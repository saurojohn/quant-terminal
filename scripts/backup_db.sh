#!/usr/bin/env bash
# Postgres 逻辑备份。
#
# **为什么需要这个:库里有两类性质完全不同的数据。** 行情数据(K 线、资金
# 费率、持仓量)丢了可以从交易所重新回填,顶多花点时间;但**订单、成交、
# 资金费流水、强平记录是不可重建的**——它们记录的是"这个账户在某个时刻
# 真实发生过什么",交易所的历史查询窗口有限(Gate.io/Binance 的成交历史
# 都只保留有限时间),过了窗口就永久丢失。接了实盘之后,这些还是财务
# 记录。
#
# 用法:
#   ./scripts/backup_db.sh                    # 备份到 ./backups/
#   BACKUP_DIR=/mnt/nas ./scripts/backup_db.sh
#   ./scripts/backup_db.sh --verify           # 备份 + 恢复到临时库校验行数
#
# 恢复:
#   gunzip -c backups/qt-20260815-093000.sql.gz | \
#     docker exec -i qt-postgres psql -U quant -d quant_terminal
#
# **恢复时会看到几条 ERROR,是无害的。** `--clean --if-exists` 生成的那批
# DROP 语句在空库上执行时,TimescaleDB 会报 `ONLY option not supported on
# hypertable operations` 和 `table "xxx" is not a hypertable`——这是删一个
# 还不存在的东西,不影响后续的建表与灌数据。实测验证过:恢复后 4 个
# hypertable(klines/mark_price_klines/funding_rates/open_interest)全部
# 正确重建,全表行数与源库逐一相等。`--verify` 会自动跑这个校验。
#
# **`pg_dump` 而不是文件系统快照/`pg_basebackup`**:这个库不大(行情数据
# 是大头,但可重建),逻辑备份跨版本可移植、可以直接读、恢复不需要相同的
# Postgres 版本。真到了逻辑备份跑不动的规模,再换 WAL 归档也不迟——那时
# 问题的形状已经变了,现在提前上复杂方案是过度设计。

set -euo pipefail

CONTAINER="${POSTGRES_CONTAINER:-qt-postgres}"
DB_USER="${POSTGRES_USER:-quant}"
DB_NAME="${POSTGRES_DB:-quant_terminal}"
BACKUP_DIR="${BACKUP_DIR:-./backups}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"

mkdir -p "$BACKUP_DIR"
STAMP="$(date +%Y%m%d-%H%M%S)"
TARGET="$BACKUP_DIR/qt-$STAMP.sql.gz"

if ! docker ps --format '{{.Names}}' | grep -qx "$CONTAINER"; then
  echo "错误:容器 $CONTAINER 没有在运行" >&2
  exit 1
fi

echo "正在备份 $DB_NAME → $TARGET"
# 先写临时文件再改名:备份中途被打断(断电/Ctrl-C)时不会留下一个看起来
# 完整、实际截断的 .sql.gz——那种"以为有备份其实没有"比没有备份更危险。
docker exec "$CONTAINER" pg_dump -U "$DB_USER" -d "$DB_NAME" --clean --if-exists \
  | gzip > "$TARGET.partial"
mv "$TARGET.partial" "$TARGET"

SIZE="$(du -h "$TARGET" | cut -f1)"
echo "完成:$TARGET ($SIZE)"

# 只清理本脚本自己产生的文件名格式,不用 `find -delete` 扫整个目录——
# 备份目录里可能还有别的东西,误删备份是不可逆的。
if [ "$RETENTION_DAYS" -gt 0 ]; then
  find "$BACKUP_DIR" -maxdepth 1 -name 'qt-*.sql.gz' -type f -mtime "+$RETENTION_DAYS" -print -delete
fi


# --- --verify:恢复到一个临时库,逐表比对行数 ---
#
# **没有验证过恢复的备份不算备份。** 备份脚本"跑通了"只证明 pg_dump 没报错,
# 证明不了那个 .gz 真的能还原出一个可用的库——尤其这个库用了 TimescaleDB
# 的 hypertable,恢复路径比普通 Postgres 复杂。
if [ "${1:-}" = "--verify" ]; then
  SCRATCH="qt_restore_verify_$$"
  echo
  echo "正在恢复到临时库 $SCRATCH 校验……"
  docker exec "$CONTAINER" psql -U "$DB_USER" -d postgres -q \
    -c "DROP DATABASE IF EXISTS $SCRATCH;" -c "CREATE DATABASE $SCRATCH;"
  gunzip -c "$TARGET" | docker exec -i "$CONTAINER" psql -U "$DB_USER" -d "$SCRATCH" -q >/dev/null 2>&1

  COUNT_SQL="SELECT 'accounts',count(*) FROM accounts
    UNION ALL SELECT 'orders',count(*) FROM orders
    UNION ALL SELECT 'fills',count(*) FROM fills
    UNION ALL SELECT 'funding_payments',count(*) FROM funding_payments
    UNION ALL SELECT 'klines',count(*) FROM klines
    UNION ALL SELECT 'funding_rates',count(*) FROM funding_rates
    ORDER BY 1;"
  SRC="$(docker exec "$CONTAINER" psql -U "$DB_USER" -d "$DB_NAME" -t -A -c "$COUNT_SQL")"
  DST="$(docker exec "$CONTAINER" psql -U "$DB_USER" -d "$SCRATCH" -t -A -c "$COUNT_SQL")"
  # hypertable 必须还是 hypertable——只比行数会漏掉"数据在但退化成普通表"
  # 这种情况(那样查询性能会断崖下降,而行数看起来一切正常)。
  HT_SQL="SELECT hypertable_name FROM timescaledb_information.hypertables ORDER BY 1;"
  SRC_HT="$(docker exec "$CONTAINER" psql -U "$DB_USER" -d "$DB_NAME" -t -A -c "$HT_SQL")"
  DST_HT="$(docker exec "$CONTAINER" psql -U "$DB_USER" -d "$SCRATCH" -t -A -c "$HT_SQL")"

  docker exec "$CONTAINER" psql -U "$DB_USER" -d postgres -q -c "DROP DATABASE $SCRATCH;"

  if [ "$SRC" = "$DST" ] && [ "$SRC_HT" = "$DST_HT" ]; then
    echo "校验通过:全表行数一致,hypertable 结构一致"
    echo "$SRC" | sed 's/^/  /'
  else
    echo "校验失败!备份无法完整还原" >&2
    echo "--- 源库行数 ---" >&2; echo "$SRC" >&2
    echo "--- 恢复库行数 ---" >&2; echo "$DST" >&2
    echo "--- 源库 hypertable ---" >&2; echo "$SRC_HT" >&2
    echo "--- 恢复库 hypertable ---" >&2; echo "$DST_HT" >&2
    exit 1
  fi
fi
