"""补齐缺失的索引:外键列 + 列表查询的排序支撑。

**背景:除了主键与唯一约束隐含的索引,这个库到 0011 为止只有一个显式的
二级索引**(`ix_auto_trade_runs_account_id_ts`,0007 建的)。数据量小的时候
看不出来,但有两类查询会随数据增长明显变慢:

1. **没有索引的外键列**——实测 16 个应用外键列上没有任何索引。Postgres
   **不会**为外键自动建索引(与 MySQL/InnoDB 不同,这是个常见的踩坑点),
   后果有两个:`ON DELETE CASCADE` 删父行时要对子表做全表扫描;按这些列
   过滤/连接的查询也走全表扫。审计类查询(某账户的杠杆调整历史、强平事件)
   正是这个形状。

2. **`WHERE account_id = ? ORDER BY <时间> DESC LIMIT N` 拿不到排序支撑**
   ——`list_orders`/`list_fills` 都是这个形状。现有的
   `(account_id, client_order_id)` 唯一索引能帮上过滤那一半,但排序键不在
   索引里,Postgres 仍然要把该账户的全部订单读出来排一遍才能取前 200 条。
   补成 `(account_id, created_at DESC)` 之后这个查询变成纯索引扫描 + 提前
   终止。

**只补真实存在的查询路径,不是把每个外键都无脑加满。** 索引不是免费的
(写放大 + 磁盘),这里每一条都能对应到 `app/repositories/` 里一个具体的
查询或一条 `ON DELETE CASCADE` 路径。

Revision ID: 0012
Revises: 0011
Create Date: 2026-08-15

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # --- 列表查询:过滤 + 排序一起吃到索引 ---
    # `TradingRepository.list_orders`:WHERE account_id ORDER BY created_at DESC LIMIT
    op.create_index(
        "ix_orders_account_id_created_at", "orders", ["account_id", "created_at"]
    )
    # `TradingRepository.list_fills`:WHERE account_id ORDER BY ts DESC LIMIT
    # (`fills.account_id` 是 0011 加的冗余列,同时也是这个索引的前缀)
    op.create_index("ix_fills_account_id_ts", "fills", ["account_id", "ts"])
    # `TradingRepository.list_funding_payments`:WHERE account_id ORDER BY funding_time DESC
    # 注意 `funding_payments` 的主键是 (account_id, instrument_id, funding_time),
    # 前缀已经覆盖 account_id 过滤,但排序键中间隔了 instrument_id,拿不到
    # 有序性;补一个 (account_id, funding_time) 让排序也走索引。
    op.create_index(
        "ix_funding_payments_account_id_funding_time",
        "funding_payments",
        ["account_id", "funding_time"],
    )

    # --- 外键列:级联删除 + 按父实体查询 ---
    # `accounts.user_id`:删用户时级联删账户;`list_accounts` 按 user_id 过滤。
    op.create_index("ix_accounts_user_id", "accounts", ["user_id"])
    # 审计表:目前只写不读(仓储层没有按账户查询这两张表的方法),这两个
    # 索引**纯粹是为了删账户时的 `ON DELETE CASCADE`**——没有索引的话每删
    # 一个账户都要全表扫这两张只增不减的流水表。等以后前端要展示"杠杆调整
    # 历史/强平记录"时,同一个索引也正好是那个查询需要的。
    op.create_index("ix_leverage_changes_account_id", "leverage_changes", ["account_id"])
    op.create_index("ix_liquidation_events_account_id", "liquidation_events", ["account_id"])
    # `fills.order_id`:删订单时级联删成交;`list_fills` 的 JOIN 也走这一列。
    op.create_index("ix_fills_order_id", "fills", ["order_id"])
    # `instrument_id` 系列:删合约时的级联(下架清理),以及
    # `latest_fill_ts` 这类按 (account_id, instrument_id) 过滤的查询。
    op.create_index("ix_orders_instrument_id", "orders", ["instrument_id"])
    op.create_index("ix_positions_instrument_id", "positions", ["instrument_id"])
    op.create_index(
        "ix_funding_payments_instrument_id", "funding_payments", ["instrument_id"]
    )
    # 用户维度的资源列表(`BacktestRunRepository`/`MLModelRunRepository` 都是
    # `ScopedRepository`,每次查询都带 user_id 过滤)。
    op.create_index("ix_backtest_runs_user_id", "backtest_runs", ["user_id"])
    op.create_index("ix_ml_models_user_id", "ml_models", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_ml_models_user_id", table_name="ml_models")
    op.drop_index("ix_backtest_runs_user_id", table_name="backtest_runs")
    op.drop_index("ix_funding_payments_instrument_id", table_name="funding_payments")
    op.drop_index("ix_positions_instrument_id", table_name="positions")
    op.drop_index("ix_orders_instrument_id", table_name="orders")
    op.drop_index("ix_fills_order_id", table_name="fills")
    op.drop_index("ix_liquidation_events_account_id", table_name="liquidation_events")
    op.drop_index("ix_leverage_changes_account_id", table_name="leverage_changes")
    op.drop_index("ix_accounts_user_id", table_name="accounts")
    op.drop_index(
        "ix_funding_payments_account_id_funding_time", table_name="funding_payments"
    )
    op.drop_index("ix_fills_account_id_ts", table_name="fills")
    op.drop_index("ix_orders_account_id_created_at", table_name="orders")
