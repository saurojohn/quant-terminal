# Task List: 加密货币期货量化终端

> 设计依据 [docs/DESIGN.md](../docs/DESIGN.md),阶段划分见 [tasks/plan.md](plan.md)。
> 按顺序执行。★ 标记的是全项目正确性关键任务,测试要求最高。

**已确定的范围参数**(贯穿全部任务):
Gate.io 为主 / Binance 次 · 标的池 10-20 个 · 杠杆可随时调 · **回测按 T+1 开盘价成交**
**数据窗口由交易所保留期决定**(Task 6 实测推翻了原定的 2024-01-01):完整回测近 180 天、1h 价格近 416 天、**1d 可回到合约上市日(BTC/ETH 约 2,450 根,2019-11 至今)** —— 详见 DESIGN.md §1

---

## Phase 0 — 脚手架与数据模型

### Task 1: 项目脚手架

**Description:** monorepo 结构、FastAPI 后端骨架、React+TS 前端骨架、docker-compose(postgres+timescaledb / redis)、lint 与测试基础配置。无业务逻辑。

**Acceptance criteria:**
- [x] `docker compose up` 拉起 postgres(含 TimescaleDB 扩展)+ redis,后端连通两者
- [x] 后端 `/health` 返回 200 并含数据库/Redis 连通状态
- [x] 前端可访问并成功调用 `/health`

**Verification:**
- [x] `docker compose up -d && curl localhost:8000/health` 返回 `{"status":"ok","db":true,"redis":true}`
- [x] `cd backend && pytest` 通过;`cd frontend && npm run build` 成功

**Dependencies:** None · **Scope:** M

---

### Task 2: 核心枚举与值对象

**Description:** 定义 `DESIGN.md §4` 中的全部枚举与不可变值对象(`ContractType`/`OrderType`/`OrderStatus`/`MarginMode`/`PositionMode`/`Instrument`/`MarginTier` 等),并建立 Decimal 使用规约(资金相关字段禁用 float,由类型检查保证)。

**Acceptance criteria:**
- [x] 枚举与 dataclass 与设计文档一致,全部类型标注完整
- [x] Decimal 工具函数完成:按 `tick_size`/`qty_step` 取整(向下取整,不能超出交易所精度)
- [x] mypy strict 模式无错误

**Verification:**
- [x] `pytest backend/tests/test_value_objects.py` 通过,含取整边界用例(如 qty_step=0.001 时 0.0015 → 0.001)
- [x] `mypy backend/app --strict` 无错误

**Dependencies:** Task 1 · **Scope:** S-M

---

### Task 3: 数据库 schema 与迁移(多用户就绪)

**Description:** 用 Alembic 实现 `DESIGN.md §6` 全部表。时序表建为 TimescaleDB hypertable。**所有业务表带 `user_id` 外键**,并实现强制作用域过滤的基类 Repository。seed 一个默认用户。

**Acceptance criteria:**
- [x] 全部表建成,时序表为 hypertable 且配置了压缩策略
- [x] `alembic upgrade head` / `downgrade base` 均可执行
- [x] 基类 Repository 强制 `user_id` 作用域,**绕过作用域的查询在测试中被检测到并失败**
- [x] 默认用户 seed 脚本可执行且幂等

**Verification:**
- [x] `pytest backend/tests/test_repository_scoping.py` 通过 — 含"用户A无法读取用户B数据"的测试
- [x] `alembic upgrade head` 后 `\dt` 与 `SELECT * FROM timescaledb_information.hypertables` 符合预期

**Dependencies:** Task 2 · **Scope:** M

---

## ✅ Checkpoint 0 — 地基
- [x] `docker compose up` 一条命令起全栈
- [x] 迁移可正反向执行,无残留
- [x] 多用户隔离测试通过

---

## Phase 1 — 交易所抽象层与数据采集

### Task 4: ExchangeAdapter 协议 + CCXT 通用实现

**Description:** 定义 `DESIGN.md §5.1` 的 `ExchangeAdapter` 协议,实现 `CcxtAdapter` 作为通用后端。含符号规范化(交易所原始符号 ↔ `BTC/USDT:USDT`)、限频器、退避重试。

**Acceptance criteria:**
- [x] 协议定义完整,`CcxtAdapter` 实现全部只读方法(一致性由 mypy 静态断言守护,非仅 `runtime_checkable`)
- [x] 符号规范化双向可逆,覆盖两家交易所的命名差异
- [x] 限频器在触发 429 时按 `Retry-After` 退避,不崩溃、不丢请求

**Verification:**
- [x] `pytest backend/tests/test_ccxt_adapter.py` 通过(用录制的 fixture,不打真实网络)
- [x] 符号规范化的 property test:任意合约 `denorm(norm(s)) == s`

**后续加固(代码审查发现,2026-08-11):**

1. **`fetch_instruments()` 对 `load_markets()` 返回的每个市场做同步转换(`_market_to_instrument`),原来没有 try/except——单个市场字段格式异常(下架过渡期、新上线还没补全字段等)会让整个方法直接抛异常,`backfill.py` 一次性拉全部合约(Gate.io 实测 889 个线性永续)因此全军覆没,不是只丢一个合约。** 用真实验证确认了这不是纸上谈兵:构造一个 `precision.price` 为非法字符串的市场,不加保护时 `Decimal(str(value))` 抛 `decimal.InvalidOperation`,`fetch_instruments()` 整个失败。修复:单个市场解析失败只记 `logger.exception` 并跳过,不影响其余市场。**但只吞"这个市场数值/字段格式有问题"这一类错误,不吞 `KeyError`**——`BinanceAdapter._market_to_instrument` 故意对缺失的 `PRICE_FILTER` 之类抛 `KeyError`(既有测试 `test_missing_filter_raises_rather_than_silently_defaulting` 明确要求整批硬失败),那不是"这一个市场碰巧数据格式怪",是"我们对交易所 schema 的假设整体不成立",继续跑只会让精度校验静默失效,该场景刻意保留硬失败。第一版实现用了裸 `except Exception`,把这条既有测试跑挂了才发现这个区分是必要的,收窄成 `(ValueError, TypeError, ArithmeticError, OverflowError, OSError)` 后两种场景各自的行为都对了。真实验证:新增 `test_one_malformed_market_does_not_take_down_the_whole_batch`,并手动临时去掉 try/except 确认旧代码确实会在这个场景下抛出 `InvalidOperation` 崩掉整批,不是臆测的失败模式。
2. 后端全量验证:`uv run pytest`(1129 个用例,新增 1 个)/`ruff check`/`mypy --strict` 全部通过。

**Dependencies:** Task 2 · **Scope:** M

**实测发现(已回写 DESIGN.md AD-2):**
- 38% 的 Gate.io 线性永续**不是 8 小时**资金费周期 — 硬编码 8 会错四成合约
- Gate.io 与 Binance 的维持保证金**是同一个速算额公式**;速算额可由档位连续性推导,无需交易所特供字段(19 档真实数据逐档验证)
- 张/币换算不止影响下单数量 — **K线 volume 与 openInterestAmount 同样以张计**

---

### Task 5: Gate.io 原生适配器 ★★(主交易所)

**Description:** Gate.io 是本项目的主交易所。实现原生适配器,覆盖 CCXT 归一化不可靠的精度敏感部分。**最高优先级的两项是合约乘数换算与保证金模型** —— 见 `DESIGN.md AD-2`。

**Acceptance criteria:**
- [x] **合约乘数(`quanto_multiplier`)正确解析**;`to_contracts()` / `from_contracts()` 实现完成 — Gate.io 数量以「张」计,策略层以「标的数量」思考,换算完全由 adapter 承担
- [x] 合约规格(tick_size / qty_step / min_qty / min_notional / contract_size / max_leverage)**逐项对照 Gate.io 官方 API 验证**,全部从原始 payload 解析,不依赖 CCXT 的二手归一化
- [x] 风险限额体系正确映射到 `MarginTier`(走官方 `risk_limit_tiers` 端点直读 `deduction`)
- [x] `funding_interval_hours` 按合约读取,**不硬编码为 8**
- [x] `margin_model` 标记为 `RISK_LIMIT`

**Verification:**
- [x] `pytest backend/tests/test_gateio_adapter.py` 通过(48 个用例)
- [x] **换算 property test**:8 个合约 × 5 种数量,`from_contracts(to_contracts(q)) == q` 全部无损
- [x] 抽取 3 个合约(BTC/ETH/2Z),保证金档位与官方端点逐档比对一致
- [x] 断言 1h / 4h / 8h 三种资金费周期各有合约被正确解析
- [x] **交叉验证**:官方直读的 `deduction` 与「连续性推导」结果逐档一致

**Dependencies:** Task 4 · **Scope:** M · ★★ 精度关键 — 合约乘数错误会导致全部仓位数量级出错

**实测发现(已回写 DESIGN.md AD-2):**
- **必须发 `X-Gate-Size-Decimal: 1` 请求头** — 否则 15 个小数张合约(含 **ETH/SOL/XRP/TRX/PEPE**)的 `order_size_min` 被**静默截断成 0**。CCXT 不发此头且完全不解析 `enable_decimal`
- 实盘对比:原生 vs 通用适配器在 ETH/SOL/XRP 上 `qty_step`/`min_qty` **6 处不一致,恰好都差 10 倍**
- 费率应取合约自身的 `maker_fee_rate`/`taker_fee_rate`,与 CCXT 统一层不同(BTC maker: **−0.0001 vs 0.0002**,符号相反)

---

### Task 5b: Binance 原生适配器 ★(次交易所 + 交叉验证基准)

**Description:** Binance 适配器,一半价值在扩展覆盖,另一半在**作为 Gate.io 数据的交叉验证基准**(Task 7 使用)。注意其保证金模型为分档速算额(`TIERED_DEDUCTION`),与 Gate.io 不同。

**Acceptance criteria:**
- [x] 合约规格与官方 `exchangeInfo` 一致;`contract_size` 恒为 1(无张这一层),但仍走同一换算接口
- [x] 分档维持保证金(含 `cum` 速算额)正确解析,字段映射对照官方文档核实
- [x] `margin_model` 标记为 `TIERED_DEDUCTION`
- [x] **两种保证金模型在内核看来行为一致** — 同一个 `maintenance_margin()` 同时吃两家档位表,内核无分支

**Verification:**
- [x] `pytest backend/tests/test_binance_adapter.py` 通过(34 个用例)
- [x] **内核无硬编码检查**:AST 静态扫描(交易所名 / import / 魔数三类),含 9 个自检证明扫描器真能抓到违规
- [x] 抽取 3 个合约(BTC/ETH/XTZ),`cum` 与连续性推导逐档一致 —— **跨交易所验证同一保证金模型**

**Dependencies:** Task 5 · **Scope:** M · ★ 精度关键

**实测发现:**
- **Binance 同样不能假设 8 小时**:416 个 4h、111 个 8h、3 个 1h(比 Gate.io 更极端)
- **保证金档位需签名鉴权**(`/fapi/v1/leverageBracket`)。项目未配置 Binance 凭据 → 无凭据时抛可操作错误而非返回空档位。**不阻塞**:Binance 的职责是价格交叉验证(公开数据)
- **CCXT 对 Binance 的归一化是准确的** —— Task 5 的失真是 Gate.io 小数张迁移的特例,非普遍问题
- 修正缺陷:`PENDING_TRADING` 曾被误映射为 `DELISTED`,会让新上市合约被永久排除出标的池
- ⚠️ **合约集合混有 153 个 `TRADIFI_PERPETUAL`(股票/指数永续)**,Gate.io 亦有。未做静默过滤(标的池是用户白名单),但混入因子横截面会污染结论 — **待确认是否需要过滤**

---

### Task 6: 历史数据回填服务

**Description:** 批量回填 K线、**资金费率历史、标记价K线、持仓量历史**。支持按交易所+合约+时间范围,分页拉取,幂等重入。提供 CLI。

**Acceptance criteria:**
- [x] `python -m app.cli backfill --exchange gateio --symbol BTC/USDT:USDT --since 2024-01-01` 回填四类数据
- [x] 重复运行幂等,不产生重复行(实测:拉取 10,000 / 新增 0)
- [x] 支持批量回填标的池,失败的合约不阻塞其他合约,输出汇总报告
- [x] 优先回填 1h + 1d 周期;1m 需显式指定

**Verification:**
- [x] `pytest backend/tests/test_backfill.py` 通过(24 个用例,含重入幂等)
- [x] 实际回填 3 个合约,行数精确吻合:BTC/ETH 各 10,000 根 K 线(=10000 点上限)、540 条资金费(180天÷8h)、4,320 条持仓量(180天×24)
- [x] 耗时基准:3 合约 × 4 类数据 ≈ 83 秒(约 25 页/合约/类)

**后续加固(代码审查发现,2026-08-11):**

1. **`run()` 对多个合约完全顺序执行(`for symbol in symbols: await self._backfill_symbol(...)`),标的池越大耗时越是线性叠加。** 想直接加并发,但 `AsyncSession` 不是并发安全的——多个协程共享同一个 session 并发跑会破坏它的内部状态,这不是"测试没覆盖到"的边缘情况,是 SQLAlchemy 文档明确写明的用法禁忌。修复:`run()` 新增可选的 `sessionmaker`/`concurrency` 参数,提供 `sessionmaker` 时用 `asyncio.Semaphore` 限定并发数,每个并发任务开一个全新的 `BackfillService`(复用同一个 `adapter` 实例——CCXT 的 `enableRateLimit` 本来就是为并发调用设计的),各自持有独立 session;不提供 `sessionmaker` 时(默认,全部既有测试走这条路径)行为与之前完全一致。CLI 接入,新增 `--concurrency`(默认 5)。
2. **第一版测试直接把并发 session 和测试用的 `db_session` fixture 混用,结果整个测试卡死(120s 超时),真实复现了一次死锁。** 根因:`db_session` 靠 `join_transaction_mode="create_savepoint"` 实现"测试结束自动回滚",主 session 插入合约行的 `commit()` 因此只落到 SAVEPOINT,从未真正对其他连接可见;并发 worker 各自开的独立连接尝试写外键指向这个"合约"的 K 线行时,Postgres 阻塞等待那笔看不见的插入结束,而 `db_session` 又要等并发 worker 跑完才能继续——真实死锁,不是测试写错断言那种"跑得慢"。生产环境不会有这个问题(`get_sessionmaker()` 产出的 session 每次 `commit()` 都是真提交),纯粹是测试夹具的产物。修复:并发相关的测试改用同一个真实、独立提交的 `sessionmaker` 做主 session,不借用 `db_session`。真实验证:`TestConcurrentBackfill` 两个用例——一个用会睡眠+计数在飞请求数的替身适配器证明"真的重叠执行"且"没超过并发上限",另一个证明并发路径下失败合约隔离、K 线正确写入,结果与顺序路径完全一致。又用 `uv run python -m app.cli backfill --exchange gateio -s BTC/USDT:USDT -s ETH/USDT:USDT -s SOL/USDT:USDT --since 2026-07-01 --interval 1h --skip-open-interest --concurrency 3` 对真实 Gate.io + 真实开发环境 Postgres 跑了一遍:18.5 秒回填 3 个合约共 2,567 行,3 个合约全部成功,报告输出格式与顺序路径一致。
3. 后端全量验证:`uv run pytest`(1132 个用例,新增 2 个)/`ruff check`/`mypy --strict` 全部通过。

**Dependencies:** Task 5 · **Scope:** M

**⚠️ 重大发现 — 推翻了"数据自 2024-01-01"的范围假设(已回写 DESIGN.md §1):**
- Gate.io 硬性保留期:**1h K线 ~416 天、资金费率与持仓量仅 180 天**(Binance 对照:K线/资金费可回 2019 年,但持仓量只有 30 天)
- **决定:守住 Gate.io、缩短窗口** —— 资金费率是交易所特有的经济量,跨所借用会在最关键的盈亏分项上引入系统性偏差
- 新增 `ExchangeAdapter.retention()`:回填**钳制并如实报告**,而非撞 API 报错或静默截断

**修复的两个 bug:**
- **第三处 CCXT 缺陷**:`ccxt/gate.py` 把毫秒当秒传给 `from`,持仓量**静默返回空列表**(不报错)。三处里最隐蔽 —— 前两处让数值错,这处让数据消失
- **新上市合约静默回填 0 行**:钳制只考虑保留期、未考虑上市时间,请求起点早于上市时 Gate.io 返回空页,分页循环见空即退。实测 CXMT(上市 21 天)修复后从 0 行 → 1,684 行

**第四处、事后补记的 bug(Task 10 浏览器验证时发现,不是本 Task 完成时测出的):**
- **`quote_volume`(成交额)在数据库里恒为 0 —— 不分交易所、不分周期,100% 命中。**
  根因在通用适配器 `app/exchanges/ccxt_adapter.py` 的 `_row_to_kline`:**CCXT 的统一
  OHLCV 数组只有 6 个字段**(t/o/h/l/c/v),压根不含成交额——Gate.io futures 原始
  K 线响应本身就没有这个字段,Binance 的原始响应虽然有,但 CCXT 统一层照样把它
  丢在外面不透传。当初写 `_row_to_kline` 时只映射了这 6 个字段,`quote_volume`
  从未被赋值,落库时默认成 0,**测试从未覆盖这个字段**(`test_maps_ohlc_and_timestamp`
  只断言了 OHLC 与时间戳),所以两个月都没被发现,直到 Task 10 的前端"24h 成交额"
  列显示成一片 0 才暴露出来。

  修复:用 `volume(标的数量) × close` 近似(volume 缺失时同样返回 `None`,不假装
  算出一个 0)。这是行情看盘场景下的标准做法——精确成交额需要按逐笔成交加权求和,
  K 线粒度下根本拿不到那份数据,近似值远好于恒为 0(0 在任何按成交额排序/筛选的
  地方都是最坏答案)。新增回归测试钉死"近似值非零"与"volume 为 None 时不编造 0"
  两条,并对已入库的 50,457 行历史数据做了一次性 SQL 回填订正(`quote_volume =
  volume × close`,不需要重新拉取交易所历史)。

  **这次教训不是"漏了一个字段"本身,是"字段漏了但测试和验收都没暴露"。**
  `test_maps_ohlc_and_timestamp` 这个名字已经诚实地说明了它只测 OHLC——`quote_volume`
  从一开始就不在任何断言的覆盖范围内,是真正的盲区,不是被测漏判。Task 6 完成时
  的验收标准("行数精确吻合")也只关心行数,不关心每一列的值是否合理。这类
  "字段存在、类型对、默认值合理到不会报错、但语义上完全是假的"的 bug,不靠专门
  设计的回归测试几乎测不出来——它不会让任何下游计算崩溃,只会让结果安静地错。

**测试基础设施改进:** 测试改用独立数据库(`*_test`)。此前与开发库共用,一次真实回填写入的 2 万行让测试因无关原因失败 —— 测试结果不该取决于昨天回填过什么

---

### Task 7: 数据质量校验层

**Description:** 数据可信度是整个系统的地基。实现:缺口检测(时间序列连续性)、异常价格检测(超过 N 倍滚动标准差)、OHLC 逻辑校验(`low <= open,close <= high`)、跨交易所同标的价格交叉验证。输出质量报告。

**Acceptance criteria:**
- [x] 能报告任一合约+周期的缺失时间段,并触发自动补齐(`--fill-gaps`,逐缺口按区间拉取)
- [x] 异常价格与 OHLC 逻辑错误被标记并记录,不静默通过
- [x] **跨交易所交叉验证**:Gate.io vs Binance 价差统计 + 超阈告警
- [x] 生成人类可读的数据质量报告(`app.cli quality`)

**Verification:**
- [x] `pytest backend/tests/test_data_quality.py` 通过(41 个用例)— 每类检测都配"干净数据不误报 + 注入缺陷必报警"一对测试
- [x] 对真实数据跑质量报告并人工审阅:**BTC/ETH 各 10,000 根,100% 完整度,零缺口零 OHLC 违规**

**Dependencies:** Task 6 · **Scope:** M

**人工审阅结论(Checkpoint 1 输入):**
- 12 条统计离群项**全部判定为真实行情**。关键证据:BTC 与 ETH 在**四个完全相同的时间戳**上同时被标记(2025-12-01 00:00 等)—— 两资产同步大幅波动是全市场事件的特征,数据错误则应是单合约独有的。幅度 1.9%–7.5%,对加密 1h 正常
- **跨交易所验证:10,000 个可比时点,BTC 价差中位 0.0060% / 最大 0.0891%,ETH 中位 0.0073% / 最大 0.8591%,零处超阈**。这是 Gate.io 数据可信的最强证据

**设计要点:**
- 检查按**确定性**分层:OHLC 违规(确定是错)/ 缺口(缺了但未必是错)/ 跨所价差(可疑)/ 统计离群(仅供审阅)。混在一起会让真错误淹没在统计噪声里
- 统计离群定为 WARNING 而非 ERROR —— 把它当错误处理会在真实暴涨暴跌上误删有效数据,比漏检更糟

**修复的两个缺陷:**
- **报告给出虚假信心**:`max_divergence` 原本取"超阈项的最大值",没有超阈项时显示 **0.0000%** —— 读起来像"两家完全一致",实际只是"没超阈"。会掩盖价差从 0.001% 漂移到 0.5% 这类真实信号。已拆成与阈值无关的 `max_observed` + `median_observed`
- **测试用了病态数据**:合成的平滑序列收益率near-恒定、滚动标准差趋近 0,任何扰动 z-score 都飙到 87511σ,导致阈值灵敏度测试得出错误结论。改用带真实噪声的序列 + 断言**单调关系**而非具体阈值结果

---

### Task 8: 实时行情采集服务

**Description:** WebSocket 订阅多交易所实时数据:成交价、标记价、K线、资金费率。写入 Redis 并 pub/sub 广播。断线自动重连,重连后补齐断线期间的数据缺口。

**Acceptance criteria:**
- [x] 可同时订阅两家交易所多个合约的成交/标记价/K线
- [x] 断线自动重连,**重连后自动回补断线期间缺失的 K 线**
- [x] Redis 中的最新价与标记价持续更新,带 `ts` + `received_at` 双时间戳
- [x] K 线**只在收盘后落库** —— 未收盘 K 线的 high/low/close 还会变,写进历史表就是未来函数

**Verification:**
- [x] `pytest backend/tests/test_realtime_collector.py` 通过(24 个用例,含断线重连与回补)
- [x] 实盘冒烟(Gate.io 75s):成交 729 / 标记价 99 / K线 58,**零重连**
- [x] 实盘冒烟(Binance 70s):成交 2113 / 标记价 67 / K线 230,**零重连**
- [x] Redis 内容与陈旧检测已验证

**Dependencies:** Task 5 · **Scope:** M

**实测发现 —— Gate.io 的 WS 能力有两处缺失:**
- **不支持 `watchMarkPrice`**(Binance 支持)。但其 ticker 频道本身携带 `markPrice`/`indexPrice`,原生适配器改走 `watch_tickers` 取到 —— 能力是有的,只是在协议假设之外的方法上
- **不支持 `watchOHLCVForSymbols`**(多合约 K 线订阅)。首次实盘冒烟时 K 线 0 条、7 次重连才暴露出来。通用适配器改为**按 `has` 探测能力、自动降级为多条单合约订阅并流**
- 教训:**方法存在 ≠ 支持**。ccxt.pro 在基类上定义了全部 `watch_*`,不支持的交易所调用时才抛 `NotSupported`,真正的判据是 `has` 字典

**协议变更:** 三个 `watch_*` 统一返回 `(symbol, 数据)` 元组。多合约共用一条订阅时,一条不知道归属的成交/标记价是没有用的 —— mypy 在我只改了 K 线时抓到了这个不一致

**测试基础设施:** 采集器的时间源改为可注入。K 线收盘判定依赖"现在几点",挂在墙上时钟上会让同一份测试数据在不同时刻跑出不同结果(我踩了这个坑,三个回补测试因此失败)

---

## ✅ Checkpoint 1 — 数据可信 ⚠️ 人工审阅(必须与用户确认后再继续)
- [ ] Gate.io 合约规格正确入库,**尤其是 `contract_size` 合约乘数**,抽样与官网一致
- [ ] 张数 ↔ 标的数量换算双向可逆,property test 通过
- [ ] 两家交易所保证金模型均正确,内核无硬编码检查通过
- [ ] K线/资金费/标记价/持仓量自 2024-01-01 起无缺口,质量报告无未解决问题
- [ ] Gate.io ↔ Binance 同标的价格交叉验证一致
- [ ] **与用户确认:K线主周期(1h/1d 优先,1m 是否需要)**

---

## Phase 2 — 行情看盘 UI(首个可演示成果,可与 Phase 3 并行)

### Task 9: 行情 REST + WebSocket API

**Description:** `GET /api/exchanges`、`GET /api/instruments`(支持按交易所/合约类型筛选)、`GET /api/klines`、`GET /api/funding-rates`、`WS /ws/market`(动态订阅实时价格/标记价)。

**Acceptance criteria:**
- [x] 接口参数校验完整,非法 interval / 未知合约返回 422 并附说明
- [x] WS 支持动态订阅/退订,单连接可跨交易所订阅
- [x] K线接口在百万行量级下 p95 < 200ms(**实测 43.93ms**,余量近 5 倍)

**Verification:**
- [x] `test_market_api.py`(18 项)+ `test_market_ws.py`(10 项)通过;全量 **589 passed**,ruff / mypy --strict 干净
- [x] WS 用真实 Redis 验证跨交易所订阅、退订生效、协议错误不断连(未用 websocat——
      `TestClient.websocket_connect` 走的是同一套真实 ASGI + Redis 路径,断言更精确)
- [x] **性能实测**:100 万行 1m K 线(原始 SQL 批量写入,绕开 ORM 逐行开销),
      P50 14.04ms / P95 43.93ms / P99 324.93ms;`EXPLAIN ANALYZE` 确认走的是
      hypertable 按 chunk 的 `Index Scan Backward`,没有顺序扫描

**实测发现:**

1. **`limit` 参数必须从"最新"一端取,方向选错会让分页永远卡在最旧的历史。**
   K 线/资金费率表可能有远超 `limit` 的行数,"取前 N 行"与"取最新 N 行"
   在这种情况下是不同的结果集。图表的"拖动加载更早历史"要的是后者。
   已写成回归测试:10 根 bar 里 `limit=3` 必须拿到第 7/8/9 小时,不是第 0/1/2。

2. **`TestClient`(独立线程跑 ASGI)与 `db_session` fixture(pytest-asyncio 主循环
   建的 asyncpg 连接)混用会直接报错** `attached to a different loop`。
   REST 测试因此改用 `httpx.AsyncClient` + `ASGITransport`——它在当前事件循环里跑,
   天然与 fixture 共享同一个循环,不需要引入额外的兼容层。

3. **同一个坑在 WS 测试里以更隐蔽的形式复现:不是报错,是挂死。**
   `get_redis()` 是 `@lru_cache` 单例,第一次调用时绑定在调用它的那个事件循环上;
   `TestClient` 每次 `websocket_connect()` 都在**新**线程的**新**循环里跑。
   第一个测试正常(第一次绑定),第二个测试的连接会拿到第一个测试那个循环上的
   Redis 客户端——redis-py 内部的锁绑死在原循环,跨循环等待永不返回。表现是
   `pytest` 卡住不动,不是任何断言失败,排查耗时明显长于前两条。
   修法:每个测试前 `get_redis.cache_clear()`;测试端用于发布广播的 Redis 连接
   则完全独立创建、即用即抛,不与被测应用共享。

4. **性能验证选择"接近生产的真实路径",不是"最省事的路径"。** 直接用原始 SQL
   批量写入 100 万行(ORM 逐行 upsert 在这个量级下本身就会成为写入侧瓶颈,
   与本次要测的读取延迟无关),但**查询端严格走 `MarketDataRepository.load_klines`**
   ——即 API 实际会用的同一条代码路径,而不是另写一条"更快"的裸 SQL 去测。
   `EXPLAIN ANALYZE` 附带确认延迟数字的来源:hypertable 按 chunk 分别做
   `Index Scan Backward` 再 `ChunkAppend`,而不是整表顺序扫描——这是它能在
   百万行下仍有 4.5 倍余量的原因,不是巧合。

**Dependencies:** Task 8 · **Scope:** M · **Status: ✅ 完成**

---

### Task 10: 前端行情列表

**Description:** 跨交易所合约列表:交易所标识、最新价、24h 涨跌、成交额、**当前资金费率与下次结算倒计时**、持仓量。支持搜索、排序、自选。

**Acceptance criteria:**
- [x] 列表按 WS 实时更新价格,涨绿跌红闪动(CSS keyframe + `version` 计数器强制重放)
- [x] 显示资金费率与倒计时,精确到秒、客户端每秒自行推进
- [x] 支持按交易所筛选、搜索、按任意列排序(null 值稳定排在末尾)、自选持久化(zustand + localStorage)
- [x] 持仓量列(计划外新增,见实测发现 1)

**Verification:**
- [x] `npm run test` 通过:37 项纯逻辑单测(排序/筛选/涨跌方向/watchlist/订阅差集)
      + 10 项 `MarketList` 组件测试(WS 推送更新行、跨交易所隔离、搜索/筛选/排序/自选交互);
      全量 **49 passed**,`tsc -b` 与 `oxlint` 干净
- [x] **浏览器验证**:真实后端(:8010)+ 真实 Redis + 真实 Gate.io/Binance WS 采集器跑 90 秒,
      5 个合约(2 家交易所)同屏,BTC/ETH/CXMT 价格实时跳动,green/red 双向闪动同时观测到,
      搜索"ETH"正确过滤,点击星标正确切入自选并高亮

**实测发现:**

1. **`/api/open-interest` 端点是 Task 10 过程中新增的,不在 Task 9 原计划里。**
   Task 9 的验收清单没列持仓量接口,但 Task 10 的列表明确要求这一列,且 `open_interest`
   表与写入逻辑（`upsert_open_interest`）在 Task 8 就已就绪,只是没有对应的读接口。
   照 Task 9 建立的模式(`load_latest_funding_rate` → `/api/funding-status`)补了
   `load_latest_open_interest` → `/api/open-interest`,**允许返回 `null`**——
   不是所有合约都持续采集 OI(采集器只订阅白名单),端点必须能表达"合约存在但没有
   OI 数据"与"合约不存在"(422)的区别,不能用同一个空响应混淆两者。

2. **⚠️ 后端完全没有配置 CORS,浏览器验证第一步就全军覆没。** `fetch` 到
   `/api/instruments` 与 `/health` 全部被浏览器拦在 CORS 阶段,连请求都没发出去
   (`net::ERR_FAILED`)。这在集成测试(`httpx.AsyncClient` 直接跑 ASGI app)里
   **不会被发现**——CORS 是浏览器自己的同源策略,不经过真实浏览器根本测不出来。
   Task 9 标记完成时测试全绿,是因为它的测试从没让一个真实浏览器发起过跨源请求。
   补了 `CORSMiddleware` + `Settings.cors_origins`(默认只放行 Vite 开发端口,
   本项目单用户自用不需要更宽的默认值)。**这是"浏览器验证"这一验收步骤本身
   存在的理由**——它抓到的正是自动化测试结构性抓不到的一类问题。

3. **`24h 成交额`列显示全为 0,但不是前端的 bug。** 追到 `/api/klines` 的真实响应:
   `volume` 字段有正常的非零值,`quote_volume` 字段却全部是 `0E-8`。前端按真实数据
   正确算出了 0——问题出在更早的 Gate.io K 线解析/回填(Task 6)。没有顺手"捎带修一下",
   已拆成独立的后台任务留痕,原因见下一条。

4. **发现处理原则:能在当前任务范围内验证清楚"是不是自己的 bug"就动手查,
   查完确认不是,就不顺手改。** 本任务里两类"数据不对"的表现(最新价空白、
   成交额为 0)初看一样可疑,但根因完全不同:前者是环境没启动实时采集器
   (补跑采集器验证后正常,不是 bug);后者是上游数据管线的真实缺陷(与本次
   改动无关)。分别验证清楚之后,一个继续跑通验收,另一个开一个独立任务——
   没有为了让本任务"看起来更完整"就顺手把 Task 6 的代码也改了。

5. **StrictMode 下控制台会出现一条 `WebSocket is closed before the connection is
   established` 警告,这是预期噪音,不是 bug。** React 19 StrictMode 在开发环境下
   会把每个 effect 多跑一轮(mount→cleanup→mount)来暴露副作用泄漏;`useMarketSocket`
   的连接生命周期 effect 因此在开发模式下必然先建一条连接又立刻关掉,再建真正存活的
   那条。这条警告只在 `import.meta.env.DEV` 下出现,生产构建没有 StrictMode 双调用,
   不会有这条日志。

6. **`vitest 4` 把 `test.poolOptions` 挪成了顶层字段,静默不生效而不是报错。**
   最初想用 `test.poolOptions.forks.execArgv` 关掉 Node 25 的实验性全局 `localStorage`
   (它会遮蔽 jsdom 提供的完整实现,导致 `persist` 中间件的 `setItem` 直接抛
   "not a function"),配置写完测试**依旧报同样的错**,且没有任何警告说明配置
   被忽略。用 `NODE_OPTIONS` 环境变量直接跑通后才对比出 `poolOptions` 已经不认——
   改成顶层 `pool: 'forks'` + `env: { NODE_OPTIONS: ... }` 后 vitest 打出明确的
   deprecation 提示,才确认找对了位置。**没有报错的配置项不代表配置生效了。**

**后续加固(代码审查发现,2026-08-11):**

7. **`MarketList.tsx` 对页面上展示的每个合约都用 `useQueries` 单独轮询资金费率(30s)和持仓量(30s)——Gate.io 一家就有 889 个线性永续,意味着每 30 秒上千次独立 HTTP 请求,浏览器和后端都扛不住这个量级。** 修复分两半:后端(`app/api/market.py`)新增 `POST /api/funding-status/batch`/`POST /api/open-interest/batch`,一次请求覆盖任意多个合约——`MarketDataRepository` 新增 `load_latest_funding_rates_for`/`load_latest_open_interest_for`,用 Postgres `DISTINCT ON` 一条查询取回每个合约各自最新一条记录,不是 `len(instrument_ids)` 条;`InstrumentRepository` 新增 `resolve_ids` 批量把 `(exchange, symbol)` 解析成 `instrument_id`。前端把两组 `useQueries` 换成两个批量 `useQuery`,查询键跟着当前合约集合变化。K 线(daily-stats,60s 间隔、payload 更大)暂不批量,留作后续——这次先解决轮询频率最高、payload 最小、因此请求数放大效应最明显的那两项。真实验证:后端新增 6 个测试(批量端点结果与逐个调用完全一致、未知合约静默缺席不报错、空列表 422),前端新增测试断言批量函数各自只被调用一次且带上了列表里的全部合约。又用浏览器实测走了一遍完整流程——第一次打开页面资金费率/持仓量列全是"—",查网络请求发现 `POST .../batch` 返回 404:本机长期跑着的开发用 `uvicorn`(没开 `--reload`)还是改动前的旧代码,重启后再看,两个批量请求各只发了一次、都是 200,六行数据的资金费率/持仓量列全部正确渲染。
8. 全量验证:后端 `uv run pytest`(1137 个用例,新增 6 个)/`ruff check`/`mypy --strict` 全部通过;前端 `npx tsc --noEmit`/`npx vitest run`(263 个用例,新增 2 个)/`npm run build` 全部通过。

**Dependencies:** Task 9 · **Scope:** M · **Status: ✅ 完成**

---

### Task 11: 前端 K 线图表 + 指标

**Description:** `lightweight-charts` 渲染 candlestick,周期切换、拖动加载历史、十字光标读数。叠加 MA/MACD/RSI,并支持**在副图叠加资金费率与持仓量**。

**Acceptance criteria:**
- [x] 周期切换与分页加载历史正常(8 个周期按钮;滚到起点附近自动用最早一根的
      时间当 `end` 翻页,新旧两批按 `open_time` 去重合并)
- [x] MA(7/25/99)/MACD(12/26/9)/RSI(14)可独立开关,数值与手算用例一致
- [x] 副图可显示资金费率历史与持仓量曲线(计划外新增 `/api/open-interest-history`
      端点,见实测发现 1)

**Verification:**
- [x] `npm run test` 通过:**指标 15 项 + 图表数据处理 23 项 + 组件 11 项 = 83 passed**,
      `tsc -b` / `oxlint` 干净;后端同步新增 4 项测试,全量 **598 passed**
- [x] 指标用手算用例验证(不是"跑起来看着像"):SMA/EMA 用等差数列逐项手算核对;
      MACD 用 fast=2/slow=3/signal=2 的小参数手算出常数解;RSI 用涨跌交替序列
      逐点手算精确分数值(如 `200/3`、`4700/81`)
- [x] **浏览器验证**:真实后端 + 真实数据,点击行情列表任一行,`lightweight-charts`
      渲染真实蜡烛图,MA7/MA25/MA99 叠加线带实时价格标签,十字光标读数显示真实
      OHLC(`O 63651.6 H 63733 L 63476.4 C 63661.8`),切换 4h 周期时网络面板确认
      发出 `interval=4h&limit=300` 的真实请求且蜡烛图相应更新,MACD/RSI/资金费率/
      持仓量四个副图窗格结构性确认存在(19 个 canvas 对应 4 个窗格的分层渲染),
      页脚 "Charting by TradingView" 归属信息确认走的是真实图表库而非占位符

**实测发现:**

1. **副图要求的"持仓量曲线"倒逼了一个 Task 9 没规划的新端点。** Task 9 只加了
   `/api/open-interest`(单点最新值,给列表页用),没有历史序列接口。Task 11 需要
   的是能画成曲线的一串点,补了 `MarketDataRepository.load_open_interest`(list
   读法)+ `/api/open-interest-history`,与 klines/funding-rates 的
   list-vs-latest 拆分模式保持一致,新增 4 项后端测试(598 passed)。

2. **`lightweight-charts` v5 的类型系统比想象中更严格,但抓住的是真问题。**
   `UTCTimestamp` 是 nominal type(`Nominal<number, "UTCTimestamp">`),不是普通
   `number`——`chartData.ts` 里的纯函数故意返回普通 `number`(这样才能脱离图表库
   单独跑 `toCandleData`/`toLineData` 的测试),意味着组件层必须显式 `as Time`
   转换一次。没有绕开这个类型检查、也没有把 `chartData.ts` 改成依赖图表库类型——
   转换集中在 `KlineChart.tsx` 一处,纯函数保持零依赖。

3. **组件测试为什么要整体 mock 掉 `lightweight-charts`,而不是让它真的渲染。**
   jsdom 没有 canvas,图表库会在挂载时直接抛错。组件测试因此测的不是"图表画得
   对不对"(那是浏览器验证的职责),而是"组件围绕图表库调对了参数"——周期切换后
   `fetchKlines` 是否带上新周期、滚到起点附近是否用正确的 `end` 翻页、勾选指标
   是否真的调了 `applyOptions({visible})`。第一版翻页测试用了长度为 30 的假数据
   (< INITIAL_LOAD=300),导致组件的"是否还有更多历史"判断正确地落在"没有"——
   测试失败位置提示的不是组件的 bug,是测试数据本身没有满足触发翻页的前提条件。

4. **浏览器截图工具在本次会话里出现了坐标空间与滚动状态不一致的问题**
   (`computer{action:"screenshot"}` 报告的像素坐标与 `read_page` 返回的 ref
   坐标不在同一比例尺;`scroll` 动作多次超时,`window.scrollTo` 之后截图内容
   看起来没有变化)。没有把这当成应用本身的 bug 去排查——改用 `read_page` 拿到
   的 `ref` 做点击(证实坐标系确实不同:同一个复选框,像素坐标猜测是
   `(767,846)`,ref 解析出来是 `(614,400)`)、用 `javascript_tool` 读取真实 DOM
   状态(`checked` 属性、`getBoundingClientRect()`、网络请求日志)来完成验证,
   这些信号相互印证,不依赖那个不可靠的截图坐标系。

**Dependencies:** Task 10 · **Scope:** M · **Status: ✅ 完成**

---

## ✅ Checkpoint 2 — 首个可演示成果
- [x] 跨交易所实时行情 + K线图 + 资金费率可在浏览器中演示(Task 9/10/11 均已完成
      并各自过浏览器验证;gateio + binance 同屏、WS 实时价格闪动、K 线图 + 三项
      指标 + 资金费率/持仓量副图)

---

## Phase 3 — 期货撮合内核 ★ 全项目最关键

> 本 Phase 的任何任务都不允许"顺带做掉"。内核有误则所有回测结论作废。
> 内核必须是**纯函数**:输入状态 + 事件 → 输出新状态 + 副作用描述。不含任何 IO。

### Task 12: 保证金与持仓计算 ★★

**Description:** 实现 `DESIGN.md §4.4` 的保证金体系:名义价值(含合约乘数)、起始保证金、维持保证金(**经 adapter 调用,内核不实现**)、账户权益/已用保证金/可用保证金、未实现盈亏(按标记价)、持仓均价与已实现盈亏,以及 **AD-5 的杠杆随时调整**。

**Acceptance criteria:**
- [x] ~~名义价值计算包含 `contract_size`~~ → **验收标准本身写错了,见下方实测发现 1**。已改为:名义价值 = |数量| × 标记价,**不含** `contract_size`
- [x] 维持保证金不含任何交易所特定逻辑;档位作为数据随 `InstrumentSpec` 传入,由 `app/domain/margin.py` 的纯函数计算(**未按原计划走 `adapter.maintenance_margin()`**,见实测发现 2)
- [x] 持仓均价在加仓/减仓/反手序列下正确
- [x] 已实现盈亏在部分平仓时按比例正确结转
- [x] 全仓与逐仓两种模式的保证金计算均正确
- [x] **杠杆调整 (AD-5)**:两项校验齐备,拒绝时返回原因而非抛异常;成功记录 `LeverageChange`

**Verification:**
- [x] `tests/test_kernel_position.py`(26 项)+ `tests/test_kernel_margin.py`(41 项)全部通过;全量 **370 passed**,ruff / mypy --strict 干净
- [x] 杠杆用例覆盖:提高、降低、降杠杆保证金不足被拒、加杠杆立即强平被拒、超上限、非正值、等值无变化
- [x] **对账测试**:5 步手算序列(含一次反手)逐项一致
- [x] **实盘对账**:BTC/ETH/SOL 三个合约 × 三个量级共 9 组维持保证金与 Gate.io 官方档位完全一致;组合账户 ±2% / −50% 的权益与浮亏与手算一致

**实测发现:**

1. **名义价值多乘了一次合约乘数 —— 敞口差 10000 倍。** 我按设计文档写了
   `notional = |qty| × price × contract_size`,但 `Position.qty` 已经是**标的数量**
   (张数换算在适配器边界就完成了)。结果 `0.1 BTC @ 64000` 算成 `0.64 USDT`
   而不是 `6400 USDT`。**这个 bug 会让整个保证金与强平体系静默失效**:保证金
   占用小到可忽略,强平永不触发,回测曲线照画不误。

   **更值得记的是测试为什么没抓到:我把 bug 写进了断言**
   (`assert notional(...) == Decimal("6.4")`)——测试对齐的是我的实现,不是现实。
   修复后内核测试一律锚在**外部事实**上:"0.1 个 BTC 在 64000 就是 6400 美元敞口"
   是关于世界的陈述,代码怎么写都不影响它。另加一条反向回归断言
   (`!= 0.64`)专门守这个坑。DESIGN.md §4.4 已同步更正并写明理由。

   附带证据:三个合约的乘数分别是 0.0001 / 0.01 / 1,差三个数量级,而修正后
   9 组数字全对——这本身就是"名义价值与乘数无关"的旁证。

2. **维持保证金从适配器搬进了领域层。** 原计划让内核调 `adapter.maintenance_margin()`,
   但 Task 4 已实测证明 Gate.io 与 Binance **用的是同一个公式**。若保留 adapter 调用,
   内核就得持有适配器引用,直接违背 AD-1(内核纯函数)与 AD-2(零交易所耦合)。
   改为 `app/domain/margin.py` 的纯函数 + 随 spec 传入的档位数据,两条原则都保住了。

3. **档位缺失时明确报错(`MissingMarginTiersError`),不返回 0。** 返回 0 会让强平
   判定永不触发、仓位可以无限亏损——这是比崩溃危险得多的失败模式。Binance 适配器
   在无 API key 时同样选择抛错而非返回空档位,理由一致。

4. **内核硬编码扫描器真的会拦人 —— 拦的是我自己。** 我在 `spec.py` 的文档字符串里
   写了 "Gate.io",扫描器立刻报错。没有放宽规则,改掉了措辞:内核里连交易所名字
   出现在注释中都是坏味道。

**后续加固(代码审查发现,2026-08-11):**

5. **`equity`/`used_margin`/`total_maintenance_margin` 对缺 `InstrumentSpec` 或缺标记价的持仓是静默排除的——这是 DESIGN.md §7 回测优雅降级设计的刻意行为(缺失的 bar 标记为缺失,策略可见但不可交易),但对模拟盘是不该被静默吞掉的真实风险:账户如果有一个持仓一时查不到标记价,权益/保证金率会被悄悄按"当它不存在"计算,用户看到的风险指标可能被低估,却没有任何信号提示。** 回测引擎不受影响——`self._marks.update()` 是增量合并,历史价格一旦见过就一直留着,这个场景在回测里几乎不可达;真正暴露的是模拟盘无状态、按次重建引擎、靠 Redis 现取价的设计(Task 24)。修复选择不改动 `equity`/`used_margin`/`total_maintenance_margin` 等既有纯函数的行为(避免任何回测回归风险),而是新增只读查询函数 `app/engine/account.py::missing_mark_data_symbols()`,由服务层(`app/services/paper_engine.py::_warn_if_positions_missing_mark_data`,内核少数允许 IO 的地方之一)在 `positions()`/`account_overview()` 里各调一次,查到就记一条 `logger.warning`。新增测试:`test_kernel_margin.py` 三个用例覆盖纯函数本身(含空仓不算"排除"这条边界),`test_paper_engine.py::TestPositionsQuery::test_warns_when_a_held_position_has_no_mark_data` 用 `caplog` 证明服务层真的在无标记价时记了日志,不是加了个没人调用的辅助函数。全量验证:`uv run pytest`(1121 个用例)/`ruff check`/`mypy --strict` 全部通过。

**Dependencies:** Task 5 · **Scope:** M · ★★ 最高测试要求 · **Status: ✅ 完成**

---

### Task 13: 强平引擎 ★★

**Description:** 实现强平判定与执行。维护 `DESIGN.md §4.4` 的不变量,在每次标记价更新时检查。支持全仓/逐仓不同规则,支持**穿仓**(账户余额为负)并记录,不静默截断。

**Acceptance criteria:**
- [x] 逐仓:单仓位保证金不足时仅强平该仓位,不影响其他仓位(含独立保证金不被牵连)
- [x] 全仓:账户权益低于总维持保证金时依次强平,**每平一个就重新判定**
- [x] 强平价由不变量求解得出;**用二分法独立交叉验证**,最大相对误差 8×10⁻²⁸
- [x] 穿仓场景下账户余额为负,`LiquidationEvent` 记录破产价与 `is_bankrupt`,不截断为 0
- [x] 杠杆调整后强平价立即重算(强平价不存成仓位字段,每次现算)
- [ ] ⚠️ **与 Gate.io 官方计算器逐位比对 —— 未完成**,原因见实测发现 4

**Verification:**
- [x] `tests/test_kernel_liquidation.py` 54 项通过;全量 **424 passed**,ruff / mypy --strict 干净
- [x] 解析解 vs 二分法交叉验证:合成参数 10 组 + 真实合约 18 组(3 标的 × 3 杠杆 × 多空)
- [x] 缺陷注入:忽略速算额、锁定入场档、二分区间无根 —— 三种错误实现均被测出
- [x] 实盘链路:真实档位 + 真实标记价,破产价恒低于强平价(多头),缓冲比例恒等于 mmr

**实测发现:**

1. **强平价是不动点问题,不是代数题。** 档位由名义价值决定,名义价值 = |数量| × 价格,
   而价格正是要解的未知数。网上流传的强平价公式几乎都隐含"维持保证金率固定",
   分档下不成立。解法是**逐档代入线性公式求解 + 回代检验解是否真落在该档**。

   这么做的前提是不变量函数连续——而它连续,正是因为速算额的存在(Task 4 已证)。
   连续 + 严格单调 ⟹ 根存在且唯一。**这个前提被显式测了**,不是默认假设。

   缺陷注入证明这不是过度设计:一个 1200 万名义的仓位,若按入场档锁定档位求解,
   强平价偏差 **53 点**;若忽略速算额,偏差同样可观测。两种写法都能"跑通"。

2. **两条独立算法交叉验证,而不是自证。** 解析解走档位代数,二分法只反复调用真实
   的 `margin_surplus`,完全不碰选档逻辑。18 组真实合约参数下最大相对误差
   8×10⁻²⁸(Decimal 精度极限)。这是 Task 12 教训的直接应用:**基准要么来自独立
   算法,要么来自交易所真实数据,不能来自我自己算出来的数字。**

   同理新增两条**可独立推导的恒等式**作断言,而非硬编码期望值:
   * `(强平价 − 破产价) / 强平价 ≡ mmr`(由两点权益定义推出)
   * 亏损恰好吃光权益时,`负余额 ≡ 强平手续费`(把盈亏与费率钉在一起)

   实盘验证里这两条都自然成立:BTC 缓冲 184.31 点 / 强平价 61435.60 = 0.300%
   = BTC 首档 mmr;3 标的 10 倍杠杆全线跌 10% 后余额 −202.50,正是
   270000 × 0.00075 的 taker 费。

3. **全仓强平价随其他标的移动,这是本质不是缺陷。** 实测 BTC 强平价在 ETH +30%
   时从 45785 被推低到 26443。因此强平价**不能存成仓位字段**——存了就会在其他
   标的波动或杠杆调整后立刻过期。改为每次现算,杠杆重算问题自动消失。

   一个反直觉的结论顺带被测住:**全仓下改杠杆并不移动强平价**(全仓强平价只取决于
   钱包与浮盈),逐仓下才会移动。这是常见误解,已写成断言钉死。

4. **⚠️ 官方计算器对账做不了,且不打算绕过。** Gate.io 与 Binance 的强平价都只在
   **已认证账户的持仓接口**里返回,没有公开计算端点;本项目明确不接实盘、无 API key,
   因此无法自动抓取交易所自己算的强平价逐位比对。

   已做到的替代验证:档位数据是官方录制响应(非手写)、公式由两条独立算法交叉验证、
   恒等式断言独立于实现。**但这三者都无法排除"对交易所口径的理解本身有偏差"**——
   例如交易所是否在强平价里计入预估平仓手续费。这个缺口如实留着,建议在
   Checkpoint 3 人工用官网计算器抽查 2–3 组参数补上。

5. **成交模型是有意保守的简化,已在代码与报告中声明。** 按标记价全额平仓收 taker 费。
   与真实交易所的三点差异(不做部分减仓、不没收剩余保证金、不建模跳空滑点)写在
   `liquidate` 的文档字符串里;其中"不没收剩余保证金"这一条**对策略偏乐观**,
   所以 `LiquidationEvent` 一并记录破产价,让报告能如实标注。

**Dependencies:** Task 12 · **Scope:** M · ★★ 最高测试要求 · **Status: ✅ 完成(1 项验收留待人工抽查)**

---

### Task 14: 资金费结算 ★

**Description:** 在每个合约自己的结算时刻(按 `funding_interval_hours`)按标记价对持仓结算资金费。独立记账到 `funding_payments`,不混入成交记录,以便盈亏归因。

**Acceptance criteria:**
- [x] 按合约各自的结算周期结算;周期从 `InstrumentSpec` 读,内核不含 8 这个常数
- [x] 费率符号四象限全覆盖(多/空 × 正/负费率),并有守恒律断言
- [x] 结算时刻无持仓/空仓时不产生记录
- [x] 累计资金费独立记在 `Position.cum_funding`,不进 `realized_pnl`
- [x] 标记价降级(收盘价代替)逐笔留痕 `mark_price_is_estimated`

**Verification:**
- [x] `tests/test_kernel_funding.py` 45 项通过;全量 **469 passed**,ruff / mypy --strict 干净
- [x] **对账测试**:BTC 真实费率序列(90 次结算 / 29.7 天)驱动结算,累计 −29.03 USDT;
      与"费率求和 × 敞口"独立估算的 −3.59% 年化相互印证(引擎得 −3.57%,差异来自标记价变动)
- [x] 真实数据完整性:4 个合约共 450 次结算,归一化后**零缺口**、最大抖动 3 秒

**实测发现:**

1. **结算周期不是 8 小时——近四成合约不是。** 全市场 889 个 USDT 永续实测:
   8h 占 **61.5%**、4h 占 **38.0%**、1h 占 **0.4%**。写死 8 会让这 38.5% 的标的
   资金费成本**算成实际的一半**,而回测曲线毫无异常。已录制全量 fixture
   (`gate_funding_intervals.json`, 889 条)守住这个分布。

   **最有说服力的一组实盘数字**:2Z(4h 合约)的平均费率是 BTC(8h)的**一半**
   (0.0000125 vs 0.0000242),但年化成本反而**更高**(2.74% vs 2.65%)——因为它
   一年结算 2190 次而不是 1095 次。只看费率不看周期会得出完全相反的结论。

2. **结算时间戳带 1–3 秒抖动,不是整点。** 实测是 `00:00:01` / `00:00:02`。
   用相等比较匹配结算时刻会**全部落空**;按秒截断又会把 `07:59:59` 归到上一个
   槽位。改为吸附到**最近**槽位,并把抖动量作为返回值暴露(`funding_time_drift`)
   而不是当容差吞掉。归一化后 450 次真实结算零缺口——不归一化的话每一次都会
   被报成缺失。

   附:第一次测周期时我用 `int(秒 // 3600)` 算间隔,4h 合约显示成 "3h 不一致",
   一度以为是交易所元数据错了。是我自己的取整把 3:59:59 floor 成了 3。
   **抖动这个真发现,是追查这个假发现时才浮出来的。**

3. **`funding_offset` 字段存在,但当前全为 0。** 交易所元数据里有这个字段,
   说明**支持非零偏移**,只是 889 个合约现在都是 0(且交易所公布的下次结算时刻
   对周期取模也为 0,是独立确认)。因此 `funding_schedule` 保留 `offset_seconds`
   参数而非写死 0,并**用 fixture 测住"当前全为 0"这个前提**——哪天变了会立刻
   失败,而不是悄悄错位。

4. **历史资金费不带标记价。** 交易所的 funding 历史只有时间与费率两列,结算所需的
   标记价必须另取。所以 `settle_funding` 强制调用方传入标记价,并逐笔记录它是否
   为降级值,让回测报告能如实标注(DESIGN.md §4.3 要求)。

5. **资金费扣款本身可以触发强平。** 价格一动不动、策略什么都没做,仅仅因为付了
   资金费就爆仓——高费率行情下真实发生。已写成集成用例(两个方向:付费触发强平、
   收费把濒临强平的账户救回)。相应地 `settle_funding_batch` 要求**同一时刻的多个
   标的一次性结算完再判强平**:先扣 A 就爆、但算上 B 的收入其实不会爆,是全仓下
   真实存在的顺序陷阱。

6. **硬编码扫描器第二次拦下我自己**,这次拦的是 `SECONDS_PER_HOUR = 3600`。
   没有放宽规则,改成 `timedelta` 相除彻底消掉了这个量纲常数——扫描器是对的,
   一个"秒数"混进内核,下一个进来的就是周期本身。(另拦下四处 "Gate.io" 措辞,
   实测事实保留在此处,内核里只留结论。)

**后续加固(代码审查发现,2026-08-11):**

7. **`record_funding_payment`(`app/repositories/trading.py`)曾经是普通 INSERT,幂等性完全靠调用方(`app/worker.py::_sweep_funding`)先查 `funding_payment_exists` 再插——这是一个 check-then-act 竞态窗口,不是理论风险:一旦生产环境为了可用性跑多个 arq worker 副本,同一个结算槽位会被两个副本同时判断为"还没结算过",两边都尝试插入,后插的那个撞复合主键 `IntegrityError`,并且这个异常没有被 `_sweep_funding` 的循环捕获,会直接中断当次扫描里同一账户之后所有合约、以及后续所有账户的结算,不是只丢一条记录这么轻。** 修复:`record_funding_payment` 改用 `INSERT ... ON CONFLICT (account_id, instrument_id, funding_time) DO NOTHING`,返回是否真的插入了这一行;`PaperTradingEngine.on_funding` 据此决定要不要把 `settle_funding` 算出来的账户变更(钱包扣款、仓位 `cum_funding`)应用到内存状态并落库——插入失败说明别处已经结算过,当次计算的变更整个丢弃,不会重复扣款。真实验证:新增测试对同一个 `(symbol, slot)` 连续调用两次 `on_funding`(这正是竞态发生时两条并发路径各自会做的事),断言第二次不抛异常、钱包只扣一次、`funding_payments` 表这个槽位只有一行——`test_paper_engine.py::TestFunding::test_same_slot_settled_twice_does_not_double_charge_or_raise`。
8. 后端全量验证:`uv run pytest`(1122 个用例,新增 1 个)/`ruff check`/`mypy --strict` 全部通过。

**Dependencies:** Task 12 · **Scope:** S-M · ★ 精度关键 · **Status: ✅ 完成**

---

### Task 15: 订单撮合与费率 ★

**Description:** 市价/限价/止损/止盈单的撮合;`reduce_only`、`time_in_force`(GTC/IOC/FOK/POST_ONLY);maker/taker 费率区分;滑点模型(固定 bps,可配置);下单前的合约规则校验(**contract_size 换算**/tick_size/qty_step/min_qty/min_notional/可用保证金)。

**Acceptance criteria:**
- [x] 五种订单类型撮合行为正确;`reduce_only` 方向校验 + 数量截断,不会开新仓
- [x] ⚠️ ~~下单数量换算为整数张后校验~~ → **这条验收标准本身是错的,见实测发现 1**。
      已改为「数量为 `qty_step` 的整数倍」,两种粒度制度统一覆盖
- [x] maker/taker 按 §4.4(5) 判定:类型 + 成交时价格关系 + 是否首根 bar
- [x] 违规订单返回结构化 `Rejection(code, message)`,共 11 种 code
- [x] 滑点模型可配置(默认 0 bps),方向恒对交易者不利,挂单成交不计滑点

**Verification:**
- [x] `test_kernel_orders.py` 33 项 + `test_kernel_matching.py` 39 项;全量 **541 passed**,ruff / mypy --strict 干净
- [x] 覆盖 5 种类型 × 触发/未触发 × reduce_only × 4 种 TIF × maker/taker × 跳空
- [x] 保证金不足、低于 min_qty、超风险限额、精度不合规、reduce_only 方向错误均被拒
- [x] **实盘对账**:真实合约参数 + 真实 K 线驱动撮合,4 个合约的最小单校验、
      maker 返佣、向下取整逐项核对

**实测发现:**

1. **⚠️ 计划里的「必须是整数张」是错的,而且错在最要命的地方。**

   实测 889 个 USDT 永续中有 **15 个开启了 `enable_decimal`**,允许 **0.1 张**粒度。
   这 15 个是:`ARIA, ESPORTS, ETH, JDON, LAB, M, PEPE, RAVE, RIVER, SIREN,
   SOL, SOXS, TRX, UB, XRP` —— **ETH / SOL / XRP / TRX / PEPE 全在里面**,
   任何 10–20 标的的白名单都会包含它们。

   实盘验证按计划实现的后果:

   ```
   BTC   最小单 0.0001 → 整数张校验:通过
   ETH   最小单 0.001  → 整数张校验:❌ 拒绝(= 0.1 张)
   SOL   最小单 0.1    → 整数张校验:❌ 拒绝(= 0.1 张)
   DOGE  最小单 10     → 整数张校验:通过
   ```

   **ETH 与 SOL 会被整体禁用** —— 连最小单都下不出去。正确判据是
   「数量为 `qty_step` 的整数倍」:适配器已把两种制度折进 `qty_step`
   (普通合约 = contract_size,decimal 合约 = 0.1 × contract_size),
   内核因此不必知道 `enable_decimal` 这个交易所概念(AD-2)。

   顺带印证 Task 5 的老账:这 15 个正是当初 `X-Gate-Size-Decimal` 头部缺失时
   `order_size_min` 被截断成 0 的那 15 个。同一个字段,第二次咬人。

2. **maker 费率是负的 —— 全部 889 个合约都是。** 实测 maker **−0.0001**(返佣)、
   taker 0.00075。这不是"手续费很低",是**挂单成交会给你钱**。

   `InstrumentSpec.maker_fee` 的文档早就写了「可以为负,不要假设非负」,当时
   是防御性的;现在确认它是**常态而非特例**。任何在别处把手续费 clamp 到 ≥0
   的写法都会静默吃掉这部分收益。

   判错方向的代价已量化成断言:单边差 0.00085,日均一次开平的**年化差异 62.0%**
   —— 远超任何合理的策略 alpha。因此 maker/taker 判定规则必须在回测报告中声明。

3. **跳空时止损单必须按跳空后的开盘价成交。** 止损卖单挂 59000、行情跳空低开到
   55000 时,现实中根本不存在 59000 这个可成交价。按触发价计算会凭空少亏 4000 点
   —— 而这恰恰是止损最该失效、损失最该被如实记录的时刻。已实现为
   「取触发价与开盘价中对交易者更不利者」,并单独测了未跳空时仍按触发价成交
   (不能因为怕乐观就一律用开盘价)。

4. **本模型下 IOC 与 FOK 行为完全相同,并把这件事写成了断言。** 没有盘口深度就
   没有部分成交,两者都退化为"可成交则全成、否则全撤"。与其编一个假的区别,
   不如声明相同 —— 哪天接入深度数据,这条断言会失败,提醒实现者去补真正的区别。

5. **两处刻意的不对称取整。** 数量只向下取整(向上会超出策略意图,在保证金刚够时
   直接失败);限价朝**不利于成交**的方向取整(买单向下、卖单向上)。理由相同:
   回测里"多成交"和"少成交"的风险不对称,每次只差一个 tick,但它是系统性的。

6. **滑点不得突破限价。** 买限价 60010、开盘 60000、滑点 0.1% 会算出 60060 —— 超过
   限价。限价的意义就是"不接受比这更差的价",因此吃单成交价按限价封顶。

**后续加固(代码审查发现,2026-08-11):**

7. **`_validate_margin` 无持仓时用 `spec.max_leverage`(往往 50x-100x,这个合约理论上允许的最高杠杆)估算所需保证金,但真实开仓永远按 `DEFAULT_OPENING_LEVERAGE`(1x)成交——两者相差可以是几十倍,校验因此形同虚设:一笔在真实杠杆下资金明显不够的订单会被放行。** 目前唯一的调用方(`app/services/paper_engine.py` 的下单/预览两处)恰好都在调用前手动垫了一个 `flat_position(symbol, min(DEFAULT_OPENING_LEVERAGE, spec.max_leverage))`,所以这个 bug 在当前代码里不会被真实触发——但这只是"调用方凑巧做对了",`_validate_margin` 自身的契约仍然是错的,任何新调用方忘记垫这一步就会当场暴露。修复:`validate_order`/`_validate_margin` 新增 `opening_leverage` 参数,无持仓时使用它而不是 `spec.max_leverage`,默认值保守选 `1`(用比真实杠杆更低的值估算只会让校验偏严,不会像用 `max_leverage` 那样偏松——两种偏差里前者是能接受的代价,后者是真实的资金安全问题)。真实验证:用 `curl` 对着运行中的开发环境建一个 1000 钱包的逐仓账户,预览 0.1 BTC @ 60000(需要 6000 保证金)—— 修复前会被错误接受,修复后正确返回 `insufficient_margin,需要保证金 6000.0000,可用 1000.0000`。
8. **写测试复现上一条时,顺带发现了一个完全独立的真实生产 bug:逐仓账户通过 REST API 调整杠杆(`PATCH /accounts/{id}/leverage`)会 100% 失败。** 根因:逐仓改杠杆需要标记价才能重新分配 `isolated_margin`(`app/engine/account.py::set_leverage`),但 `PaperTradingEngine.set_leverage` 只读内存缓存 `_marks`——而 REST 层每次请求都无状态重建引擎(Task 24 的设计),`_marks` 因此永远是空的,不管交易所行情有没有数据,报错永远是"暂无标记价,无法调整逐仓保证金"。`positions()`/`preview_order`/`place_order` 都已经用 `_current_price` 兜底过 Redis,唯独这个方法漏掉了同一个兜底,此前没有任何测试用"无状态重建的全新引擎"去调用它,才一直没被发现。修复:`set_leverage` 里补上同样的 `_current_price` 兜底。真实验证:对着开发环境的账户先开一个可负担的仓位,再 `PATCH .../leverage` 改成 10x——修复前返回 `{"accepted": false, "rejection": "...暂无标记价..."}`,修复后 `{"accepted": true}`,`GET .../positions` 确认 `isolated_margin` 正确按新杠杆重定靶(600/10=60)、`liquidation_price` 是一个真实数字。
9. **两处修复都让若干既有测试暴露出自己隐含依赖旧 bug 的问题,不是新回归。** 多个 `test_paper_engine.py`/`test_paper_api.py`/`test_worker_liquidation_sweep.py` 里的用例过去用"小钱包 + 大仓位"验证强平/保证金逻辑,能通过全靠 `_validate_margin` 错误地按 `max_leverage` 放行了一笔真实杠杆下早已超额的订单。逐一修正:全仓模式下 1x 开仓等于全额抵押,数学上不可能被"腰斩"这种量级的价格波动强平,所以凡是要测"高杠杆仓位被强平"的用例都改成逐仓(真正让 `isolated_margin` 随 `set_leverage` 变薄),需要测试"全仓组合强平判定要看全部持仓标记价"这类不依赖开仓路径的场景则直接用 `TradingRepository.upsert_position` 注入持仓,绕开与本次修复无关的开仓校验。全部改动都附带手算过的数字(需要多少保证金、crash 后权益是多少、维持保证金是多少),不是调整到测试变绿为止。
10. 后端全量验证:`uv run pytest`(1117 个用例,新增 2 个)/`ruff check`/`mypy --strict` 全部通过。

**Dependencies:** Task 13, Task 14 · **Scope:** M-L(实现为 2 文件:`orders.py` 校验 / `matching.py` 撮合)· ★ 关键 · **Status: ✅ 完成**

---

## ✅ Checkpoint 3 — 撮合内核验证 ⚠️ 人工审阅 ★最关键

**Phase 3(Task 12–15)已完成。全量 561 passed,ruff / mypy --strict 干净。**

- [x] **维持保证金公式已对官方文档核实通过** —— Binance 官方 FAQ 对维持保证金的
      定义是 "Position Notional × Maintenance Margin Rate − Maintenance Amount",
      与 `app/domain/margin.py` 的实现**逐字一致**;`Maintenance Amount (cum)` 也
      确认是分档表里的字段,与 Task 4 反推出的速算额语义相同。

- [x] ⚠️ **强平价的"平仓手续费预留"口径 —— 已用 Gate.io 官方文档一手确认:预留(右列)是正确口径**

      **结论(2026-08-10 复核):Gate.io 官方帮助中心当前文档(标注更新于 2025-08-19
      UTC)的逐仓强平价公式为**
      `Est. Liq. Price = (Entry ± Margin/ContractMultiplier/Amount) / [1 ± (MMR + Taker Fee Rate)]`,
      **官方给出的算例直接把 `Taker Fee Rate` 代入 `0.00075` 求解**(entry=60415,
      MMR=0.4%,margin=79.73,算出 54587.4)——与下方"预留 0.075%"这一列同构,
      不是"可能像"、是公式与算例逐项对应。之前标注"两个帮助页对自动抓取返回
      403,证据是二手的",这次直接用真实浏览器打开同一个 URL 成功读取到完整
      正文,把证据强度从二手(搜索引擎摘要)升级为一手(页面原文 + 官方算例)。
      同时实测了 Gate.io 官网的公开"强平价计算器"工具(`gate.com/futures-calculator`),
      发现它算出的数字(BTC 多头 60000/10x/1BTC → 54158.09)**既不等于左列也不
      等于右列**,且页面自带一行免责声明"When calculating liquidation price,
      we ignore current position and fees"——这个计算器是面向大众的简化工具,
      不适合拿来验证这个问题,真正权威的是帮助中心那份逐条公式+算例的文档。

      **处理方式:没有改内核逻辑或悄悄改默认值**(`liquidation_fee_rate` 默认
      仍是 0——手续费是账户/合约特有的,不该由内核替用户猜,这条设计原则见
      `app/schemas/backtest.py::FeeConfigIn` 的文档字符串),而是把这个结论写进
      `liquidation_fee_rate` 字段的 `Field(description=...)`(`app/schemas/backtest.py`
      与 `app/schemas/paper.py`):对齐 Gate.io 真实强平价时应设成
      `0.00075`(合约 taker 基准费率),对齐 Binance 则留 0(官方公式没有这一项)。
      这样字段本身在 API 文档(OpenAPI schema)里就带着这条结论,不需要用户
      另外去翻这份 todo.md 才知道该填什么。

      原先这一项是"整条公式对不对"的开放问题。查阅两家交易所官方文档后已收敛成
      **一个二选一的数值判定**,机制也已实现好(默认关闭),人工只需确认取哪个值。

      **查到的事实:**
      * Gate.io 帮助中心公布的逐仓破产价公式带一个 **0.075% 的清算费率**:
        `多头破产价 = (均价 − 起始保证金/乘数/张数) / (1 − 清算费率)`;
        全仓公式里出现的是 `(综合 MMR + 清算费率)`。
      * Binance 官方 FAQ 的强平价公式里**没有**这一项(其页面公式为图片,
        但术语表里只有 WB / MM / MMR / cum,无费率项)。
      * → 这**不是**一个"我理解错了"的问题,而是**两家交易所口径本就不同**。

      **交叉验证(这一步让结论可信度高了一个量级):**
      我没有照抄公布的公式,而是从"权益必须覆盖平仓手续费"独立推导:
      `backing + (P − entry)·q − 费率·q·P = 0` ⟹ `P = (entry − backing/q)/(1 − 费率)`,
      空头得 `/(1 + 费率)`。**与官方公布的形式逐字同构,包括多空的不对称。**
      两条独立路径吻合到这个程度,基本排除了"公式是凑出来的"。

      **已实现的机制(默认 0,行为零变化):**
      `InstrumentSpec.liquidation_fee_rate` 随 spec 传入(AD-2:交易所差异是数据
      不是内核常数),注入点唯一——只加在 `position_maintenance_margin` 里,
      全仓/逐仓/求解/级联/二分验证五条路径自动一致。代数上就是把 `mmr` 换成
      `mmr + 费率`,式子形状不变。

      **人工只需回答一个问题**:官网计算器给出的是哪一列?
      | 合约 | 方向 | 开仓价 | 数量 | 保证金 | 不预留手续费(当前默认) | 预留 0.075% |
      |------|------|--------|------|--------|------------------------|-------------|
      | BTC  | 多   | 60000  | 1    | 6000   | **54162.4874**         | **54203.2622** |
      | BTC  | 空   | 60000  | 1    | 6000   | **65802.5922**         | **65753.0655** |
      | BTC  | 多(破产价) | 60000 | 1 | 6000 | **54000.0000**       | **54040.5304** |

      两列相差 **40.77 点**(强平价)/ **40.53 点**(破产价),不存在"看不出差别"
      的风险。若官网给的是右列,把 `liquidation_fee_rate` 设成 `0.00075` 即可,
      **不需要改任何求解逻辑**;若是左列,当前默认已经正确。

      *出处*:
      [Gate.io 破产价与强平价计算](https://www.gate.com/help/futures/futures/27724/liquidation-price-and-bankruptcy-price-calculations)、
      [Gate.io 维持保证金计算](https://www.gate.com/help/futures/futures/38042/maintenance-margin-calculation)、
      [Binance USDⓈ-M 强平价计算](https://www.binance.com/en/support/faq/how-to-calculate-liquidation-price-of-usd%E2%93%A2-m-futures-contracts-b3c689c1f50a44cabb3a84e663b81d93)

      ~~⚠️ Gate.io 的两个帮助页对自动抓取返回 403,上述 Gate 公式来自搜索引擎
      摘要(二手)。~~ **这条已过期**,与本条目开头 2026-08-10 的复核结论矛盾:
      那次已用真实浏览器打开同一 URL 读到完整正文。2026-08-31 再次直接读取确认。
      Binance 页面一直是一手抓取的。

- [x] **顺带修掉一个潜伏的交叉验证缺陷(引入费率时才暴露)** ——
      `verify_invariant_by_bisection` 的文档字符串写的是"对 `margin_surplus` 做二分",
      但代码**内联重抄了一遍不变量**(绕过 `position_maintenance_margin`,直接调
      domain 的 `maintenance_margin`)。费率为 0 时两份定义恰好等价,所以一直没露馅;
      费率一旦非零,两者立刻分叉 **40.77 点**,而且旧版给出的"根"处真实余量是
      **−40.62**(早就该强平了)而不是 0。

      **交叉验证工具自己抄一份定义,是它最不该犯的错**——它存在的全部意义就是
      提供一条独立路径,而"独立"指的是**算法独立(数值 vs 代数)**,不是
      **不变量也另写一份**。已改为真正调用 `margin_surplus`,并且顺手让 ruff
      报出了那个不再被用到的 import,等于给这次去重留了一个客观证据。

- [x] 资金费累计与真实历史数据手算结果一致 —— BTC 90 次结算 / 29.7 天累计 −29.03 USDT,
      与"费率求和 × 敞口"独立估算的 −3.59% 年化相互印证(引擎 −3.57%)
- [x] 手工推算的复杂交易序列(加减仓/反手/**杠杆调整**/穿仓)与内核输出完全一致 ——
      `test_kernel_integration.py::TestHandComputedFullSequence`,6 步全链路,
      逐行算式写在文档字符串里可独立复核
- [x] 合约乘数换算在整条链路(下单校验 → 撮合 → 持仓 → 保证金)中一致 ——
      3 个乘数跨 5 个数量级的合约,对着**现实敞口**验(Task 12 的 bug 正出在这里)
- [x] 内核为纯函数,无 IO,**静态扫描确认无交易所常量硬编码** ——
      扫描 7 个内核文件,4 类检查(交易所名 / 交易所 import / 参数魔数 / **IO 与时钟**),
      每类都有注入缺陷自测证明其能失败;纯度检查为本检查点新增

**审阅时建议重点看的三处**(都是实测推翻了原计划的地方):
1. Task 15 实测发现 1 —— "整数张"验收标准是错的,会禁用 ETH/SOL/XRP
2. Task 12 实测发现 1 —— 名义价值多乘合约乘数,且**测试当初把 bug 写进了断言**
3. Task 13 实测发现 1 —— 强平价是不动点问题,按入场档锁定求解偏差 53 点
- [ ] **与用户一起 review 本 Phase 全部测试用例** — 这是全项目正确性的地基

---

## Phase 4 — 组合回测引擎与轮动策略

### Task 16: 统一事件时间轴 + T+1 开盘成交 ★

**Description:** 实现 `DESIGN.md §7` 的多标的事件队列:合并 BarClose / BarOpen / 标记价 / 资金费事件按时间戳有序处理;同一时刻所有标的 bar 收齐后才触发一次 `on_bar`。**核心是 AD-4 的 T+1 开盘成交模型**:`on_bar(T)` 产生的订单进入待成交队列,在 T+1 的 BarOpen 事件按开盘价成交。

**Acceptance criteria:**
- [x] 多标的 bar 严格对齐,同一时刻只触发一次 `on_bar`(所有标的合并进一个
      `BarCloseEvent`,组合策略才能做横截面决策)
- [x] **策略在 bar T 下的订单,成交价严格等于 bar T+1 的开盘价(加滑点)**
- [x] **T+1 bar 缺失时订单顺延;超过 `max_deferrals`(默认 3)撤单并记录原订单**
- [x] 上市前的标的**根本不出现**在 `BarCloseEvent.bars` 里(AD-8 幸存者偏差)
- [x] 中途下架的标的强制平仓,且**平仓盈亏单列在 `delisted_closures`**,不混进策略成交
- [x] 数据缺失的 bar 可见但不可交易(`bars[s] is None` 且不在 `tradable`);
      `MissingDataStats` 按标的统计缺失率并支持阈值告警

**Verification:**
- [x] `tests/test_event_loop.py` **36 项**通过,六项验收各有专门用例;
      全量 **643 passed**,ruff / mypy --strict 干净
- [x] **T+1 成交断言**:构造 bar0 收盘 50000、bar1 开盘 90000(跳空 80%)的数据,
      断言成交价 == 90000,且**穷举断言不等于 bar0 的开/高/低/收四个价格中的任何一个**
- [x] 顺延与超时撤单:缺 2 根+上限 3 → 挺过缺口成交;缺 5 根+上限 2 → 撤单,
      且参数化验证撤单时的顺延次数恰好是 `limit + 1`
- [x] 下架强制平仓:断言持仓归零、记录进 `delisted_closures`、`fills` 保持为空
- [x] **缺陷注入验证**:三种缺陷(交换 BAR_OPEN/BAR_CLOSE 优先级、用当根收盘价成交、
      开盘事件里泄露 high/low)逐一注入,确认对应断言都会失败
- [x] **实盘对账**:数据库里 BTC+ETH 各 800 根真实 1h K 线 → 2788 个事件、全序检查通过、
      缺失率 0%;15 笔成交**全部**等于下一根开盘价;资金费结算 94 次

**实测发现:**

1. **⚠️ `margin_tiers` 表从来没有被写过——整条数据库路径下的回测是跑不起来的。**

   表在(Task 3 建的)、适配器能取(Task 5 的 `fetch_margin_tiers`)、内核要用
   (Task 12/13),但**中间没有任何代码把档位写进库**:`InstrumentRepository`
   只有读档位的 `get_by_symbol`,没有写档位的方法;回填服务(Task 6)回填四类
   行情数据,唯独不碰档位。实测 `SELECT count(*) FROM margin_tiers` = **0**。

   后果是:任何从数据库驱动的回测,会在**第一次强平判定**时抛
   `MissingMarginTiersError`。而这正是 Task 12 刻意设计的行为——档位缺失时
   拒绝计算,而不是当作 0(当作 0 会让强平永不触发,回测曲线照画不误)。
   **所以这个断链不是被内核容忍了,是被内核拦住了**,只是一直没人走到那一步。

   这类"每一层单独看都完整、串起来才发现中间少一环"的问题,**只有真的把
   端到端跑通才会暴露**——单元测试全绿(643 passed)、每个模块的实盘验证也
   都通过,唯独没人从数据库读档位喂给内核。

   已补:`InstrumentRepository.upsert_margin_tiers`(**先删后插**而非 upsert——
   交易所会调整档位**数量**,按主键 upsert 会把多余的旧档留下,形成新旧混杂、
   边界不连续的档位表,而边界连续性正是强平价可解的前提)+ 回填服务在写合约时
   一并拉取并落库,报告里单列"档位失败"一节(行情有、回测不可用,必须显眼)。
   实测重跑回填:**38 档 / 2 个合约**写入成功,端到端随即跑通。

2. **同一时刻的事件顺序是本任务最关键的设计,`BAR_CLOSE` 必须排在 `BAR_OPEN` 之前。**

   一根 bar 的收盘时刻与下一根的开盘时刻是**同一瞬间**。若开盘排在收盘之前,
   策略这一刻下的单就赶不上这个开盘,要等到再下一根成交——**T+1 悄悄退化成 T+2**,
   凭空多出一根 bar 的延迟,而且从结果上完全看不出来。完整顺序与逐条理由写在
   `EventPriority` 里,并且每一对都有专门的断言:
   `BAR_CLOSE(0) < BAR_OPEN(1) < FUNDING(2) < MARK_PRICE(3) < DELISTING(4)`。

   其中 `FUNDING < MARK_PRICE` 直接来自 Task 14 的实测发现(资金费扣款本身
   足以触发强平),先判强平会漏掉这类爆仓。

3. **待成交订单被喂的是一根"四价相等于开盘价"的合成 bar。** 不是把真 bar 传进
   `match_order` 再只用 open —— 而是**在数据上就让它拿不到** high/low/close。
   这样即使日后有人往撮合里加了基于 high/low 的触发判断,也无法经由这条路径
   读到未来信息。防线做在数据结构上,不是做在"记得只用 open"的自觉上。

4. **真实连续行情有 54.1% 的 bar 满足 `close[N] ≠ open[N+1]`** —— 剩下 45.9%
   两者完全相等,那些样本**在原理上无法区分**"用了下根开盘"和"用了当根收盘"。
   所以实盘对账只能作为佐证,**结构性的断言必须靠人造跳空的单元测试**
   (本任务构造了 80% 的跳空,差异大到任何一处用错价格都会立刻显形)。

   写验证脚本时我自己先踩了这个坑:最初的断言写成
   `成交价 == 下根开盘 且 != 当根收盘`,在真实数据上有 6/15 笔报 ✗——
   而那 6 笔恰恰是 `close == open` 的连续样本,**引擎完全正确,是断言本身
   对真实数据不成立**。修正为只断言 `成交价 == 下根开盘`,并单独统计有区分力的
   样本数,让证据强度显式可见。

**Dependencies:** Task 15 · **Scope:** M · ★ 关键 · **Status: ✅ 完成**

---

### Task 17: 策略上下文与无未来函数防护 ★

**Description:** 实现 `Context` / `BarView` / `HistoryView` / `PortfolioView`,以及 `ctx.set_leverage()`(AD-5)。**在结构上保证** `ctx.history` 只能访问 `<= ctx.now` 的数据,而非依赖策略作者自觉。这是防未来函数的第二道防线(第一道是 Task 16 的 T+1 成交)。

**Acceptance criteria:**
- [x] `ctx.history(symbol, field, lookback)` 返回 numpy 数组,由**游标**严格截断到 `ctx.now`
- [x] 未来数据在**公开 API 上无路径可达**(而非运行时警告),返回值为只读视图
- [x] `ctx.portfolio` 反映持仓/权益/可用保证金/维持保证金/保证金率/**各仓位当前杠杆**/强平价
- [x] `ctx.set_leverage()` 失败返回 `False` 并记录 `LeverageAttempt`,**不抛异常**

**Verification:**
- [x] `test_no_lookahead.py` 14 项 + `test_context.py` 25 项;全量 **682 passed**,
      ruff / mypy --strict 干净
- [x] **对照实验**(见实测发现 1):作弊版赚 **15,423**,诚实版只赚 **23.46(0.2%)**,
      加真实 taker 费率后 **−4,345**
- [x] `lookback` 越界返回**更短数组**而非补 NaN;游标越界抛 `LookaheadError`;
      只读数组写入抛 `ValueError`;未知字段/非正 lookback 均拒绝
- [x] **内存实测**:单标的 800 根 × 5 字段 = 31.2 KB;外推 20 标的 × 1 年 1h(8760 根)
      = **6.7 MB**,全程峰值 1.36 MB —— **AD-3「全量面板可常驻内存」的假设成立**,
      且留出一个数量级余量(测试断言 < 50 MB)
- [x] **实盘验证**:真实 BTC+ETH 各 800 根 → 2932 事件、193 笔成交、194 次资金费、
      16 次杠杆调整全部接受;**`history[-1] != 当根收盘价` 的违规次数 = 0**

**实测发现:**

1. **⚠️ 「只有能看到未来才能盈利的策略」第一版根本赚不到钱 —— 而原因揭示了
   AD-4 一个比预想更强的性质。**

   第一版的作弊策略偷看「下一根涨还是跌」,结果只赚了 **494**(几乎等于零),
   `test_cheating_version_makes_a_large_profit` 直接失败。查下去才明白:

   ```
   在 bar i 收盘下单 → 在 bar i+1 的**开盘价**成交 → 盈亏取决于 i+1 之后的走势
   ```

   预测「i → i+1 的涨跌」**毫无用处**,因为等你成交时那段行情已经走完了。
   要靠作弊赚钱,必须预测「i+1 → i+2」,即**成交之后**的那一段。

   **也就是说:T+1 成交模型让「能看到下一根」这件事一文不值。** 真正危险的是
   能看到两根之后。这不是我设计时就想到的,是被一个失败的测试逼出来的——
   而它反过来说明防线不能只挡一根,必须是「游标之后的一切都看不到」。

   修正作弊版看两根之后,对照实验才成立:

   | | 已实现盈亏 |
   |---|---|
   | 作弊(看到成交后那一段) | **+15,423.34** |
   | 诚实(只有 `ctx.history`) | **+23.46**(作弊的 0.2%) |
   | 诚实 + 真实 taker 费率 | **−4,345.05** |

2. **「断言它无法盈利」本身是不充分的验收标准,必须配一个对照组。**

   一个什么都不做的策略也「无法盈利」。所以测试先证明**这个测试有牙齿**——
   把未来数据直接喂给同一个策略,它必须赚得盆满钵满;如果连作弊都赚不到,
   那「没赚到」就什么都说明不了。两步都做,结论才成立。只做第二步是这类
   「防护测试」最常见的自欺形式。

   价格序列刻意用**固定种子的随机游走**:若序列本身有可从历史推断的规律,
   「诚实版赚了钱」就无法区分是防线失效还是策略真学到了东西。

3. **游标的推进时机就是这道防线本身。** 在 `_run_strategy` 里、调用策略**之前**
   推进到「含这一根」,于是 `ctx.history(s,"close")[-1]` 恰好是刚收盘那根,
   下一根还没被计入。**推早一格是未来函数,推晚一格是策略看不到刚收盘的数据。**
   有专门用例断言「游标每根恰好推进一格」(长度序列 1,2,3,4,5,5,5,…)。

4. **把「结构上保证」的边界如实写清楚,不声称做不到的「不可能」。** 本模块能保证的是:
   公开 API 无一条路径能返回未来数据、返回值只读、越界返回更短数组。它**不是沙箱**
   ——策略作者执意去读 `_panels` 私有属性或自己查数据库,拦不住。这道防线拦的是
   **无意的**未来函数(顺手多切一格、忘了偏移一位),而那才是实际发生的绝大多数。

5. **切片返回视图而非副本**,有断言守着(`data.base is not None`)。否则每根 bar
   复制一次历史,回测退化成 O(n²) 的内存搅动 —— 在 8760 根 × 20 标的的规模上
   这不是理论问题。

6. **顺带修正了一处测试夹具的不现实设定。** `test_liquidation_prices_are_computed_live`
   最初用「10 万钱包撑 6 万敞口」的账户,强平价返回 `None` 导致失败——但**引擎是对的**:
   保证金足以覆盖跌到零的全部损失,这个仓位确实爆不掉,Task 13 刻意返回 `None`
   而不是负价格。改用较薄的保证金,并**额外补了一条用例**把「爆不掉时返回 None」
   这个行为正面钉住。

**Dependencies:** Task 16 · **Scope:** M · ★ 关键 · **Status: ✅ 完成**

---

### Task 18: 调仓器 (Rebalancer) ★

**Description:** 目标权重 + 当前持仓 + 合约规则 → 订单列表。这是轮动策略最容易出错的环节:必须处理 **`contract_size` 张数换算**、`qty_step` 取整、`min_notional` 门槛、可用保证金约束、调仓顺序(先减后加,避免中途保证金不足)。

**Acceptance criteria:**
- [x] 目标权重正确转换为增量订单。⚠️ ~~经 `contract_size` 换算为整数张~~ ——
      **这条描述沿用了 Task 15 已被实测推翻的说法**,实际判据是"落在 `qty_step` 上"
      (ETH/SOL/XRP 等 15 个合约允许 0.1 张)。已按正确判据实现。
- [x] **调仓顺序:先平/减仓释放保证金,再开/加仓**,且加仓额度按**减仓之后**的
      可用保证金计算
- [x] 保证金不足时**按比例**缩减(保住组合相对形状),记录 `scaled_down` 与被砍掉的标的
- [x] 权重变化小于阈值(默认 0.5%)时不产生订单
- [x] 合约粒度导致达不成目标时记录实际权重与目标权重的偏差

**Verification:**
- [x] `tests/test_rebalancer.py` **33 项**通过;全量 **715 passed**,ruff / mypy --strict 干净
- [x] 覆盖:朝零取整(多空双向)、最小下单量/最小名义价值、保证金不足按比例缩减、
      先减后加顺序、微小权重变化过滤、空 targets 全平、可复现性
- [x] **用 Gate.io 真实合约参数**验证:BTC(乘数 0.0001)/ETH(0.01)/SOL(1)/
      DOGE(10)/XRP(10)五等分组合,1 万 USDT 账户下逐标的偏差均 ≈ −2.0%
- [x] 保证金紧张场景:把计划**按序**逐单应用,每一步之后断言账户未进入强平状态;
      并有反证用例——倒序执行的中途可用保证金更低

**实测发现:**

1. **⚠️ 「2% 的权重偏差」不是精度损失,是保证金缓冲的直接后果 —— 两个误差源
   的标度方向恰好相反。**

   实盘验证时发现:五等分组合(权重合计 1.0)的偏差在账户从 1 千涨到 100 万的
   过程中**恒为 2.0%,完全不收敛**。合约粒度误差本该随资金增大而变小,不收敛
   说明另有原因。把缓冲设成 0 再跑一遍,真相立刻分离:

   | 账户资金 | 含缓冲(默认 10%) | 缓冲=0(纯粒度) |
   |---|---|---|
   | 200 | 5.400% | 1.7500% |
   | 1,000 | 2.480% | 0.2900% |
   | 10,000 | 2.042% | 0.0710% |
   | 100,000 | 2.006% | 0.0053% |
   | 1,000,000 | 2.000% | **0.0002%** |

   **权重合计 1.0 × 杠杆 1 需要占满全部保证金,被 10% 的缓冲按 0.9 缩减,
   于是每个 20% 变成 18%。** 粒度误差随资金增大收敛到 0,缓冲误差恒定为
   `权重 × 缓冲`。已把这个关系写成两条不变量断言,免得日后有人看到 2% 就
   去"修"精度;`DEFAULT_MARGIN_BUFFER` 的注释里也写明了这个代价。

2. **测试抓到一个真实的静默失败:目标被粒度抹成 0 时什么也不记录。**

   1000 USDT 账户、目标权重 0.5、合约 min_qty=1 手 → 目标数量 0.0083 手,
   取整后是 **0**。我的实现里 `delta == 0` 的早退分支把它连同"无需调整"
   一起静默跳过了 —— 而这恰恰是**最该被看见**的一种偏差:策略以为自己持有
   50% 仓位,实际是 0%。

   已修:目标非零但取整后为 0 时,记录"合约粒度够不着"。这个 bug 是测试
   先写、实现后跟的直接产物 —— 如果先写实现再补测试,大概率会顺着实现
   把这条也写成"预期跳过"。

3. **取整必须朝零,不能用 `floor`。** `orders.round_qty` 是向下取整且只收
   无符号量;直接拿它处理带符号的目标数量,−1.50001 会变成 −2,**空头敞口
   被放大**。调仓永远只能朝"更小的敞口"取整,所以对绝对值取整再还原符号。
   有专门用例覆盖多空两侧,并把"取整绝不放大敞口"这条原则本身写成断言。

4. **「先减后加」的判据是名义敞口的绝对值变化,不是 delta 的符号。**
   空头减仓的 delta 是**正数**、多头减仓是负数——按符号分类会把两者拆散,
   让空头减仓被错当成加仓排到后面。有专门用例守这个。

5. **保证金不足时按比例缩减,而不是砍掉其中几个。** 按比例保住了组合的
   **相对形状**——轮动策略要的是"这几个标的按这个比例持有";砍掉一个会让
   实际组合变成策略从未打算持有的东西。代价是每个标的都略微欠配,但那是
   可度量、可报告的偏差(`scaled_down`),而不是一个静默的结构改变。

6. **四个测试夹具的失败源自同一个我自己写的问题:`account()` 把所有标的的
   开仓价都硬编码成 60000。** ETH 在 3000 的标记价下于是背着 −114,000 的
   浮亏,权益直接变负,调仓器正确地拒绝在负权益下工作。**引擎是对的,
   夹具是错的。** 改成"开仓价默认等于该标的的基准标记价"(初始浮盈为零),
   想测浮盈浮亏就显式传不同的 marks。

**Dependencies:** Task 17 · **Scope:** M · ★ 关键 · **Status: ✅ 完成**

---

### Task 19: 轮动策略基类 + 示例策略

**Description:** 实现 `DESIGN.md §5.3` 的 `RotationStrategy`:声明式 `rank()` + 引擎自动完成选 top_n → 权重分配(等权/逆波动率/风险平价/得分比例)→ 调仓。附两个示例策略:动量轮动、资金费率套利。

**Acceptance criteria:**
- [x] 策略作者只需实现 `rank()`,其余由基类处理(选 top_n → 算权重 → 调仓)
- [x] 四种权重方案均正确,权重和为 1(多空时按总敞口归一化,再由 leverage 缩放)
- [x] 调仓周期支持 `1d`/`1w`/`4h` 等任意 `<数字><单位>`;
      ⚠️ **cron 未实现**,改为支持谓词函数(严格更通用,且不引入依赖)
- [x] 三个示例策略(动量轮动、波动率调整动量、资金费 carry)在多标的池上跑通

**Verification:**
- [x] `tests/test_rotation.py` **47 项**通过;全量 **762 passed**,ruff / mypy --strict 干净
- [x] 四种权重方案**逐一数值验证**:等权、按分平移归一化(手算 13/19、6/19、0)、
      逆波动率(手算 100/175、50/175、25/175)、风险平价(**直接验等风险贡献**)
- [x] **10 标的 × 8760 根 1h(一年,87,600 根 K 线)完整跑通**,三种配置均无异常:
      26,280 个事件、构建 0.23s、单次回测 **0.17–0.24s**(AD-3 "纯 Python 够用"再次证实)

**实测发现:**

1. **⚠️ 风险平价的朴素迭代**不收敛**,而且失败方式是"悄悄退化成等权"。**

   教科书式的不动点迭代 `w_i ← 1/(Σw)_i` 不动点是对的,但**迭代本身以周期 2
   振荡**。跑满 500 次(偶数)恰好回到起点的等权:

   ```
   对角协方差 diag(0.01, 0.04, 0.16),起点等权
     朴素迭代:[1/3,1/3,1/3] → [0.762,0.190,0.048] → [1/3,1/3,1/3] → …  永不收敛
     正确答案:                [0.571,0.286,0.143]                      (= 逆波动率)
   ```

   **等权是一个看起来完全合理的输出**,所以"权重和为 1""每个权重都在 (0,1)"
   之类的表面性质测试**永远发现不了它**。抓住它的是
   `test_equal_risk_contribution_is_actually_achieved` —— 直接验算法的**定义**
   (各标的风险贡献 `w_i·(Σw)_i` 是否真的相等),而不是验它的副产品。

   修法是加**几何阻尼** `w_i ← sqrt(w_i/(Σw)_i)`:不动点不变,但把对数空间的
   步长减半,消掉了振荡。对角情形一步收敛。

   这也是四种权重方案里唯一一个"不验定义就测不出错"的:等权/按分/逆波动率
   都能直接手算比对,只有风险平价必须验它自己的定义。

2. **`INVERSE_VOL` 与 `RISK_PARITY` 必须是两个不同的算法,否则枚举并列它们
   就是误导。** 前者 `w ∝ 1/σ` 完全忽略相关性;后者用协方差,会自动压低
   高度相关的一组标的的合计权重。有两条互补的用例钉住这个关系:
   * 相关性为 0 时两者**必须一致**(这是"逆波动率 = 朴素风险平价"的确切含义)
   * 相关性不为 0 时两者**必须不同**(构造 A/B 高度相关、C 独立,风险平价给 C 更高权重)

3. **内核纯度扫描器第四次拦下我自己**,这次是 `RebalanceSchedule.__init__` 里
   为了提前校验周期字符串而调用的 `datetime.now()`。**它是对的**:策略必须是
   确定性的,读当前时刻会让同一份输入在不同时候产出不同结果,回测就不可复现了。
   改成不依赖时钟的字符串解析。

   它同时还拦下了周期表里的 `8`(来自 `"8h": timedelta(hours=8)`)。这个字面量
   在语义上是"调仓周期标签"而非"资金费结算周期",属于误报——但**我没有给扫描器
   开口子**,而是把整张枚举表换成通用的 `<数字><单位>` 正则解析。结果是字面量
   根本不存在了,顺带支持任意周期(`30m`/`3d`/…),比原来更灵活。

4. **换手成本是压倒性的,而且这套系统能把它量化出来。** 同一份数据、同一个
   动量信号,只改调仓周期:

   | 配置 | 成交笔数 | 手续费 | 已实现盈亏 | 净额 |
   |---|---|---|---|---|
   | 1d 调仓 | 1,275 | **27,639** | 107,700 | 80,061 |
   | 1w 调仓 | 250 | **7,367** | 149,169 | 141,802 |

   手续费差了 3.75 倍。这与 Task 15 的实测(taker 0.075% vs maker −0.01%,
   日均一次开平的年化差异 62%)是同一件事的两个侧面:**在加密永续上,
   换手率本身就是一个一阶的策略参数**,不是实现细节。

5. **⚠️ 上表的盈亏数字不能当作策略有效性的证据。** 验收用的是**合成数据**,
   而且我刻意给 10 个标的安排了单调递减的漂移(S00 最强 → S09 最弱)——
   动量策略在这种数据上必然盈利,那是构造出来的,不是发现的。
   这一轮只证明了**管道能跑通**(无异常、无强平、无撤单、权重偏差 < 0.2%),
   策略是否有效要等 Task 20 的绩效归因 + 真实数据才谈得上。

6. **示例策略里的 `FundingCarry` 有一个必须写明的局限。** 它裸露着方向性风险:
   收到的资金费很可能被价格波动吞掉,而极端费率往往正是单边行情的伴生现象。
   真正的资金费套利要用现货或反向合约对冲掉 delta,**而本项目明确不接现货**。
   把这个局限写进文档字符串,好过让使用者以为它是个可以直接用的中性策略。
   它的 `rebalance = "8h"` 同理:Task 14 实测 38% 的合约是 4h 结算,组合持有
   多个结算周期不同的合约时,**不存在**一个能同时对齐所有标的的调仓周期。

**Dependencies:** Task 18 · **Scope:** M · **Status: ✅ 完成**

---

### Task 20: 绩效指标与盈亏归因

**Description:** 实现 `DESIGN.md §7` 的全部指标,含期货特有指标(资金费收支、手续费、强平次数与损失、最大保证金占用率、杠杆时序),以及盈亏归因分解。

**Acceptance criteria:**
- [x] 基础指标(夏普/索提诺/最大回撤/Calmar/胜率/盈亏比/换手率)计算正确
- [x] 期货特有指标全部输出,含**杠杆使用时序**(AD-5:必须能看出收益靠 alpha 还是靠加杠杆)
- [x] 盈亏归因恒等式成立:`总盈亏 = 价格盈亏 − 手续费 − 资金费 − 强平损失`(误差在 Decimal 精度内)
- [x] 数据降级情况(如标记价缺失回退收盘价、订单顺延成交)在报告中显式标注

**Verification:**
- [x] `pytest backend/tests/test_metrics.py` 通过 — 用已知收益序列验证每个指标数值
- [x] **归因恒等式测试**:随机生成的交易序列,断言分解结果与总盈亏严格相等
- [x] 杠杆时序测试:构造一个中途加杠杆的策略,断言报告能反映杠杆变化区间

**Dependencies:** Task 19 · **Scope:** M

**实测发现:**

1. **索提诺比率算错了,而且错得"看起来很合理"** —— 全任务最重要的一条。
   第一版用 `np.std(负收益, ddof=1)` 当下行标准差。那度量的是**亏损之间的
   离散程度**,不是亏损的**大小**。反例:一个每两期稳定亏 5% 的策略,负收益
   全部相等 → `std = 0` → 下行风险为零、索提诺无法计算。
   正确定义(Sortino & Price 1994)是
   `下行标准差 = sqrt( (1/N) · Σ min(rᵢ − MAR, 0)² )`,两处关键差别:
   平方项相对 **MAR** 取(不是相对负收益自己的均值),分母是**总期数 N**
   (不是负收益的个数,否则"少亏但亏得狠"和"经常亏"无法区分)。
   真实数据上修正前后:**−0.5224 → −0.5654**。
   *为什么原来的测试没抓到:* `test_sortino_only_penalises_downside` 只断言
   了"索提诺 ≥ 夏普"这个**表面性质**,三种写法全都满足。换成直接对着公式
   独立算一遍、并断言结果**不等于**那两个错误写法,才有区分力。

2. **"归因恒等式必须逐位精确相等"这条验收标准本身是错的。**
   `Decimal` 默认上下文是 28 位有效数字,**每次加法都按此舍入**。引擎的钱包
   从期初余额(如 100000)起累加,归因分项从 0 起累加 —— 同一串数、同样的
   顺序,只因中间结果量级不同,末位就不同:
   ```
   从 5000 累加 400 项再减 5000 : -61.536202877126101924285711
   从 0     累加同样 400 项      : -61.53620287712610192428571433
   ```
   而且持仓均价那一步是除法(`总成本 / 数量`),结果本就可能是无限小数,
   **精确相等在原理上做不到**。
   改成按量级缩放的相对容差(1e-18)。**关键是证明它没被放宽到掩盖真问题**:
   10 万量级账户上实测检出下限 **1e-12**,而实际舍入噪声是 **1e-24** ——
   中间隔着十二个数量级,一分钱的漏记都远在检出范围内。
   `test_tolerance_still_catches_real_missing_paths` 把这个检出能力钉死了。

3. **`最大保证金占用率` 目前不是一个风险指标。** 真实数据回测显示 0.50%,
   看着极其安全,实际上是因为引擎在 `engine.py:260` 给新仓位默认套用
   `spec.max_leverage` —— 真实 Gate.io BTC 是 **200x**。策略侧的
   `RotationStrategy.leverage = 1` 是**组合总敞口**,与每仓位的**保证金杠杆**
   是两回事,同名不同义。全仓模式下强平由维持保证金决定,所以这不影响强平
   行为,但这个数字会让任何人误判风险。
   → **留给 Task 21**:回测配置需要显式的杠杆参数,不能默认吃满交易所上限。

4. **测试夹具造了一个引擎永远产生不了的账户,归因检查当场抓住。**
   `_result_with_curve` 早期把 `wallet_balance` 直接设成权益曲线末值,于是
   钱包凭空多出 200 而没有任何成交能解释 → `AttributionMismatchError`。
   **报错是对的**:权益上涨来自浮盈,钱包不该变。这条检查的价值在此得证。

5. **真实数据端到端(Gate.io BTC+ETH,各 10,013 根 1h K 线,541 条资金费):**
   30,871 个事件、219 笔成交、1,082 次资金费结算、0 次强平。
   归因残差 **2.25E-22**(容差 2.47E-15)✓。
   五个指标全部与**另写一遍的 numpy 实现**吻合到 1e-15:
   总收益 −31.08%、年化 −27.79%、夏普 −0.4058、索提诺 −0.5654、最大回撤 60.95%。
   (动量轮动在这段行情上亏钱 —— 与 Task 19 记录的"加密市场反转很凶"一致。)
   *库里目前只回填了 BTC/ETH,所以 `top_n=3` 实际只选出 2 个标的。*

---

## Phase 5 — 回测 UI

### Task 21: 回测任务 API

**Description:** `POST /api/backtests`(策略+参数+标的池+时间范围+费率/滑点/杠杆配置,异步执行)、`GET /api/backtests/{id}`、`GET /api/backtests`。任务队列执行,结果落库。

**Acceptance criteria:**
- [x] 提交立即返回 id,状态 pending → running → completed/failed,含进度百分比
- [x] 结果含权益曲线、成交明细、调仓明细、全部绩效指标、盈亏归因
- [x] **相同参数重复运行结果完全一致**(确定性)
- [x] 失败任务记录完整错误信息,不影响其他任务

**Verification:**
- [x] `pytest backend/tests/test_backtest_api.py` 通过,含失败任务处理
- [x] 同一配置连续提交两次,断言结果哈希相同

**Dependencies:** Task 20 · **Scope:** M

**实测发现:**

1. **Task 19 遗留的一个"接线债"补上了:`FundingCarry` 原来收不到未持仓标的的
   费率。** `_settle_funding` 原本只对**已持仓**标的结算资金费(`symbol not
   in self.account.positions: continue`),资金费套利类策略却恰恰要在**建仓
   之前**比较整个标的池的费率才能选出该做多哪个。加了 `FundingRateAware`
   协议(`isinstance` 结构化检查,不硬耦合具体策略类),把 `event.rates`
   **全量**转发给实现了 `update_rates()` 的策略。决定性测试:构造一个
   **完全空仓**的账户,断言收到的费率字典不为空——若接线沿用旧的持仓过滤
   逻辑,空仓时会收到空字典,`FundingCarry` 永远排不出候选。

2. **`最大保证金占用率` 问题(Task 20 finding #3)的真正修复,并在真实
   环境验证。** `BacktestConfig.default_leverage`(默认 1)取代了开仓处硬编码
   的 `spec.max_leverage`,超过合约上限时钳制而不是放行非法杠杆。用真实
   Gate.io BTC/ETH 数据、通过**真实的 API + arq worker + Redis**(不是直接
   调函数)提交 `"leverage": 3` 的回测,结果里 `leverage_series` 精确显示
   `{BTC: 3, ETH: 3}`——不再是隐式拉满的 200x。

3. **动态构造策略类时,"先 `cls()` 再赋值给实例"是一个真实的坑,而不是
   假设。** `RotationStrategy.__init__` 在构造那一刻用 `self.rebalance`
   建好 `RebalanceSchedule`;若在构造后才覆盖实例属性,调度器仍按旧周期跑,
   配置校验能通过、`build_strategy()` 也不报错,但调仓频率**完全没变**——
   这是一个只有跑起来比较行为才能发现的错误("配置生效检查"那类坑的又
   一例)。用 `type(name, (cls,), overrides)` 动态子类在构造前覆盖类属性,
   规避了这个问题;`test_overridden_rebalance_actually_changes_the_schedule`
   直接比较两种周期下的调仓触发次数,而不是只读属性值。

4. **一开始为"进度百分比"这条验收项设计的方案本身有 bug,构建过程中
   发现并推翻重来。** 第一版用 `asyncio.to_thread` 跑同步的 `engine.run`,
   配一个独立协程每隔几秒轮询进度写库。问题出在轮询协程内部直接调用
   `get_sessionmaker()`——这个函数连的是**真实开发库**,而不是测试注入的
   `db_session`。结果是:`_execute(session, run)` 表面上接受注入的 session、
   看起来完全可测,实际执行时会在背后悄悄开一个连到生产库的连接,试图更新
   一个只存在于测试库、且测试结束就回滚掉的 `run_id`——这正是
   `tests/conftest.py` 开头那段话点名警告的"测试结果不该取决于打到了哪个库"
   的翻版,只是这次是我自己在新代码里重新引入的。撤掉了整套线程+轮询机制,
   改成诚实的粗粒度进度(0 = pending/running,100 = completed),不再假装
   有实时子进度。**这里的教训是过程性的**:在工具(shell)长时间不可用、
   无法即时跑测试的情况下写代码,更容易把"看起来对"的设计当成"测过的"
   设计——事后靠仔细通读发现了这个问题,但更应该做的是压缩这类有状态/
   有并发的设计,而不是事后靠读代码查。

5. **真实数据端到端(通过实际 HTTP API + arq worker + Redis,不是直接调用
   函数):** Gate.io BTC/ETH,窗口 2025-07-27→2026-08-06(9,001 个 1h 采样
   点)。动量轮动 top_n=2、3× 杠杆、10 万本金:总收益 −47.10%、Sharpe
   −0.98、最大回撤 60.95%、372 次调仓、185 笔成交、资金费收支相抵后净支出
   243.88。归因残差 −2.6E-22,与 Task 20 记录的舍入量级一致。**同一份配置
   完整走一遍提交→排队→执行→落库→查询的全流程两次,结果序列化后逐字节
   相同**——确定性验证不是在单元测试的构造场景下做的,是在真实基础设施上做的。
   另外验证了失败隔离:先提交一个必然因数据窗口越界而失败的任务(完整
   traceback 正确落库到 `error` 字段,JSON 转义无误),紧接着提交的两个
   正常任务不受影响,干净完成。

---

### Task 22: 前端回测界面

**Description:** 策略选择与参数表单、标的池选择、费率/滑点/杠杆配置、执行进度、结果展示(权益曲线 + 回撤曲线 + 绩效卡片 + **盈亏归因图** + 调仓明细表 + 成交明细表)。

超过 5 文件,按计划拆成两块:**22a(配置表单 + 提交/轮询)** 和
**22b(结果展示:权益曲线/基准对比/归因图/杠杆时序/调仓明细/成交明细)**。两块都已完成。

**Acceptance criteria:**
- [x] 参数表单由策略的 `params_schema` 动态生成 —— 22a
- [x] 权益曲线可与基准(买入持有 BTC)对比 —— 22b
- [x] **盈亏归因以堆叠图展示**:价格盈亏 / 手续费 / 资金费 / 强平损失 —— 22b
- [x] **杠杆使用时序图**,与权益曲线共享时间轴 —— 22b
- [x] 调仓明细可按时间查看每次调仓的目标权重、实际成交、**权重达成偏差** —— 22b

**Verification:**
- [x] `npm run test` 通过(表单校验与结果渲染)—— 183 个用例
- [x] 浏览器完整跑一次动量轮动策略回测并查看全部结果视图

**Dependencies:** Task 21 · **Scope:** M-L — 若超 5 文件,拆为 22a(配置表单)/ 22b(结果展示)

**实测发现(22a):**

1. **`refetchInterval` 在浏览器后台标签页会静默停掉——真实浏览器验证抓到的,
   单元测试完全测不出来。** TanStack Query v5 默认 `refetchIntervalInBackground:
   false`,`document.visibilityState !== "visible"` 时暂停轮询。用 vitest+jsdom
   跑的组件测试里标签页恒为 "visible",这条路径永远不会被触发,**全部
   132 个用例当时都通过**,直到真拿 Chrome DevTools 风格的 Browser 工具跑一遍
   提交流程:自动化标签页处于 `hidden` 状态,进度永远停在提交那一刻的
   "pending (0%)",尽管后端几百毫秒就跑完了——`GET /api/backtests/{id}`
   在数秒内只发出过一次。这是那类"看起来测过、实际路径没被覆盖"的问题,
   只有真机验证才挡得住。加了 `refetchIntervalInBackground: true`,并补了
   一条把 `document.visibilityState` 钉在 `hidden` 的回归测试锁住这个行为。
   *对真实用户的意义*:提交回测后切去别的标签页等结果是完全正常的操作,
   之前的实现会让进度条在这种情况下直接冻结。

2. **内置策略按 `sorted(REGISTRY)` 返回,不是任务描述里隐含的"动量轮动
   排第一"。** 后端 `list_strategies()` 按 key 字母序排:`funding_carry` <
   `momentum_rotation` < `volatility_adjusted_momentum`,所以前端默认选中
   的是资金费率套利,不是动量轮动。这不是 bug(默认选"字母序第一个"是
   合理且确定性的行为),但写测试 fixture、做浏览器验证时都得显式选择
   策略/交易所,不能假设默认值是"最常用"的那个——`BacktestForm.test.tsx`
   里因为这个假设错了一次,连带 6 个用例失败,修法是显式 `selectOptions`
   而不是依赖默认排序。

3. **手续费在前端也不给默认值,呼应后端 `FeeConfigIn` 的设计决定。**
   maker/taker 费率是必填字段,留空会被客户端校验拦下(与提交时的服务端
   校验重复,但避免了一次无谓的 422 往返)——原因写进了错误提示本身:
   "必填,且必须是数字——手续费不猜默认值"。

4. **起止日期用 `<input type="date">` 换算成 UTC 零点,不用
   `datetime-local`。** `datetime-local` 在浏览器本地时区解释输入且不带
   时区信息,会让回测窗口随用户系统时区悄悄漂移几个小时——对一个通篇
   强调"时间正确性"的项目(AD-4/AD-8)这是不该踩的坑,所以在设计阶段
   就选了明确无歧义的方案。

**实测发现(22b):**

5. **"买入持有 BTC"基准对比不能一次性拉完——`/api/klines` 单页上限
   5000 根,真实一年期 1h 窗口有 9000+ 个权益采样点。** 而且 `load_klines`
   在 `start`+`limit` 同时给定时**从最新一端往回取**,超出 `limit` 的部分
   会静默丢掉靠近 `start` 的那一段——图会显示成"基准从回测中途才开始",
   看起来正常实则是错的。做法是照抄 `KlineChart.tsx` 已有的翻页合并模式,
   从 `end` 往回分页拉、按 `open_time` 去重,直到覆盖到 `start` 或触达页数
   上限(有上限就显式提示"基准历史被截断",不悄悄吞掉)。**真实浏览器验证
   确认了这条路径**:9001 点的窗口用了 3 页(5000+3999+…)、请求的 `end`
   逐页从 `2026-08-06` 退到 `2025-07-27`,第三页因为已经覆盖到 `start`
   正常停止而不是撞页数上限,`truncated` 标志也确实是 `false`。

6. **`lightweight-charts` 用 canvas 画图,jsdom 没有 canvas,浏览器截图
   工具在这个环境里对滚动后的画面也不稳定(整个会话里反复出现空白
   截图,与本次改动无关)。** 验证图表真的画出了东西,靠的不是看图,是
   直接读 DOM 里的 `<canvas>` 元素:三个 pane(权益+基准 393px、回撤
   195px、杠杆时序 195px)对应 15 个 canvas 层,每层 `toDataURL()` 的
   长度都是几千到七万字节量级(不是空白画布的几十字节)——这是比"看着
   像"更硬的证据。归因柱状图同理,直接读 `style.height`:价格盈亏那根
   （数值最大)是 160px 满高,强平损失(数值为 0)是 0px,比例关系正确。

7. **归因图里资金费成本/手续费/强平损失的柱子要整体取负号**,不能直接
   照抄 `Attribution` 的数值画——它们在归因恒等式里是被**减去**的项
   (`钱包变动 = 价格盈亏 − 手续费 − 资金费成本 − 强平损失`),图上如果
   不取负号,会跟同方向的价格盈亏堆在一起,让人以为"手续费也是收益的
   一部分"。`resultData.test.ts` 里专门测了资金费**净收入**(后端
   `funding_cost` 为负)取负号后应当画成正的柱子,防止双重反转抵消。

真实浏览器验证覆盖了回测 #5(gateio BTC+ETH,动量轮动,3x 杠杆,
2025-07-27→2026-08-06,9001 个采样点):绩效卡片、盈亏归因柱状图、
权益/基准/回撤/杠杆三 pane 图表、372 条调仓明细、187 笔成交明细全部
用真实数据渲染,控制台零错误。**标的池只有 2 个标的(BTC/ETH)**,不是
Checkpoint 4 写的 10-20 个——库里目前只回填了这两个标的的真实数据
(Task 20 已记录过这一点),不是系统限制,要跑更大标的池得先跑
`uv run python -m app.cli backfill` 回填更多合约。

---

## ✅ Checkpoint 4 — 回测闭环
- [x] 轮动策略在完整回测上跑通,前端展示权益曲线、盈亏归因、杠杆时序——标的池规模受限于当前只回填了 2 个标的的真实数据(见上方紧邻的说明),不是引擎本身对标的数量有限制;今天(2026-08-10)的端到端演练额外用真实浏览器操作又跑通一次动量轮动回测,#8 完整返回夏普/索提诺/Calmar/最大回撤等指标
- [x] **T+1 开盘成交模型生效**,成交价断言测试通过——`test_event_loop.py`/`test_no_lookahead.py`(Task 16/17 验收标准已列出对应用例)
- [x] 回测确定性可复现——`test_kernel_integration.py::test_sequence_is_reproducible`
- [x] 无未来函数测试通过(两道防线:T+1 成交 + history 截断)——`test_no_lookahead.py`,含"构造一个只有能看到未来才能盈利的策略,断言它无法盈利"这类用例
- [ ] **与用户确认:滑点 bps 取值、费率档位**——这一项留白不是漏做,是这类数字本身就该由用户的真实账户情况决定,不该由我替用户猜(`app/schemas/backtest.py::FeeConfigIn` 的设计原则同理:没有默认值不是疏漏)。已在 Checkpoint 3 的强平价手续费复核里查到 Gate.io BTC/USDT:USDT 的合约基准费率是 taker 0.00075(与官方公式的算例一致),这个数字已经写进 `liquidation_fee_rate` 字段说明里,可以作为"没有更具体信息时"的起点,但滑点 bps 取值仍需要你按自己实际会用的账户/品种确认。

---

## Phase 6 — 模拟盘

### Task 23: 模拟盘引擎

**Description:** 复用 Phase 3 撮合内核,以实时行情流驱动。虚拟期货账户持久化:资金、持仓、挂单、杠杆与保证金模式设置。**资金费按真实结算时刻自动结算**。服务重启后状态完整恢复。

**Acceptance criteria:**
- [x] 市价/限价/止损单在实时行情驱动下正确成交(模拟盘为实时驱动,**不适用 T+1 开盘成交** — 该规则仅用于回测)
- [x] 资金费在真实结算时刻自动结算并入账
- [x] 强平在实时标记价驱动下正确触发
- [x] **持仓杠杆可随时调整**,含安全校验(与 Task 12 共用)
- [x] 账户状态持久化(含杠杆设置),重启后挂单/持仓/余额完整恢复

**Verification:**
- [x] `pytest backend/tests/test_paper_engine.py` 通过,含重启恢复与资金费结算场景
- [x] 手动下限价单后重启服务,确认挂单仍在且价格触及后成交

**Dependencies:** Task 15, Task 8 · **Scope:** M

**实测发现:**

1. **`match_order`(回测的 bar 撮合)不能直接复用给模拟盘。** AD-1 说"内核
   由回测与模拟盘共用",但 `app/engine/matching.py` 从骨子里是按 bar 设计的
   (T+1、`_touches` 读 bar.high/low)——模拟盘没有 bar,只有逐笔价格。硬套
   会凭空引入一个模拟盘里根本不存在的 T+1 延迟。新写了
   `app/engine/realtime_matching.py`,与 bar 撮合结构对称、共享
   `MatchResult`/`fee_for`/`is_marketable`,但触发判定改成基于单一价格。
   真正共用的是 `apply_fill`/`liquidate`/`settle_funding`/`set_leverage`
   这些与"价格从哪来"无关的纯计算——这才是 AD-1 实际能兑现的部分。

2. **`place_order` 第一版有个真实 bug:校验前就把占位仓位写进了
   `self.account`,校验失败不回滚。** 开一个新 symbol 的仓位需要先知道
   "用什么杠杆"才能算保证金,但 `validate_order` 没通过时,那个临时垫的
   占位仓位却留在了账户里——凭空多出一条不存在的持仓,污染后续所有计算。
   写单测时才发现(`test_rejected_order_leaves_no_trace_in_the_account`),
   改法是校验用一份不写回 `self.account` 的临时账户,校验通过才真正赋值。

3. **新开仓位的杠杆不能是"每次下单可传的参数",必须是固定常量。**
   最初想法仿照 `BacktestConfig.default_leverage` 做成 `place_order` 的
   可选参数,但模拟盘的挂单可能在成交前经历一次服务重启:一个还没成交的
   仓位从未落库(flat 仓位不写行),重启后"这张挂单原本该用哪个杠杆开仓"
   这个信息就丢了。改成 `DEFAULT_OPENING_LEVERAGE` 固定常量,`place_order`
   与 `_settle_fill`(不论是否经历过重启)永远读同一个值,不存在这类分叉。
   真要用别的杠杆,仓位开出来之后调 `set_leverage`。

4. **挂单成交价与强平判定的价格来源必须分开。** 挂单用**最新成交价**
   (`on_trade`),强平只认**标记价**(`on_mark_price`)——这是真实交易所
   区分"最新成交价"与"标记价"的本意:标记价是刻意平滑过的指数价,用来
   隔绝插针操纵最后成交价从而引发不该发生的强平。两条方法分开正是不让
   这层防护在模拟盘里被悄悄合并掉。

5. **资金费没有现成的推送流,只能主动轮询结算槽位。** Task 8 的
   `RealtimeCollector` 只广播成交价与标记价。写了 `_last_settlement_slot`
   按合约的 `funding_interval_hours` 算出"当前已经过去的最近一个结算槽
   位",每 30 秒扫一次持仓,槽位变了就调 `ExchangeAdapter.
   fetch_funding_history(symbol, limit=1)` 拿**真实结算的费率**——不猜、
   不拿历史值顶替。资金费结算完照 Task 14 记录的顺序陷阱补一次
   `on_mark_price` 重新判强平。

6. **Redis 客户端忘开 `decode_responses=True` 会让驱动"看起来正常运行、
   实际永远什么都不处理",而且没有任何报错。** 写驱动的真实 Redis 测试时
   自己先踩了一次:pubsub 消息的 channel/data 变成 bytes,字符串比较
   永远比不中,整条订阅静默失效。给 `_handle_market_message` 加了类型
   检查,不是这种情况就直接抛 `TypeError` 并指出诊断方向,不再静默丢弃。

7. **真实数据端到端**(dev 库,真实 Gate.io BTC 最新价 64393.8):建模拟盘
   账户 → 下限价单(63105.9,自动按真实 tick_size 0.1 取整)→ 确认挂单
   状态 → **真实模拟一次服务重启**(丢弃内存状态,重新
   `PaperTradingEngine.create()`)→ 确认挂单仍在数据库里、价格仍是
   63105.9 → 喂一笔跌破限价的成交价 → 确认按**挂单价**成交(不是触及价),
   挂单清空。全链路走的是真实持久化数据,不是测试库里的构造场景。

8. **⚠️ 逐仓(`MarginMode.ISOLATED`)在整个内核 + 模拟盘引擎里从未真正分配
   过独立保证金 —— 这是在 Task 24 写 `positions()` 查询时才发现的。** 全仓库
   搜索 `isolated_margin=` 只有两处赋值:`Position` 的默认值 `0`,以及
   `liquidation.py` 强平平仓时把它**清零**。开仓路径(`orders.py` 的
   `validate_order`/`_validate_margin`、`position.py` 的 `apply_fill`、
   `paper_engine.py` 的 `_settle_fill`)、以及 `set_leverage`,都完全没有
   往里写入过任何数值。后果:
   - 逐仓账户开仓后 `position.isolated_margin` 永远是 `0`;
   - `used_margin()` 在逐仓分支下对每个仓位求和 `isolated_margin`,因此
     逐仓账户的已用保证金永远算作 `0`——保证金校验形同虚设,理论上能在
     逐仓模式下无限开仓;
   - `positions()`(本任务)算出的逐仓 `margin_ratio` 因此永远是 `None`
     (除零判断兜住了,没有崩,但这个数字本身没有意义)。
   本次只在 `test_paper_engine.py::TestPositionsQuery::
   test_isolated_mode_never_actually_allocates_isolated_margin` 钉住了
   **当前真实行为**(不是"正确行为"),没有顺手修——分配多少保证金、何时
   分配(开仓时?调杠杆时?)、加减保证金的显式 API 这些都是需要单独设计
   的决定,牵动的是 Task 12/13/15 共用的内核,不是 Task 24 这一层查询代码
   的职责。**全仓(`CROSS`)模式不受影响,验证过是正确的**——这也是目前
   唯一在生产路径(回测与已有测试)里实际用到的模式。是否现在补齐逐仓
   保证金分配,还是先留着只支持全仓,需要用户决定。

   **✅ 已修复(与用户确认设计后实现,见 `docs/DESIGN.md` AD-9)。**
   `app/engine/account.py` 新增共享纯函数 `apply_fill_to_account()`:
   逐仓下每笔成交后把 `isolated_margin` 重新定靶到 `notional / leverage`,
   差额在 `wallet_balance` 与 `isolated_margin` 之间转移,开仓/加仓/减仓/
   平仓/反手共用同一条公式,不按情形分支。`set_leverage` 同理接上同一条
   目标公式。**改动波及四个此前各自重复"调 `apply_fill` 再手动拼
   `wallet_balance`"的调用点**——比最初排查时看到的还多一个:
   `app/backtest/engine.py` 的开仓成交与下架强平两处、
   `paper_engine.py::_settle_fill`,以及 `paper_engine.py::preview_order`
   (Task 24.5 新写的下单预览,同样漏了这件事)。全部改为调用共享函数。
   `test_kernel_margin.py::TestApplyFillToAccount`/`TestIsolatedSetLeverage`
   用独立算出的期望值(不是重新断言实现自己的输出)覆盖开仓/加仓/减仓/
   平仓/反手/升降杠杆六种情形,`test_backtest_isolated_margin.py` 与
   `test_paper_engine.py` 分别验证回测引擎与模拟盘引擎接上了这条共享路径。
   全仓模式的回归测试(`TestApplyFillToAccount::
   test_cross_mode_matches_the_old_hand_rolled_wallet_arithmetic`)证明
   行为与改动前完全一致。**手动追加/减少逐仓保证金**(不改杠杆的独立动作)
   明确不在本次范围内,原设计文档与任务清单都未覆盖,列入 AD-9 的"本期
   明确不做"。

**后续加固(代码审查发现,2026-08-11):**

9. **`PaperTradingEngine.create()` 对每个持有的合约(持仓 + 挂单涉及的)单独调 `InstrumentRepository.get_by_id()`,该方法内部还要再单独查一次档位表——一次引擎创建就是 2N 条查询。** 因为 Task 24 的设计是"每次 REST 请求都无状态重建一个引擎",这个 N+1 在持仓较多的账户上会被每次请求放大;`GET /accounts` 遍历账户列表时(`app/api/paper.py::list_accounts`)又对每个账户各建一次引擎,把这个 N+1 再乘一层账户数。修复:新增 `InstrumentRepository.get_by_ids()`,用 2 条查询(合约表一次 `IN`、档位表一次 `IN`)批量取回任意多个合约,`create()` 改成先收集全部持有的 `instrument_id` 再一次性批量查。真实验证:新增 `tests/test_instrument_repository.py`,断言批量结果与逐个调用 `get_by_id` 完全一致(含档位)、不存在的 id 被无声跳过、空输入不发查询。
10. `list_accounts` 本身仍然是每个账户一次引擎创建(N 次独立的 `create()` 调用)——这一层还没消掉,是更大的重构(需要一次批量查询取回多账户的持仓/挂单/合约再分账户组装),这次只解决了单次 `create()` 内部的 N+1,留作后续。
11. 后端全量验证:`uv run pytest`(1128 个用例,新增 3 个)/`ruff check`/`mypy --strict` 全部通过。

---

### Task 24: 模拟盘 API

**Description:** 下单/撤单/改杠杆/改保证金模式/查持仓(含强平价)/查挂单/查成交/查资金费流水/查账户总览,以及 WS 推送账户变动。

**Acceptance criteria:**
- [x] 参数校验完整,保证金不足/精度不合规/低于最小名义价值返回明确错误
- [x] 持仓查询返回强平价与保证金占用率
- [x] **有持仓时修改杠杆随时可用**,校验不通过(保证金不足 / 会立即强平)时返回明确原因
- [x] WS 在成交/持仓变动/资金费结算时推送(**强平未单独真机验证,见下方实测发现 3**——代码路径与 fill/position 共用同一条 `_publish`,逻辑上等价,但没有专门造一次强平场景过 WS)
- [x] ⚠️ **"改保证金模式"未实现**——见下方实测发现 2,与 Task 23 findings 里发现的逐仓保证金分配缺口是同一个根因,需要先做设计决策再实现,已作为独立任务提出

**Verification:**
- [x] `pytest backend/tests/test_paper_api.py` 通过(16/16),含全部错误分支
- [x] 手动下单后确认 WS 收到推送(真实 dev 库 + 真实 Redis,见下方实测发现 4)

**实测发现:**

1. **持仓的强平价/保证金率不落库,每次查询现算**(`PaperTradingEngine.
   positions()`)。全仓模式下同一账户里每个持仓的 `margin_ratio` 其实是
   同一个数(风险账户级共担),这里按持仓分别塞了一份只是方便前端展示,
   不代表它们互相独立——用 `TestPositionsQuery::
   test_cross_mode_reports_the_same_margin_ratio_for_every_position`(见
   Task 24 引擎补丁那次提交)钉住了这条断言。

2. **"改保证金模式"(`PATCH` 切换 cross/isolated)没有实现,description
   提到但验收标准没有单独测它。** 内核里压根不存在"切换保证金模式"这个
   操作——`Account.margin_mode` 创建后就固定了,而且切换到逐仓要决定
   给每个已有持仓分配多少独立保证金,这正是 Task 23 findings 8 记录的
   那个更大的缺口(逐仓保证金分配在整个内核里都从未真正实现)。这两件事
   本质是同一个设计决策,已经作为一个独立任务提出(见 spawn_task:
   "Implement isolated-margin allocation in kernel"),不在本任务里强行
   补一个不完整的实现。

3. **强平事件的 WS 推送用的是与 fill/position 完全同一条 `_publish` 管线**
   (`on_mark_price` 里强平触发后调用 `_publish("liquidation", ...)` +
   `_publish_position`),`test_paper_engine.py::TestEventPublishing::
   test_liquidation_publishes_a_liquidation_event` 已经用真实 Redis
   验证过这条推送本身能到达订阅者。**但没有单独针对 `/ws/paper/{id}`
   这个 WS 端点造一次真实强平场景做手动验证**——因为要在真实行情基础上
   人为造出一次强平,需要先开一个高杠杆仓位再喂一个跌破强平价的价格,
   比 fill/position 的验证复杂不少。风险可控:两类事件经过的是同一段
   `_forward_paper_events` 转发代码,fill/position 已经验证过转发链路
   本身没问题,唯一没有端到端覆盖的只是"强平"这一种 payload 内容。

4. **真机验证**(真实 dev 库,真实 Redis):建模拟盘账户 → 喂一条真实
   格式的最新成交价到 Redis(`LAST_TRADE_KEY`)→ 通过 REST 下市价单,
   **同时用 `TestClient` 开着 `/ws/paper/{account_id}` 的 WS 连接**→
   确认 WS 立刻收到 `fill` 与 `position` 两条事件,内容与 REST 响应一致。
   `WS 推送` 这条验收标准因 todo.md 明确标注为手动验证项,没有放进
   `test_paper_api.py`——那个文件用 `httpx.AsyncClient` 以便与
   `db_session` 共享事件循环,而 WS 测试需要 `TestClient` 的独立线程,
   两者的隔离方式互斥,只能二选一(与 `test_paper_driver.py::
   TestRealRedisWiring` 面对的是同一类限制)。

**后续加固(代码审查发现,2026-08-11):**

6. **`GET /api/paper/accounts`(`list_accounts`)对用户名下每个账户各调一次 `PaperTradingEngine.create()`,每次内部都单独查一遍该账户涉及的合约元数据——用户名下多个账户如果持有同一个合约(常见:同一个人开好几个模拟盘账户练不同策略,但都在交易 BTC),这批合约数据被重复查了 N 遍。** fix #7 已经把单账户 `create()` 内部从 2N 条查询降到 O(1),这次解决的是跨账户重复的那一层:新增 `TradingRepository.list_held_instrument_ids_for_accounts()`,一次性取回多个账户涉及的 `instrument_id` 并集(2 条查询,不是每账户 2 条),`list_accounts` 用它对 `InstrumentRepository` 只发一次批量查询,结果作为 `instrument_cache` 传给每个账户的 `create()` 调用(新增可选参数,命中缓存的合约不再重复查,只有极端情况——缓存本身查完后又被删的合约——才会退化成单独补查)。真实验证:新增测试 `test_shares_one_instrument_lookup_across_accounts_instead_of_one_per_account`,两个账户都开了同一个合约的仓位后 `patch` `InstrumentRepository.get_by_ids` 记调用次数,断言恰好 1 次;临时改回旧的逐账户查询方式重跑这条测试确认它会失败(`2 == 1` 断言不通过),证明测试真的在验证这个改动而不是巧合通过。
7. `account_row`/`positions`/`pending_orders` 仍是每账户各查——这部分是账户级数据,天然没有跨账户重叠可省,批量化需要把 `PaperTradingEngine.create()` 改成支持"批量构造多个引擎"的模式,是比这次改动大得多的重构,不在本次范围内。
8. 后端全量验证:`uv run pytest`(1133 个用例,新增 1 个)/`ruff check`/`mypy --strict` 全部通过。

**Dependencies:** Task 23 · **Scope:** M

---

### Task 25: 前端模拟盘界面

**Description:** 下单面板(方向/类型/数量/杠杆滑块/保证金模式/预估强平价)、持仓表(实时未实现盈亏 + 强平价 + 保证金率)、挂单表(可撤单)、成交历史、**资金费流水**、账户总览。

**Acceptance criteria:**
- [x] 下单面板实时预估强平价与所需保证金(25a)
- [x] 持仓表未实现盈亏与强平价随行情实时更新;保证金率危险时高亮预警(25b)
- [x] 资金费流水独立可查(25c)
- [x] 挂单可一键撤单(25b)

**Verification:**
- [x] `npm run test` 通过(216 个用例,含下单校验、预览计算、方向/盈亏派生逻辑的纯函数测试)
- [ ] ⚠️ 浏览器验证:开仓 → **持有跨越资金费结算** → 平仓,全流程数据正确——**资金费结算这一段未覆盖**,见下方实测发现 9:需要 `PaperTradingDriver` 真实跑一段时间(或人工触发结算)才能验证,已做完开仓/预估/持仓展示/撤单/成交历史/资金费空状态的真机验证

**Dependencies:** Task 24 · **Scope:** L — **拆为 25a(下单面板+账户总览)/ 25b(持仓与挂单表)/ 25c(成交与资金费流水)**

**实测发现(25a):**

1. **"下单面板实时预估强平价与所需保证金"这条验收标准,Task 24 的 REST
   端点里根本没有对应的预览接口**——`place_order`/`positions()` 都要求
   订单已经真的存在(要么已下单、要么已成交),没有"如果这笔单现在成交
   会怎样"的只读推演。补了 Task 24.5:`PaperTradingEngine.preview_order()`
   + `POST /api/paper/accounts/{id}/orders/preview`,复用 `place_order`
   同一段校验与 `account_liquidation_prices` 同一段强平价计算,不落库、
   不改 `self.account`。

2. **⚠️ 又一次踩中 Task 22a 记录过的同一个坑:TanStack Query 默认在
   `document.visibilityState === "hidden"` 的后台标签页暂停
   `refetchInterval`。** 真实浏览器验证时发现:账户总览下单后迟迟不刷新
   ——这个自动化浏览器面板本身长期处于 hidden 状态,`PaperPanel.tsx` 的
   账户轮询因此永远停在下单前的旧数字。加了 `refetchIntervalInBackground:
   true` 修复。**这是本项目第二次在完全不同的组件里撞上同一个 TanStack
   Query 默认值**,值得记一笔:以后任何新增的 `refetchInterval` 轮询都该
   默认带上这个选项,而不是等浏览器验证时再发现一次。

3. **真机验证**:真实 dev 库(已有 Task 23/24 验证脚本建的账户)+ 真实
   Redis(手动灌一条 `LAST_TRADE_KEY`,因为 Task 8 采集服务这一刻没在
   跑)。账户选择器正确列出已有账户 → 选中后账户总览显示真实权益/保证金
   → 下单面板选 gateio/BTC,填 0.001 数量 → 预估区自动算出所需保证金
   122.00(已有 0.001 仓位 + 新增 0.001,按标记价 61000/1x 杠杆的目标
   保证金)→ 点下单 → 提示"已成交:0.001 @ 61000" → 账户总览立即刷新为
   已用保证金 122.00、可用保证金 99,878.91——与后端独立算出的数字一致。

4. **`.claude/launch.json`(在仓库根 `/Users/shledergmbh/Projects/`,不是
   `quant-terminal/` 里)之前只配了 `frontend`,没有 `backend` 条目。**
   补了一条用 `uv run --directory quant-terminal/backend uvicorn ...`
   启动后端,端口按 `frontend/.env.local` 里已经写死的 `VITE_API_BASE_URL
   =http://localhost:8010` 对齐成 8010(不是 FastAPI 默认的 8000)——
   第一次启动时端口没对上,前端所有 `/api/paper/*` 请求都是
   `ERR_CONNECTION_REFUSED`,靠读网络请求日志才定位到。

**实测发现(25b):**

5. **"持仓表随行情实时更新"没有让强平价/未实现盈亏这类数字在前端重新
   实现一遍公式**——`PositionsTable.tsx` 只是每 3 秒轮询一次
   `GET /positions`,数字始终是后端 `account_liquidation_prices`/
   `unrealized_pnl` 算出来的同一份,前端不重复造轮子。WS 只用来在
   成交/强平/资金费这类离散事件发生时提前触发一次 `invalidateQueries`,
   让更新更及时,不是拿它传输可以直接渲染的盈亏数字——真正连续的标记价
   漂移终究要靠轮询兜底,WS 事件之间的间隙不会推送。

6. **真机验证**(接着 25a 同一个真实账户):持仓表正确显示已有仓位
   (0.0020 BTC,开仓均价 60500——两笔 0.001 成交的加权均价,标记价
   61000,未实现盈亏 1.00 绿色高亮,保证金率 0.00%);下一张限价单
   (0.001 @ 50000,不会立即成交)→ 挂单表立刻出现该记录 → 点"撤单"
   → 挂单表变回"暂无挂单",持仓表不受影响。

7. **控制台出现一次 `WebSocket ... closed before the connection is
   established` 警告,不是 bug**——`main.tsx` 开着 `React.StrictMode`,
   开发模式下会把 effect 挂载一次、卸载、再挂载一次来暴露不干净的
   清理逻辑,`usePaperAccountSocket` 第一次挂载建立的连接被这次刻意的
   立即卸载关掉,第二次挂载的连接才是真正生效的那个(WS 事件确实触发了
   查询失效,持仓/账户数据确实实时更新了,证明连接本身没问题)。生产
   构建不会有 `StrictMode` 的双调用,这条警告不会出现。

**实测发现(25c):**

8. **成交历史与资金费流水没有新的计算逻辑**——`FillsHistoryTable`/
   `FundingHistoryTable` 就是 `GET /fills`/`GET /funding` 的直接展示,
   轮询间隔比持仓表更宽松(10s/30s,历史记录不需要盯着标记价那种秒级
   刷新),两处都带上了 25a/25b 踩过的 `refetchIntervalInBackground`。

9. **真机验证**:成交历史正确显示两笔真实成交记录(8/7 与 8/8 各一笔
   0.001 BTC,价格分别是 60000/61000,手续费 0.0450/0.0457,均非
   maker,已实现盈亏 0.00——两笔都是加仓不是平仓,符合预期);资金费
   流水显示"暂无资金费记录"——正确的空状态,这个账户从未经历过资金费
   结算(没有驱动 Task 23 的 `PaperTradingDriver` 长时间跑,不会有真实
   结算事件)。**"开仓 → 持有跨越资金费结算 → 平仓"这条端到端验收项
   因此没有条件在这次真机验证里走完**——需要 `PaperTradingDriver` 长时间
   运行(或人工触发一次资金费结算)才能补全,留给用户在完整环境里手动
   验证,不阻塞 Task 25 前端三个子任务本身的完成。

10. **本次 Task 25 全流程(25a/25b/25c)完整走过一遍,不是分段验证**:
    选账户 → 下单(市价 + 限价)→ 预估强平价/保证金 → 成交后持仓/账户
    总览立即更新 → 撤销一张挂单 → 成交历史与资金费流水正确展示。
    `npm run test`(216 用例)、`tsc -b`、`oxlint` 全部通过。

---

## ✅ Checkpoint 5 — 模拟盘闭环
- [x] 下单 → 成交 → 持仓 → 资金费结算 → 平仓全流程正确
- [x] 重启后状态无丢失(Task 23 `TestRestartRecovery` 已用真实数据库验证过,见该任务实测发现)

**实测发现:**

1. **这条验收标准之前一直卡在"资金费结算"这一段,原因不是没测过,是这套机制在真实部署里根本没有被启动过——`PaperTradingDriver`(Task 23 实现,`app/services/paper_driver.py`)从写完的那天起就没有任何地方真正实例化并 `.run()` 过它。** `app/main.py` 的 FastAPI 生命周期不会起它,`app/worker.py` 的 `WorkerSettings.functions` 也只有 `run_backtest`。这不是一次代码审查能发现的问题——单测(`test_paper_driver.py`)全部通过,因为它们直接构造 `PaperTradingDriver` 实例来测,根本不检查"生产环境里到底有没有人启动过这个类"。是这次按 checkpoint 要求实际执行一遍完整流程(而不是读代码确认"实现存在")时才发现:本机开发环境跑了几个月,`funding_payments` 表里一行数据都没有,任何持有模拟盘仓位的账户实际上从未真正结算过资金费——这是一个会一直悄悄存在下去、直到有人专门去查这张表才会被发现的生产缺口。
2. **修复没有直接把 `PaperTradingDriver` 接上,而是新写了一条不同生命周期模型的路径:`app/worker.py::settle_paper_funding`,注册成 arq 定时任务(每 5 分钟跑一轮),不是长驻事件循环。** 原因:`PaperTradingDriver` 的设计前提是"一个引擎实例长期持有 + 靠 Redis pub/sub 增量喂标记价 + 内存里记一份 `_last_settled`",这套模型要在 arq(每次调用都是全新进程状态)里活下来,得额外解决"进程重启这份内存状态怎么办"——与其给一个从没跑起来验证过的组件打补丁,不如复用 `app/api/paper.py` 早就验证过的"每次请求无状态重建 `PaperTradingEngine`"模式:幂等性直接查 `FundingPaymentRow` 的复合主键 `(account_id, instrument_id, funding_time)` 是否已存在,不依赖任何进程内状态,天然扛得住 worker 重启和同一槽位被扫描两次。判断"当前结算槽位"复用的仍是 `paper_driver.py` 里那个纯函数(改成不带下划线的 `last_settlement_slot`,两处对"槽位"的定义不允许分叉)。
3. **新增的 `PaperTradingEngine.current_mark_price()`、`TradingRepository.list_accounts_with_open_positions()`/`funding_payment_exists()` 都补了真实测试**(`tests/test_worker_funding_settlement.py`,4 个用例,真实 Postgres + 真实 Redis,交易所适配器用假的避免打真实网络请求):到点结算且金额算对、同一槽位不重复结算、没有行情时正确跳过且不浪费一次网络请求、没有任何持仓账户时空跑不报错。写测试过程中原地踩中一个坑:一开始在 `_sweep_funding` 内部调用全局单例 `get_redis()`(`@lru_cache` 缓存的客户端,绑定在第一次调用时所在的事件循环上),pytest-asyncio 每个测试函数起一个新事件循环,第二个用到 Redis 的测试函数直接炸出 `RuntimeError: Event loop is closed`——改成把 `redis` 做成显式注入参数(与已有的 `make_adapter` 注入同一个模式),问题消失,顺带也让生产环境这条路径的依赖关系更明确。
4. **在真实开发环境里对着这次会话早前开的真实持仓(`e2e-walkthrough` 账户,0.02 BTC 多头)手动跑了一遍 `settle_paper_funding`,不只是单测。** 第一次调用返回 `{"settled": 3}`(这台机器上当时有 3 个账户持有非空仓位,包括更早的 Task 23/24 验证账户),`funding_payments` 表第一次出现真实行:`rate=0.0000940000`(真实从 Gate.io 拉到的费率)、`amount=-0.12050217`(多头正费率,正确地表现为支付),账户 `wallet_balance` 相应扣减。立刻重跑第二次返回 `{"settled": 0}`,验证幂等性在真实数据上同样成立。最后确认 `uv run arq app.worker.WorkerSettings` 能正常启动并识别出新任务:`Starting worker for 2 functions: run_backtest, cron:settle_paper_funding`。
5. 后端全量验证:`uv run pytest`(1101 个用例,新增 4 个)/`ruff check`/`mypy --strict` 全部通过。
6. **后续做了一次完整代码审查(7 个并行专项审查),审查报告指出上面第 1-5 条只补上了这个生产缺口的一半——`PaperTradingDriver` 是全项目里唯一会在标记价实时更新时触发强平判定的地方,`settle_paper_funding` 只在资金费结算槽位到点时顺带调一次 `on_mark_price`,槽位最短也是 1 小时。也就是说结算修好了,但强平判定在生产环境里最长仍然可能晚一小时才跑一次,与"模拟盘要如实模拟真实交易所风险"直接矛盾——审查意见是 Critical。** 修复:新增 `app/worker.py::sweep_liquidations`/`_sweep_liquidations`,注册成每分钟一次的 arq cron(比资金费的 5 分钟粒度更密,因为强平比资金费结算更时间敏感),与 `_sweep_funding` 共享同一套设计(无状态重建引擎、`redis` 显式注入、不依赖交易所适配器)。
7. **实现过程中发现并修了一个真实的判定顺序 bug,不是理论风险。** 最初打算按持仓合约挨个调 `engine.on_mark_price()`,但 `on_mark_price` 每次调用都会立刻用**当前已知的全部**标记价跑一次全仓强平判定,而扫描用的引擎是每轮无状态重建的(`_marks` 起始为空)——按合约顺序调用意味着除最后一个合约之外的每一次判定都是拿着不完整的标记价集合在跑。用一个具体场景验证了这确实会导致误判(`tests/test_paper_engine.py::TestLiquidation::test_on_mark_price_called_sequentially_on_a_fresh_engine_can_false_positive`):账户同时持有 BTC(单独看已经资不抵债)和 ETH(浮盈巨大,合并看账户其实很健康),如果引擎先知道 BTC 的标记价、还不知道 ETH 的,`liquidate()` 会把 ETH 整个仓位从权益和维持保证金里都排除掉(账户已知的"缺失标记价静默跳过"行为,这次代码审查里也单独记了一条),判定退化成"只看 BTC 健不健康",于是被误判强平——尽管合并计算账户根本没有触发强平的理由。修复:给 `PaperTradingEngine` 新增 `refresh_marks()`,先把一批标记价一次性灌进 `_marks`,再统一跑一次判定(`on_mark_price` 本身保留,只是把强平检查逻辑抽成共享的 `_check_liquidation()`)。同一场景换成 `refresh_marks()` 后账户正确保持健康(`test_refresh_marks_batches_before_checking_avoiding_the_false_positive`)。
8. `tests/test_worker_liquidation_sweep.py` 新增 5 个用例(真实 Postgres + 真实 Redis):真实腰斩触发真实强平(强平事件落库可查)、健康账户不受影响、全仓判定确实用了全部持仓的标记价(不是只用最后一个合约的)、没有持仓账户空跑不报错、行情缺失时正确跳过。`test_paper_engine.py` 另加 2 个用例专门证明上一条的 bug 真实存在、`refresh_marks()` 确实修复了它。全部用真实杠杆/价格数字手算过,不是断言实现自己的输出。
9. 后端全量验证:`uv run pytest`(1108 个用例,比上次又新增 7 个)/`ruff check`/`mypy --strict` 全部通过。多次连续跑全量测试时观察到偶发的单个用例失败(`test_paper_driver.py::TestRealRedisWiring`、`test_paper_engine.py::TestStatelessPriceFallback` 等,均为本次改动之前就存在的用例),单独重跑均通过——与本 session 更早记录过的"真实 Redis 集成测试在全量套件连续快速重跑时偶发超时"是同一类环境噪音,不是本次改动引入的回归,不作进一步处理。

**后续加固(代码审查发现,2026-08-11):**

10. **`paper/`、`screener/`、`universe/`、`factor/` 四个前端目录里,纯业务逻辑(`orderFormValidation`/`screenerRequest`/`universeFormValidation`/`factorEvalRequest` 等)早就有 `.test.ts` 覆盖,但 React 组件本身(渲染/交互/与 react-query mock API 的接线)几乎零覆盖——只有 `factor/ICSummaryCard.test.tsx` 一个例外。** 给每个目录最核心的用户入口组件各补了一个组件测试文件,风格对齐已有的 `MarketList.test.tsx`/`ICSummaryCard.test.tsx`(mock `api/client`,真实渲染 + 交互断言,不重新断言纯函数自己的规则):`paper/OrderForm.test.tsx`(6 用例:默认选中、数量校验挡提交、防抖预览请求、成交/拒绝两种提交结果分支、顶栏全局选中标的同步)、`screener/ScreenerPanel.test.tsx`(4 用例:未选标的池挡提交、提交请求体正确、翻页发新请求、请求失败态)、`universe/UniversePanel.test.tsx`(5 用例:空态、点击加载详情、创建后自动选中、删除确认弹窗的取消/确认两条路径)、`factor/FactorEvalPanel.test.tsx`(4 用例:必填项校验、提交请求体正确、衰减表按 `decay` 是否为空对象条件渲染、请求失败态)。
11. **写 `FactorEvalPanel.test.tsx` 时顺带发现一个测试环境噪音:`LineChart`(底层用 `lightweight-charts`)挂载时读 `window.matchMedia` 探测像素比,jsdom 不实现这个 API,不 mock 就是一堆 unhandled rejection 污染每次测试输出(不影响断言本身)。** 在 `src/test/setup.ts` 加了个形状够用的 `matchMedia` polyfill,消掉了这部分噪音;`lightweight-charts` 在 jsdom 下画布尺寸恒为 0,组件卸载后仍有一次异步 `requestAnimationFrame` 回调会抛 `Value is null`,这是该库在无头 canvas 环境下的已知限制,不是这次改动引入的问题,断言全部通过后才发生,不作进一步处理。
12. 全量验证:前端 `npx tsc --noEmit`/`npx vitest run`(38 个测试文件、282 个用例,新增 4 个文件共 19 个用例)/`npm run build` 全部通过;浏览器实测走了一遍行情/选股两个页面确认真实渲染正常,无新增控制台错误。

---

## Phase 7 — 标的池、因子分析与选股

### Task 26: 标的池管理(point-in-time)

**Description:** 自定义白名单标的池的 CRUD,支持跨交易所选择合约。**保存历史快照**(`universe_snapshots`),回测在时间 T 只能看到 T 时刻的成分。

**Acceptance criteria:**
- [x] 标的池可创建/编辑/删除,支持跨交易所混合选择(`members` 按 `(exchange, symbol)` 收发,`exchange` 逐条指定,同一次提交可以混合多个交易所)
- [x] 每次成分变更生成带 `effective_from` 的快照(`update_membership` 只追加,不改写旧快照)
- [x] 查询接口可返回任意历史时刻的成分(`GET /symbols-at?ts=`)
- [x] 回测引擎按 point-in-time 读取成分(Task 16/21 早已用 `get_symbols_at` 接好,本任务只是给它补上用户可管理的 CRUD 外壳,没有改动这条集成本身)

**Verification:**
- [x] `pytest backend/tests/test_universe.py` 通过(14 用例)—— **含幸存者偏差测试**:`TestSurvivorshipBias` 构造标的在 T1 加入、T2 移除,断言 T0 时刻看不到它、T1~T2 之间能看到、T2 之后又看不到,BTC 作为控制组全程可见
- [x] 历史快照不被篡改——`test_universe.py::TestListSnapshots` 与
      `test_universe_api.py::test_update_membership_creates_a_new_snapshot`
      两处都直接断言:追加新快照后,用旧时间戳查询拿到的仍是旧成分,不是
      新成分覆盖后的结果。`test_universe_api.py`(REST 层,15 用例)另外
      覆盖未知合约拒绝、重名冲突、跨用户 404。

**实测发现:**

1. **`get_symbols_at` 原本直接返回 `list[int]`,没有暴露"这条成分实际是
   从什么时候开始生效的"。** 写 point-in-time 查询接口时发现:如果直接
   把查询参数 `ts` 回显成响应里的 `effective_from`,会让用户误以为标的池
   恰好在查询那一刻发生了变更——而 `ts` 落在两次成分变更之间才是常态。
   拆出 `get_snapshot_at`(返回真实的 `UniverseSnapshot` 行)作为底层
   实现,`get_symbols_at` 改为基于它的一个薄封装,原有调用方
   (`worker.py`、`backtests.py`)签名不变、行为不变。

2. **`Universe.user_id` 有真实外键约束,写仓储测试时不能用一个不存在的
   哨兵 id 去 `INSERT`。** 已有的跨用户隔离测试(`STRANGER_USER_ID`)全部
   走只读路径(`get_by_id` 查不到即返回 None/空列表,不需要那一行真的
   存在),但"两个用户可以用同名标的池"这条测试需要真的插入第二个
   `User` 行——直接复用那个哨兵 id 会撞上外键约束报错,补了一个
   `_seed_second_user` helper 插入真实的第二个用户。

**Dependencies:** Task 3, Task 16 · **Scope:** M

---

### Task 27: 因子计算引擎

**Description:** 实现 `DESIGN.md §5.4` 的 `Factor` 协议与注册机制。内置因子:多周期动量、波动率、成交量比、持仓量变化、**资金费率**、价量背离、RSI。支持批量计算标的池并落库。

**Acceptance criteria:**
- [x] 新增因子只需实现一个类并注册,无需改动其他代码(`app/factors/library.py` 加类 + `app/factors/registry.py` 加一行)
- [x] 至少内置 7 个因子,计算结果与手工计算一致(实际注册 9 个:momentum_7/20/60、volatility_20、volume_ratio_5_20、oi_change_20、funding_rate_3、price_volume_divergence_20、rsi_14,覆盖 DESIGN.md §5.4 列出的全部 7 类)
- [x] 批量计算 100 个标的的性能可接受(记录基准耗时)—— 实测 0.36s(见下方实测发现 4)
- [x] 因子值含横截面分位数排名(`cross_sectional_rank`,`Series.rank(pct=True)`,NaN 天然排除在排名基数外)

**Verification:**
- [x] `pytest backend/tests/test_factors.py` 通过(28 用例)—— 每个因子的预期值都是手算出来的(不是拿实现自己的输出断言自己),另有 `test_factor_engine.py`(6 用例,含 point-in-time 正确性与性能基准)、`test_market_data_repository.py`(4 用例)
- [x] 抽样 3 个标的手工核对因子值,误差在浮点精度内——真实 dev 库(gateio BTC/ETH/CXMT 的真实 1h K 线),`momentum_20` 落库值与独立查询手算值逐位一致(见下方实测发现 5)

**实测发现:**

1. **`app/factors` 早就被列进了内核纯度扫描器的 `KERNEL_PACKAGES`
   (`tests/test_kernel_has_no_exchange_hardcoding.py`),但此前这个目录
   一直是空的。** 这意味着这里的代码必须满足 AD-1 的全部纯度约束:不
   `async def`、不 import `sqlalchemy`/`redis`/`asyncio`、不调用
   `.now()`。真正的数据库查询因此拆到了新的 `app/services/
   factor_engine.py`(不在内核目录里,允许 IO)——`app/factors` 只接受
   调用方已经查好的数据,通过纯函数 `build_panel` 对齐成面板,再交给
   `Factor.compute()`。

2. **DESIGN.md §5.4 的 `Factor.compute(panel) -> pd.Series` 是字面要求
   用 pandas,但项目此前所有统计计算(`app/backtest/metrics.py`、
   `app/strategies/*`)都只用 numpy,从未引入过 pandas 依赖。** 确认这不是
   "文档过期、代码已经用了别的方案"的情形(factors 目录之前是空的,没有
   任何实现分歧可参照),而是设计文档对这一个 Protocol 的明确技术选型
   ——`.rank(pct=True)`、`.corrwith()`、DataFrame 按 index 自动对齐这些
   能力手写 numpy 版本要重新发明不少轮子。因此把 `pandas` + 开发期的
   `pandas-stubs` 正式加进了 `pyproject.toml`,不是绕过设计文档改用 numpy。

3. **⚠️ 真实 bug,被测试当场抓到:`VolumeRatio` 与 `FundingRateFactor` 的
   数据充分性判断有整整一个 bar 的 off-by-one。** 这两个因子直接对**原始
   值**取滚动均值(不像 `Momentum`/`Volatility`/`RSI` 那样先经过
   `pct_change()`/`diff()`,那类因子确实需要 `lookback+1` 根原始数据才能
   凑出 `lookback` 个差分值)。最初所有因子的"数据不够"判断统一抄了同一句
   `len(...) <= self.lookback`,对只需要精确 `lookback` 根数据的这两个
   因子来说判断过严,会把本该正常算出来的结果错报成 NaN。
   `test_computes_at_exactly_long_window_bars_of_history`/
   `test_computes_at_exactly_lookback_bars_of_history` 这两条边界测试
   一写,立刻在真实运行里失败(不是靠人工审查发现的),改成 `<` 后修复。

4. **性能基准(验收标准要求"记录"而非卡死一个阈值,测试机性能差异大)**:
   100 个标的、每个 70 根 1h K 线,`compute_and_store_factors` 全量跑完
   (9 个因子、横截面排名、落库)实测 **0.36 秒**,写入 600 行。

5. **真机验证**:真实 dev 库(Task 6 回填的 gateio 真实 K 线)。对
   BTC/ETH/CXMT 三个标的算 `momentum_20`,落库值与"直接另外查一次最近
   21 根 K 线、手算 `close[-1]/close[-21]-1`"这条独立路径逐位一致
   (`0.008794`/`0.020378`/`-0.038436`)。

6. **写因子引擎时顺带发现:`MarketDataRepository.load_funding_rates`/
   `load_open_interest` 只有 `load_klines` 那样的 `start`,没有对应的
   `end`。** 因子计算必须能限定"截止某个历史时刻"——不加 `end`,
   point-in-time 计算在数据层面就会看见 `ts` 之后才产生的资金费/持仓量,
   是比策略逻辑里的未来函数更隐蔽的一种,而且现在没跑历史回测式的分析
   根本发现不了(Task 28 的 IC 时序分析才会真正依赖这条边界)。给两个
   方法都补上了 `end` 参数(向后兼容,默认 `None` 不影响现有调用方),
   `test_market_data_repository.py` 单独验证这条新边界,
   `test_factor_engine.py::test_point_in_time_correctness_does_not_see_data_after_ts`
   则是端到端地构造"ts 之后价格暴涨 + 一条异常资金费"的场景,证明落库的
   因子值确实没被污染。

**后续加固(代码审查发现,2026-08-11):**

6. **`KERNEL_PACKAGES = ("engine", "factors", "strategies")` 漏了 `app/domain`——它是 `app/engine` 依赖的纯值对象/纯函数层(`margin.py` 的维持保证金分档计算、`instruments.py` 的合约规格值对象),同样受 AD-1(纯函数、无 IO)/AD-2(不感知具体交易所)约束,但从未被扫描过。** 补进去之前先跑了一遍实测:直接把 `domain` 加进扫描范围,`_find_exchange_names` 立刻在 `app/domain/enums.py`/`instruments.py`/`margin.py`/`market_data.py` 里炸出一批误报——查下来是扫描器自己的一个真实 bug,不是 `app/domain` 真的违规:`_find_exchange_names` 的文档字符串豁免只用 `ast.get_docstring()` 认 module/class/function 首语句这一种文档字符串,漏掉了"紧跟在赋值后面的属性文档字符串"这种写法(`TIERED_DEDUCTION = "tiered_deduction"` 后面单独一行 `"""分档 + 速算额,如 Binance。"""`)——`app/domain` 大量用这种写法说明枚举/字段含义,之前没被扫描过所以这个盲区一直没暴露。修复:把文档字符串的判定从"按内容比较是否命中 `ast.get_docstring()` 收集到的字符串集合"改成"按 AST 形状识别——任何作为独立表达式语句出现的字符串字面量都算文档",用 `id()` 记录节点身份而不是按内容比较(两处巧合写了同一段说明文字时,内容比较会漏放行其中一处)。新增 `test_allows_exchange_name_in_attribute_docstring` 证明扫描器现在认得这种写法,再把 `domain` 加进 `KERNEL_PACKAGES`——这次扫描干净通过,`app/domain` 本身确实没有违规,只是扫描器之前认不出它的文档写法。
7. 后端全量验证:`uv run pytest`(1130 个用例,新增 1 个)/`ruff check`/`mypy --strict` 全部通过。

**Dependencies:** Task 26 · **Scope:** M

---

### Task 28: 因子评价工具

**Description:** 让因子分析从"算个数"变成"能判断因子有没有用":IC / RankIC 时序与统计量、分层回测(quantile portfolios)、因子衰减曲线、因子相关性矩阵。

**Acceptance criteria:**
- [x] IC/RankIC 计算正确,输出均值、标准差、IR、t 统计量(`compute_ic_series` + `summarize_ic`,method="pearson"/"spearman" 切换 IC/RankIC)
- [x] **必须同时输出横截面样本量与置信区间**(`ICSummary.avg_cross_section_size`/`ci_low`/`ci_high`,用 t 分布而非正态近似——小样本下两者差异不小,见下方实测发现 1)
- [x] 分层回测将标的按因子值分 N 层(`quantile_backtest`,`recommended_quantile_count` 按"每层至少 5 个标的"给出建议值,`QuantileBacktestResult.is_n_reasonable` 显式标注当前层数是否合理)
- [x] 因子衰减曲线显示因子预测力随持有期的变化(`factor_decay`)
- [x] 因子相关性矩阵可识别冗余因子(`factor_correlation_matrix`,按 `(时间, 标的)` 复合索引两两配对,不是先按时间取均值再比较)

**Verification:**
- [x] `pytest backend/tests/test_factor_eval.py` 通过(16 用例)—— **完美因子(因子值=未来收益本身)IC > 0.999,RankIC 同理;随机因子(独立采样)|IC| < 0.15 且 |t 统计量| < 3(不显著)**
- [x] 对一个真实因子跑完整评价,人工审阅结论合理性——见下方实测发现 3

**实测发现:**

1. **置信区间用 t 分布而不是正态近似,是这个任务本身的验收标准逼出来的
   设计决定。** "标的池仅 10-20 个,IC 统计显著性天然偏弱"这句话不是
   一句提醒,是要求置信区间的宽度必须真实反映小样本的不确定性——正态
   近似(`mean ± 1.96·std/√n`)在 n 小的时候系统性低估区间宽度,会让一个
   实际上不显著的因子看起来显著。为此把 `scipy` 加进了依赖(此前项目
   全程只用 numpy),`summarize_ic` 用 `scipy.stats.t.ppf`/`t.cdf` 算
   临界值与 p 值。`test_wider_ci_for_fewer_periods_same_variance` 直接
   断言"样本期数越少,同等方差下置信区间越宽"这条 t 分布特有的性质。

2. **`factor_decay` 最初的测试断言"IC 在所有持有期上都接近 1"失败了,
   但不是评价函数的 bug,是测试数据构造的问题。** 用复利公式
   `(1+drift)^h` 构造价格序列时,IC 用的默认方法是 Pearson(线性相关),
   而复利是漂移率的**非线性**(虽然单调)函数——horizon 越长曲率越明显,
   Pearson 相关系数因此没有理由精确等于 1。改成断言"衰减曲线在测试范围
   内保持明显为正、不跌到接近 0",这才是衰减曲线这个工具实际要验证的
   东西,而不是重新证明一遍"完美因子 IC=1"(那是另一条测试的职责)。

3. **真机验证**:真实 dev 库,5 个真实标的(gateio/binance 各自的
   BTC、ETH,加 gateio CXMT),对 `momentum_20` 跑了 80 个采样点
   (每 6 小时一次,覆盖约 20 天)的完整评价:
   - **RankIC 均值 0.1486,t 统计量 1.71(p=0.09,95% 置信区间
     `[-0.02, 0.32]` 跨过 0)**——这正是"标的池太小、显著性天然偏弱"
     这条设计约束在真实数据上的体现:IC 数值看着有点意思,但置信区间
     诚实地告诉你现在还不能下结论,不能只看均值。
   - 平均横截面样本量只有 3.0(不是 5)——`momentum_20` 需要 21 根历史
     K 线,`CXMT` 只从 7 月中旬才有数据,窗口早期该标的因数据不足被
     正确排除在横截面之外,不是 bug。
   - 分层回测方向合理:层 3(动量最高)平均前瞻收益 0.0078,层 1
     (动量最低)为 -0.0030,单调递增,符合动量因子的直觉。
   - **`is_n_reasonable=False`**:用 3 层去分一个有效横截面只有 3 个标的
     的样本,系统正确判定"这个层数不合理"——这正是这条验收标准要在真实
     小样本场景下亲眼验证的行为,不是只在单元测试的人造数据里成立。
   - 衰减曲线在不同持有期之间没有呈现干净的单调下降(在 0.07~0.21 之间
     波动),这是横截面样本量太小导致的噪声,不是实现的问题——如实记录
     而不是挑一个好看的 horizon 子集来展示。

**Dependencies:** Task 27 · **Scope:** M

---

### Task 29: 选股与因子 API

**Description:** `GET /api/factors`、`POST /api/screener`(多因子组合筛选与排序)、`GET /api/factors/{instrument_id}`、`POST /api/factor-eval`(触发因子评价)。

**Acceptance criteria:**
- [x] 支持多因子组合条件(AND/OR + 阈值 + 分位数)与任意因子排序(`ScreenerCondition.op`/`threshold`/`min_quantile`/`max_quantile`,`logic: "and"|"or"`,`sort`)
- [x] 返回分页结果,含原始值与分位数排名(`ScreenerResultItem.factors` 每个因子同时带 `value` 与 `rank_pct`)
- [x] 非法因子名/条件返回 422 并附说明(条件/排序引用的因子名、`members` 里的未知合约、`universe_id`/`members` 都不给,统一走 422 + 具体原因)

**Verification:**
- [x] `pytest backend/tests/test_screener_api.py` 通过(17 用例)—— 含 AND/OR 组合、阈值、分位数、分页、排序、非法输入
- [x] 手动调用筛选接口,人工验证结果符合筛选条件——见下方实测发现 3

**实测发现:**

1. **筛选/评价接口都会先补算一遍因子值,不是假设 `factor_values` 表里已经
   有数据。** 项目里没有任何定时任务持续跑 `compute_and_store_factors`
   (Task 27 只交付了这个能力,没有调度)——如果 API 只读现成数据,用户
   第一次筛选一个从没算过的时间点必然拿到空结果,比多等一两秒当场算一遍
   更糟。`upsert_values` 本来就是幂等的(DO UPDATE),重复计算没有副作用。

2. **`compute_ic_series` 对横截面样本量 < 3 的时间点直接跳过,这是设计
   使然,但手动验证时被当场绊了一次。** 第一次跑真机验证只给了 BTC/ETH
   两个标的,`ic_summary` 全是 `null`、`sample_periods=0`——不是 bug,是
   两点相关系数在数学上要么是 ±1 要么未定义,`compute_ic_series` 的文档
   字符串本来就写了"少于 3 个有效标的的时间点直接跳过"。换成三个标的
   (BTC/ETH/CXMT)后立刻拿到正常结果。记在这里是因为这个"陷阱"很容易在
   未来手动调试时又踩一次,值得留一笔提醒。

3. **真机验证**:真实 dev 库,gateio 的 BTC/ETH/CXMT。
   - `POST /api/screener`:筛"momentum_20 排名前 50%"——3 个标的里
     ETH(rank_pct=1.00)与 BTC(rank_pct=0.50)通过,CXMT 被正确排除,
     按 momentum_20 值降序排列(ETH 0.0002 > BTC −0.0025)。
   - `POST /api/factor-eval`:对 `momentum_20` 跑了 45 个采样点(10 天,
     每 6 小时一次)的完整评价——IC 均值 0.089(t=0.81,p=0.42,95% 置信
     区间 `[-0.13, 0.31]` 跨零,与 Task 28 的结论一致:小样本下"看着有点
     意思"但够不上显著);分层回测方向合理,层 3(动量最高)平均前瞻收益
     0.0042 > 层 2 的 0.0025 > 层 1 的 0.0020,单调递增;衰减曲线在
     horizon 1/4/8 上分别是 −0.021/0.089/0.119,预测力随持有期变长而
     增强;`is_n_reasonable=False` 正确标注"3 层分 3 个标的的横截面"不合理。

4. **⚠️ 已知的、刻意不修的边界行为:请求的采样时刻晚于真实数据最后一根
   K 线时,`load_klines(end=ts, ...)` 会原样返回"当前能找到的最新数据"
   (不管它离 `ts` 有多远),导致那些采样点的因子值与最后一个有真实数据
   的采样点完全相同。** 手动验证时第一次不小心把评价窗口的 `end` 设成了
   系统当前时间(`datetime.now()`),而这个 dev 库的真实回填数据在
   ~3.6 天前就停了(没有采集服务在跑)——评价窗口后半段因此全部复用了
   同一份陈旧数据,量化结果虽然没有违反 point-in-time 不看未来这条硬
   约束(用的确实都是 `ts` 之前的信息),但对用户来说容易造成"这段时间
   因子完全没变"的误导。**没有在这次任务里修**,因为这是 `load_klines`
   从 Task 6/9 起一直如此的既定契约(图表、回测等好几处都依赖同一个
   "取最近已知值"的语义),不是 Task 29 这层的责任;真要修,应该是给
   "数据明显过期"加一个显式降级标注(与 DESIGN.md §4.2 标记价缺失时的
   处理方式同一个思路),属于更大范围的数据新鲜度问题,留给以后单独评估。

**后续加固(代码审查发现,2026-08-11):**

10. **`ScreenerRequest.members`/`FactorEvalRequest.members`/`decay_horizons`,以及 Task 21 的 `BacktestCreate.symbols`、Task 26 的 `UniverseCreate`/`UniverseMembershipUpdate.members`,全都只有 `min_length` 没有 `max_length`。** 已鉴权端点不代表没有资源耗尽面:这些字段里每一项都会触发一次真实工作(回测按 symbol 拉历史数据、选股/因子评价按 member 算 IC),超长列表能让一次请求换来成比例放大的真实计算量。修复:给 `members`/`symbols` 加 `max_length=2000`(留了远超当前两个交易所合并约 889 个合约的余量),`decay_horizons` 加 `max_length=50`(持有期分析不会真的需要几十个以上的档位)。全部在 pydantic 校验阶段用 422 拦下,不会碰到数据库或触发任何计算。真实验证:新增 4 个测试,分别对 `/api/universes`、`/api/backtests`、`/api/factor-eval` 的 `members`/`symbols`/`decay_horizons` 提交刚好超过上限一项的列表,断言 422。
11. 后端全量验证:`uv run pytest`(1125 个用例,新增 4 个)/`ruff check`/`mypy --strict` 全部通过。

**Dependencies:** Task 28 · **Scope:** S-M

---

### Task 30: 前端标的池 + 选股 + 因子界面

**Description:** 三个页面:标的池管理(含历史快照查看)、选股(筛选条件构建器 + 热力标注结果表 + 点击跳转看盘)、因子分析(因子库 + IC 图表 + 分层回测曲线)。

**Acceptance criteria:**
- [x] 标的池可视化编辑,历史快照可查看 —— 30a 完成,见下方实测发现
- [x] 筛选条件可视化构建,结果表按分位数热力着色,可跳转看盘 —— 30b 完成,见下方实测发现
- [x] 因子分析页展示 IC 时序图与分层回测收益曲线 —— 30c 完成,见下方实测发现

**Verification:**
- [ ] `npm run test` 通过
- [ ] 浏览器验证:建标的池 → 筛选 → 查看因子评价 → 跳转看盘

**Dependencies:** Task 29, Task 11 · **Scope:** L — **拆为 30a(标的池管理)/ 30b(选股界面)/ 30c(因子分析界面)**

**实测发现(30a):**

1. **`GET /api/universes` 泄露内部 ad-hoc 标的池,不是新代码引入的 bug,是 Task 21 遗留的设计缺口。** 浏览器验证标的池管理界面时,列表里出现了一条本 session 早些时候回测/选股联调时由 `UniverseRepository.get_or_create_adhoc`(Task 21,给回测 API 直接传入的合约列表包一个真实 `Universe` 行以满足 `backtest_runs.universe_id` 外键约束)自动生成的 `ad-hoc:53,54` 记录。这类记录不是用户创建的标的池,不该出现在 Task 26/30a 的用户可见列表里。修复:给 `Universe` 加 `is_adhoc` 列(迁移 `0005_universe_is_adhoc.py`,回填规则按 `get_or_create_adhoc` 自己的命名约定 `ad-hoc:%` 识别历史记录),`get_or_create_adhoc` 插入时标记 `is_adhoc=True`,新增 `UniverseRepository.list_visible()` 过滤掉这些记录,`GET /api/universes` 端点改用它而不是 `list_all()`。补了 2 个仓储测试(`TestListVisible`)。全量 `pytest`(1067 个用例)/`ruff`/`mypy --strict` 通过后,浏览器里重新确认标的池列表从"还没有标的池"正确起步,不再显示内部记录。
2. 完整 CRUD 全走通,用真实 dev Postgres/Redis + 真实浏览器验证:新建标的池(`主流币观察池`,gateio BTC/ETH/CXMT 三个真实合约)→ 列表与详情正确显示 → "编辑成分"加入 `binance:BTC/USDT:USDT` 后保存 → 历史快照面板正确展示两条不可篡改的快照(`2:45:33 PM` 的 3 成分 + `2:45:58 PM` 的 4 成分,新的在前),证明 AD-8 point-in-time 语义在 UI 这一层没有被破坏。
3. 删除按钮走 `window.confirm()`——自动化浏览器环境里原生 confirm 对话框默认返回 false(取消),点击"删除"后网络请求里确实没有发出 DELETE 请求,证明确认门禁生效(不会误删);删除接口本身单独用 `curl -X DELETE` 验证返回 `204`,之后 `GET /api/universes` 返回 `[]`,证明删除链路本身没问题,只是当前自动化工具无法点掉原生确认弹窗。
4. Console/network 检查全程无报错。唯一观察到的异常是 `computer scroll` 工具调用有两次瞬时超时("Browser pane is currently hidden"),但截图和后续操作证明页面本身没有卡死,判断是工具层瞬时抖动,不是应用 bug——改用 `read_page` 拿 ref 而不依赖滚动定位,规避掉了。

**实测发现(30b):**

1. 筛选条件构建器(阈值比较 + 分位数区间双模式,AND/OR 组合)、排序、分页全部走通,用真实 dev 库验证:建一个 4 标的的标的池(`选股测试池`:binance BTC、gateio BTC/ETH/CXMT),按 `momentum_20` 的分位数下限 0(等价于"不过滤,只是走一遍分位数校验路径")筛选并按同一因子降序排序,结果表返回 `binance:BTC 0.0107(100%)`→`gateio:ETH 0.0002(100%)`→`gateio:BTC -0.0025(50%)`→`gateio:CXMT -0.0384(33%)`,数值单调递减且与 `rank_pct` 百分比顺序一致,证明前端对 `ScreenerResponse.results` 的排序展示没有引入额外的排序 bug,后端算出来是什么顺序就原样展示什么顺序。
2. 结果表的热力着色(红→绿,按 `rank_pct` 线性插值)在真实数据上目视符合预期:100% 分位的两行是绿色,33% 的一行是红色,50% 的居中呈现过渡色。
3. "点击结果行跳转看盘"端到端验证通过:点击 `gateio:ETH/USDT:USDT` 这一行后,自动切换到"行情"标签并渲染该合约的 K 线图——**用网络请求日志核实**(`GET /api/klines?exchange=gateio&symbol=ETH%2FUSDT%3AUSDT&interval=1h&limit=300`),不是只看界面截图,因为这次截图本身有渲染假象:被点击行旁边的 `binance BTC/USDT:USDT` 一度显示为深色高亮,起初怀疑是选中了错误的标的,核对网络请求后确认那只是截图时的悬停态残留,实际请求的合约与点击的完全一致。
4. `npm run test` 233 个用例通过(比 30a 完成时新增 10 个,全部是 `screenerRequest.ts` 的纯函数测试:表单校验的 4 种边界情况、请求体构造、因子列去重顺序),`tsc -b`/`oxlint` 全干净。测试运行日志里有一条与本次改动无关的 `Unhandled Errors`(`App.test.tsx` 里 undici 的 WebSocket mock 抛 `ERR_INVALID_ARG_TYPE`),不影响任何用例的通过/失败判定,是测试环境对原生 WebSocket 的 mock 缺口,本次未处理。

**实测发现(30c):**

1. **`FactorEvalResponse` 之前没有把 `ic_series` 传出来——验收标准明确要"IC 时序图",但 API 只给了聚合统计量。** Task 29 建 `/api/factor-eval` 时,`compute_ic_series` 算出的逐点 IC 序列只喂给了 `summarize_ic` 生成摘要,原始序列本身没有进响应体(`quantile_layer_returns`/`decay` 都有,唯独逐点 IC 没有)。做前端时对着 acceptance criteria("IC 时序图与分层回测收益曲线")才发现这个落差——分层收益曲线的数据是有的,IC 时序图的数据没有。修复:给 `FactorEvalResponse`/`ICSummaryOut`(`app/schemas/factor.py`)加 `ic_series: dict[str, float]` 字段,`run_factor_eval` 里从已经算出来的 `ic_series` 直接序列化,不需要新算一遍。
2. **`ICSummaryOut` 的字段类型骗了 mypy 和前端——实测触发了一次真实的空指针级 bug。** 手动用短时间窗口(2 个采样点)测 `/api/factor-eval` 时,响应里 `ir`/`t_stat`/`p_value` 全是 JSON `null`——`summarize_ic` 在样本点 < 2 或方差为 0 时算出 `float("nan")`,Pydantic 序列化成 `null`,但 schema 一直标的是不可空的 `float`。前端 `ICSummaryCard.tsx` 最初直接对这些字段调 `.toFixed()`,如果不是在做 30c 时手动跑了一次短窗口查询,这个崩溃会在用户第一次用小时间范围试因子评价时才暴露。修复:后端把 `ICSummaryOut` 六个统计字段(`mean`/`std`/`ir`/`t_stat`/`p_value`/`ci_low`/`ci_high`/`avg_cross_section_size`)全改成 `float | None`(如实反映线上早就在发的行为,不是新增行为),补了一条 HTTP 层测试(`test_degenerate_sample_reports_null_not_nan_or_a_500`)钉死这个契约;前端类型同步改成 `number | null`,`ICSummaryCard` 加 `fmt()` helper 把 null 渲成"—",补了 3 个组件测试(含一个专门验证"null p_value 不算显著,而不是崩溃")。
3. 完整因子评价流程用真实 dev 库验证通过:对 `选股测试池`(4 个标的)跑 `momentum_20` 的 Spearman IC 评价(2026-08-01→08-10,6 小时采样间隔,32 个采样点),结果:IC 均值 0.3594、IR 0.5422、t=3.067/p=0.0045(标记为绿色显著)、95% CI [0.1204, 0.5983]、平均横截面样本量 3.0、建议分层数 1(因为标的池只有 4 个,实际选了 3 层,界面正确标黄提示"当前分层数可能不合理")——这条建议分层数的黄色警告是 Task 28 `recommended_quantile_count`(每层至少 5 个标的)在真实小标的池上的预期表现,不是 bug。IC 时序图渲染出真实的逐点折线(用 `document.querySelectorAll('[data-testid="line-chart-canvas"] canvas')` 核实两个 lightweight-charts 实例都挂载出了非零尺寸的 canvas,不只是看 DOM 文字)。分层回测累计收益曲线三层单调分离(层 3 绿色 +0.10、层 2 黄色 +0.05、层 1 红色 -0.02),与正的 IC 方向一致,视觉上直接能看出"这个因子有效"。因子衰减表(持有期 1/3/5 → IC 0.3594/0.2000/0.1379)单调递减,符合动量类因子随持有期拉长预测力衰减的常识。
4. **浏览器截图工具在本次验证中反复卡死(返回全白图),但 `get_page_text`/`read_console_messages`/`javascript_tool` 内省 canvas 尺寸/`read_network_requests` 全部证明页面本身工作正常**——用 `window.scrollTo` 直接改 `scrollY` 之后必现,普通的 `computer scroll` 动作偶发同样的超时("Browser pane is currently hidden"),`resize_window` 之后能立刻恢复正常截图。判断是这个 session 里浏览器面板截图管线的瞬时状态问题,不是应用渲染 bug——这是本次窗口第二次遇到同类工具层抖动(第一次是 30a 的 `computer scroll` 超时),记录下来是为了下次别把它当成真实 bug 去排查。
5. `npx tsc -b`/`npx oxlint` 全干净,`npx vitest run` 248 个用例通过(比 30b 完成时新增 15 个:`chartData.test.ts` 4 个、`factorEvalRequest.test.ts` 8 个、`ICSummaryCard.test.tsx` 3 个)。后端因为 30c 反向触发的 schema 改动,全量 `pytest` 1068 个用例(新增 1 个 HTTP 层测试)/`ruff`/`mypy --strict` 全部通过。

---

## ✅ Checkpoint 6 — 因子分析可用
- [x] 标的池 point-in-time 正确,幸存者偏差测试通过 —— Task 26 `TestSurvivorshipBias`,30a 浏览器验证快照历史不可篡改
- [x] 因子值抽样校验正确 —— Task 27 实测发现 5(真实 K 线手算值与落库值逐位一致)
- [x] IC 分析与分层回测能给出因子有效性判断,**且报告中样本量与置信区间清晰可见** —— 30c 因子分析页 `ICSummaryCard` 同时展示采样期数/平均横截面样本量/95% CI,浏览器实测一个正显著因子(t=3.067, p=0.0045)全链路走通

---

## Phase 8 — 整合与鉴权

### Task 31: 统一终端 Shell

**Description:** 六大模块整合到统一布局:侧边导航、顶栏(交易所切换 + 全局标的选择器 + 账户切换)、深色主题、等宽数字字体、响应式。

**Acceptance criteria:**
- [x] 模块间切换不丢失各自状态
- [x] 顶栏选中标的后,看盘/模拟盘同步切换
- [x] 深色主题统一,数字等宽对齐

**Verification:**
- [x] `npm run test` 通过,`npm run build` 无警告
- [x] 浏览器验证模块间来回切换

**Dependencies:** Task 11, 22, 25, 30 · **Scope:** M

**实测发现:**

1. **`src/index.css` 从 Task 1 脚手架开始就没被替换过——整个 session 里浏览器截图看到的"深色卡片摆在白色页面上"不是设计意图,是页面级背景从来没被设成深色过。** 每个组件自己的卡片/表格确实一直按 `#161616` 底配 `#e6e6e6` 字这套深色配色写(从 Task 10 行情列表开始就是这个约定),但 `index.css` 还是 `npm create vite` 自带的营销页样式(`--bg: #fff`、无关的 `h1`/`h2`/`code`/`.counter` 排版、`#root { text-align: center }`)。这条不是本任务引入的新 bug,是从 Task 1 起就存在、直到做 Task 31"深色主题统一"这条验收标准时才第一次被真正检查到的遗留缺口。修复:重写 `index.css`,建一套 `:root` CSS 变量(`--bg`/`--bg-raised`/`--bg-hover`/`--border`/`--text`/`--text-dim`/`--accent-green`/`--accent-red`/`--accent-blue`),页面背景设深色,去掉不相关的营销排版和 `text-align: center`。新建的 shell 组件(`Sidebar`/`TopBar`)引用这套变量;其余几十个组件文件的硬编码深色值本来就和这套配色视觉一致,不需要跟着重写。
2. **"模块间切换不丢失各自状态"原来是假的——旧代码用 `{view === "x" && <Panel/>}` 条件渲染,切走一个标签页组件就被卸载,内部的 `useState` 表单草稿全部丢失。** 改成六个模块全部常驻挂载、只用 CSS `display:none` 切换显隐(`.shell-view`/`.shell-view--active`)。补了一条集成测试(`App.test.tsx`)专门钉死这个行为:切到"标的池"输一半标的池名字草稿、切到"因子分析"、再切回来,断言草稿还在——不是只测"点了按钮页面没崩",是直接测验收标准写的那句话。
3. **全局"当前标的"用一个不持久化的 zustand store(`shell/instrumentStore.ts`)统一,而不是继续在 `App.tsx` 里用本地 `useState` 往下传 props。** 原因很直接:模拟盘下单面板(`OrderForm.tsx`)藏在 `PaperPanel` 底下两层,要是继续走 props 就得把"当前标的"一路穿透两层组件,而账户选择(`usePaperAccountStore`)、自选列表(`watchlistStore`)在这个项目里本来就是全局 store 的既定写法——跟着同一个约定,而不是给"标的选择"单开一条 props 通道。顶栏选中标的后,浏览器实测验证:切到"行情"标签,K 线图立刻渲染选中的合约;切到"模拟盘"标签,下单面板的"交易所"/"合约"下拉立刻同步成同一个标的,不需要用户在下单面板里重新选一遍。
4. **响应式验证时发现一个真实的窄屏布局 bug,不是我凭空加的:`.shell-sidebar` 在 `@media (max-width: 860px)` 下自己从纵向 flex 变成横向 flex,但父容器 `.shell` 没有同步从 `flex-direction: row` 切到 `column`。** 结果窄屏下侧边栏和主内容区还是并排布局,只是侧边栏现在要求 100% 宽度,把主内容挤到右侧一条窄缝里,顶栏文字挤成一团、标的池表单和侧边栏重叠——浏览器截图直接暴露了这个问题,不是靠读代码猜到的。修复:给 `.shell` 本身也加同一个断点,窄屏下改 `flex-direction: column`,侧边栏纵向堆叠到主内容上方。修复后窄屏(700px)下侧边栏正确变成顶部的横向标签条,内容区正常纵向排列。
5. 全量验证:后端本任务不涉及改动,跳过;前端 `npx tsc -b`(0 错误)/`npx oxlint`(0 警告)/`npx vitest run`(253 个用例全过,比 Task 30c 完成时新增 5 个:`instrumentStore.test.ts` 4 个 + `App.test.tsx` 1 个状态保持集成测试)/`npm run build`(无警告,产物 486KB JS / 31KB CSS,gzip 后 148KB / 4.8KB)全部通过。测试日志里那条与 WebSocket mock 相关的 `Unhandled Errors`(undici 抛 `ERR_INVALID_ARG_TYPE`)在 Task 30b 的实测发现里已经记录过是测试环境的既有缺口,这次因为 `MarketList` 现在常驻挂载而更稳定地触发,但依然不影响任何用例的通过/失败判定,本次继续不处理。浏览器里手动来回切换全部六个模块(行情/回测/模拟盘/标的池/选股/因子分析),每次都确认 console 无报错、之前在其他标签页里的数据/草稿都还在。

---

### Task 32: 鉴权(多用户就绪)

**Description:** JWT 鉴权 + 登录页。**鉴权层设计为可插拔**:单用户模式下 `get_current_user()` 返回默认用户,开启多用户时切换为真实 JWT 校验,业务代码零改动。

**Acceptance criteria:**
- [x] 未携带有效 token 的 API 返回 401
- [x] 单用户/多用户模式通过配置切换,业务代码不变
- [x] token 与密钥经环境变量配置,不硬编码
- [x] **跨用户数据隔离测试通过**(与 Task 3 的 Repository 作用域集成)

**Verification:**
- [x] `pytest backend/tests/test_auth.py` 通过,含无 token / 错误 token / 过期 token / 跨用户越权访问
- [x] 浏览器验证登录登出流程

**Dependencies:** Task 31 · **Scope:** M

**实测发现:**

1. **`get_current_user()` 用工厂函数 `build_current_user_dependency(session_dependency)` 按路由模块生成绑定版本,不是一个全局共享依赖。** 原因:项目里每个 `app/api/*.py` 文件从 Task 21 起就各自定义了一份逻辑等价但对象不同的 `_session` 依赖,FastAPI 按依赖函数对象本身做请求内缓存——鉴权依赖如果绑死另一个 session 来源,同一个请求里业务端点和鉴权会各开一条数据库连接。工厂函数让每个路由模块生成"跟这个模块的业务端点共用同一个 `_session`"的鉴权依赖,比强行把 5 个路由模块的 `_session` 定义合并成一个共享依赖(那样连带 5 个既有测试文件的 `app.dependency_overrides[_session]` 覆盖点都要跟着改)风险小得多——业务代码零改动这条承诺,连测试基础设施都算在内。
2. **真正的重点发现:`TradingRepository`(模拟盘账户仓储,Task 23)从来不是 `ScopedRepository`,一系列按 `account_id`操作的端点(`GET/PATCH .../accounts/{id}`、下单预览/下单/撤单/改杠杆、持仓/挂单/成交历史/资金费流水查询,以及 `/ws/paper/{account_id}` WebSocket 推送)完全不检查账户归属。** 单用户部署下这是无害的死代码路径(只有一个用户,无人可越权),但一旦真的启用多用户模式,任何登录用户只要知道或猜到别人的 account_id,就能查看甚至替别人下单——这正是"跨用户数据隔离"这条验收标准存在的理由,不是顺手加固。修复:`app/api/paper.py` 加 `_authorize_account()`(账户不存在或不属于当前用户,统一返回 404,不用 403——不额外泄露"这个 id 存在,只是不是你的"这条信息,与 `ScopedRepository.get_by_id` 的既有约定一致),`_load_engine()` 内部调用它;`app/api/ws.py` 的 WebSocket 端点同样加了校验,但传递方式不同——浏览器原生 WebSocket 不支持自定义请求头,鉴权凭证只能走 `?token=` 查询参数,不是 `Authorization` 头,所以是两条独立实现、两份独立测试(`tests/test_auth.py::TestCrossUserIsolation` 覆盖 REST,`tests/test_paper_ws_auth.py` 覆盖 WS),但校验逻辑(`decode_access_token` + 账户归属比对)是同一份,没有各写一遍。
3. **密码哈希用 `bcrypt` 直接调用,不引入 `passlib`**——bcrypt 本身对输入超过 72 字节直接抛异常,`hash_password`/`verify_password` 做了截断处理,不让一个正常的长密码触发注册接口 500;`verify_password` 对格式不对的哈希(比如 seed 脚本写的哨兵值 `"unset"`)返回 `False` 而不是抛异常,不需要调用方各自包一层 try/except。JWT 用 `PyJWT`,`decode_access_token` 把 PyJWT 的具体异常子类统一收窄成 `InvalidTokenError`/`ExpiredTokenError` 两种,路由层不需要关心 PyJWT 内部到底抛的是哪个。
4. **`GET /api/auth/mode` 是前端决定要不要展示登录页的依据,不是硬编码猜的。** 单用户模式下所有接口本来就不检查 token,硬塞一个登录页只会让唯一的用户多点一次无意义的按钮;前端 `App.tsx` 请求这个端点,只有 `mode === "multi"` 且本地没有 token 时才渲染 `LoginPage`,其余情况(包括查询还在 loading 的瞬间)默认按单用户对待,不能让一次慢查询把唯一的用户挡在登录页外面。
5. **浏览器实测复现了一个真实的 UX 死循环 bug,不在"鉴权"本身范围内,但是被鉴权改动直接触发的:`PaperPanel.tsx` 的账户查询用默认 `retry`(3 次退避重试)+ 默认 `networkMode: "online"`,在这次浏览器验证环境里稳定复现成 `fetchStatus` 永久停在 `"paused"`(`navigator.onLine` 读出来是 `true`,但 TanStack Query 内部的 `onlineManager` 状态没跟着更新)——`status` 因此永远到不了 `"error"`,"账户不存在就清掉本地状态回到选择器"这条兜底逻辑永远不触发,页面卡死在"正在加载账户…"。** 用真实交互复现:登录用户 A 的浏览器里残留着单用户模式测试期间选中的旧 `account_id`(`usePaperAccountStore` 是独立于登录状态的 localStorage,logout/login 不会清它),多用户模式下这个旧 id 不属于新登录的用户,查询正确地一直收到 404,但前端因为上面这个卡死 bug 永远不知道该怎么办。根因诊断:先怀疑是自动化浏览器环境的连通性上报问题,加了 `networkMode: "always"` 想绕开在线检测,但复测发现同样的 `paused` 状态还会在退避重试的间隙里出现——最终认识到这条查询语义上本来就不该重试(404 不会因为重试变成别的结果),改成 `retry: false` 直接解决,不用继续纠缠 `networkMode` 的细节。这个 bug 在单用户模式下大概率也存在(只是没有"跨用户旧 id 变成 404"这种事件触发它),记录下来是因为它可能是别的地方也在用默认重试策略处理"检测到无效资源就退回上一级"这类逻辑的同一类风险。
6. 后端全量验证:`uv run pytest`(1097 个用例,新增 29 个:`test_auth.py` 25 个 + `test_paper_ws_auth.py` 4 个)/`ruff check`/`mypy --strict` 全部通过。前端:`npx tsc -b`/`npx oxlint`/`npx vitest run`(262 个用例)/`npm run build` 全部通过,无警告。浏览器手动验证完整走了一遍:注册 → 自动登录进主界面(账户列表按新用户隔离,显示"还没有模拟盘账户")→ 刷新页面会话保持 → 退出登录回到登录页 → 重新登录成功 → 用另一个用户的 token 访问第一个用户的账户/标的池,REST 全部 404、WS 连接被拒绝。验证结束后把 `backend/.env` 的 `AUTH_MODE`/`JWT_SECRET` 改回默认(不设置,即单用户模式),重启后端确认恢复原状,`GET /api/auth/mode` 回到 `single`,不带 token 也能正常访问所有接口。

**后续加固(代码审查发现,2026-08-10):**

7. **`login` 对"邮箱不存在"和"密码错误"原本用 `and` 短路——已存在的邮箱会跑一次 bcrypt 比对(几十上百毫秒),不存在的邮箱直接跳过,响应几乎瞬时。** 两种情况返回同一句错误提示,原本的注释以为这样就防住了枚举,但没考虑到响应耗时本身就是一个旁路信号,足以靠计时区分"邮箱存在但密码错"和"邮箱压根没注册"。修复:邮箱不存在时改为对一个固定的陪跑哈希(`_DUMMY_PASSWORD_HASH`,模块加载时算一次)跑真的 `verify_password`,两条分支耗时因此一致。测试(`test_unknown_email_still_runs_a_real_bcrypt_comparison`)不测真实耗时(CI 环境下不稳定),改为用 monkeypatch 钉死"确实调用了 `verify_password`,且传的是陪跑哈希"这个更精确的不变量。
8. **`/api/auth/login`、`/api/auth/register` 原来完全没有限流——配合上一条的计时旁路,给了脚本化撞库/密码喷洒可乘之机,`register` 的 409 状态码本身也会暴露邮箱是否已注册(与 `login` 刻意做成同一句提示的设计初衷矛盾)。** `register` 的 409 语义本身保留未改——完全隐藏"邮箱已被占用"意味着重复注册静默失败,对一个自用/自托管的量化终端来说这个 UX 代价大于它防住的枚举风险,这是刻意权衡,已在代码注释里写明,不是遗漏。真正的缓解手段是限流:新增 `app/auth/rate_limit.py`(Redis `INCR`+`EXPIRE` 固定窗口计数器,不追求滑动窗口的精确性,足够挡住脚本化批量请求),接入 `login`(10 次/5 分钟/IP)与 `register`(5 次/1 小时/IP),超限返回 429。当前实现只信任 `request.client.host`,不读 `X-Forwarded-For`——反向代理链路是否可信是这个项目目前还没有的前提,不该假装信任一个可伪造的请求头。真实打满验证过(`for i in 1..12; curl .../api/auth/login`,前 10 次 401,第 11/12 次 429),不只是单测断言。
9. **`JWT_SECRET` 的两个已知占位符(`app/config.py` 字段默认值 `dev-insecure-secret-change-me-in-production`,以及 `.env.example`/`docker-compose.yml` 里的 `change-me-before-enabling-multi-user-mode`)原来只在注释里警告"部署前必须改",没有任何运行期强制——`AUTH_MODE=multi` 却忘了改的部署会正常启动,用一个这个仓库自己就公开写着的密钥签发 token,等价于鉴权形同虚设。** 修复:`Settings` 加 `model_validator(mode="after")`,`auth_mode == "multi"` 且 `jwt_secret` 命中已知占位符时直接在启动期抛 `ValueError`,把静默的安全漏洞变成一次立刻失败的明确报错;`single` 模式不校验(那个模式下这个值本来就不生效,不该为用不到的值挡住启动)。
10. **写限流测试时踩中了这个 session 已经在 `app/worker.py` 里记录过一次的同一类坑:`app/redis_client.py::get_redis()` 是 `@lru_cache` 单例,绑定在第一次调用时所在的事件循环上,pytest-asyncio 每个测试函数起一个新事件循环,复用缓存的客户端会在下一个用到 Redis 的测试函数里炸出 `RuntimeError: Event loop is closed`。** 这次的修复方式不一样(上次是给 `_sweep_funding` 加显式 `redis` 参数),这里因为路由处理函数是 FastAPI 端点,改成走 FastAPI 原生的依赖注入:`login`/`register` 从直接调用 `get_redis()` 改成 `redis: Redis = Depends(get_redis)`,测试的 `client` fixture 新增一个函数作用域的 `_test_redis` fixture(每个测试函数建一条当前事件循环下的新连接),通过 `app.dependency_overrides[get_redis]` 注入,不再触碰全局单例。两次踩坑加起来,这类"跨事件循环复用 Redis 单例"的坑在这个项目里已经出现两次,值得记住:任何要在多个 pytest-asyncio 测试函数间复用的 Redis 客户端,都不能是模块级 `@lru_cache` 单例。
11. `app/schemas/auth.py` 顺手给 `password` 字段加了 `max_length=256`——不是修正确性缺口(bcrypt 的 72 字节截断已经安全处理了长密码),只是不让一个远超合理密码长度的请求体在真正被截断之前先在 pydantic 校验层白跑内存分配。
12. 新增测试:`tests/test_auth.py` 新增 8 个用例(计时旁路 1 个、限流 3 个、JWT_SECRET 启动校验 4 个)。后端全量验证:`uv run pytest`(1116 个用例)/`ruff check`/`mypy --strict` 全部通过。多次连续跑全量测试观察到偶发的单个用例失败(均为本次改动之前就存在的用例,单独重跑均通过)——与本 session 更早记录过的"真实 Redis 集成测试在全量套件连续快速重跑时偶发超时"是同一类环境噪音,不是回归。

---

### Task 33: 文档与部署

**Description:** README(架构、启动步骤、数据回填指引、策略开发指南、因子开发指南、FAQ)、生产级 docker-compose(健康检查、重启策略、数据卷持久化)。

**Acceptance criteria:**
- [x] 新人按 README 可从零启动全栈并跑通一次回测
- [x] 策略开发指南含一个完整的自定义轮动策略示例
- [x] 生产 compose 数据卷持久化,容器重启数据不丢

**Verification:**
- [x] 在干净环境按 README 走一遍,无遗漏步骤

**Dependencies:** Task 32 · **Scope:** S-M

**实测发现:**

1. **`backend/Dockerfile` 原来的版本没法在干净环境里跑起来——不是本任务新写的 bug,是从项目更早期就没被真正跑过一次的缺口。** 三处实测发现的具体问题:(a) 没有 `COPY uv.lock`,`uv sync` 会在构建期重新解析依赖版本,生产镜像不该允许这种不可复现构建;(b) 没有 `COPY alembic`/`alembic.ini`,容器内部完全没有能力跑迁移,只能依赖宿主机 bind mount,这在"干净环境从零启动"场景下不成立;(c) 项目在 Task 9 就已经有 `/health` 端点,但 Dockerfile 从来没有配 `HEALTHCHECK` 去用它——`docker compose ps` 因此永远看不出 backend 是不是真的起来了,只能看进程有没有崩。三处都已修复;`HEALTHCHECK` 用 `python -c "urllib.request..."` 而不是装 curl/wget,避免为一个健康检查往生产镜像里加额外的包。
2. **`docker-compose.yml` 起容器时,`postgres`/`redis` 与本机长期运行的开发环境共用同一组具名卷(`pgdata`/`redisdata`)——这是刻意保留的行为,不是疏漏。** 动手前先用 `docker inspect` 核对了 `com.docker.compose.project` 标签和卷名,确认 `docker compose up` 面对已经在跑且服务定义未变的 `postgres`/`redis` 时只会识别为"已是期望状态",不会重建/清空。这个设计选择的直接后果(也是刻意验证的点):这次为 Task 33 起的生产栈 `worker` 容器,连的是与本机开发环境同一个 Redis 队列——它一启动就开始处理挂了数小时的 `run_backtest` 积压任务(日志里能看到 `delayed=18529.93s` 这类条目)。这不是 bug,是"共享同一套持久化数据"这个设计的自然结果:不管哪个 worker 进程消费队列,结果都写回同一个 Postgres,业务上无冲突。验证前额外确认了本机没有另一个 `arq` worker 进程在跑(`ps aux | grep arq` 为空),排除了两个 worker 同时消费导致的竞争可能性。
3. **"容器重启数据不丢"这条验收标准做了真实的重启测试,不是只看卷是不是具名卷。** 记录重启前 `universes`/`users` 表行数 → `docker compose restart postgres`(不删卷)→ 重启后行数完全一致,且 backend 容器自动重连成功(`/health` 恢复 `{"status":"ok","db":true,"redis":true}`),不需要手动干预。
4. **README 里"回填数据 → 提交一次完整回测"这条 quickstart 链路整段真实跑了一遍,不是照抄接口签名写出来的猜测流程——过程中发现并修正了一个会让新人卡住的坑:`POST /api/backtests` 允许直接传 `symbols` 列表,不需要提前手工建标的池(内部会自动生成一个 ad-hoc point-in-time 快照),这一点原先写文档时没有依据,是读 `app/api/backtests.py` 源码确认的。** 但第一次实测提交(`start=2025-06-01`)直接失败,报错"标的池里没有任何合约在请求的时间区间内有 K 线数据"——查库发现该合约 1h K 线的实际起点是 `2025-06-15`,比请求的 `start` 晚。根因:`backfill` 的 `--since` 只是期望值,实际起点会被交易所保留期钳制(Gate.io 1h 约 416 天),命令输出里会打印真正生效的起点,但文档草稿一开始用的是没有依据的固定日期,不是钳制后的真实值。这正是"在干净环境按 README 走一遍"这条验证要求存在的意义——按 README 原样操作确实会在这一步卡住。修复:把 README 里的具体日期换成"请用你自己 backfill 报告打印的实际起点"这类占位说明,并加了一条明确的⚠️提示。改用落在实际数据窗口内的日期(`start=2025-07-01`)重新提交,全链路验证通过:提交后 `status: pending` → `arq worker` 日志里能看到任务被拾取 → 几秒后查询 `status: completed` 且带有完整的 `result`(权益曲线/绩效指标)。同时确认了这个环境本地此前一直没有 `arq` worker 进程在跑(只有 `uvicorn --reload`),意味着这台机器上此前提交的任何本地回测都会永久卡在 `pending`——这也是 README FAQ 里单独列一条"回测卡在 pending"的直接原因,不是凭空猜的常见问题。
5. `frontend/README.md` 原来还是 `npm create vite` 自带的脚手架说明(讲 Oxlint 插件配置,和这个项目实际用的技术栈、启动方式毫无关系),替换成指向根目录 README 的精简说明,避免新人被两份互相矛盾的文档误导。清理验证过的生产栈测试容器(`backend`/`worker`/`frontend`/`migrate`)后停止并移除,只保留一直在跑的开发用 `postgres`/`redis`,避免和本机既有的 `uvicorn --reload`(8010 端口)开发环境产生端口/资源冲突。

**后续加固(代码审查发现,2026-08-11):**

6. **`backend/Dockerfile`/`frontend/Dockerfile` 都没有 `USER` 指令,四个容器(backend/worker/migrate/frontend)全部以 root 跑——容器逃逸的后果从"拿到容器内权限"直接变成"拿到宿主机 root"。** 修复:`backend/Dockerfile` 新增非 root 用户 `app`(uid 1000),`chown` 整个 `/app` 后 `USER app`;同时加 `PYTHONDONTWRITEBYTECODE=1`,因为 `/app/app` 在开发环境是宿主机 bind mount(`docker-compose.yml`),非 root 用户对宿主机文件的写权限在 Linux 上不可控(宿主机文件属主未必是 uid 1000),干脆不写 `.pyc` 缓存,不去踩这个权限坑。`frontend/Dockerfile` 换成 `nginxinc/nginx-unprivileged:1.27-alpine`——这个变体专为非 root 设计,默认已经是非 root 用户且监听 8080(普通用户绑不了 80 这种 1024 以下端口),不需要自己再手动改 `USER`/`listen`,`nginx.conf` 和 `docker-compose.yml` 的端口映射同步改成 8080。真实验证:两个镜像分别 `docker build` + `docker run` 起来,`docker exec ... whoami` 确认容器内进程分别是 `app`/`nginx` 而不是 `root`;backend 额外接了真实的开发环境 Postgres/Redis(`host.docker.internal`),`curl /health` 返回 `{"status":"ok","db":true,"redis":true}`;又单独用 bind mount(`-v ./backend/app:/app/app`)重跑一遍,确认非 root 用户下挂载卷场景同样能正常启动、`/health` 依然健康,验证 `PYTHONDONTWRITEBYTECODE` 确实避免了权限问题而不是理论上没测过。
7. 后端全量验证(容器化改动不涉及 Python 代码,回归性质的确认):`uv run pytest`(1128 个用例)/`ruff check`/`mypy --strict` 全部通过。

---

## ✅ Final Checkpoint
- [x] 端到端演练:建标的池 → 因子选股 → 配置轮动策略回测 → 模拟盘运行 → 看盘监控
- [x] 后端 `pytest` 全绿,`mypy --strict` 无错误
- [x] 前端 `npm run test` + `npm run build` 全绿
- [ ] 与用户完成最终验收(需要用户参与,不在自动化范围内)

**实测发现:**

1. **端到端演练全部走浏览器真实操作,不是拼接各任务已有的截图。** 顺序:标的池页新建"E2E演练池"(gateio BTC+ETH)→ 选股页选中该标的池、按 `momentum_20` 降序排,ETH(0.0002)排在 BTC(-0.0025)之前 → 回测页选"动量轮动"策略、gateio BTC+ETH、2025-07-01~2025-08-01,提交后 `#8` 状态 `completed`,绩效指标卡片(夏普 6.08/索提诺 9.58/Calmar 211/最大回撤 4.85%)与盈亏归因柱状图正常渲染 → 模拟盘页新建账户 `e2e-walkthrough`、市价买入 0.02 BTC/USDT:USDT,成交后持仓表实时显示标记价/未实现盈亏随行情跳动 → 行情页确认 gateio 两个合约的"最新价"列同步更新。五步全部打通,不是分别独立验证后口头拼接的结论。
2. **模拟盘下单预览一开始返回"暂无行情数据,无法估算保证金",不是前端 bug——根因是这台机器上一直没有 Task 8 的实时采集进程(`app.cli collect`)在跑。** 历史 K 线回填(Task 6)和实时行情采集(Task 8)是两条独立的数据管线:前者喂 `klines` 表,给回测用;后者喂 Redis 的 `mark_price:*` hash,给模拟盘的保证金预估、强平价、持仓标记盈亏用——两者互不代替。这台开发机此前只跑了 `uvicorn --reload`,从未启动过 `collect`,所以 Redis 里没有新鲜的 `mark_price` 数据,下单预览端点(Task 24.5)正确地拒绝在没有行情的情况下估算保证金,而不是悄悄按一个陈旧/缺省价格算出一个看似正常实则错误的数字——这是期望行为,不是缺陷。启动 `uv run python -m app.cli collect --exchange gateio -s BTC/USDT:USDT -s ETH/USDT:USDT --seconds 0` 后,`redis-cli HGETALL mark_price:gateio:BTC/USDT:USDT` 能看到几秒内更新的 `mark_price`/`index_price`/`ts`,预览随即正常返回"所需保证金 1,280.10"。这个采集进程验证完之后保留在后台运行,因为它同时是行情页"最新价"列有数据的前提——之前行情页那一列一直是空的(`—`),也是同一个根因。
3. **浏览器工具在这次演练里复现了本 session 更早"Task 31 截图卡死"那条实测发现的同一类问题,但触发点不同:这次是 `scroll`/`scroll_to` 之后 `computer` 调用直接超时("Browser pane is currently hidden"),而不是截图纯白。** 复现两次都是在表单填完、即将提交前的滚动操作上。规避方式与 Task 31 一致——不是重试同一个操作,而是整页 `navigate` 刷新,刷新后渲染管线立刻恢复正常(市场列表、回测结果详情页都在刷新后正确渲染)。两次都是先用 `curl` 直接查 REST API 确认后端状态正确(订单已成交/回测已完成),再刷新浏览器复核 UI,没有让这个已知的渲染工具限制拖慢或误导验证结论。
4. 全量测试:后端 `uv run pytest`(1097 个用例)/`ruff check`/`mypy --strict` 全部通过,零警告零错误——本 checkpoint 未改动任何后端代码,这次运行是复核而非新增覆盖。前端 `npx vitest run`(34 个文件、262 个用例全过)/`npm run build`(`tsc -b` 0 错误,产物 489KB JS / 32KB CSS,gzip 后 149KB / 5KB,无警告)。vitest 输出里那 4 条 `ERR_INVALID_ARG_TYPE`(undici WebSocket mock)在 Task 30b 就已定位为测试环境本身的既有缺口,不影响用例通过/失败判定,这次复现位置变成了 `App.test.tsx` 的"多用户模式下登录成功后切换到主界面"用例附近,但性质不变,继续不处理。
5. **"与用户完成最终验收"未勾选是刻意的,不是遗漏**——这一项按其定义就需要用户本人参与确认,不属于可以自动化完成的验收范围,已在 Final Checkpoint 里保留未勾选状态并加了说明。项目的其余 33 个任务加 3 个 checkpoint 中的自动化部分,到此全部完成。

---

## Phase ML — 收益预测因子 + 模拟盘自动调仓(项目完成后新增功能)

> 完整计划见对应会话的 plan 文档:预测未来收益率(回归),训练完作为新因子接入既有因子/选股/回测体系,并进一步驱动模拟盘账户实时自动调仓。分四个阶段交付:A(训练管线)→ B(接入因子体系)→ C(前端"模型"页)→ D(模拟盘实时自动调仓)。

### Phase A: 训练管线(Schema + 训练服务 + arq job)

**Description:** `MLModelRun`/`MLModelResult` 两表(生命周期行 + 1:1 详情行,模式与 `BacktestRun`/`BacktestResult` 一致);`assemble_training_matrix` 组装训练矩阵(特征=已有 9 个手写因子的原始 `value`,point-in-time 正确性直接复用 `compute_and_store_factors` 的 `end=ts` 机制);`train_model` arq job(Ridge/HistGradientBoostingRegressor 二选一,`joblib.dump` 落盘,验证集预测复用 `compute_ic_series`/`summarize_ic` 做质量评估,`permutation_importance` 算特征重要性);`POST/GET /api/ml-models`。

**Acceptance criteria:**
- [x] 训练矩阵组装的行数/切分边界正确(`val_start >= train_end` 硬校验)
- [x] `_execute_training` 端到端跑通,产出真实 `.joblib` 文件,IC 摘要/RMSE/MAE/R² 数值有限或可空(不崩溃)
- [x] 坏超参数导致训练失败且 `error` 列写入完整 traceback
- [x] 跨用户越权:`get_result` 按 owner 校验

**Verification:**
- [x] `uv run alembic upgrade head` → `curl POST /api/ml-models` → 真实 `arq` worker 跑完 → `curl GET /api/ml-models/{id}` 看到 `status=completed` 和真实指标 → 磁盘上确实有 `.joblib` 文件
- [x] `uv run pytest`(1160 个用例)/`ruff check`/`mypy app --strict` 全部通过

**Dependencies:** 项目主体(Task 1-33)已完成 · **Scope:** L

**实测发现:**

1. **`val_metrics_json` 直接拼 Python dict 交给 SQLAlchemy 的 JSONB 列,绕过了 Pydantic,真实训练在验证窗口标的数不足时(本例:标的池只有 2 个标的,`compute_ic_series` 要求每个时间点至少 3 个有效标的才算 IC,详见 `evaluation.py` 里 `n < 3: continue` 的门槛)让 `summarize_ic` 按文档约定的退化分支返回一整包 `float('nan')`,`asyncpg` 落库时直接报 `InvalidTextRepresentationError: Token "NaN" is invalid`——JSON 规范本身不允许裸 NaN,Postgres 的 JSONB 解析器照规范拒收。** 这个 bug 是靠真实 `curl POST` + 真实 arq worker 跑一次完整训练才暴露的,不是单测覆盖不到——根本原因是当时的单测只断言 `_execute_training` 返回的内存字典,从没有真的把结果落到 Postgres 的 JSONB 列。`/api/factor-eval` 端点没有这个问题,是因为它经过 `ICSummaryOut`(nullable float 字段),Pydantic 的 JSON 编码器序列化时会自动把 NaN 转成 `null`;这条新路径直接拼字典落库,绕过了这层保护,需要手动补。修复:`app/worker.py` 新增 `_json_safe_float(value) -> float | None`(`value != value` 判定 NaN,转 `None`),应用到 `ic_summary` 的全部 8 个字段以及 `rmse`/`mae`/`r2`。同时把这个坑变成永久回归测试而不是只改代码:`tests/test_worker_train_model.py` 新增 `test_degenerate_ic_payload_round_trips_through_postgres_jsonb`,故意复用只有 2 个标的的既有夹具触发这个退化分支,并且真的调 `MLModelRunRepository.save_result` 走一遍落库+`get_result` 读回,不再只停留在断言内存字典——这样以后任何人往 `val_metrics_json`/`feature_importance_json`/`ic_series_json` 里加新字段,只要漏了同样的 NaN 处理,这个测试会用真实 Postgres 而不是靠人工再跑一次 curl 才发现。
2. 真实验证覆盖了两种"训练失败"和一种"训练成功"的路径,不只是 happy path:(a) `val_end` 早于标的池创建时间,`TrainingDataError: 标的池为空` 正确抛出(point-in-time 正确性生效,不是 bug);(b) 上述 NaN 落库崩溃(已修复);(c) 修复后重新提交,`train_row_count: 152`/`val_row_count: 35`,真实 R²=-0.331/MAE=0.00264/RMSE=0.00310,三个特征(`momentum_7`/`rsi_14`/`volatility_20`)都有非零 `feature_importance`,`ic_summary` 里全部字段正确显示为 JSON `null` 而不是让接口 500。
3. `mypy` 项目约定的实际调用是 `uv run mypy app --strict`(见 README),不含 `tests/` 目录——`tests/` 下有一批与本次改动无关的既有 mypy 报错(缺返回类型标注等),用 `uv run mypy .`(不带路径限制)会把这些噪音和本次改动的验证结果混在一起,应以 README 记录的命令为准。

---

### Phase B: 接入因子/选股/回测评价体系

**Description:** `app/factors/ml.py`(`MLFactor` 内核类,满足 `Factor` protocol,持有已加载好的 `Predictor` 对象,`compute()` 全内存计算)+ `app/services/ml_registry.py`(按 `model_id` 加载已训练模型,IO 层)+ `app/services/factor_lookup.py`(`resolve_factor`/`resolve_all_factors`,内核静态因子 ∪ 当前用户已完成的 ML 模型,是整条链路唯一的越权把关点)。`app/services/factor_engine.py::compute_and_store_factors` 加可选 `factors` 参数,`app/api/factors.py` 四个端点(`list_registered_factors`/`get_instrument_factors`/`run_screener`/`run_factor_eval`)切到这层动态解析。

**Acceptance criteria:**
- [x] 静态因子照常可用,ML 因子按 `ml_model_{id}` 命名约定可查
- [x] 跨用户越权:A 拿不到 B 的 `ml_model_N`,统一返回"未知因子"(422),不是 403/500,不泄露该 id 是否存在
- [x] `list_registered_factors`/`get_instrument_factors` 补齐了原本缺失的鉴权依赖(ML 因子解析必须有 `user_id`)
- [x] 内核纯度扫描器(`test_kernel_has_no_exchange_hardcoding.py`)对新增的 `app/factors/ml.py` 仍然全绿——不直接 import sklearn,只声明本地 `Predictor` Protocol
- [x] `screener`/`factor-eval` 用一个真训练出来的模型端到端跑通,拿到真实预测数字

**Verification:**
- [x] `curl /api/factors` 能看到 `ml_model_{id}`;拿它去跑一次真实的 `/api/screener`(按预测值排序)、`/api/factor-eval`(IC 评价),看到真实数字,不是占位符
- [x] `uv run pytest`(1177 个用例)/`ruff check`/`mypy app --strict` 全部通过

**Dependencies:** Phase A · **Scope:** M

**实测发现:**

1. **`app/services/factor_engine.py::compute_and_store_factors` 新增的 `factors` 参数,`app/api/factors.py` 里没有让"手写因子"和"ML 因子"共用同一份无条件全量计算逻辑——这是刻意的取舍,不是漏改。** 内核静态因子继续保持"每次筛选/评价都无条件全量补算"的既有行为不变(改动前就是这样,不该因为这次改动顺带收窄);ML 因子只有在这次请求真的引用到时才会被计算——一次模型推理是有真实成本的操作,不该让用户 A 训练的模型仅仅因为用户 B 顺手跑了一次不相关的筛选就被拉去做一遍无意义的预测。`run_screener`/`run_factor_eval` 因此各自拼出"全部内核因子 + 本次实际引用到的 ML 因子"这样一份混合列表,而不是直接把 `resolve_all_factors` 的结果整个传进去。
2. **`resolve_all_factors` 最初的实现里,一个模型加载失败(比如状态是 `COMPLETED` 但 `.joblib` 文件读不出来)会让整个因子列表请求直接 500——不只是这一个模型不可用,是该用户看不到任何因子,包括跟这个坏模型毫无关系的 9 个内核静态因子。** 这不是猜的场景,是真的复现了一次:Phase A 遗留的一个 bug(`test_worker_train_model.py` 有个模块级 `teardown_module()`,清理路径 `./data/ml_models` 字面上和 `model_artifact_dir` 的生产默认值撞了车)在这次 Phase B 开发过程中被 `uv run pytest` 顺手删掉了此前 live 验证产出的真实模型文件(id=3),而数据库那一行还留着 `status=completed`——`curl /api/factors` 因此直接 500。根因诊断后做了两处修复:(a) 删掉那个危险的"双保险" `teardown_module`(`tests/test_worker_train_model.py`)——它清理的从来不是自己的临时目录(`MODEL_ARTIFACT_DIR` 早就 monkeypatch 到 `tmp_path` 了),而是字面撞上生产默认路径本身;(b) `app/services/ml_registry.py::load_ml_factor` 把 `joblib.load` 包进 `try/except (OSError, EOFError)`,统一转成 `MLModelNotAvailableError`(与"模型不存在"/"不归你"/"没训完"三种情况同等对待,理由一致:调用方不该借着异常类型的差异反推出额外信息),`app/services/factor_lookup.py::resolve_all_factors` 遇到这个异常时跳过并记一条 `logger.warning`(与 `paper_engine.py` 缺标记价持仓那条 warning 同一个"跳过不等于没人该知道"的既有模式),不再让一个模型的损坏拖垮整个列表。`resolve_factor`(单个按名查找)则保持原样直接抛出——用户明确要这一个,理应知道它不可用,不该被静默吞掉。补了两个回归测试:`tests/test_factor_lookup.py::TestResolveAllFactorsIsResilientToOneBrokenModel`(故意造一行状态 `COMPLETED` 但文件不存在的模型,断言列表请求不炸、静态因子照常可见)。修复后重新对着真实开发环境验证:`curl /api/factors` 恢复 200,日志里能看到 `模型 3 加载失败,已从因子列表中跳过`,新训的模型(id=4)正常出现在列表里。
3. **`data: dict[str,Any]` 类型的 `val_metrics_json`/`feature_importance_json`/`ic_series_json` 这三个 JSONB 字段与共享的 `factor_values` 表之间没有直接关系,容易搞混:ML 因子算出的预测值走的是 `app/repositories/factor.py::FactorRepository.upsert_values`,落进和 9 个手写因子完全同一张无 `user_id` 的 `factor_values` 表(`instrument_id`/`factor_name`/`ts`/`value`/`rank_pct`)。** 这是设计阶段就写进计划的刻意选择(`factor_values` 本来就是全用户共享的市场衍生数据存储),归属校验完全交给 `resolve_factor`/`resolve_all_factors` 这一层做,不在存储层重复——`compute_and_store_factors` 本身不关心某个因子是手写的还是训练出来的,`Factor` 协议已经抹平了这个差异。这次 live 验证顺带确认了这一点:`ml_model_4` 的预测值和 `momentum_7`/`rsi_14` 一样,通过同一次 `curl /api/screener` 请求原样返回在 `factors` 字典里,没有走任何单独的响应分支。

---

### Phase C: 前端"模型"页

**Description:** `frontend/src/models/{ModelsPanel,ModelForm,ModelResults}.tsx`,风格照抄 `backtest/{BacktestPanel,BacktestForm,BacktestResults}.tsx`(表单 + 历史列表 + 结果视图的三段结构,提交后轮询 `pending → running → completed/failed` 同一套 `refetchInterval`/`refetchIntervalInBackground` 配置)。`App.tsx` 加第 7 个 tab,`api/client.ts` 加 `createMLModel`/`fetchMLModel`/`fetchMLModels` 三个函数。

**Acceptance criteria:**
- [x] 浏览器里能提交一次真实训练配置,看着 pending → completed,看到真实 IC 摘要卡片和特征重要性图
- [x] 训练特征选择器只列内核静态因子,不列 `ml_model_*`(后端 `assemble_training_matrix` 目前只认静态注册表,选了会必然训练失败)
- [x] 退化样本(IC 摘要字段为 `null`)显示成 "—",不崩溃
- [x] 七个模块常驻挂载(Task 31 既有约定)下,新表单字段的 label 不与其它模块已挂载的表单冲突

**Verification:**
- [x] 浏览器实测:填完表单提交 → 真实 arq worker 跑完 → 结果页显示真实 RMSE/MAE/R² 和特征重要性条形图,历史列表里能看到这次提交
- [x] `npx tsc -b`/`npx oxlint src`/`npx vitest run`(309 个用例)/`npm run build` 全部通过

**Dependencies:** Phase A, Phase B · **Scope:** M

**实测发现:**

1. **`ModelForm.tsx` 的"模型名称"字段最初直接叫"名称",和 `universe/UniverseForm.tsx` 的标的池名称字段撞了同一个 label 文本——这在写代码时看不出问题,只有在真的把新表单接进 `App.tsx` 之后才会暴露:七个模块全部常驻挂载(Task 31 的既有设计),`getByLabelText("名称")` 在 DOM 里同时能匹配到两个输入框,不只是测试选择器歧义,真实浏览器里对屏幕阅读器同样是歧义的——`App.test.tsx` 里"切换标签页不卸载模块"这条既有用例因此直接失败(它靠 `getByLabelText("名称")` 定位标的池表单)。修复:改成"模型名称",不是遇事先想"避免和别的模块撞名",是"常驮挂载"这条架构约束决定了这个项目里任何新表单字段都不能只看字面意思顺手起名,必须先查一遍是否已被其它同时挂载的模块占用。
2. **训练特征选择器故意不透出 `ml_model_*`,不是遗漏一个"两个模型不能互相当特征"的产品规则,是精确匹配 Phase A 遗留的一个后端边界:`app/services/ml_training.py::assemble_training_matrix` 一直调用的是 `app.factors.registry.get_factor`(静态注册表直查),不是 Phase B 新加的 `resolve_factor`(动态解析层)。** 这意味着即便 Phase B 已经让 `ml_model_{id}` 能被 screener/factor-eval 当因子用,训练管线本身仍然认不出它——选了会在提交后训练失败("未知因子")。前端没有"顺手把它也接进训练特征",是刻意核对了这个边界之后做的选择;把 ML 模型接成训练特征需要另外决定"模型的模型"这类嵌套训练是否是本期该支持的能力,不属于 Phase C 前端页面的范围,留给以后按需评估。
3. **浏览器自动化工具这次复现了两个此前 session 记录过的同一类环境问题,规避方式与既有记录一致,不是新问题**:(a) 首次用 `ref` 定位/`computer` 点击"模型" tab 没有触发 view 切换(点击本身在工具日志里"成功",但页面状态没变),用原生 DOM `.click()` 通过 `javascript_tool` 触发同一个按钮反而成功了——不深究是渲染时序还是坐标换算的问题,直接换一种可靠的触发方式;(b) 在表单填完、准备点提交按钮前 `computer scroll` 直接超时(`Browser pane is currently hidden`),与 Task 31/Final Checkpoint 记录过的同一个已知限制同源,改用 `javascript_tool` 里的 `querySelector` + `.click()` 绕开滚动直接触发提交,提交后回来 `screenshot` 复核,浏览器面板本身也自行恢复正常。两次都是先用 `curl` 直接查 REST API 确认后端真实状态(训练已提交/已完成),再回到浏览器复核 UI,没有让这个已知的工具限制拖慢或误导验证结论。
4. 真实浏览器端到端提交(不是 mock):模型名 `browser-verify-model`(id=5),特征 `momentum_7`+`rsi_14`,标的池"E2E演练池",训练/验证窗口手动填入——提交后真实 arq worker 跑完,结果页显示 RMSE=0.003024/MAE=0.002344/R²=-0.1960,IC 摘要全部字段正确显示为 "—"(2 个标的的退化样本,同 Phase A/B 已经验证过的场景),特征重要性图两条(`rsi_14` 正值绿色条、`momentum_7` 负值红色条),历史模型列表里 5 条记录(3 条来自本 session 之前 curl 验证、1 条来自这次浏览器提交、1 条是本 session 更早的失败/运行中记录)按预期顺序展示。
5. 全量验证:后端 `uv run pytest`(1177 个用例,本阶段前端改动未涉及后端代码,数字与 Phase B 一致)/`ruff check`/`mypy app --strict` 全部通过;前端 `npx tsc -b`(0 错误)/`npx oxlint src`(0 警告 0 错误,121 个文件)/`npx vitest run`(42 个文件、309 个用例全过,新增 `models/` 下 4 个测试文件共 27 个用例)/`npm run build`(产物 503KB JS / 36KB CSS,gzip 后 151KB / 5KB,`tsc -b` 0 错误)。vitest 的 unhandled-errors 计数在多次运行间从 4 到 7 波动(lightweight-charts/WebSocket mock 相关),与 Task 30b 已记录的既有环境噪音同源,不影响用例通过判定,不是本阶段引入的新问题。

---

### Phase D: 模拟盘实时自动调仓

**Description:** 用训练好的模型实时打分,驱动 `PaperTradingEngine` 自主调仓——全项目第一个"系统自己决定下单"的自动化执行路径。新增 `auto_trade_configs`(与 `accounts` 1:1)/`auto_trade_runs`(每次 tick 一行的审计流水)两表、`app/repositories/auto_trade.py`、`app/services/auto_trading.py`(核心 tick 逻辑:打分排序→`equal_weights`/`normalise`(复用内核 `app.strategies.weighting`)→`plan_rebalance`(复用内核 `app.backtest.rebalancer`,不复用 `RotationStrategy`——它依赖回测专用的 `Context.history()`)→ `PaperTradingEngine.place_order`)、`app/api/auto_trade.py`(配置增删查 + 熔断复位)、`app/worker.py` 新 cron `run_auto_trading`(5 分钟节奏检测,每账户真实调仓频率由 `min_rebalance_interval_minutes` 单独控制)。前端 `frontend/src/paper/AutoTradeConfigForm.tsx` 挂进 `PaperPanel.tsx`。

**安全阀(比其余部分更保守,理由见计划文档):** 默认关闭、逐账户显式开启;杠杆上限由账户配置给死,模型永远不能决定杠杆;熔断开关(手动可置位,tick 抛未预期异常自动置位且不重试);最小调仓间隔;只能对着 `status=COMPLETED` 的模型开启;全程只调 `PaperTradingEngine`,不新增任何真实交易所下单路径;`joblib.load` 只加载后端自己训练时产出的文件。

**Acceptance criteria:**
- [x] `top_n` 打分正确产出订单(真实训练出来的模型,不是 mock)
- [x] 关闭/熔断的账户被跳过,不进入 tick 逻辑
- [x] 最小调仓间隔生效,且"还没到点"的跳过不占审计表(过于频繁,不值得留痕)
- [x] 故意注入一次失败,确认熔断置位、审计行记下原因,且下一轮扫描不再重试
- [x] 一个账户的失败不连累同一轮扫描里其它账户
- [x] 跨用户越权:GET/PUT/DELETE/reset-kill-switch 四个端点全部用真实多用户 token 验证过
- [x] 浏览器里能看到警告横幅、安全阀表单、熔断横幅 + 复位按钮、最近调仓记录表

**Verification:**
- [x] `curl PUT /api/paper/accounts/{id}/auto-trade` 开启(临时把 `min_rebalance_interval_minutes` 调到 1 分钟以便观察)→ 真实 arq cron 跑完 → `curl /api/paper/accounts/{id}/positions` 看到真实持仓、`curl .../auto-trade/runs` 看到真实审计行 → 浏览器打开"模拟盘"页确认同一份数据正确渲染 → 验证完关闭该账户的自动调仓,不留一个持续跑单的自动化配置
- [x] `uv run pytest`(1211 个用例)/`ruff check`/`mypy app --strict` 全部通过;前端 `npx tsc -b`/`npx oxlint src`/`npx vitest run`(323 个用例)/`npm run build` 全部通过

**Dependencies:** Phase A, Phase B, Phase C · **Scope:** L

**实测发现:**

1. **计划阶段留的一处待核实项("`RotationStrategy._weights_for` 能不能直接复用")在写代码前读了一遍 `app/strategies/rotation.py` 确认:不能——它是依赖 `Context.history()`(回测专用的历史 bar 面板)的实例方法。** 按计划的备选方案,在 `app/services/auto_trading.py` 里重新写了一份"打分排序→top_n→等权分配"的独立纯函数 `_rank_targets`(与 `RotationStrategy._targets` 同一套算法:多空各占一半总敞口),但复用了两个真正的内核纯函数——`app.strategies.weighting.equal_weights`/`normalise`(不挑数据来源,不复用没有额外成本)和 `app.backtest.rebalancer.plan_rebalance`(同样是纯函数,原样接实时数据)。
2. **`PaperTradingEngine` 原来的私有 `_resolve()` 只覆盖"已经决定要交易的合约"这个场景(单笔下单前才解析规格)——自动调仓需要在调 `plan_rebalance()` 之前,为"排进 top_n 但当前没有持仓"的候选合约预先解析规格,不能等到下单那一刻才现查。** 按计划加了一个 public 包装 `resolve_spec()`,内部就是 `_resolve()`,理由写在新方法的文档字符串里,不是重新发明一套解析逻辑。
3. **`_run_auto_trading` 最初的实现有一个只有在真实多账户场景下才会暴露的 bug,靠"每个账户独立提交、独立处理异常"这条设计意图本身写的回归测试(`test_one_accounts_failure_does_not_break_processing_of_other_accounts`)复现出来的:一轮扫描处理多个账户共用同一个 `session`,账户 A 的 tick 抛未预期异常时 `session.rollback()` 会让这个 `session` 里全部 ORM 对象过期——不只是账户 A 的,包括还没处理到的账户 B。SQLAlchemy 的 asyncio 扩展不支持通过普通属性访问触发懒加载(需要显式 `await session.xxx()`),账户 B 处理时如果继续读原始 `AutoTradeConfig` 行的属性(`is_due()`、`run_auto_trading_tick()` 内部一路都在读),会直接炸 `MissingGreenlet: greenlet_spawn has not been called`。** 这不是一个边界情形,是"一个账户失败不该连累其它账户"这条安全阀设计意图的字面对立面——如果不修,一个账户熔断会直接让同一轮扫描里排在它后面的所有账户全部失败(以一种和"熔断"毫无关系的方式)。修复:新增 `AutoTradeConfigSnapshot`(`app/services/auto_trading.py`)——进入循环前把 `AutoTradeRepository.list_enabled()` 返回的每一行都整个拷贝成不可变快照,循环体从此只读普通 Python 值,不再触碰任何可能过期的 ORM 属性;`run_auto_trading_tick`/`is_due` 的参数类型相应从 `AutoTradeConfig` 改成这个快照类型。同时给 `list_enabled()` 加了 `ORDER BY account_id`——不是业务语义要求,是为了让这类"扫描顺序敏感"的回归测试的结果不取决于 Postgres 恰好按什么顺序返回行。
4. **同一类 `MissingGreenlet` 问题在 API 层的 `reset_kill_switch` 端点又踩了一次,根因不同但表现完全一样:`AutoTradeConfig.updated_at` 是 `onupdate=func.now()`(服务端生成),flush 之后 SQLAlchemy 会把这一列单独标记为过期,不受 `expire_on_commit=False` 影响——`session.commit()` 之后再查一次、访问 `.updated_at` 触发的懒加载同样在 asyncio 扩展下不安全。** 修复:改用 `await session.refresh(config)`(显式的异步安全重新加载)而不是"再查一次 + 普通属性访问"。两次踩坑加起来的教训:这个项目里任何"改了字段值之后马上要把最新状态返回给调用方"的代码路径,只要涉及 `onupdate`/服务端生成字段,或者代码路径上有 `rollback()`,都不能相信普通属性访问——要么用 `RETURNING` 子句(`upsert_config` 用的是这个,天然没有这个问题),要么显式 `session.refresh()`。
5. **真实浏览器 + 真实 arq worker 端到端验证,不是分别独立验证后拼接结论**:新建账户 `phase-d-live-verify`(id=51),PUT 一份指向真实训练完成的模型(`phase-b-verify`,id=4)、真实标的池(`E2E演练池`,id=10)的配置,`top_n=1`、`leverage_cap=1`、`min_rebalance_interval_minutes` 临时调成 1 分钟以便在验证窗口内观察到真实的调仓。真实 arq cron(5 分钟节奏)跑到点后:模型在 ETH/BTC 间打分选中 ETH,`plan_rebalance` 正确应用了默认 10% 保证金缓冲(`scaled_down≈0.9`,`achieved_weights≈90%` vs `target_weights=100%`,与 `app/backtest/rebalancer.py::DEFAULT_MARGIN_BUFFER` 文档描述的"缓冲会成比例压低总敞口"这条既有行为完全一致,不是新发现的偏差),真实下单成交(34.615 ETH @ 2600),账户持仓、审计流水(`auto_trade_runs`)、`last_run_at` 全部正确落库。第二轮 cron tick(5 分钟后)再次成功执行,审计表出现第二条记录。浏览器打开"模拟盘"页选中该账户,`AutoTradeConfigForm` 正确渲染出这份真实配置(表单预填、"上次调仓"时间戳)和最近两条真实调仓记录(目标/实际权重、缩减比例、订单数)。验证完成后把该账户的 `enabled` 改回 `false`、`min_rebalance_interval_minutes` 改回 60——不留一个会无人看管持续下单的自动化配置在跑,这是刻意的清理动作,不是这个项目"验证痕迹一律保留"的既有惯例的例外(既有惯例针对的是静态历史记录,不适用于一个会持续自主变更状态的活跃进程)。
6. 全量验证:后端 `uv run pytest`(1211 个用例,新增 `auto_trade`/`auto_trading` 相关 5 个测试文件共 43 个用例)/`ruff check`/`mypy app --strict` 全部通过;前端 `npx tsc -b`(0 错误)/`npx oxlint src`(0 警告 0 错误)/`npx vitest run`(45 个文件、328 个用例全过,新增 `autoTradeFormState.test.ts` + `AutoTradeConfigForm.test.tsx` 共 14 个用例)/`npm run build`(产物 513KB JS / 39KB CSS,gzip 后 154KB / 6KB)。

---

## Phase A-D 总结

ML 收益预测因子从"训练一个模型"到"这个模型自主驱动模拟盘下单"的完整链路,分四个阶段交付并逐阶段用真实数据/真实浏览器/真实 arq worker 验证过:

- **Phase A**(训练管线):`ml_models`/`ml_model_results` 表 + `assemble_training_matrix`(复用既有 point-in-time 机制)+ `train_model` arq job(Ridge/HistGradientBoosting)。live 验证时发现并修复了一个真实的 NaN-in-JSONB 落库崩溃(退化样本下 `summarize_ic` 返回的 `float('nan')` 没有像 `/api/factor-eval` 那样经过 Pydantic 编码器转成 `null`,直接写 JSONB 列会报错)。
- **Phase B**(接入因子体系):`MLFactor` 内核类 + `ml_registry`/`factor_lookup` 动态解析层,`ml_model_{id}` 因此能像手写因子一样被 `/api/screener`、`/api/factor-eval` 使用,归属校验集中在 `resolve_factor`/`resolve_all_factors` 这一个把关点。live 验证时发现并修复了"一个模型文件读不出来会拖垮该用户全部因子可见性"的问题(改成跳过+警告,不是让整个列表请求失败)。
- **Phase C**(前端"模型"页):训练配置表单 + 结果展示(IC 摘要、特征重要性图),浏览器提交一次真实训练看着 pending→completed。
- **Phase D**(模拟盘自动调仓):`run_auto_trading` cron job 用模型实时打分驱动 `PaperTradingEngine` 下单,配套一整套安全阀(默认关闭、杠杆上限锁死、熔断不重试、最小调仓间隔)与审计流水。live 验证时发现并修复了两处同一类根因的 `MissingGreenlet` bug(session 在多账户循环中因某个账户失败而 rollback 后,其它账户/端点继续读原始 ORM 对象属性触发的异步懒加载问题)。

四个阶段每一个都在合并前用真实 Postgres + 真实 Redis + 真实 arq worker + 真实浏览器验证过至少一次端到端场景,不是只靠单元测试通过就算完成——这与本项目从 Task 1 起就贯彻的验收纪律一致。

---

## 实盘下单:Gate.io + Binance 真实交易所自动交易

**这是全项目第一次真正碰真实资金。** 完整方案见批准的计划(`app/schemas/live_account.py`/`app/api/live_accounts.py` 等文件头注释),分四阶段交付:**Phase 1(凭据存储 + 认证适配器 + 账户创建/测试连接)→ Phase 2(下单/撤单 + 幂等提交)→ Phase 3(WebSocket 实时成交监听 + 对账兜底)→ Phase 4(接入全自动调仓)**。用户明确选择:Gate.io + Binance 两家同时做、全自动执行(不设人工逐笔确认)、前端界面按账户单独录入 API Key、Binance 走经典独立测试网账户、成交摄取走 WebSocket 实时监听(而非更保守的轮询)。**本计划任何一步的验证只对 Gate.io/Binance 测试网执行,不触达主网。**

### Phase 1: 凭据存储 + 认证适配器只读方法 + 账户创建/测试连接

**Description:** 从零建立实盘账户的地基——不下单,只打通"存一把加密的 API Key/Secret → 用它认证 → 查一次真实(测试网)余额"这条链路。新增 `app/auth/credential_crypto.py`(Fernet 对称加密,`credential_encryption_key` 配置项)、`AccountMode.LIVE` 枚举值 + `accounts.exchange` 列 + `exchange_credentials` 表(`alembic/versions/0008_live_accounts.py`)、`app/exchanges/base.py::AuthenticatedExchangeAdapter` Protocol(`fetch_balance`/`fetch_positions`/`set_position_mode`/`set_margin_mode`/`set_leverage` + `close`)、`GateioAdapter`/`BinanceAdapter` 的 `authenticated()` 工厂 classmethod、`app/schemas/live_account.py` + `app/api/live_accounts.py`(`POST /api/live-accounts` 建账户、`GET /api/live-accounts` 列表、`POST /api/live-accounts/{id}/test-connection` 只读测连接)、前端 `AccountPicker.tsx` 的"模拟盘/实盘" tab 切换 + 建号表单 + 测试连接按钮。

**Acceptance criteria:**
- [x] `credential_encryption_key` 留占位符时,加密/解密操作在真正被调用的那一刻拒绝(不是启动期,理由见该配置项文档字符串)
- [x] `LiveAccountOut`/`GET /api/live-accounts` 的响应体任何字段都不包含明文或密文形式的 API Key/Secret
- [x] `TradingRepository.list_accounts`(模拟盘账户列表用)排除 `AccountMode.LIVE`——避免实盘账户被套上 `PaperTradingEngine` 的假"零余额"视图
- [x] `test-connection` 端点对认证失败/网络错误分别返回 422/502,不是裸 500
- [x] `GateioAdapter.authenticated(testnet=True)`/`BinanceAdapter.authenticated(testnet=True)` 真的调用了 `set_sandbox_mode(True)`,不是摆设参数
- [x] 前端实盘账户列表条目不可点击进入交易面板(那需要 `LiveTradingEngine`,是 Phase 2 的范围)

**Verification:**
- [x] `uv run pytest`(1250 个用例,新增 `test_credential_crypto.py`/`test_live_account_repository.py`/`test_authenticated_adapter.py`/`test_live_account_api.py` 共 43 个用例)/`ruff check`/`mypy app --strict` 全部通过
- [x] `npx tsc -b`/`npm run lint`/`npm run test`(323 个用例)全部通过
- [x] **真实浏览器 + 真实(伪造的)凭据,对着 Gate.io 官方测试网 `api-testnet.gateapi.io` 发起真实网络请求**:新建实盘账户 `gateio-testnet-verify`(exchange=gateio,testnet 勾选),点"测试连接"→ 后端解密凭据 → `GateioAdapter.authenticated(testnet=True)` → 真实 HTTP 请求打到 Gate.io 测试网 → 收到 Gate.io 自己返回的 `{"label":"INVALID_KEY","message":"Invalid key provided"}`(因为用的是伪造的 key,预期如此)→ 后端捕获 `ccxt.AuthenticationError` 映射成 422 → 前端就地展示错误消息,不崩溃。这条链路证明了加密存储、`authenticated()` 工厂、`set_sandbox_mode` 沙盒路由、错误处理、前端展示全部真实打通——**唯一没有验证的是"输入真实测试网 Key 后成功路径返回真实余额"这一步,需要用户自己在 Gate.io/Binance 测试网申请 Key 才能验证,我没有能力代为申请**
- [x] 浏览器复核:新建的实盘账户不出现在"模拟盘"tab 的账户列表里(`list_accounts` 排除 LIVE 的回归验证)

**Dependencies:** 无(全新子系统)· **Scope:** L

**实测发现:**

1. **`accounts.mode` 列没有 CHECK 约束**——`app/models/base.py::str_enum_column` 用 `native_enum=False` 建列,现场用 `psql \d accounts` + 查 `pg_constraint` 核实过:这一列就是个普通 `varchar(8)`,枚举校验完全在 Python 侧。这意味着新增 `AccountMode.LIVE` 不需要 `ALTER TYPE`/改约束这类通常让 Alembic 迁移变麻烦的操作,纯粹是 Python 侧加一行 + 迁移里加列/加表,原计划里"Postgres 原生枚举增删值不好处理"这条顾虑在这个项目里其实不成立(因为一开始就没用原生枚举)。
2. **`ExchangeCredential.is_testnet` 是计划文档没有列出、但写 Phase 1 API 时发现必须有的字段。** 计划里 `exchange_credentials` 表只设计了 `api_key_encrypted`/`api_secret_encrypted`,但 Phase 2/3 的下单与 WebSocket 监听要复用这把凭据时,必须知道它是测试网还是主网的,否则要么打不通测试网(忘了 sandbox 模式),要么最坏情况把测试网凭据的账户误当主网下单(或反过来)。**这个字段和 `AccountCreate.fee_config` 一样不给默认值——是否测试网直接决定这把凭据能不能被拿去动真实资金,必须由调用方每次显式给出。** 由于这一列是在 0008 迁移已经在本机 apply 过之后才发现遗漏的,直接在同一个未提交的迁移文件里补列(downgrade → 改文件 → upgrade 重新跑),没有另开 0009——迁移当时还没有任何真实数据依赖它,不需要为了"迁移历史不可变"这条通常该遵守的规则,专门制造一次空的补丁迁移。
3. **`authenticated()` 工厂 classmethod 不能定义在共享基类 `CcxtAdapter` 上,尽管两个子类的实现逻辑完全一样。** 最初写成 `CcxtAdapter.authenticated(cls, ...) -> Self: adapter = cls(retry_policy=retry_policy); ...`,`mypy --strict` 报 `Missing positional argument "exchange_id"`——`CcxtAdapter.__init__` 本身要求 `exchange_id` 位置参数,而 `GateioAdapter`/`BinanceAdapter` 各自的 `__init__` 把这个参数写死、不再对外暴露,两者签名不兼容;mypy 检查 `cls(...)` 调用时按方法**定义所在类**(`CcxtAdapter`)的 `__init__` 签名校验,不会考虑子类可能覆盖过签名。修复:把公共逻辑收缩成 `CcxtAdapter._apply_credentials()`(实例方法,只做"把凭据写进已构造好的 `_exchange`/`_pro_exchange`"这一步,不涉及构造),`GateioAdapter`/`BinanceAdapter` 各自定义一个薄的 `authenticated()` classmethod(`cls(retry_policy=...)` 走子类自己的 `__init__`,类型对得上),调用这个共享方法收尾。三行重复代价换来 mypy strict 干净通过,比为了消除这点重复引入一个精心构造但脆弱的类型规避更值。
4. **Gate.io 的 `fetchBalance`/`fetchPositions` 默认查的是现货钱包,不传 `settle`/`type` 参数会查到错的账户。** 这是 `X-Gate-Size-Decimal`/`enable_decimal`/`from` 单位 bug 之后,这个项目里第四处"CCXT 通用层在 Gate.io 上不能直接信"的实测证据,处理方式与前三处一致:`GateioAdapter` 覆盖 `CcxtAdapter._balance_params()` 钩子方法,显式传 `{"settle": "usdt", "type": "swap"}`,不依赖 CCXT 的默认钱包判断;Binance(`binanceusdm` 这个 ccxt id 本身就绑定合约钱包)不需要这个覆盖。
5. **`ExchangePosition`/`ExchangeBalance` 两个新值对象放在 `app/exchanges/base.py`(与 `AuthenticatedExchangeAdapter` Protocol 同文件),不是 `app/domain/`。** 内核纯度边界(AD-1)保护的是 `app/domain`/`app/engine`/`app/factors`/`app/strategies` 四个目录不含 IO,不代表"任何领域相关的数据类都必须放 `app/domain`"——这两个类型是"认证适配器返回值的形状",本质上是 `app/exchanges` 这个 IO 边界层自己的概念(和 `Instrument`/`MarginTier` 放在 `app/domain/instruments.py` 却被 `ExchangeAdapter` Protocol 引用不矛盾:那两个是交易所员观察到的、独立于"怎么查到它"的客观规格,这两个新类型是"一次查询调用的返回形状",归属更接近调用方式而非被描述的对象本身)。
6. **`fetch_positions()` 的"张数→标的数量"换算复用了 `_contract_size()`/`instrument()` 既有的"未加载 `fetch_instruments()` 就抛 `InstrumentsNotLoadedError`"前提,不是新发明一套校验。** 这与协议里 `round_qty`/`to_contracts` 等既有方法的前提完全一致,写进了 `AuthenticatedExchangeAdapter.fetch_positions` 的文档字符串里,调用方(Phase 2 起)必须记得先加载合约规格。
7. **全量验证:** 后端 `uv run pytest`(1250 个用例)/`ruff check`/`mypy app --strict` 全部通过;前端 `npx tsc -b`(0 错误)/`npm run lint`(oxlint,0 错误)/`npm run test`(44 个文件、323 个用例全过)。真实浏览器端到端验证详见上方 Verification 小节——用伪造凭据真实打到了 Gate.io 测试网并收到该交易所自己的错误响应,证明沙盒路由、加解密、错误处理、前端展示全链路打通;真正的"成功路径"(真实测试网 Key → 返回真实余额)留给用户提供 Key 后验证,不属于本次自动化验证的范围。

**下一步(Phase 2,未开始):** 下单/撤单 + 幂等提交(`client_order_id` 落 `SUBMITTING` 行 → 提交 → 超时走 `fetch_order` 幂等确认)、`LiveTradingEngine` + `trading_engine_factory.py` 替换现有 5 处 `PaperTradingEngine` 具体类名引用、人工二次确认下单 UI——全部继续只对测试网验证。

---

## 研究与运维工具链(实盘 Phase 1-4 之后新增)

前四个实盘阶段建立的是"能不能安全地下单";这一批解决的是**"下完单之后,怎么知道自己在赚什么、亏什么、为什么这么做"**——回测早就能回答这些问题,真金白银的账户此前不能。

### 实盘/模拟盘盈亏归因

**Description:** `app/services/attribution.py`(纯函数)把账户权益变动拆成价格盈亏 / 手续费 / 资金费三项,符号约定与 `app/backtest/metrics.py::compute_report` 逐字对齐;`TradingRepository.attribution_by_instrument()` 两个 GROUP BY 在 Python 合并;`GET /api/paper/accounts/{id}/attribution`;前端 `AttributionPanel.tsx`。同时给 `list_fills` 补上 `since`/`until`/`limit`(此前仓储写死 `limit=200`、端点连参数都不暴露)。

**Acceptance criteria:**
- [x] 分项之和恒等于账户总数——只有资金费、没有成交的合约(长期持有不动的仓位)不能被 JOIN 掉
- [x] 合约被删但历史成交还在时用 `#id` 兜底,不丢行
- [x] `dominant_cost` 只在那一项确实是拖累时返回;账户纯赚时返回 None
- [x] 符号约定与 `compute_report` 一致,实盘归因可与回测报告并排比较

**Verification:**
- [x] 账户 51 真实数据交叉核对:74.2034 手续费 / -3.0918 资金费与直接查库一致;7d/30d/365d 三个窗口的差额与各笔资金费流水逐笔对得上
- [x] 后端 1597 / 前端 447 用例全过,CI 绿

**实测发现:** 屏幕上暴露出三个单测全绿也没拦住的前端缺陷,全部已用"还原成旧写法后测试必须失败"验证:(1) 表头写着"手续费(正=成本)"却显示 `-74.20`,而下面明细表同一笔是 `74.20`——同一个数在同一屏出现两种符号;(2) 提示语渲染成"手续费——手续费是主要拖累",重复;(3) `cls(\`-${fees}\`)` 在 maker 返佣让 fees 为负时拼出 `"--5"`,`Number()` 成 NaN,配色悄悄消失。**教训:纯函数单测覆盖不到"同一个数在同一屏上是否自洽"这类问题,这类缺陷只有把真实数据放到真实页面上才看得见。**

**Scope:** M

### 成交流水导出 CSV

**Description:** `fillsCsv.ts`(纯函数)+ `FillsExportButton.tsx`。导出按所选区间重新拉数,不是屏幕上那 200 行。

**Acceptance criteria:**
- [x] 数值一律按 API 给的 `Decimal` 字符串原样写出,绝不过 `Number()`
- [x] 取满 5000 上限时明确告知被截断——一份被悄悄截断的对账文件比没有这个功能更糟
- [x] 带 UTF-8 BOM(实测落盘字节确为 `EF BB BF`)
- [x] 公式注入只对文本列设防,不碰数字列(一刀切会把负数变成文本,整列没法求和)

**Verification:**
- [x] 浏览器里真实导出账户 51:`6.70410000 + 67.49925000 = 74.20335`,与库里一致
- [x] 截断警告已用"删掉它测试必须失败"验证

**实测发现:** **端到端跑一遍才发现的问题:真实导出的"已实现盈亏"整列都是 `0E-8`。** Python `Decimal` 的零带标度时就是这样序列化的,而这一列正是要在 Excel 里被求和的,各版本对科学计数法的解释并不一致。补了 `plainDecimal()` 做字符串上的小数点平移(不能用 `Number().toFixed()` 绕过去——那正是这个模块明令禁止的路)。

**Scope:** S

### 调仓决策打分留痕

**Description:** `alembic/versions/0017_auto_trade_run_scores.py` 给 `auto_trade_runs` 加 `scores`(JSONB)+ `model_id`;`app/services/score_audit.py::summarise()`;`GET /runs/{id}/scores`;前端调仓记录表新增"打分"列 + 「全池最高分为负」角标。

**Acceptance criteria:**
- [x] 落选标的的分同样入库——否则答不出"第 4 名和第 3 名差多少",而这正是决定门槛该定在哪的依据
- [x] 两列可空;没走到打分那一步的轮次不编造摘要
- [x] 列表接口只给摘要,原始打分走详情端点(100 标的 × 50 轮 = 5000 个浮点数)
- [x] `get_run` 按 `(account_id, run_id)` 取,不是只按 `run_id`
- [x] 查不到分的那一轮返回 409 而非 404——记录确实存在,只是它在打分之前就跳过了

**Verification:**
- [x] 对真实账户跑了一次真的 tick:全池两个标的 -0.0011308 / -0.0012330,模型预测**都要跌**,而目标权重那一列只说"做多 ETH 100%"——前端如实打出了角标
- [x] 跨账户越权、"不编造摘要"、白屏三条均已用还原验证

**实测发现:**

1. **写过一版 `has_conviction()`,测的时候才发现它衡量的根本不是信心,于是整个删掉。** 用 `edge / dispersion` 是否超阈值来判断"这一轮模型有没有观点"看起来很合理,但 top-N 取的是样本里最大的那几个,而**任何样本的最大值本来就必然高于它的均值**——哪怕分数完全是掷骰子掷出来的。那个比值主要由 `top_n` 和池子大小决定,几乎恒定,给纯噪声也会判"有信心"。**一个看起来很有道理、实际什么都没测量的指标,比没有这个指标更糟,因为人会照着它做决定。** 留下的是事实陈述(全池最高分为负),不依赖任何阈值,直接就是模型自己说的话。真要回答"模型此刻是不是没观点",得拿今天的分布跟这个账户自己的历史比——现在原始打分逐轮落库了,这件事才做得了。
2. **真实白屏:** `score_summary` 用 `=== null` 严格判断,滚动发布期间前端打到还没升级的后端实例时字段是 `undefined`,漏进格式化函数后整页崩掉,浏览器里实测复现过。改成 falsy 判断,类型改成可选。**一个多出来的字段不该有整页白屏的杀伤力。**
3. **`model_id` 故意不建外键**——审计流水不该因为模型被删就跟着消失(CASCADE),也不该反过来把模型钉死删不掉(RESTRICT)。查不到就说明那个模型已经不在了,这本身也是一条有用的信息。

**Scope:** M

### 对账差异台账与人工核销

**Description:** `alembic/versions/0018_reconciliation_breaks.py` + `app/models/reconciliation.py` + `app/repositories/reconciliation.py` + `app/services/reconciliation_ledger.py`(纯决策函数)+ `app/api/reconciliation.py`(列台账 / 核销)+ 前端 `ReconciliationPanel.tsx`。`_check_position_drift` 改为把差异写进台账,由纯函数决定通知与否。

**Acceptance criteria:**
- [x] 同一条差异只在第一次出现(或核销后差额变化)时通知
- [x] `first_seen_at` 在后续轮次里不动
- [x] 核销记下当时的差额;差额没变继续静默,一变重新报
- [x] 部分唯一索引:同时最多一条未核销,历史记录不限条数
- [x] `acknowledged` 与 `disappeared` 分开
- [x] 核销说明必填;重复核销 409;`resolve()` 拒绝改写已核销的行
- [x] 跨账户越权返回 404
- [x] 核销不修改任何财务数据

**Verification:**
- [x] 把"只在该报时报"退回成"每轮都报",测试报出「同一条差异通知了 3 次」
- [x] 浏览器 + 真实后端跑完整生命周期:空说明按钮禁用 → 填写 → 核销 → 台账落 `acknowledged_delta=-22.615` → 未处理列表清空 → 勾选「显示已处理的」看到带说明的历史记录
- [x] 后端 1639 / 前端 498 用例全过,CI 绿

**实测发现:** 这个功能真正的设计难点不是"记一张表",而是**核销的语义**。最初的想法是"核销 = 这条差异处理完了",但那样一次核销就等于永久静音这个合约——在已知缺口之上又发生的新事再也没人会知道,而那正是最危险的形状。改成"核销的是**当时那个数额**"之后语义才立得住:差额没变继续闭嘴,一变就重新报。另外 `acknowledged`(人看过、认了)和 `disappeared`(这一轮碰巧对上了)必须分成两个值——后者完全不代表有人弄明白过发生了什么,混成一句话会让人以为问题查清楚了。

**Scope:** M

### 前端路由与深链接

**Description:** `src/shell/route.ts`(纯 parse/format)+ `src/shell/useRoute.ts`(接 `location.hash`)+ `App.tsx` 的双向同步。URL 形如 `#/paper?account=51`、`#/market?symbol=gateio%3AETH%2FUSDT%3AUSDT`。

**Acceptance criteria:**
- [x] 深链接直达对应模块;刷新停在原处;后退键在应用内逐级回退
- [x] 切模块留历史,改参数不留
- [x] 认不出的路径回落到默认视图,不白屏
- [x] 账户 id 非纯数字一律当作没给(`Number("")` 是 0、`Number("abc")` 是 NaN,两者都会发出坏请求)
- [x] `parseSymbolKey` 只在第一个冒号处切
- [x] 链接里的参数优先于 localStorage

**Verification:**
- [x] 把"改参数不留历史"退回成全部 pushState,两条测试失败
- [x] 浏览器实测深链接、后退键逐级回退、`?account=50` vs localStorage 51 的优先级(采样 3 秒无抖动)、手动抹掉参数会被补回
- [x] 前端 525 用例全过,CI 绿

**实测发现:** **最值得记的一条是"能跑通"和"对"的区别。** URL↔状态最初写成两条 effect 各写各的,浏览器里实测完全正常;但那是运气——两条 effect 在同一次 commit 里读到的是同一份旧值,谁最后写谁赢取决于 React 的批处理顺序。换个 React 版本或在中间多一次重渲染,结果就可能翻过来:链接里的账户被 localStorage 里那个覆盖掉,而这恰恰是深链接最主要的用途。改成互斥的两个分支(URL 写了就以 URL 为准;没写才用本地状态补全地址栏)之后,无论 effect 以什么顺序执行都收敛到同一个结果。**浏览器验证能证明"这次跑对了",证明不了"每次都会对"。**

另外用 hash 而不是 pathname 是刻意的:`/paper` 要求服务端把未知路径回落到 `index.html`,而这个终端自托管、部署方式不固定,配错了的表现是刷新后 404 且只在生产环境出现——不该为了 URL 好看引入一条静默的部署前提。

**Scope:** S

### 最低分门槛(auto_trade_configs.min_score)

**Description:** `alembic/versions/0019_auto_trade_min_score.py` + `_rank_targets(min_score=...)` + `_gated_weights()` + 配置/schema/API/前端表单字段。

**Acceptance criteria:**
- [x] 默认关闭;关闭时 `_rank_targets` 与加参数之前逐字节等价
- [x] 没通过门槛的名额留成现金,不摊给通过的那几个
- [x] 多空对称;一边没人够格时另一边不顶上来占满
- [x] 全池没人够格时目标为空仓,**不** raise `AutoTradingSkipped`(该做的是平仓)
- [x] 不校验上下界(打分尺度随模型而变);负门槛合法
- [x] 留空写 NULL 不写 0

**Verification:**
- [x] 把"名额留成现金"退回成"够格的摊满敞口",测试报出 `{'BTC': 1} != {'BTC': 1/3}`
- [x] 真实账户 51 三次 tick:关闭 → 100% 做多 ETH;门槛 0.0 → 空仓;门槛 -0.0012 → 只有 ETH 够格
- [x] 浏览器填 0.002 保存 → 库里 `0.002000000000`;清空保存 → 库里 NULL
- [x] 后端 1648 / 前端 531 用例全过,CI 绿

**实测发现:** 这个功能是**上一个 commit 的打分留痕直接催生的**——加了留痕之后跑的第一次真实 tick 就撞上了"模型看空全池、策略照样满仓"的场景。留痕本身不改变任何行为,但它让一个一直存在、却看不见的问题变得无法忽视;这也是"先把事实记下来,再谈怎么判断"那条思路的回报。

设计上最容易写错的一处是**名额没通过门槛时该怎么办**。直觉写法是把敞口摊给够格的那几个(代码更短,权重和还是 1),但那等于把"机会变少了"读成"信心变强了"——三个名额只有一个够格时给它 100%,门槛就从风控变成了在最不该加杠杆的时候加杠杆。

**Scope:** M

## 功能升级三项(B → C → A)

用户点名做三个方向,按风险从低到高排:模型超参搜索 → 选股表达能力 → 限价/maker 调仓。

### B. 超参校验与网格搜索

**Description:** `app/services/hyperparams.py`(提交期校验,有效参数名问 sklearn `get_params()` 要)+ `alembic/versions/0020_ml_model_sweeps.py` + `MLModelSweepRepository` + `POST /api/ml-sweeps` + 前端 `MLSweepResults.tsx` / `mlSweepGrid.ts`。

**Acceptance criteria:**
- [x] 打错字的超参在提交时 422,并给出"是不是想写 X"
- [x] 只校验名字不校验取值
- [x] 网格里错一个名字整批拒绝,不留孤儿父记录
- [x] 网格点不进「历史模型」列表,且名字带序号
- [x] 结果表默认按 IC 排序;差异不到 5% 时明说是噪声

**Verification:**
- [x] 真实数据 + 真实 worker 跑完 alpha ∈ {0.01, 1.0, 100.0} 三个点:R² 分别 -0.0039 / +0.0017 / +0.0016
- [x] 把网格校验挪到建父记录之后,测试报出留下了孤儿父记录

**实测发现:** 三个 alpha 的 RMSE 差在小数点后第五位(0.0025238/0.0025168/0.0025169),而表格照样把它们排出一二三名——看起来像分出了胜负。于是加了 `isIndistinguishable()`,差异不到 5% 就明说"这多半是噪声"。同一批结果按 R² 排则**不**出这条提示,因为 R² 从 -0.0039 到 +0.0017 是真实差别(alpha=0.01 为负,比直接预测均值还差)。**两个指标对"到底有没有差别"给出相反答案**,面板把两者都如实呈现。

**Scope:** M

### C. 选股筛选表达式

**Description:** `app/services/screener_expr.py`——手写递归下降解析器,支持四则运算、括号、and/or/not、比较符、`rank(因子名)`;`ScreenerRequest.expression` 与结构化条件并存,给了表达式就完全走表达式那条路。

**Acceptance criteria:**
- [x] 两个因子可以直接比、可以做四则运算
- [x] `(A and B) or C` 这类嵌套可以表达
- [x] 绝不用 `eval()`;`__import__`/`.__class__`/`open`/`[0]` 四种形状全部解析失败
- [x] 除零判"算不出来"不返回无穷;`or` 不短路;`==` 用 isclose
- [x] 单独一个数值表达式在解析期就被拒绝
- [x] 长度与嵌套深度设上限,防止把递归下降的栈打穿

**Verification:**
- [x] 真实 4 标的池:三条表达式分别筛出 BTC+CXMT / 空 / BTC;浏览器走完整表单同样得到 BTC+CXMT
- [x] 把"表达式参与筛选"那一步注释掉,三条表达式测试全部失败

**实测发现:** 写测试时踩到两个自己的错,**都改了测试而不是代码**。一是用了不存在的 `momentum_30`(真实注册名是 momentum_7/20/60)。二是误以为 `m7 > m20` 表示"动量在加速"——两者都是**累计**收益率,单调上涨时窗口越长累计涨幅越大,反而是 m20 更高;真正能区分开的是走势拐点(触底反弹 m7=+0.397>m20=+0.173 vs 冲高回落 m7=-0.030<m20=+0.077)。

**Scope:** M

### A. 限价 / maker 调仓

**Description:** 引擎侧 `BacktestConfig.limit_resting_bars` + `Context.limit_order()` + `maker_limit_order()`;调仓侧 `plan_rebalance(maker_offset_bps=...)` + `RotationStrategy.maker_offset_bps`;实盘侧 `orders.source`(0021)+ `auto_trade_configs.maker_offset_bps`(0022)+ ccxt `postOnly`。

**Acceptance criteria:**
- [x] `limit_resting_bars=0`(默认)与本功能上线前逐字节等价
- [x] 挂住的单按**它挂在盘口期间**那根 bar 的真实高低价判定,成交计 maker
- [x] AD-4 不变:一张单永远看不到提交它的那根 bar
- [x] 超过配置根数仍未成交则撤单
- [x] 实盘每轮先撤掉上一轮**自己**挂的单,不碰手工单与紧急平仓单
- [x] `SUBMITTING` / `SUBMISSION_UNKNOWN` 永不撤单
- [x] 回测侧也能开(否则只能实盘开、没法先验证)

**Verification:**
- [x] 经产品自己的 API 与 worker:市价 81 笔手续费 +3694 收益 -1.19%;挂单 5bp 75 笔手续费 -466 收益 +4.77%
- [x] 撤单的来源过滤与状态过滤各自还原,都会捞出不该撤的单

**实测发现:**

1. **动手之前先查了一件事,结论是决定性的:回测引擎根本无法建模挂单。** `_execute` 给每张待成交订单喂的是一根**四价全等于开盘价**的合成 bar,然后把任何没有立即成交的订单就地撤掉;`MatchResult.resting` 由撮合内核算出来、**却从来没有被引擎消费过**。也就是说 post-only 调仓单会在每一根 bar 上被撤掉,回测永远显示"从来没交易过"——在这之上做 maker 调仓,等于建模一件不会发生的事。这件事必须先解决,而它动的是 AD-4 的落地点,所以停下来问了一次再动手。

2. **"只还原一处"证明不了防线有效。** 挂住不成为未来函数有两道独立防线:`_fill_resting` 在策略之前跑(订单是策略跑完才进 `_pending` 的),以及 `resting_bars == 0` 的订单不参与整根 bar 判定。**去掉其中任何一道,测试都还是绿的;两道都去掉才失败**,失败形态正是未来函数本身(订单在 bar 0 的收盘就以 101000 成交,而它正是 bar 0 收盘时提交的)。

3. **顺手补了一个更基础的缺口:策略此前根本下不出限价单。** `ctx.order()` 只构造市价单,撮合内核那整条 LIMIT/POST_ONLY 分支从公开 API 完全够不着。

4. **改完注册表后回测仍报"不支持 maker_offset_bps"——arq worker 是独立常驻进程,重启了 uvicorn 却没重启它。** 不是代码问题,记下来免得下次再查一遍。

**Scope:** L

## 前端可用性四项(1+2+3 → 4 → 响应式)

用户点名"看看前端哪里可以再提升的",选了四项加响应式,按这个顺序做。

### 1+2+3. 后端出问题时界面要说实话,并且能自己恢复

已提交(`0c75f1e`)。`shell/QueryStatus.tsx` + `shell/PanelBoundary.tsx` + `shell/useStalenessTick.ts`。

### 4. 超参搜索的提交表单

**Description:** 上一轮做了 `fetchMLSweeps`/`fetchMLSweep` 和结果表 `MLSweepResults.tsx`,**却没有任何地方能建一次搜索**——这个功能此前只能用 curl 打 `POST /api/ml-sweeps` 才能用上。本轮补上:`ModelForm.tsx` 加"单次训练 / 超参搜索"模式切换与网格输入,`modelFormState.ts` 加 `summarizeGrid`/`validateGrid`/`parseAxisValue`,后端新增 `GET /api/ml-hyperparams/{algorithm}`。

**Acceptance criteria:**
- [x] 默认仍是单次训练,网格那一栏不在没选它的时候占地方
- [x] 网格随整份训练配置一起提交(各格之间只有超参不同,这是搜索成立的前提)
- [x] 提交成功直接跳到结果表(搜索没有"等一个模型跑完"那种形态)
- [x] 组合数在按下之前就显示;**有非法行时不报数字**
- [x] 行内错误显示在那一行上;重复取值/同名轴/空轴/超 32 项/超 8 轴各自能拦
- [x] 超参名的补全清单来自后端 sklearn 自己,跟着算法走

**Verification:**
- [x] 经产品自己的界面提交一次真实搜索:alpha ∈ {0.1, 100},worker 跑完两点,R² 分别 -0.00780 / -0.00807(取值确实进到了 sklearn,不是同一个模型跑了两遍)
- [x] 提交分支写死成单次训练,三条测试失败;同名轴防护与空网格判定各自还原,对应测试失败
- [x] 网格三栏布局实测 189/377/28 px,无横向溢出

**实测发现:**

1. **`known_hyperparams()` 此前只作为拒绝理由存在。** 它的返回值只出现在 `validate()` 的报错信息里——用户得先写错一次,才知道有哪些可选项。搜索的网格要人自己敲超参名,于是把同一份清单正着开成一个端点,输入框做 `<datalist>` 补全。清单仍然是问 sklearn 要的,前端不抄。

2. **回测那边的 `GridDraft` 是 `Record<参数名, 取值文本>`,这里不能照抄。** 回测的参数名来自策略的 `params_schema`,是一份已知的固定清单;超参的名字是用户自己敲的,`alph` 这种敲到一半的中间状态在 Record 里会和敲完的那个变成两行、顺序还会跳。所以这里是有序的行数组。

3. **组合数在有非法行时不该报数字。** 第一版一直显示,于是出现了"取值有重复"和"将展开成 3 次训练"同时挂在屏幕上——那个 3 只由合法的行算出来,把那一行修好之后它就会变。等于替用户做了一个他还没做完的决定。

4. 第一次真实提交三个点全部失败于"标的池为空"——不是提交路径的问题:选的标的池最早的快照生效于 2026-08-10,而训练窗口填的是 6 月到 8 月初,那段时间这个池子里一个标的都没有。换到快照覆盖得到的窗口就跑通了。

**Scope:** M

### 5. 响应式 / 窄屏

**Description:** `shell/Sidebar.css` 的 `box-sizing` + 新文件 `shell/responsive.css`(跨组件的窄屏覆盖,单一断点 640px)+ `shell/responsive.test.ts`。

**Acceptance criteria:**
- [x] 七个标签页在 375px 与 360px 上都不横向溢出
- [x] 表单标签与输入框在窄屏上改成上下堆叠,`datetime-local` 不再被裁
- [x] 桌面(1280px)布局逐项复核未变
- [x] 断点只有一个数字,且这个文件的规则全部在 `@media` 里

**Verification:**
- [x] 实测:改之前七个标签页**每一页都横向溢出 32px**;改之后全部为 0
- [x] 实测:训练窗口的 `datetime-local` 从 141px 变成 313px,不再被裁
- [x] 三条测试各自还原(类名写错 / 断点写成两个 / 规则漏在 `@media` 外),都会失败

**实测发现:**

1. **溢出的根因不是内容太宽,是 `box-sizing`。** 七个标签页整齐地都溢出 32px 这件事本身就说明问题不在各页的内容里——`.shell-sidebar` 在窄屏下是 `width: 100%` 加左右各 1rem 的 padding,而本项目**没有全局 border-box reset**(只有 `#root` 单独设了),于是它自己这个盒子就比视口宽 2rem。它身上的 `overflow-x: auto` 管的是内部内容,管不住自己。

2. **没有顺手加全局 reset,是量过之后决定不加的。** 把 `*{box-sizing:border-box}` 临时注入再逐元素比对位置:六个标签页零位移,但**模拟盘那一页有 108 个元素会动**。整套布局是按 content-box 调出来的,为修一处 padding 去改全局盒模型不划算,也没法逐一验证那 108 个变化都是改好而不是改坏。

3. **窄屏规则集中在一个文件里,破了"每个组件带自己的 CSS"的约定,理由是断点必须只有一个数字。** 六份 `@media (max-width: 640px)` 抄在六个组件文件里,改的时候漏掉一个,结果是"有的表单 620px 就换行、有的要到 580px"——这种不一致没人会报上来。测试里直接钉住了"整个文件只能出现一个断点值"。

4. **这类失效是静默的:** 某个组件把 `.model-form-row` 改个名字,窄屏规则就一声不响地不再生效,桌面上一切正常,而没人会在手机上打开它。所以有一条测试专门检查 responsive.css 里的每个类名都真实存在于某个组件的 CSS 中。

5. `import.meta.glob(..., {query:"?raw"})` 在 vitest 里读 CSS **拿回来的是空串**(默认 `css: false`,CSS 走它自己那条链),测试会全绿而什么都没检查过——发现之后改回 `node:fs`,并用文件级的 `/// <reference types="node" />` 把 node 类型限制在这一个测试文件里,而不是加进 `tsconfig.app.json`。

**Scope:** S


## 按下单量计价的滑点(冲击成本)

**Description:** `SlippageModel.impact_bps_at_full_bar` + 引擎侧的点位内流动性估计(`_trailing_liquidity`/`_participation`)+ `SlippageConfigIn.impact_bps_at_full_bar` + 前端字段。`FIELDS` 加进 `quote_volume`。

**Acceptance criteria:**
- [x] 系数默认 0,与本功能上线前逐字节等价
- [x] 冲击按 `系数 × sqrt(参与率)` 缩放,不是线性
- [x] 流动性分母**只取已收盘的 bar**,取中位数不取均值
- [x] 挂单成交不付冲击成本,且 `MatchResult.participation` 不带数字出去
- [x] 缺 `quote_volume` 时退回只算固定滑点,不猜数字
- [x] 规模超出模型适用范围时报进降级清单,而不是给一个精确数字
- [x] 只填固定滑点(不开冲击)时也报一条降级——固定 bps 不等于考虑了执行成本

**Verification:**
- [x] 经产品自己的 API 与 worker,真实 Gate.io 数据,同一份配置只改这一个参数:
      **混合标的池(含三个微盘)10 万本金,冲击=0 时 +128.16% / 夏普 4.99;
      冲击=100bps 时 −25.39% / 夏普 −0.55**;冲击=1000bps 时 −97.10%
- [x] 同一参数在主流标的池上只从 −3.37% 变到 −10.28%(最大参与率 21%)
      ——模型是按流动性区分的,不是一刀切加罚
- [x] 四道防护各自还原都会失败:窗口含成交那根 bar(未来函数)、中位数换均值、
      sqrt 换线性、去掉上限

**实测发现:**

1. **动手之前先量了一遍库里的流动性,结论决定了整个设计。** 1h `quote_volume`
   中位数:ETH 2.72 亿、BTC 2.57 亿、SOL 2617 万,而 AKE 只有 **8000**、
   CYS 13350、ACE 13929——**差五个数量级**。固定 bps 对这两端收同样的钱。

2. **回测里真的发生了最坏的情况。** 那次 +128% 的回测,**在 AKE 上成交了
   75.1 万美元的名义额(78 笔)**,和它在 BTC 上的 72.6 万几乎一样多——而
   AKE 一小时通常只成交 8000 美元,BTC 是它的三万两千倍。平均每笔 AKE 单
   就是一根 bar 全部成交额的 1.2 倍,冷清时段的最大单达到 **309 倍**。
   这不是一个边缘案例,是选股/轮动类策略的默认行为。

3. **流动性分母必须来自已收盘的 bar,这一点差点被写错。** 最自然的写法是
   直接用 `bar.quote_volume`,但那是正在成交的这根的**已实现**成交额,在
   成交那一刻不可知——而且方向是乐观的:放量的 bar 往往也是大涨大跌的 bar,
   "刚好赶上放量所以便宜"会系统性地让高换手策略显得更好。改成用游标截断的
   历史中位数,复用的正是 `HistoryView` 那套防未来函数的机制。

4. **第一版的未来函数测试是假绿的。** 把放量那根放在了索引 2,而 AD-4 下
   成交发生在索引 1 的开盘——那根 bar 本来就不参与任何计算,所以还原防护
   之后测试照样全绿。改到索引 1 才真的钉住。**"还原后测试失败"这一步不做,
   就发现不了这种错。**

5. **`_filled` 里那道 `is_maker` 闸原本是死代码。** maker 那个调用点压根没
   传 `participation`,于是把闸去掉测试照样绿。改成所有调用点都传、由
   `_filled` 统一决定——规则集中在一处,而且这下它是活的、被测到的。

6. `test_context.py` 的内存占用断言把数字钉死在 6.68 MB,加了 `quote_volume`
   这一列之后变成 8.02 MB,测试失败。这正是那条断言存在的意义——"又多了一列"
   必须被有意识地确认一次,而不是悄悄涨上去。

**Scope:** M

## 多周期视图(`HistoryView.resampled`)

**Description:** `HistoryView.resampled(symbol, period, field, lookback)` 从已截断的窗口重采样;`bucket_of`/`period_to_timedelta` 迁到 `app/domain/periods.py`;新增内置策略 `TrendFilteredMomentum`。

**Acceptance criteria:**
- [x] 只返回**已完成**的桶,判据是 `bucket_of(now)`,且不损失新鲜度
- [x] 按时间戳分桶,不按根数切(数据缺口不会让后面整段错位)
- [x] 聚合:open 取首 / close 取尾 / high 最大 / low 最小 / 成交量求和
- [x] 整桶缺数据给 NaN,不往前借上一个桶的值
- [x] 只往回扫到凑够 lookback 个桶为止,不做整段历史重采样
- [x] 有一个内置策略真的用上它——纯函数没人调等于不存在

**Verification:**
- [x] 经产品自己的 API 与 worker,真实 Gate.io 数据,2026-01-01→08-15,6 个主流标的:
      **动量轮动 −47.50% / 夏普 −1.67 / 最大回撤 58.46% / 611 笔;
      加上日线趋势过滤 −16.25% / 夏普 −0.32 / 最大回撤 37.79% / 313 笔**
- [x] 同一策略把过滤周期换成 4h:−43.47%,几乎没改善——4h 离 1h 基础周期太近,
      本来就不该算"高周期",这条反过来说明重采样确实在按周期干活而不是在制造噪声
- [x] 六道防护各自还原都会失败(不丢半截桶 / 按根数切 / 扫描起点用面板长度 /
      成交量取均值 / 去掉趋势判据 / 去掉高周期预热检查)

**实测发现:**

1. **多周期不必再读一份数据。** 第一反应是从数据库另拉一份日线,但那要另建
   一套时间轴、另推一组游标,而"日线游标推早了一格"是一条**全新的、和现有
   防线无关的**未来函数路径。从 `[:cursor]` 这个已经防住的窗口聚合,则在结构上
   不可能看到未来——聚合是它的纯函数。代价只是高周期的精度受限于基础周期,
   而那正是回测本来就有的约束。

2. **`bucket_of` 已经在了,而且正是要的东西。** 它按时间戳分桶(对数据缺口
   鲁棒)、`1w` 走 ISO 周编号(周界与回测起点无关)。直接复用,没有另写一份。

3. **但它住错了地方。** 它在 `app/strategies/schedule.py`,而 `app/strategies/*`
   是**依赖** `app/backtest/context` 的(策略拿 `Context` 当入参)。让 context
   反过来 import strategies 会绕成一个环——今天不炸只是因为 `schedule.py` 恰好
   没有 import backtest,那是个随时会被破坏的巧合。迁到 `app/domain/periods.py`,
   `schedule.py` 原样再导出,既有 import 路径不受影响。

4. **"游标之外不可见"那条测试第一版是假绿的。** 面板给了两天、游标停在第一天
   末尾——但第二天本来就会被"丢掉未完成的桶"过滤掉,所以把扫描起点从游标改成
   面板长度,测试照样绿。必须让面板里有**第三天以后**的数据才真的钉住。
   **这已经是这个会话里第二次栽在同一种坑上**(上一次是冲击成本那条把放量
   bar 放错了索引)——两次都是靠"还原防护看测试会不会失败"发现的。

5. **趋势过滤那条测试也是我写错了,不是代码错。** `trend_lookback=5` 时一天
   急拉确实能把最新日线收盘顶到 5 日均线之上——那是"收盘价高于自己 N 日均线"
   这条判据本身的性质。改成 20 日才测到想测的东西,并把 5 日那个行为单独写成
   一条测试钉住:不知道这件事的人会去改过滤逻辑,而该改的是参数。

**Scope:** M

## 按标的的流动性安全阀(自查发现的洞 #1)

**Description:** `app/services/liquidity_guard.py`(纯函数)+ `alembic/versions/0023_auto_trade_liquidity_cap.py` + `auto_trade_configs.max_bar_participation` + `run_auto_trading_tick` 接入 + 前端 `AutoTradeConfigForm` 字段。

**Acceptance criteria:**
- [x] 默认 `NULL` = 关闭,与这个字段加入之前完全一样
- [x] **只拦增加敞口的单,减仓与平仓永远放行**
- [x] 翻过头去(多头 1000 卖 20000)按绝对值判定为加仓,一样受约束
- [x] 流动性估不出来时拦下加仓(与回测冲击成本模型的相反选择是有意的)
- [x] 只拦这一条腿,其余标的照常调仓;拦下必须留痕(走既有 `skipped` 通道)
- [x] 流动性闸排在名义总额闸之前

**Verification:**
- [x] 真实数量级构造:1.67 万美元打进 AKE(1h 成交额中位数 8000)= 209%,拦下;
      同样金额打进 BTC 是一根 bar 的 0.0065%,放行
- [x] 真实 Postgres + 真实 Redis 跑完整 tick:上限压到万分之一 → `order_count == 0`、
      `skipped` 里有原因、库里没有任何持仓;对照组放宽上限 → 照常下单
- [x] 五道防护各自还原都会失败(减仓也受约束 / 按方向而非绝对值判定 /
      中位数换均值 / 零成交额 bar 计入 / 估不出来也放行)
- [x] 浏览器实测:`10.5` → "填的是比例不是百分数",`-1` → "必须为正数",`0.05` → 通过

**实测发现:**

1. **这个洞是上一轮自查量出来的,不是猜的。** `max_notional_per_tick` 只看一次
   tick 的名义**总额**:上限 5 万、top_n=3 等权 → 每标的 1.67 万美元,而 AKE 的
   1h 成交额中位数是 8000 美元。杠杆上限、保证金缓冲、名义上限、回撤熔断会
   **全部通过**。标的池那边也没有任何东西拦得住:25 个内置因子里没有一个表达
   "这个市场太小",`volume_ratio_5_20` 是相对量比,微盘放量反而得高分。

2. **"永远不拦减仓"是这个闸能安全存在的前提,不是顺手放宽。** 一个已经建起来的
   超额仓位,禁止它平仓比让它平掉危险得多——规模问题在那时已经既成事实,而把人
   锁在里面是另一个更糟的问题。判定按**绝对值**而不是按方向,否则"多头 1000 卖
   20000"这种翻过头去的单会被当成减仓漏掉。

3. **和回测的冲击成本模型在"数据缺失"上选了相反的方向,是有意的。** 那边缺
   `quote_volume` 就退回只算固定滑点(算错只是成本估得不准);这边估不出来就
   不放行加仓(放行的是真金白银的一单)。

4. **回测与实盘对"参与率"的定义必须一致,但没法共用同一个函数体**(一个是 numpy
   面板列,一个是 `Kline` 列表)。用一条测试钉住"两边对同一批输入给出同一个数",
   那才是防止定义漂开的防线。

5. **改这个功能时把一处既有校验改坏了,当场被自己写的测试抓住。** 新字段的校验块
   插进去之后吞掉了回撤/日亏上限那个循环——于是实盘账户只要不填流动性上限,就能
   在**没有任何熔断阈值**的情况下开启自动调仓。补了一条专门盯这件事的测试
   (`填不填它都不影响实盘对回撤/日亏上限的强制要求`),还原即失败。

**Scope:** M

## 性能:批量端点 + 每请求写事务 + 面板可见性门控

**Description:** 多智能体审计(6 维度并行 + 逐条对抗验证)找出的瓶颈,实现其中三条:
`app/scripts/seed.py` 先查后写、`POST /api/klines/batch`(LATERAL)、
`frontend/src/shell/usePanelVisibility.ts` 按面板可见性门控轮询。

**Acceptance criteria:**
- [x] 鉴权依赖不再给每个只读请求挂写事务
- [x] 行情页 24h 涨跌走批量端点,结果与逐个调用 `/klines` 逐条一致
- [x] 看不见的面板停止轮询;**可见的面板轮询频率一点不变**
- [x] 切回可见面板时立刻取一次,不等一整个轮询周期
- [x] 「提交后等任务跑完」那类轮询(回测/训练/扫描进度)不受门控影响
- [x] `refetchIntervalInBackground` 原样保留(它管的是浏览器标签页,正交)

**Verification:**
- [x] `seed_default_user` 真实 Postgres 30 次取中位:5.38ms → 0.89ms
- [x] 批量端点仓储层(预热 prepared statement):337.6ms → 100.6ms;
      端到端按浏览器 6 并发模拟:561–719ms → 96–109ms
- [x] 浏览器实测请求量(单标签页):
      停在「行情」145 → **6 次/分**(只剩不受门控的 /health);
      停在「模拟盘」145 → 77 次/分(可见面板轮询频率与改前逐项一致)
- [x] 真实浏览器测切回延迟:**64ms**(轮询间隔 3000ms),证明立刻取数生效
- [x] 五道防护各自还原都会失败(升序翻转 / 取最新 N 根 / 停轮询 /
      切回立刻取数 / 批量渲染真的用上了)

**实测发现:**

1. **我自己第一版的测量方法是错的,被审计的对抗验证驳回了。** 我用 psql 的
   `EXPLAIN (ANALYZE)` 量出"363 个 chunk 让规划耗时 50ms",据此推出批量化
   有 20 倍收益。但应用走 asyncpg 的 prepared statement 缓存,**根本不按次
   付规划开销**——psql 里每条字面量 SQL 都重新规划,那条路径不是应用走的。
   改用真实仓储层重测得到 3.4 倍,这才是真数。同一次验证还证明另一条候选
   修法(给 funding/OI 也加时间下界)对 3 个端点里的 2 个是**负优化**。

2. **"每个只读请求都在写库"是这轮性价比最高的一条。** 单用户模式下
   `seed_default_user` 挂在鉴权依赖上,无条件 `INSERT ... ON CONFLICT` +
   `COMMIT`。它藏得深是因为名字听起来只在启动时跑一次。

3. **测量被两个浏览器标签页污染了,差点得出"门控没生效"的结论。** 现象是
   持仓停了、挂单/账户/成交没停——同一个 `PaperPanel` 里的兄弟组件行为
   不一致,这本身就说不通。查下去是 `preview_start` 开了第二个标签页,
   那个页停在模拟盘上正常轮询。**先怀疑测量而不是先怀疑代码**,这次是对的。
   (中途还有一次误判:用"页面文字里有没有『持仓』"去定位模拟盘面板,
   而行情页有一列叫「持仓量」,于是把行情页认成了模拟盘。)

4. **停轮询必须配一个"切回来立刻取数",否则它是 bug 不是优化。** 实测
   React Query 在 `refetchInterval` 从 `false` 变回数字时**不会立即取数**,
   要等一整个周期。持仓页停留五分钟再切回来看到五分钟前的仓位是危险的,
   而且 `QueryStatus` 的陈旧判据会立刻把它标成"已停止更新"。

**Scope:** M

## 性能第二轮:响应压缩 + 因子引擎批量化

**Description:** `GZipMiddleware`(后端 API)+ `frontend/nginx.conf` 开 gzip 与长缓存 +
`load_funding_rates_for`/`load_open_interest_for`(批量,带 `end`)+ 因子引擎去掉逐标的 4 次串行 await。

**Acceptance criteria:**
- [x] API 响应带 `Accept-Encoding: gzip` 时压缩,小响应不压
- [x] 压缩不改变内容
- [x] nginx 压缩前端产物,带内容哈希的资源长期缓存、`index.html` 不缓存
- [x] 批量加载器与单标的版本**逐条相同**,包括 `end`
- [x] `end` 之后的数据一条都不能漏进来(独立断言,不只是"两边一致")

**Verification:**
- [x] 回测详情实测:1.76 MB → 190 KB(9.5×)、1.41 MB → 134 KB(10.8×)、0.51 MB → 67 KB(7.8×)
- [x] 压缩级别是量过之后选的:同一份 1.76 MB,level 1 → 229 KB/6.0ms,
      level 6 → 190 KB/19.2ms,level 9 → 185 KB/50.5ms。选 6。
- [x] 前端产物经真实 nginx 容器实测:633 KB → 177 KB(3.6×),
      响应头 `Content-Encoding: gzip` + `Vary` + `Cache-Control: immutable` 齐全
- [x] 因子引擎 20 个标的:569ms → 161ms(3.5×),写入行数一致(223 行)
- [x] 六道防护各自还原都会失败(去掉中间件 / minimum_size=1 /
      批量 klines 漏 end / 三个批量都漏 end / 升序翻转 / 取最新 N 根)

**实测发现:**

1. **API 响应从来没压缩过**,即便客户端带了 `Accept-Encoding: gzip` ——
   压缩后字节数与不压完全一致,这就是没有中间件的直接证据。回测详情
   1.76 MB 的纯 JSON,压完 190 KB。对比视图会并行拉好几份,慢的不是
   数据库而是这几 MB 本身。

2. **`asyncio.gather` 不是这里的解法。** 因子引擎逐标的 4 次串行 await,
   看着像典型的"并发一下就好",但**一个 `AsyncSession` 不能被并发使用**。
   真正的问题是往返次数,批量化才是对症的。

3. **批量化最大的风险不是性能而是 `end`。** 三个加载器都带 `end`,那是
   point-in-time 计算的要害;批量版本漏掉它就是一条数据层面的未来函数,
   而因子值看着完全正常。测试里除了"批量与单点一致",还单独断言了
   "结果里不能有 `end` 之后的任何一条"——**万一两边同时漏了 `end`,
   前一条仍然会通过**。

4. **一次假失败,原因是我自己并发跑了两个 pytest。** 改完因子引擎后
   `-k factor` 报 2 个失败,单独跑却全过。当时后台还挂着一个全量 pytest,
   两个进程同时打同一个测试库。`git stash` 前后各跑一次确认了与改动无关。
   教训与前面那次"两个浏览器标签页"是同一个:**先怀疑测量环境**。

**Scope:** M

## 性能第三轮:模拟盘引擎不再把同一批行读两遍

**Description:** `TradingRepository` 拆出 `load_position_rows`/`load_pending_order_rows`
(取行)与 `domain_account_from_rows`/`pending_orders_from_rows`(纯映射);
`PaperTradingEngine.create` 改成先取行、再从行里拿 `instrument_id`。

**Acceptance criteria:**
- [x] `create()` 的 SQL 条数从 7 降到 5,且持仓表/挂单表各只读一次
- [x] 省查询不改变结果(新旧两条路径的账户与挂单逐项相同)
- [x] 旧的 `load_domain_account`/`load_pending_orders` 保留(别处仍在用)

**Verification:**
- [x] `PaperTradingEngine.create` 实测 7 → 5 条 SQL(还原改动后测试报 `assert 7 == 5`)
- [x] 走 `_load_engine` 的接口路径 6 → 4 条,同一段调用 82.2ms → 58.5ms
- [x] `GET /api/paper/accounts` 六个账户 29 → 17 条,33.6ms → 24.3ms
- [x] 两道防护各自还原都会失败(条数断言 / 同一张表被读两次)

**实测发现:**

1. **审计给的优先级是错的,按实测流量重排了。** 它盯的是
   `GET /api/paper/accounts`(6 个账户 29 条 SQL),但实测流量里那个接口
   **每分钟只调 1 次**;真正每分钟三十多次的是单账户的
   `/accounts/{id}`、`/positions`、`/orders`——三个接口各自 `_load_engine`。
   修单账户路径的收益比修列表路径大一个数量级,而且列表路径顺带也快了。

2. **多余的两条查询是"为了知道要查什么而先查一遍"。** `create()` 先发
   `list_position_instrument_ids` + `list_pending_order_instrument_ids`
   只为得到 instrument_id 集合,然后 `load_domain_account` /
   `load_pending_orders` 把**同一批行再查一遍**。而行里本来就带着
   `instrument_id`——先取行,那两条就消失了。

3. **测试里踩了两个环境坑,都不是被测代码的问题。** 一是把 SQL 监听挂到了
   全局 `get_engine()` 上,而测试用的是绑在测试事件循环上的另一条引擎,
   直接抛 "attached to a different loop";二是给文件加了
   `pytestmark = pytest.mark.anyio`,而本仓库跑的是 pytest-asyncio 的
   auto 模式,anyio 会另建一个循环,同样撞上跨循环。两处都是**测量装置**
   的问题,不是被测对象。

**Scope:** S

## 对抗式复审这批性能改动,修掉五条(含一条 HIGH)

**Description:** 用 5 个角度 × 逐条验证的 workflow 复审前四个性能提交。
**验证阶段 13 个 agent 里 8 个撞会话额度挂了**,所有发现的 verdict 都是 null
——所以全部由我自己重新验了一遍再修。

**修掉的:**

1. **[HIGH] 面板可见性门控被 `refetchOnWindowFocus` 整个绕过。** `src/main.tsx`
   用的是 `new QueryClient()`(全默认,`refetchOnWindowFocus: true`),而我
   第一版只门控了 `refetchInterval`。**用户 alt-tab 走开再回来,七个面板
   包括看不见的六个,全部查询一次性重取** —— "看不见的面板不再轮询"在最
   常见的交互下根本不成立。
   验证:vitest 里用默认 QueryClient + `focusManager.setFocused()`,隐藏面板的
   queryFn 被调用 2 次(挂载 1 + 回焦 1)。
   修法是把三个字段绑成一个 `useVisiblePolling()` 返回,**没法只改一个**。

2. **nginx 少了 `gzip_proxied`(默认 off)。** 只要前面有一层加 `Via` 的
   代理/CDN,压缩全部静默失效。实测:直连 172,960 字节 gzip,加一个
   `Via: 1.1 cloudfront` 就变回 **589,636 字节未压缩**——正好是提交信息里
   号称已经修掉的那个数。更糟的是它仍带 `Vary: Accept-Encoding`,CDN 会把
   这份未压缩响应按"支持 gzip"的 variant 存下来,叠加 `/assets/` 的
   `immutable, max-age=31536000`,**钉一整年**。

3. **`index.html` 一个 Cache-Control 都没有。** 只有 ETag + Last-Modified,
   浏览器/CDN 走启发式缓存。重新部署后,拿着旧 index.html 的客户端会去请求
   已经不存在的哈希产物——硬 404、白屏。而 todo 里"index.html 不缓存"这条
   验收标准当时是**勾了的**,实际从未实现。改成 `no-cache`(用之前必须回来
   问一次),实测复验返回 304 / 0 字节。

4. **`/api/klines/batch` 没有对「合约数 × limit」设上限。** 端点未鉴权,
   `instruments` 上限 2000(那个数字是按"每个合约回一行"定的)× `limit`
   上限 1000 = **200 万行**,一个 POST 就能把事件循环占住几十秒,还要过一遍
   新加的 GZip。实测 21 × 1000 已经是 3.75 MB / 1.18s。加了 50000 行的乘积
   上限 = 2000 × 25,而 25 正是行情页真正要的根数,**真实用法一格不受影响**。

5. **`daily-stats` 的 queryKey 绑在合约返回顺序上。** 后端 `list_instruments`
   只按 symbol 排,而同一个 symbol 在多家交易所都有(库里 BTC/ETH 各两条),
   并列行的先后由堆内物理顺序决定,合约同步 `on_conflict_do_update` 每次
   重写全部行。顺序一变 queryKey 就变 → 缓存落空 → 24h 涨跌与成交额整列
   清空,而**默认排序键正是成交额**,整张表先跳成 symbol 序再跳回来。
   三处修:后端排序补 `exchange` 让它确定;key 抽成 `instrumentSetKey()`
   先排序再拼(与顺序无关);加 `placeholderData: keepPreviousData`。

6. **停轮询让 `QueryStatus` 的陈旧告警必然误报。** 切到别的面板待够
   `staleAfterMs` 再切回来,在第一次 refetch 返回之前会画出一条红色的
   「持仓已停止更新……下面显示的不是当前值」。那是必然发生的良性操作,
   几次之后这个本来指示"后端断了"的信号就没人当真了。改成**从"面板变得
   可见"开始计时**——判据回到它本来的意思:在我们确实应该轮询的这段时间里,
   有没有刷新成功过。

7. 批量加载器不对 `instrument_ids` 去重:`unnest` 会为重复 id 各跑一次
   LATERAL,序列被追加两遍且不再升序。调用方确实可能传重复项
   (`compute_and_store_factors` 的入参不保证唯一)。

**订正一个我自己报错的数字:**

"停在行情页 145 → **6** 次/分(只剩不受门控的 /health)"是错的,实测是
**10.9 次/分**,而且残留的一半不是 /health。原因是我当时的 60 秒采样窗口
正好错过了行情页 30s/60s 的批量刷新。正确的说法是:10/分 是 `/health`
(10 秒一次,故意不门控),其余是**可见的**行情面板自己的批量查询——
都是应该发生的;来自隐藏面板的是 0。

**方法论:**

- **验证 agent 挂掉时,"survived" 不等于"成立"。** 这次 8 条里 0 条被驳回,
  不是因为它们都对,而是因为**没有一条真的被验过**。自己重验之后,五条
  成立、一条(我的 6 次/分)反过来证明是**我**错了。
- **又一次"测试测不出想测的东西"。** 给批量端点写的"重复合约"测试,还原
  去重逻辑之后照样通过——因为 `resolve_ids` 返回的是以 `(exchange, symbol)`
  为键的字典,重复项在到达仓储层之前就合并了。真正该测的位置在仓储层,
  移过去之后还原即失败。这是这个会话里第六次。

**Scope:** M

## 复审剩下的低优先级项:清完,其中一条反过来被驳回

**修掉的:**

1. **`refetch()` 无视 `enabled: false`。** 实测:一个 `enabled: false` 的查询,
   切回可见时 queryFn 照样被调了一次。行情页三个批量查询都是
   `enabled: instrumentRefs.length > 0`,合约列表为空时(后端挂了、或者
   一个还没同步过合约的新库)切到行情页会发出三个 `instruments: []` 的请求
   ——实测后端三个**全部 422**。给 `useRefetchOnBecomingVisible` 加了
   `enabled` 参数。

2. **nginx `add_header` 的继承陷阱。** 实测:server 块设了 `X-Server-Level`,
   带自己 add_header 的 `location /assets/` 拿到 **0** 个,不带的
   `location /` 拿到 1 个。今天这里没有别的头,但只要有人加一条 CSP /
   X-Frame-Options / HSTS,**带内容哈希的产物就会静默丢掉它们**——而那正是
   最需要它们的那批文件。改成用 `map $uri` 在 server 级统一发 Cache-Control,
   location 里一条 add_header 都不留,这个坑就不存在了。验证:在 server 块
   加一条 X-Frame-Options,改前 assets 拿到 0 个、改后 1 个;同时 index.html
   的 no-cache、assets 的 immutable、经代理的 gzip 全部保持不变。

**被我的实测驳回的一条:**

3. 复审说"3.4× 的收益是在 21 个合约上量的,推不到注释自己引用的 889 合约"。
   实测**恰恰相反,优势随 N 增长**——每次请求的固定开销被摊薄,而逐个查是
   付 N 次:

   | N | 批量 | 逐个 | 加速 |
   |---|---|---|---|
   | 21 | 57.4ms | 235.3ms | 4.1× |
   | 100 | 122.5ms | 1518.8ms | 12.4× |
   | 500 | 423.1ms | 8070.3ms | 19.1× |
   | 889 | 794.3ms | 14990.7ms | 18.9× |

   不过它底下那个观察是真的:**每个合约有约 0.89ms 的底噪**(TimescaleDB
   的 chunk 开销,空结果也要付),所以 889 个合约的一次刷新是 ~800ms 的单个
   请求。那不是这次改动引入的——另一条路是 15 秒——但记下来:真到那个规模,
   要动的是 chunk 布局或者分页,不是再改批量方式。

**方法论:** 复审报上来的每一条都要自己验,包括那些听起来很合理的。这一批
三条里,两条成立、一条实测方向相反。

**Scope:** S

## 模拟盘价差(自查发现的洞 #2,机制部分)

**Description:** `accounts.spread_bps`(0024 迁移)+ `PaperTradingEngine` 把它
接进两处 `match_order_at_price` + `FeeConfigIn.spread_bps` + 前端建账户表单字段。

**Acceptance criteria:**
- [x] `NULL`(默认)= 不收价差,与这个字段加入之前逐字节等价
- [x] 市价买上浮、市价卖下压,同一瞬间往返有真实成本
- [x] 挂单成交仍按挂单价、不计价差(那是对的:挂单是别人来吃你的价)
- [x] 前端留空发 `null` 而不是空串;范围 0–1000 基点

**Verification:**
- [x] 经真实 API 建两个账户(151 带 2bp / 152 不带),各下一笔市价买:
      **成交价 190.038 vs 190.000**(实时价 190,190×1.0002 精确吻合)
- [x] 四道防护各自还原都会失败(引擎不读该字段 / 空串不转 null /
      去掉范围校验 / 默认值不为零)

**实测发现:**

1. **原来的洞比"缺价差"更具体:** 同一瞬间市价买与市价卖的成交价**都是**
   实时价,价差成本恰好为 0;叠加 maker 返佣(-0.0001),一次 10 万名义的
   POST_ONLY 双边挂单往返**净赚 20 USDT**——什么都不做也能赚钱。而挂单调仓
   (`maker_offset_bps`)正跑在这条路径上。

2. **但这个字段只补上了其中一半,另一半没法补,如实记下来了。** 价差只作用
   在**吃单**上;挂单成交仍然按挂单价,所以 maker 双边往返在返佣账户上**依然**
   是净收入。现实里那部分成本来自**队列位置与逆向选择**:`_touched` 用的是
   "触及即成交"(`price <= order.price`),等于假设你排在队首且没有竞争者,
   而现实里通常要价格**穿过**你才轮得到——穿过意味着行情正往对你不利的方向走。

3. **没有去动那条判据,是一次有意识的取舍。** 把 `_touched`/`_touches` 从
   "触及"改成"穿过",会同时改变**所有既有回测与模拟盘账户**的成交结果
   ——那是一次需要单独立项、单独验证的改动,不该顺手塞进一个加字段的提交里。
   `TestWhatItDoesNotFix` 那一组就是为这件事留的落点:看到"加了价差"的人
   不会误以为模拟盘的挂单经济学已经真实了。

**Scope:** M

## 挂单成交判据:「触及」还是「穿过」

**Description:** `matching._touches` / `realtime_matching._touched` 加
`requires_trade_through` 参数;`BacktestConfig.fill_requires_trade_through`(回测)
与 `accounts.fill_requires_trade_through`(0025 迁移,模拟盘);两端前端各一个选择器;
关着时回测报告带降级注脚。

**Acceptance criteria:**
- [x] 默认 `False` = 触及即成交,与这个字段加入之前逐字节等价
- [x] 开着时"恰好摸到"不成交,"穿过"才成交
- [x] **买卖两个方向都改**,bar 撮合与 tick 撮合**同进同退**
- [x] 关着且真的挂了单时,报告里带一条降级注脚(不挂单的回测不报,免得稀释清单)
- [x] 回测表单只在 `limitRestingBars > 0` 时才显示这个选项

**Verification:**
- [x] 真实 Gate.io 数据,7.5 个月,6 个主流标的,挂单调仓(5bp / 挂 4 根):
      **触及即成交 −36.89% / 夏普 −1.10 / 581 笔;要求穿过 −39.76% / 夏普 −1.22 / 577 笔**
      —— 差 2.87 个百分点,方向符合预期(乐观的那一侧更好看)
- [x] 五道防护各自还原都会失败(bar 买 / bar 卖 / tick 买 / tick 卖 / 引擎不读该字段)
- [x] 浏览器实测:挂单根数为 0 时不显示该选项,改成 4 之后出现、默认 `touch`、带警示

**实测发现:**

1. **这是模拟盘与回测里最后一个已知的系统性乐观假设。** 关着时,一根 bar 的
   最低价**恰好等于**买单价就算成交——等于假设你排在那个价位队列的最前面
   且没有任何竞争者。现实里成交的是队首那批人。更要紧的是:**穿过同时意味着
   行情正往对你不利的方向走**,这正是挂单真实成本的来源(逆向选择)。

2. **两者都不是真相。** 真相要有队列深度与逐笔成交量,bar 级与本项目的 tick 级
   模拟都给不了。"穿过"是保守的那一侧,"触及"是乐观的那一侧。默认取乐观的
   **只是为了不改变既有结果**,所以关着时报告里必须带注脚——与"滑点设为 0"
   同一个待遇。

3. **实测影响比预想的小:7.5 个月差 2.87 个百分点。** 原因是 1h bar + 主流标的
   下,"最低价恰好等于挂单价"并不常见(价格接近连续、tick 很细)。真正会被它
   放大的是粗 tick 的小票,以及挂单价正好压在整数关口上的策略。**如实记下这个
   量级,不夸大。**

4. **`spread_bps` 与这个开关是互补的两半。** 价差只作用在吃单上,挂单成交仍按
   挂单价——只开价差的话,maker 双边挂单往返在返佣账户上**依然是净收入**。
   挂单那部分的成本正是这个开关要逼近的东西。两个开关的文案里互相指了一下。

5. **又一次靠还原防护发现测试有洞。** 第一版四道还原里,"bar 侧卖单仍按触及"
   那一道**测试全绿**——因为我的对称性测试只走了 tick 路径。补了一条 bar 级的
   卖单测试之后才真的钉住。这是这个会话里第七次。

**Scope:** M

## 功能调研揪出的两个 bug(不是缺功能)

调研 24 条候选里,只有这两条是**已有功能给出错误结果**,其余是缺口。
两条都是我自己实测确认的(调研的验证阶段 14 个 agent 里 8 个撞了额度限制,
全部 verdict 为 null,不能当成结论)。

### 1. 策略想空仓时不会空仓

**Description:** `app/strategies/rotation.py::on_bar` 在 `rank()` 返回空
(或 `_targets` 返回空)时直接 `return`,不调用 `ctx.set_target_weights`。

**Acceptance criteria:**
- [x] 没有标的够格时传空目标权重 = 平掉全部持仓
- [x] 一直有分的策略行为原样不变
- [x] 空仓那几根也留下调仓计划记录

**Verification:**
- [x] 实测:一个前 3 根给分、之后一律不给分的策略(意图=空仓避险),
      价格从 100 跌到 20 —— **改前权益 20080,改后 90010**;
      持仓 999 → 0;调仓计划 3 条 → 12 条
- [x] 还原成改前形态,三条测试失败

**实测发现:**

1. **这不是"少一个功能",是回测结果错的。** 整个"择时进出"类策略——趋势
   过滤、regime 切换、打分门槛——在这个基类下全部退化成"只进不出",而且
   **退化得没有任何提示**:调仓计划列表里只是少了几条记录,报告不会说
   "策略想空仓但没空成"。剩下那 10% 的损失是 AD-4 下"第 3 根收盘决定、
   第 4 根开盘成交"那一根的正常滑落,是对的。

2. **它让回测与实盘分叉。** `app/services/auto_trading.py` 的 `min_score`
   门槛明确实现了"没通过门槛的名额留成现金"——**实盘能部分空仓,而这个
   行为在回测里跑不出来**。用户没法回测他实盘正在用的那个开关。

3. **不需要新机制。** `plan_rebalance` 的语义本来就是"完整的目标状态描述,
   没写进去的持仓会被平掉",传空字典正好表达空仓。

4. **一条既有测试固化了旧行为**(`test_records_every_rebalance_plan` 断言
   每条计划的 `target_weights` 都非空)。那个断言只在"空分 bar 根本不产出
   计划"时才成立;现在空目标本身就是一条有意义的记录("这一刻应当空仓")。
   改成断言每条都带时刻 + 确实产出过非空权重。

### 2. 模拟盘强平不进盈亏归因,面板给出错误答案

**Description:** `AccountAttribution` 加第四项 `liquidation_loss`,数据源是
`liquidation_events` 而不是 `fills`;空状态判据也要看它。

**Acceptance criteria:**
- [x] 强平损失进入 `net` 与 `dominant_cost`,符号约定与回测报告一致
- [x] 数据源与另外三项互不重叠(实盘强平走 fills,模拟盘走事件表)
- [x] 为 0 时不显示那一行,也不凭空多一个"拖累"
- [x] 一笔成交都没有、只被强平过的账户不能显示成"什么都没发生"

**Verification:**
- [x] 真实 API 实测账户 50:**改前 `net: -0.45` / `dominant_cost: "fees"`,
      改后 `net: -598.55` / `dominant_cost: "liquidation"`**,与
      `liquidation_events` 里的 598.10142500 逐位吻合
- [x] 四道防护各自还原都会失败(net 不减 / dominant 不含 / 不渲染那一行 /
      空状态只看成交)

**实测发现:**

1. **后果不是"少一项"而是给出错误答案,还是自洽的错误答案。** 面板会说
   "手续费是主要拖累",用户照着它去调手续费假设,而真正发生的是账户被
   强平清掉了 —— 差约 1300 倍。

2. **根因是两个数据源。** `PaperTradingEngine._check_liquidation` 只写
   `liquidation_events`、不写 `Fill` 行,而归因完全建立在 fills 上。
   实盘不同:交易所强平以普通成交进 fills,已计入 `price_pnl`。两条路径
   分开取,不重复计数——原来代码里那段注释只论证了实盘那一半。

3. **空状态也有同一个洞。** 前端 `by_symbol.length === 0` 就显示"这段时间
   没有成交",而一个被强平清仓、期间没有别的成交的账户会正好落进这里——
   它刚亏掉几百块,界面说什么都没发生。

**Scope:** M

## 参数扫描的邻域稳健性

**Description:** `frontend/src/backtest/sweepGrid.ts` 加 `neighbourhoods()` 与
`sortByWorstNeighbour()`(纯函数);`SweepResults.tsx` 加「邻域最差」列与
「按邻域最差排序」开关。**不碰后端** —— 数据早就全在 `sweep.points` 里。

**Acceptance criteria:**
- [x] 每格显示"挪一格之后还剩多少",以及有几个邻居
- [x] 邻居按各轴 ±1 取,不含对角线
- [x] 跑失败/没跑完的格不参与任何一格的邻域统计
- [x] 默认仍按自身指标排序,不悄悄改变既有行为
- [x] 「越小越好」的指标(最大回撤)排序方向跟着反过来

**Verification:**
- [x] **用户库里真实的 2×3 扫描,结论完全翻转**:按自身夏普排,
      `lookback=40, top_n=1` 以 **0.8142** 遥遥领先(次名 0.29);
      按邻域最差排,它**直接垫底**,因为挪一格掉到 **−0.9398**。
      新的第一名 `lookback=60, top_n=1` 自身只有 0.2848,但邻域最差 **+0.2908**
      —— 全网格唯一一个邻域全为正的格子。
- [x] 三道防护各自还原都会失败(开关不生效 / 不收集邻居值 / 取最好而非最差)

**实测发现:**

1. **判据取"邻居里最差的"而不是邻居均值。** 均值会被一个很好的邻居把一个
   很差的邻居盖过去,而"最差的邻居有多差"正是这个参数掉进坑里的下界。

2. **边缘格是一个真实的解读陷阱,而且我自己算错过两次。** 网格边缘的格只有
   一个邻居,只要那个邻居不错就能排到最前,而内部格要两个邻居都不错才行。
   **判据本身不替用户加权**(那是凭空发明一个权重),但 `neighbourCount`
   必须暴露出来、界面上要显示。为此专门写了一条测试钉住这个行为,免得
   后来的人把它当 bug"修掉"。

3. **写测试时两次把期望值算错**,都是被边缘效应绊倒。第二次改成断言
   **相对次序**(高原排在尖峰前面)而不是绝对名次——绝对名次会被边缘格
   继承尖峰高值这件事打乱,而那不是判据出错。

4. 组件测试的假数据一开始只给了 `sharpe`,整张表直接崩——表格渲染的是
   `SWEEP_SORT_METRICS` **全部**列,不只是当前排序那一个。

**Scope:** S

## 基准从「一条线」变成可比的数字

**Description:** `frontend/src/backtest/curveMetrics.ts`(纯函数,口径照抄后端
`compute_report`)+ `benchmark.ts::benchmarkEquityCurve`(保留时间戳)+
`PerformanceCards` 每张卡下面加一行基准值。**不碰后端**。

**Acceptance criteria:**
- [x] 口径与后端逐条一致(有一条测试直接验证)
- [x] 只在有可比基准的四项上显示(换手率/手续费没有基准可比)
- [x] 取不到基准时一个都不显示,不用 0 冒充
- [x] 不传 benchmark 时行为与这个功能加入之前完全一样
- [x] 与 `EquityChart` 共用同一个 queryKey,不多拉一遍 K 线

**Verification:**
- [x] **决定性的一条:拿真实回测 #27 自己的权益曲线跑这个前端函数,
      四个指标必须复现后端报告的数字。** fixture 的 expected 由后端
      `metrics.py` 的函数直接算出,不是手编也不是前端算的。
- [x] 浏览器实测回测 #27 —— **策略 −16.25% / 夏普 −0.3191 / 回撤 37.79%;
      持有 BTC −28.35% / 夏普 −1.0142 / 回撤 40.28%**。它在每一个维度上
      都跑赢了买入持有。
- [x] 四道防护各自还原都会失败(年化常量 / 标准差 ddof / 负权益记 0 / 不渲染)

**实测发现:**

1. **这条测试当场抓出一个口径差异。** 我按"更正确"写了 365.25 天,而后端
   `SECONDS_PER_YEAR = 365 * 24 * 3600`。总收益、夏普、回撤三项都对得上,
   唯独年化差到第四位小数(−0.249203 vs −0.249056)。**"哪个更对"在这里是
   错的问题**:两个数要摆在一起比,口径一致比口径精确重要。改成照抄后端。
   还原成 365.25 之后那条测试立刻变红——这正是它存在的意义。

2. **它也抓得住 `ddof`。** 把样本标准差改成总体标准差(后端是
   `np.std(excess, ddof=1)`),同一条测试同样变红。这种差异肉眼看不出来,
   却会让夏普系统性偏高。

3. **这个功能立刻改写了我自己之前的一次汇报。** 我在"多周期视图"那一节里
   把 #27 的 −16.25% / 夏普 −0.32 当成"策略不行"报给用户;加上基准才看到
   同期持有 BTC 是 −28.35% / 夏普 −1.01。**没有基准的绝对指标决定不了任何
   事**,而我自己就是那个被它误导的人。

4. fixture 第一版取了曲线**前 400 个点**,结果是预热期、权益恒定、标准差为 0,
   直接除零。改成均匀抽稀覆盖整段行情(388 点,34.5 KB;第一版 409 KB)。
   抽稀后采样间隔变成 14 小时,顺带也验证了"年化倍数从时间戳自己推"这条。

5. 基准标的仍然是写死的 BTC。资金费率套利这类策略的合理基准根本不是 BTC
   —— 把它做成回测配置的一个字段是下一步,但在那之前至少让卡片上写清楚
   现在比的是谁(`BENCHMARK_LABEL = "持有 BTC"`)。

**Scope:** M

---

## 成本敏感性扫描:让扫描的轴不只是策略参数

**Problem:** 参数扫描一直只能扫策略参数。可"这条曲线在多大的滑点下还活着"
是研究里更常问的一句——回测里 5bp 和 20bp 的差别,往往比任何一个策略参数的
差别都大,而现在要看这个只能手动一次次改配置、建一堆互相看不出关系的回测。

**Plan:** 新增 `SweepCreate.cost_grid`,与 `grid` 做笛卡尔积。后端
`app/services/sweep_grid.py` 加 `COST_AXES` 白名单(`slippage.bps` /
`slippage.impact_bps_at_full_bar` / `fee.taker_fee` / `fee.maker_fee`)、
`expand_cost_grid()`、`apply_cost_point()`;`create_sweep` 双层循环,格点数按
**乘积**校验上限;点位端点把 `cost_point` 并进 `params` 回给前端。前端
`sweepGrid.ts` 对称加 `COST_AXES`/`summarizeCostGrid()`,`validateGrid` 同样
按乘积校验,表单里加四个成本轴输入框。

**Acceptance criteria:**
- [x] `cost_grid` 省略时行为与这个功能加入之前逐字节一致(空网格 → `[{}]`
      一个空操作格点,而不是"跳过循环")
- [x] `apply_cost_point` 复制配置字典,绝不原地改传进来的那份——同一次扫描
      里几十个格点共用调用方的那一个 dict,改了就是串味
- [x] 只认白名单里的轴;未知键在 schema 层就被拒
- [x] 格点数上限按 `策略组合 × 成本档` 的乘积算,不是分别算
- [x] 成本轴自动变成结果表的一列(表格代码零改动)

**Verification:**
- [x] 后端 `tests/test_cost_sweep.py`(12)+ `TestCostSweep`(5,过真实
      Postgres,断言落库的 `slippage_config` 本身而不是记录的 `params`)
- [x] 前端 `sweepGrid.test.ts` 成本网格一组;全前端 688 passed / 70 files
- [x] `mypy --strict` 干净,`ruff check .` 干净
- [x] **真实数据实测**(扫描 #2,滑点 0/5/10/20/40 bp):总收益
      −39.87% / −43.62% / −47.11% / −53.46% / −63.99%
- [x] 浏览器实测:成本轴自己长成表格的一列;表单显示"将展开成 6 次回测
      (2 个参数组合 × 3 个成本档)"

**实测发现:**

1. **每 10bp 滑点约吃掉 7 个百分点的总收益,而且是线性的。** 这个斜率是这次
   改动真正的产出:它把"这条曲线经得起多差的成交"从一个感觉变成一个数。同一
   条策略在 0bp 下 −39.87%、40bp 下 −63.99%,而这两个数此前在系统里根本没法
   放在同一张表里比。

2. **第一版 API 测试是假绿的。** 它断言的是记录下来的 `params` 里有
   `cost_point`——而那份 `params` 正是我自己写进去的,等于自己验自己。把
   `apply_cost_point` 整个短路掉,测试照样通过。改成断言落库的
   `slippage_config`(引擎真正读的那份)之后,短路立刻变红。

3. 结果表零改动就把成本轴显示出来了,是因为它一直是照 `params` 的键渲染列的
   ——把成本值并进 `params` 这一句,比在表格里加一套并行的"成本列"便宜得多。

**Scope:** M

---

## 多窗口样本外:把"最高的夏普是多少"换成"最差的一段是多少"

**Problem:** 参数扫描给的是"哪组参数最好",而在一整段历史上挑出来的冠军,
恰恰最可能只是最会背这段历史的那一个。系统此前没有任何一处能问出
"这条曲线是真的稳,还是某一段行情替它扛了"。

**Plan:** `SweepCreate.window_count`(默认 1),把 `[start, end]` 等分成 N 段
**互不重叠**的窗口,与 `grid`/`cost_grid` 一起做笛卡尔积,每段用自己的区间落
库。前端在有窗口轴时默认切到「样本外视图」:一行一组参数,逐窗口一列,外加
**最差窗口 / 最好窗口 / 几段为正**,排序只认最差窗口。

**Acceptance criteria:**
- [x] `window_count=1` 与这个功能加入之前逐字节一致(没有窗口列、`params`
      里不多键、区间不变)
- [x] 相邻两段**不共用边界那根 bar**(`load_klines` 两端都是闭区间)
- [x] 除法余数只落在最后一段,不沿着窗口一路攒
- [x] 格点上限按 `参数 × 成本 × 窗口` 的乘积算
- [x] 与策略参数同名(`window`)时整批拒绝,不静默覆盖那一列
- [x] `neighbourhoods` 不沿窗口轴迈步,但窗口仍进坐标
- [x] 有窗口轴时逐格表**不给任何一格标绿**

**Verification:**
- [x] 后端 `tests/test_sweep_windows.py`(15,纯函数)+ `TestWindowSweep`
      (7,过真实 Postgres,直接断言落库的 `start`/`end`)
- [x] 前端 `sweepGrid.test.ts` 一组 + `SweepResults.test.tsx` 6 条
- [x] 全量:后端 1948 passed,前端 703 passed;`mypy --strict` / `ruff` 干净
- [x] 六道防护逐一还原都会失败(边界退让 / 预热长度 / 每段自己的区间 /
      上限乘积 / 不沿窗口迈步 / 不标绿)
- [x] **真实数据实测**(扫描 #3,BTC+ETH 动量轮动,2025-06-16→2026-08-17
      切三段,lookback ∈ {20,60,120})
- [x] 浏览器实测:默认进样本外视图,开关能来回切

**实测发现:**

1. **两种排法在真实数据上恰好完全颠倒。**

   | lookback | 最好窗口 | 最差窗口 |
   |---|---|---|
   | 20 | 0.1010 | −2.7518 |
   | 60 | **1.0728** | **−3.4891** |
   | 120 | 0.9154 | −2.7484 |

   按最好窗口排:60 → 120 → 20;按最差窗口排:120 → 20 → **60**。
   **`lookback=60` 同时是第一名和最后一名。** 它在第一段里 +17.24% / 夏普
   1.07,是全场最亮的一格——而它最差的一段是 −55.22%,也是全场最差。
   这正是这个功能存在的全部理由,而且不需要构造数据就出现了。

2. **一个更硬的结论顺带掉出来:三组参数在第二段全是 −48% 到 −55%。**
   没有哪个参数救得了那段行情。这是策略层面的事实,单看整段的一个数字
   永远看不到——整段回测会把它摊平成一个中庸的负数。

3. **第一版的"预热长度"校验弄红了四个既有测试。** 那条约束是"切开"带来的
   (每段都要重新预热),但我让它对 `count == 1` 也生效,于是它借着新功能
   给旧路径加了一条新门槛,把此前一直能跑的短区间回测拒掉了。**默认值必须
   什么都不改**,这条规则在"新校验"上和在"新行为"上一样成立。

4. **标签只截到日期时,相邻两段显示成 `…→11-05` / `11-05→…`,看起来像重叠**
   ——而不重叠正是这个功能的全部卖点。真实边界是 07:00 与 08:00(差一根
   bar)。把小时显示出来,表自己就证明了这件事。

5. **`neighbourhoods` 会把相邻时间窗口当成参数邻居。** 「邻域最差」问的是
   "参数挪一格还剩多少",沿时间挪一格是另一个问题。不修的话这一列对每一行
   都是错的,而表面完全看不出来。修法是:窗口进坐标(否则不同窗口的同一组
   参数撞成一格),但不沿它迈步。

6. **逐格表原本会把 `lookback=60 / 窗口 1/3` 标成绿色的"最好一格"。**
   一格 =(一组参数, 某一段行情),把其中一格标绿等于说"这组参数在它表现
   最好的那段历史上最好"——那就是过拟合本身。绿色不只是排序,是一句断言。

7. **我为这条写的第一版测试是假绿的。** 它停在默认的"总收益"上,而 fixture
   里每个点的 `total_return` 都是 "0" —— 全场并列,`bestPointRunId` 本来就
   返回 null。对着去掉防护的版本照样通过。换到夏普之后才真正测得出。

**Scope:** L

---

## 强平价对着 Gate.io 官方算例逐位核对 —— 全项目第一个外部基准

**Problem:** 强平价是全系统最安全关键的数字,而它此前只被**内部**交叉验证过
(代数解 vs 二分法)。两条路径都是我写的:它们一起错的概率不高,但对"口径"
这件事完全没有发言权——如果我对"权益要不要覆盖平仓手续费"的理解整个是错的,
两条路径会一致地错下去。todo.md 里"官方计算器对账做不了"那条注记也已经过期。

**Plan:** 用 Gate.io 帮助中心那份文档里**它自己给出的算例**当基准:输入和答案
都是对方的,我这边只把同一组输入喂进真实的 `liquidation_price()`。

**Acceptance criteria:**
- [x] 走产品真实的求解器(过分档、回代检验那一整套),不是重抄一遍代数
- [x] 两个算例(BTC 逐仓 / ETH 全仓),不同合约、不同 MMR、不同数量级
- [x] 判据只比到官方**印出来那一位**,不假装对方给了更多有效数字
- [x] 有一条测试证明这个算例**分辨得出**两种口径

**Verification:**
- [x] 2026-08-31 用真实浏览器直接读取官方原文(页面标注更新于 2025-08-19 UTC),
      拿到两个完整算例
- [x] BTC 逐仓多头:官方 `(60415−79.73722738/0.0001/131)/[1−(0.004+0.00075)]
      = 54587.4`;**我们的求解器给 54587.47927618…**
- [x] ETH 全仓:官方 112.64;我们 112.6395…
- [x] `tests/test_kernel_liquidation.py::TestGateOfficialWorkedExamples`(3 条)

**实测发现:**

1. **求解器与官方公式重合到 3.7×10⁻²⁴。** 那 0.079 的差是**页面自己截断**
   造成的:精确值 54587.479…,页面印 `54587.4`(四舍五入会印 54587.5)。
   而同一份文档的 ETH 算例又是**四舍五入**的(112.6395… → 112.64)——
   两个算例的显示惯例不一致。所以判据取"落在印出来那一位的一个 ulp 内",
   在两种惯例下都成立。第一版写死 `< 0.05` 当场变红,红得有道理。

2. **这个算例分辨得出口径:两种算法差 41.11 USDT**,是页面显示精度(0.1)的
   411 倍。不存在"怎么算都差不多"。

3. **⚠️ 但产品里没有任何一个账户用着正确的值。** 查库:`accounts` 表里
   8 个模拟盘 + 14 个实盘账户(含 6 个 gateio)的 `liquidation_fee_rate`
   **全是 0**。也就是说 Gate.io 实盘账户此刻算出来的强平价比 Gate 自己的
   低 41 个点(上例:我们 54546.37,Gate 54587.48)。

   **误差方向是低估风险**:价格跌到 54587 时 Gate 已经强平了,而我们的系统
   还认为距离强平有 41 个点。这不是求解器的 bug——正确取值早就写在
   `liquidation_fee_rate` 的字段文档里了,只是从来没有人(也没有任何代码)
   真的去设它。**"文档里写清楚了"和"系统里是对的"是两回事**,这一条正是
   外部基准才照得出来的东西:内部交叉验证两条路径都用同一个默认值 0,
   永远不会发现这件事。

**Scope:** S(验证本身);**遗留的取值接线是一个独立决定,未擅自改**

---

## 强平预留费率按交易所推导(接上一条查出来的缺口)

**Problem:** 上一条查出:库里 22 个账户的 `liquidation_fee_rate` 全是 0,其中
6 个是 gateio 实盘。正确取值早就写在字段文档里,但从来没有代码去读它——
Gate.io 实盘账户算出的强平价比 Gate 自己的低 41 个点,**方向是低估风险**。

**Plan:** 新增 `app/services/liquidation_fee.py::effective_liquidation_fee_rate`,
在构造 `InstrumentSpec` 的三个调用点(paper_engine ×2、live_engine ×1)统一
调它,而不是在每处加一个分支。

**为什么这不违反"不替用户猜手续费":** 那条原则对回测/模拟盘完全成立——
那里的费率是**建模选择**。实盘不是:账户已经绑定了一家具体交易所,强平价
在实盘里是**对"对方会在哪个价位把我平掉"的预测**,预测错了不叫口径不同,
叫算错了。属于 AD-2「交易所差异是数据不是内核常数」。

**Acceptance criteria:**
- [x] 只对 `AccountMode.LIVE` 推导;回测/模拟盘逐字节不变
- [x] 只对**查证过官方公式**的交易所推导(目前只有 gateio);binance/bybit/
      okx/未设 一律留 0
- [x] 跟随账户自己的 taker 费率,不是写死 0.00075(费率由账户等级决定)
- [x] 显式设过非 0 值时以用户填的为准
- [x] 负 taker 费率钳到 0(负预留会把强平价推远 = 往低估风险的方向错)
- [x] 推导发生在构造 spec 的边界上,**不改库**(账户行仍是 0)

**Verification:**
- [x] `tests/test_liquidation_fee_policy.py`(10)+ `test_live_engine.py::
      TestLiquidationFeeReserveReachesTheSpec`(1,过真实 Postgres)
- [x] 四道防护逐一还原都会失败(只对 LIVE / 交易所白名单 / 负费率钳制 /
      引擎接线)

**实测发现:**

1. **单写策略函数是不够的,必须有一条"接线测试"。** 把 `live_engine` 改回
   直接读原始列值,`test_liquidation_fee_policy.py` 那 10 条**全绿**——因为
   它们只验策略函数自己。而"策略算对了但没接到引擎上"正是这个缺口原本存在
   了很久的确切形态:正确取值一直写在字段文档里,只是没有代码去读它。
   接线测试是唯一照得出这件事的东西。

2. **`0` 与"没设过"分不开,这个代价如实记着。** 列的默认值就是 0,至今没有
   账户设过它,所以对 LIVE 账户把 0 读作"没设过"是唯一说得通的解释。代价:
   Gate.io 实盘用户如果真心想要不预留的口径,填 0 达不到目的——但那个口径
   对 Gate.io 本来就是错的(不匹配交易所自己的行为),所以可以接受。

3. **改动范围为零风险的原因是先查了库**:6 个 gateio 实盘账户当前**一个持仓
   都没有**(所有未平仓位都在模拟盘账户上,而模拟盘不绑交易所)。所以这次
   改动不动到任何现有数字,纯粹是向前生效的。

**Scope:** S

**追加(同一天):接线之后,API 报告的值和引擎用的值分叉了。**

推导发生在构造 spec 的边界上,而 `AccountOut`/`LiveAccountOut` 照实回列里的
0 —— 于是一个 gateio 实盘账户在 API 上显示 `liquidation_fee_rate: 0`,而强平价
是按 0.00075 算的。**一个叫 `liquidation_fee_rate` 的字段不等于系统正在用的
那个费率,这个字段就是错的。**

实测(账户 55,gateio 实盘):API 报 `0E-10`,`effective_liquidation_fee_rate`
返回 `0.0007500000`。bybit/okx 账户两边都是 0,一致。

这个项目在"同一个数在同一屏上有两种值"上栽过一次(盈亏归因面板表头写
"正=成本"却显示负数)。改成两处响应都回推导后的值,并补两条测试:gateio
必须回 0.00075、binance 必须仍回 0(没查证过的口径不能套到别人家头上)。
两条各自还原都会失败。

---

## 回测数据覆盖率:"你以为测了两年半,实际只测了一年二个月"

**Problem:** 数据完整性审计查出来的。库里 11 个合约的 K 线历史**远短于它们的
上市时间**:BTC 上市 2019-09-08,库里最早的 1h bar 是 2025-06-15,差 2107 天。
而回测遇到这种情况既不报错也不提示——它照跑、照给年化收益。

**实测(改动前,回测 #92):** 请求 2024-01-01 → 2026-08-17(959 天),权益
曲线实际是 2025-06-15 → 2026-08-17(428 天)。**请求区间的 55% 从未被模拟**,
降级清单里只有一条关于冲击成本的注记,一个字都没提这件事。而 API 响应里
`start` 仍然写着 2024-01-01,任何按它显示"回测区间"的界面都在说谎。

**Plan:** 新增 `app/services/coverage.py`(纯函数),在 worker 里 `engine.run()`
之后把注记**插到降级清单最前面**——其余几条说的是"成交假设有多乐观",这条
说的是"你以为测了的那段根本没测",后者更根本。

**关键区分:缺数据 ≠ 合约还没上市。** `listed_at` 晚于请求起点的合约,在起点
那天本来就不存在,没有它的 bar 是**正确的 point-in-time 行为**。把这种也报成
降级,清单就会在几乎每个含新标的的回测上多一条噪声——而降级清单一旦被当成
噪声,真正重要的那几条也就没人看了。

**Acceptance criteria:**
- [x] 数据完整时一条注记都不发
- [x] 上市晚于起点的合约不报(库里 AKE/WLFI/BEAT 等首根 bar 与 `listed_at` 同日)
- [x] 一天以内的出入不报(交易所对"上市时刻"的定义本就有几小时差异)
- [x] `listed_at` 缺失时退回按请求起点判定,不静默放行
- [x] 整段覆盖率按**最早**有数据的标的算(引擎时间轴从第一根 bar 开始)
- [x] 半路进池的标的单独一条(轮动/选股的可选集会因数据不全而变化)

**Verification:**
- [x] `tests/test_coverage_notes.py`(8)
- [x] 三道防护逐一还原都会失败(listed_at 判定 / 最早 vs 最晚 / 一天容差)
- [x] **真实回测实测**:
      * #93(BTC+SOL,2024-01-01 起):两条注记都发出,**55% 与手算吻合**,
        SOL 被正确识别为 2025-06-26 才进池
      * #94(区间完全落在数据内):**0 条**
      * #95(含 2025-09-26 才上市的 AKE,区间从 2025-07-01 起):**0 条**
        —— AKE 前三个月确实没数据,但那是合约还不存在,不是缺口

**实测发现:**

1. **数据本身没有洞。** 先查了 gap:按 (exchange, symbol) 分组,每一条序列的
   `count(*)` 与时间跨度推出的期望根数**完全相等**,一个缺口都没有。问题不是
   数据有洞,是**历史被截断**——10 个合约恰好各有 10000 根,那是抓取上限的
   数字,不是自然边界。

2. **我自己的第一版查询差点报出一个假 bug。** 按 `symbol` 分组时 BTC/ETH 显示
   20287 根、期望 10284 根,看着像重复行;实际是这两个标的**在两个交易所都有**,
   而我没有按 exchange 分组。

3. **第一版实现的第二条注记永远发不出来。** 整段覆盖率我按"最晚开始的标的"
   算,然后又去筛"谁比它还晚"——那是空集,恒为空。测试当场抓住。改成按最早
   的算之后才对,而且这也才与实测的权益曲线起点吻合。

**Scope:** M

**追加:后端说了,但界面上没人看得见。**

覆盖率注记进了降级清单,而降级清单在前端是 `PerformanceCards` 里一个**默认
折叠**的 `<details>`。"你请求的区间有 55% 没被回测"和"滑点设为 0"并列摆在
同一个折叠框里,是把一条改变全部指标含义的事实当成了脚注。

更根本的问题:**结果页此前根本不显示任何区间。** 一个 −40.37% / 年化 −35.71%
的结果摆在那里,读的人只能拿自己当初填过的日期去理解它。

改法不是"加个警告",是**把区间显示出来,而且显示真正跑过的那个**——与后端把
`liquidation_fee_rate` 的响应改成回实际生效值是同一条道理:报告系统真正做了
什么,不是它被要求做什么。区间吻合时(绝大多数情况)就是平淡的一行
`区间 2025-07-01 → 2026-08-17`,不制造噪声;不吻合时整行标红并写出差多少天。

- [x] `resultData.ts::simulatedPeriod`(6 条测试)+ `BacktestResults` 区间行(2 条)
- [x] 两道防护还原都会失败(去掉区间行 / 永不报差异)
- [x] 浏览器实测 #92:红色一行"前 532 天没有数据,没有被回测过"就在总收益上方
- [x] 浏览器实测 #94(区间落在数据内):平淡的一行,无警告
- [x] **顺带一个好性质:它是从权益曲线算的,所以对改动之前跑的旧回测同样生效**
      —— #92 是在后端注记上线之前跑的,区间行照样正确

前端 711 passed。

---

## 资金费数据缺失:比 K 线缺失更隐蔽的一种失真

**Problem:** 沿着上一条的覆盖率视角往下查资金费,结果比 K 线那次严重得多:

| 情况 | 合约数 |
|---|---|
| 资金费行数 = **0** | 10 个 gateio 合约(LINK/BTW/XRP/BEAT/WLD/BNB/DOGE/H/ADA/ACE) |
| 只有 **1** 行(全在 2026-02-18,像是一次性测试插入) | 4 个(WLFI/CYS/HYPE/AKE) |
| 有数据但覆盖不全 | gateio BTC/ETH(K 线 2025-06-15 起,资金费 2026-02-07 起) |
| 完整 | 只有 binance BTC/ETH |

**为什么这比 K 线缺失更危险:** K 线缺了,那段时间根本没被模拟,权益曲线自己
会短一截,前一条的区间行就能看出来;**资金费缺了,那段时间照常模拟,只是把
一项真实成本当成了 0——输出里没有任何东西会露馅。**

**实测(改动前,回测 #96):** ADA 跑 2025-07-01 → 2026-08-17,换手率 1.37
(确实一直持仓),`资金费支出 0 / 收入 0`,降级清单里只有一条关于冲击成本的
注记。永续合约持仓一年多、资金费一分没付,而结果看起来完全正常。

**Plan:** `services/coverage.py` 加 `FundingCoverage` / `funding_coverage_notes`。
分母是**实际被模拟的那段区间**(首末 bar)而不是请求区间——没有 bar 的时段
本来就不会产生持仓,那里缺资金费不构成失真。

**Acceptance criteria:**
- [x] 说出"本应有多少次结算",而不只是"没有数据"
- [x] 部分覆盖报百分比
- [x] 覆盖到 90% 以上不报(交易所偶尔漏播一两次是正常的)
- [x] 区间短到放不下一次结算时不报
- [x] 按标的名排序,清单顺序稳定

**Verification:**
- [x] `tests/test_coverage_notes.py::TestFundingCoverage`(7)
- [x] 三道防护逐一还原都会失败
- [x] **真实回测对照(同一份配置,改动前后):**
      * #96(改动前,ADA)→ 资金费 0,**无任何提示**
      * #97(改动后,ADA)→ 资金费 0,注记:"**没有任何资金费数据**
        (按 8 小时一次估算,本应有约 **1236** 次结算)"
      * #100(gateio BTC 2026-02-10→08-11,资金费覆盖满)→ 真实收取
        支出 1372.57 / 收入 831.94,**0 条注记**

**实测发现:**

1. **量级不小。** #100 那半年里资金费净支出 540(初始资金 10 万)。ADA 那次
   13.5 个月的同类成本被整个记成了 0。

2. **顺带撞出一个无关的既有数据缺口:两个 binance 合约的维持保证金档位一个
   都没有**(`margin_tiers` 表里 0 行),任何碰 binance 的回测直接抛
   `MissingMarginTiersError` 失败。gateio 的 CXMT 同样缺。**但这个缺口是
   「响亮」的**——回测整个失败,不会给出一个看起来正常的错数字,危险性比
   资金费那个低一个量级。如实记在这里,没有顺手改。

**Scope:** M

---

## 资金费为什么会缺:回填器有个静默 bug,而且是"报告显示成功"的那种

**Problem:** 上一条只做了披露(缺了就说出来)。往下追一步问"为什么会缺",
答案不是"交易所没有",而是**我们的回填器取不到**——直接问 Gate.io 同一个
合约同一段时间,它返回 90 行;而 `backfill` 命令的报告写着
`funding_rate: 拉取 0 / 新增 0`,并且整行标着 **✓ 成功**。

**根因(一个变量被当成两种含义):** `_step()` 对资金费率返回 **1 秒**,这是
刻意的**游标推进量**(资金费按合约 1h/4h/8h 不等,没有固定周期)。但分页
循环里有两处把它当成了**点间距**:

1. "交易所是不是跳过了窗口开头"的判据 `batch[0] > cursor + step` —— 容差
   1 秒。而从任意时刻起算,下一次结算本来就可能在几小时之后,于是这条
   补救路径对资金费率**几乎每次都误触发**。
2. 误判之后收窄的窗口宽度 `len(batch) * step` —— 90 条就是 **90 秒**。
   这么窄的窗口里一次结算都没有,每页都空,分页当场结束、返回 0 行。

**Fix:** 新增 `_observed_spacing(batch, fallback)` —— **从交易所刚刚返回的
那一页里量间距,不从配置里猜**。判据的容差和窗口宽度都改用它。

**Verification:**
- [x] `TestFundingRatePagingOnFixedSlots`(2 条回归测试)。假适配器改成
      **只在固定 8 小时刻度上结算**——此前所有资金费测试的假适配器都是
      "从你给的 since 那一刻开始返回",而现实不是这样,**这正是 bug 藏身
      的地方**
- [x] 还原成 `step` 两条都失败
- [x] **真实回填实测:** 同一条命令,修复前 `拉取 0 / 新增 0`,修复后
      `拉取 540 / 新增 540`
- [x] 全库回填:16 个 gateio 合约,现在**每一个有 K 线的合约都有资金费数据**
      (此前 10 个是 0、4 个只有 1 行)

**顺带修掉一个我自己刚引入的假警报源:**

回填完之后对账发现 `instruments.funding_interval_hours` **靠不住**:
CXMT 存 1 小时、实际约 4.64;ACE 存 4 小时、实际约 6.44(Gate.io 对部分合约
动态调整结算频率)。上一条的注记拿这个值当分母算"本应有多少次结算",会把
一个数据其实是全的合约报成"只覆盖了 25%"。**降级清单里的假警报比没有警报
更糟**——它会让人开始忽略这一整栏。

改成:**有数据就从数据里量间距,一条都没有时才退回配置值**(那种情况没得量,
所以注记的措辞本来就是"按 N 小时一次**估算**";估歪了也不影响结论,0 就是 0)。

**端到端实测(同一个策略、同一个标的):**

| 回测 | 资金费 | 注记 |
|---|---|---|
| #96 修复前 | 0 / 0 | **无 —— 静默** |
| #97 加注记后 | 0 / 0 | 报出来了 |
| #101 回填后 | **支出 1852.78 / 收入 1079.32** | 无(数据全了) |

净成本 773 USDT / 10 万本金 / 5.5 个月 ≈ **1.4% 的资金**,此前一直记成 0。

**留下的边界(交易所限制,不是我们的 bug):** Gate.io 的资金费历史接口只给
**最近 180 天**,K 线只给**最近 10000 根**。所以更早的历史无法回填,回填报告
会明确标出实际起点。这是数据源的硬限制。

**Scope:** M

---

## 回填报告要能自己喊出「一条都没拉到」—— 上一个 bug 的元层面修复

**Problem:** 上一条那个分页 bug 之所以能存在很久,不是因为它难修,是因为
**报告说一切正常**。回填报告只区分「抛了异常」和「没抛异常」:前者 ✗,后者
一律 ✓,哪怕那一行写的是 `拉取 0 / 新增 0`。资金费率整整半年一行都没取到,
每次回填都显示 ✓ 成功,直到有人手工去问交易所才发现。

**对照组就在同一份报告里:** 保证金档位拉取失败时,报告会打出一整块显眼的
⚠️,写明"行情数据有,但**回测中不可用**"。同一份报告对「失败」很负责,对
「成功但什么都没拿到」完全无感。

**Plan:** `DatasetResult.fetched_nothing_over(window)` + `BackfillReport.
empty_datasets`,在报告里单列一块,理由与 `tier_errors` 一样:它不是错误,
但几乎总意味着出了问题。

**Acceptance criteria:**
- [x] 判据是 **`拉取 0`,不是 `新增 0`** —— 重复回填时 `新增 0` 是幂等的正常
      表现(实测 ADA 第二次:拉取 4,317 / 新增 0),把它报出来会让这条警告
      立刻变成噪声
- [x] 区间短于一天时不报(刚上市的合约、只请求几小时的窗口,拉到 0 是正常的)
- [x] 正常回填不报

**Verification:**
- [x] `TestEmptyDatasetsAreCalledOut`(4)

**实测发现 / 这条能力的边界:**

1. **它抓得住的是"一条都没有",抓不住"取了一部分就停了"。** 把分页 bug 放
   回去、对真实交易所重跑 XRP,报告是 `funding_rate: 拉取 90 / 新增 0` ——
   因为前几页成功了、收窄窗口之后才卡死,`拉取` 不是 0,这条警告**不会**触发。
   而最初 ADA 那次(资金费表是空的)报告是 `拉取 0 / 新增 0`,这条会触发。

   所以如实说:**这是最坏情况的兜底,不是分页正确性的完整保证。** 部分缺失
   由另一层兜着——回测里的资金费/K 线覆盖率注记是在**使用时**发现缺口的,
   两层各管一段。

2. 写测试时踩了两个假适配器的坑,都是"测试测的是假货的行为而不是真实行为":
   * 幂等那条用同一个 `FakeAdapter` 跑两次,而它记着翻页状态,第二次直接
     返回空 —— 真交易所会把同一批再给一遍。换成两个全新实例。
   * 短窗口那条用了写死的 `NOW` 常量,而窗口宽度是拿**本次回填开始的真实
     时刻**减起点算的,两者差了几十天,窗口根本不短。

**Scope:** S

---

## 用交叉验证去**判定**离群点,而不是把它们留给人工

**背景:先跑了一次从没跑过的 `quality` 命令,结果是一张干净的体检单:**
BTC/ETH 1h 各 10,612 根,完整度 **100.0000%**,零缺口零确定性错误;跨交易所
比对 10,612 个点,价差中位 **0.0061% / 0.0073%**,最大 0.15% / 0.86%,超过
1% 阈值的 **0 处**。上一轮回填之后的价格数据是干净的,这是一条阴性结论。

**Problem:** 但报告里还挂着"待审阅 5 条 / 9 条(统计离群,未必是错误)"。
而**判定它们所需要的数据就在同一份报告里**:一边写着"跨所价差中位 0.006%",
一边写着"待审阅 14 条",两句从不说话。同一根 bar 在另一家也这么走,那是行情;
只有这一家这么走,那才是数据错误。

**一个报告如果对自己能判定的事说"请人工判断",人就会开始不看它。**

**Plan:** `resolve_outliers_against(outliers, klines, reference)`,在
`-x binance` 已经给了参照交易所时自动逐条判定;已确认为真实行情的从
`findings` 里摘掉,但**单独记住数量**并在报告里说出来——统计项凭空消失比
留着更让人不放心。

**Acceptance criteria:**
- [x] 判据是**收益率**不是价位(两家绝对价位可以差一截,涨跌幅应当一致)
- [x] 只有一家走出来的仍然留在待审阅 —— **那才是真正的候选错误**
- [x] 对方那个时刻没数据时留在待审阅,**「无从判断」不能当成「没问题」**
- [x] 报告说出"N 条已交叉确认",不让数字默默变小

**Verification:**
- [x] `TestResolveOutliersAgainstAnotherExchange`(4)
- [x] 两道防护还原都会失败(无条件确认 / 对方没数据时当成已确认)
- [x] **真实数据实测:14 条离群候选(BTC 5 + ETH 9)全部被 binance 确认为
      真实行情**,两家最大差 0.08 个百分点;其中 5 个时刻在 BTC 和 ETH 上
      同时出现——是全市场级别的行情。**零条数据错误。**
- [x] 改动后重跑同一条命令:待审阅那两行消失,换成"离群候选 N 条已用另一家
      交易所确认为真实行情"

**顺带记一条风险(不改代码):** 48 个已完成回测里有 **47 个是资金费回填之前
跑的**,其中 7 个资金费为 0。拿它们和新回测比较,会把**数据变化**当成策略
差异。补救办法是重跑,这是用户自己的决定;为 7 个本地开发回测建一套数据版本
系统不成比例。

**Scope:** S

---

## point-in-time 加载纪律:从"靠 review 守"变成一条会响的测试

**先说一条阴性结论:现有的架构守卫是真的有牙齿。** 项目里已有
`test_kernel_has_no_exchange_hardcoding.py` 静态扫描 AD-1(内核纯函数)与
AD-2(内核无交易所硬编码)。往 `app/engine/liquidation.py` 里逐条注入违规,
**8 种全部被拦下**:`import random` / `import asyncio` / `from sqlalchemy
import` / `datetime.now()` / `async def` / 魔数 28800 / 字符串 `'binance'` /
`import ccxt`。这一层不用动。

**Problem:** 但项目自己说过,还有一条**比策略逻辑里的未来函数更隐蔽**的风险
——服务层加载数据时漏掉右端界。`test_no_lookahead.py` 守的是**内核**那一层
(策略只能通过 `ctx.history` 看数据);可内核拿到什么数据是**服务层**决定的:
`load_klines` 少写一个 `end=`,喂进内核的那批 bar 里就已经含着未来,内核再纯
也没用。**这一层此前只靠人工 review。**

**审计结果:纪律当前是守住的**,决策路径(`auto_trading` / `factor_engine` /
`ml_training` / `worker`)全都带 `end=`。只有一处例外:

`worker.py` 加载回测资金费时写的是 `load_funding_rates(start=run.start)`,
右端在下一行用 Python 过滤 `[r for r in rates if r.funding_time <= run.end]`。
**功能上等价,但结构上不等价**——过滤那一行一旦被谁挪走或改写,回测就会看见
`run.end` 之后的资金费结算,而权益曲线看着完全正常。改成把边界写进查询。

**Plan:** 新增 `tests/test_point_in_time_loading.py`,AST 扫描全部 `app/`:
时间序列加载器的调用要么带 `end=`,要么在调用处写一行
`# point-in-time-exempt: <理由>`。

**用调用处的豁免注释,不用模块白名单**:白名单会腐烂,而且漏 `end=` 和
"这里确实该读全量"在代码上长得一模一样,唯一能区分的是当时的意图——意图只
有写的人知道,就该留在他写代码的那一行旁边。

**Acceptance criteria:**
- [x] 8 处合法豁免逐一写明理由(3 处图表接口、5 处数据质量审计)
- [x] 决策路径漏掉 `end=` 会失败
- [x] 扫描自己扫不到东西时要自己报警

**Verification:**
- [x] 自动调仓丢掉 `end=ts` → 失败(第 300 行)
- [x] 回测资金费丢掉 `end=run.end` → 失败(第 221 行)
- [x] 全量:后端 1994 passed

**实测发现:**

**我自己的哨兵第一版是瞎的。** `test_scan_finds_the_loaders_at_all` 断言的是
"总命中数 ≥ 10"。把 `load_klines`(用得最多的那个,12 处调用)在名单里拼错
一个字母,其余六个加起来仍然过线,**测试照样绿**——而 `load_klines` 的所有
调用从此不受任何检查。**一个只看总量的哨兵,正好在最重要的那一项上失明。**
改成逐个加载器检查:名单里的名字在 `app/` 里一次都没出现,就报出来。重放
同一个变异,这次被抓住了。

**Scope:** M

---

## 对四条铁律逐条做变异测试:三条完好,一条的"核心"其实是钝的

把上一条的方法用到底——**不是读测试写了什么,是往生产代码里注入违规,看它响不响。**

| 铁律 | 注入的违规 | 结果 |
|---|---|---|
| AD-1 内核纯函数 | `import random` / `asyncio` / `sqlalchemy` / `datetime.now()` / `async def` | **5/5 被拦** |
| AD-2 内核无交易所常量 | 魔数 28800 / 字符串 `'binance'` / `import ccxt` | **3/3 被拦** |
| AD-4 成交时序 | 让订单在**提交的那根 bar 上**就成交 | **101 个测试失败** |
| AD-4 历史截断 | `ctx.history()` 多看一根(真实的未来函数) | 6 个失败 —— **但抓住它的全是结构性断言** |

**最后一条是这次的发现。** `test_no_lookahead.py` 的模块文档把收益对照实验
称作"本文件的核心",并说只做结构性断言是"这类防护最常见的自欺形式"。实测
恰好相反:注入一根货真价实的未来函数之后,**收益对照那三条全部照常通过**,
抓住它的是 `history[-1] 必须恰好是当根收盘价` 这类结构性断言。

**为什么会这样,数字说了话:**

| | 收益 |
|---|---|
| 作弊版 | 15,423 |
| 诚实版(基线) | **23.46** ← 随机游走上"没有优势"长这样 |
| 诚实版(注入未来函数后) | **494.27** |

信号是有的(21 倍),但当时的判据是 `honest < cheat / 10`,放行到 **1,542**
—— 基线的 65 倍,494 稳稳落在里面。**根因是 AD-4 本身**:订单在下一根开盘
成交,所以"提前知道一根"的优势被稀释掉大半,而阈值没有按这个现实校准过。

**改动:** 阈值收紧到 `cheat / 100`(154)——比基线高 6.5 倍留足噪声余量,
同时把 494 挡在外面。重放同一个变异,这次抓住了。模块文档也一并改正:在这个
引擎里**结构性断言才是更锋利的那把刀**,对照实验是粗一档的兜底,两者都留着。

**Scope:** S

---

## 生存者偏差:下架链路整条都在,但在生产中从来没被执行过

**Problem:** 回测标的池如果只包含**今天仍在交易**的合约,每一次回测都隐含着
"我当初就知道哪些币能活下来"——期间下架的合约连同它们通常极难看的收益一起
从样本里消失了。这是生存者偏差,**在任何指标上都看不出来**。

**查下来的状态很特别:引擎那一侧早就准备好了。**
`Listing.delisted_at` → `DelistingEvent` → `_force_close`(用最后已知标记价
强平,单独记进 `delisted_closures`)整条链路都在,还有测试覆盖。但:

* `CcxtAdapter._to_instrument()` 把 `delisted_at` **写死成 `None`**;
* 库里 21 个合约**全部** `status='trading'`,`delisted_at` 无一非空。

于是 `build_timeline` 里那句 `if listing.delisted_at is not None` 恒为假 ——
**整条下架链路在生产中不可达,只被测试执行过。** 又一个"机制建好了但没接线"。

**Plan:** `services/delisting.py`(纯函数)+ 回填时顺手判定。回填**已经**
拉取了交易所的完整合约列表(`all_instruments`,`wanted` 只是它的子集),
不需要额外请求。

**Acceptance criteria:**
- [x] `delisted_at` 取**最后一根 K 线**的时刻,不是"发现它不见了"的时刻 ——
      回测要知道的是它什么时候停止交易,`_force_close` 要在那一刻强平;用
      发现时刻会让仓位在一段根本没有行情的区间里继续持有,那段盈亏是凭空
      捏造的
- [x] **交易所列表看起来不完整时,一条都不标**(覆盖不到库里已知合约的一半
      就拒绝判定并报出原因)——判据是"交易所没返回它",而没返回也可能是这次
      请求出了问题;错报一次的后果是整个标的池被标成下架,并安静地污染之后
      所有的回测。宁可漏报一次(下次扫描还会发现),不要错报一片
- [x] 已经标过的不再重复标记,否则 `delisted_at` 每次回填都被往后推,而那个
      时刻本该是固定的历史事实
- [x] 拒绝判定的原因必须报出来 —— 否则"这次没标任何下架"和"这次根本没敢判"
      长得一模一样

**Verification:**
- [x] `tests/test_delisting_detection.py`(8,纯函数)+ `TestDelistingIsRecorded`
      (3,过真实 Postgres)
- [x] 五道防护逐一还原都会失败
- [x] **真实交易所实测**:回填只请求了 BTC 一个合约,但判定用的是**完整
      列表**,所以另外 18 个没有被误标;库里仍是 21 trading / 0 下架 ✓

**如实说清边界:** 这**只能向前生效**。在这套系统开始运行之前就已经下架的
合约,交易所接口里也查不到了,历史上的生存者偏差**无法追溯修复**。装了这个
不等于历史数据就干净了。

**Scope:** M

---

## 把"机制建好了但没接线"这条线索走到底 —— 收尾的一组阴性结论

这一轮里连着找到三处同一形态的问题(强平预留费率文档写了没人读、资金费回填
报成功却一行没取、下架链路整条不可达),所以把这个形态**系统性地**扫了一遍。
下面全是**阴性结论**,记下来是为了以后不必重扫:

**1. 全库"永远是默认值"的列扫描 —— 没有新发现。**
逐表统计可空列的非空率,结果都能用"这个功能还没开始用"解释,而不是"它不可能
工作":`orders.exchange_order_id` / `fills.exchange_fill_id` 全空(实盘还没下过
单)、`orders.stop_price` 全空(没用过条件单)、`reconciliation_breaks` 零行
(对账还没跑过)。`positions.isolated_margin`、`factor_values.rank_pct` 全部
有值。**与 `delisted_at` 的区别是关键**:那个是**构造上不可达**(适配器写死
`None`),这些只是没被用到。

**2. 实盘自动调仓的安全阀 —— 已正确强制,而且没有静默。**
`list_enabled` 对 LIVE 账户要求 `max_notional_per_tick` /
`max_drawdown_pct` / `max_daily_loss_pct` 三个全部非空,否则不进调仓队列;
另有 `list_live_missing_safety_valves` 专门把"因此被排除掉的账户"捞出来,
worker 每轮打警告。**"停下来是对的,但无声地停下来不对"** —— 这条推理已经
写在代码里了。变异验证:去掉那个 where 条件,
`test_excludes_live_accounts_even_if_somehow_enabled` 失败。

**这条线索到此为止。** 三处真问题已修,剩下的都查过是干净的。

---

## 停下来用一次这套工具:资金费套利的首次可信回测

**为什么现在才能跑。** 库里 7 个策略,此前**只有 2 个被回测过**
(`momentum_rotation` 67 次、`trend_filtered_momentum` 2 次)。而
`funding_carry`(资金费率套利)一次都没跑过——**跑了也没有意义**:它的全部
收益来源是资金费,而在上一轮修复之前,19 个 gateio 合约里 14 个的资金费数据
是空的。修好数据 + 修好回填器之后,这个策略才第一次有可信的输入。

**做法:** 用这一轮建的全部东西一起跑一次——三段样本外 × 真实成本
(taker 0.075% + 滑点 5bp + 强平预留)× 16 个合约 × 数据完整的区间
(2026-03-05 → 2026-08-31,资金费覆盖满)。

**结果(扫描 #4,总收益):**

| top_n | 1/3 | 2/3 | 3/3 | 最差窗口 | 几段为正 |
|---|---|---|---|---|---|
| 1 | −17.25% | −47.82% | **+117.18%** | −47.82% | 1/3 |
| 3 | +17.68% | −29.29% | +30.67% | −29.29% | 2/3 |
| 5 | +17.63% | −26.47% | +35.26% | −26.47% | 2/3 |

**1. 没有任何一组参数在三段里都活着。** 最好的一组(top_n=5)最差的一段仍然
是 −26.47%。

**2. `top_n=1` 第三段的 +117.18% 正是这个视图存在的理由。** 单看那一格,这
是全场最亮的数字;而同一组参数在第二段是 −47.82%,也是全场最差。**没有多窗口
视图的话,有人会照着 +117% 去实盘。**

**3. 手续费吃掉的量级超出直觉。** top_n=1 在两个月里付了 11k–15.6k 手续费
(本金 10 万),8 小时调仓一次的换手在这个成本结构下本身就是个大漏斗;
top_n=3/5 摊薄到 4.6k–6.6k,这也是它们表现更好的一部分原因。

**4. 资金费收入是真的,大得离谱也是真的。** 第二段 top_n=3 收到 109,099 的
资金费(本金 10 万),而总收益仍是 −29.29% —— 裸腿套利的教科书式风险:
**费收满了,价格把你埋了**。

**这个数字我没有直接采信,而是逐层核了一遍:**

* 源头是 `H/USDT:USDT`,那两个月的资金费均值 **−0.109%/次**,最低到 **−2.0000%**;
* `-2.0000` 恰好出现 6 次,像是交易所的封顶而不是脏数据;
* 拿库里 2026-05-20..27 的记录与**交易所实时返回**逐条比对,时间戳与费率
  **4 位小数完全一致** —— 回填是忠实的;
* 那个窗口里 H 的结算间隔是 **8 小时与 1 小时混合的**(106 个 8h 间隔、
  ~258 个 1h 间隔)。Gate.io 会对承压合约缩短结算周期,这是真实机制;
  主键 `(instrument_id, funding_time)` 也排除了重复计数。

**顺带确认一处此前的隐忧:`instruments.funding_interval_hours` 是个标量,
而真实间隔会随时间变化。** 好在**回测引擎是按真实结算时间戳排事件的**
(`build_timeline(funding=...)`),不用这个标量,所以回测不受影响。它只被
模拟盘的结算槽位和覆盖率注记用到,后者已经改成"有数据就从数据里量"。

**Scope:** 无代码改动 —— 这一条是**用**工具,不是造工具。

---

## 把七个策略全部跑一遍样本外 —— 结论:没有证据表明任何一个有效

接上一条。库里 7 个策略,此前只有 2 个被回测过。用同一套协议把从没跑过的
4 个也跑了(共 5 个策略 × 3 组参数 × 3 段窗口 = 45 次回测,零失败):
真实成本(taker 0.075% + 滑点 5bp + 强平预留)、16 个合约、数据完整的区间。

**全部 15 个参数组合的最差窗口:**

| 策略 | 参数 | 1/3 | 2/3 | 3/3 | 最差窗口 | 为正 |
|---|---|---|---|---|---|---|
| volatility_adjusted_momentum | 120 | +19.53% | +32.62% | +16.31% | **+16.31%** | 3/3 |
| breakout_momentum | 40 | +2.69% | +64.51% | +3.83% | **+2.69%** | 3/3 |
| volatility_adjusted_momentum | 60 | −1.73% | +89.72% | +205.73% | −1.73% | 2/3 |
| breakout_momentum | 20 | −12.10% | +152.80% | +20.17% | −12.10% | 2/3 |
| funding_carry | 5 | +17.63% | −26.47% | +35.26% | −26.47% | 2/3 |
| …其余 10 组最差窗口均在 −9% 到 −57% 之间 | | | | | | |

**看起来有两个赢家。但它们正好是纯运气应该产出的数量。**

* 45 个"窗口结果"里为正的有 24 个 → 单个窗口为正的基础概率 **p = 0.533**
* 三段全正的组合:**实际 2 个,纯靠运气的期望 15 × 0.533³ = 2.28 个**
* 「至少出现 2 个三段全正」的概率 = **68.8%**

**也就是说,这次研究里没有任何统计证据表明这些策略中有哪一个是有效的。**
两个"幸存者"完全落在噪声里。

**而且真实情况比这个算法更糟,不是更好:** 上面的二项计算假设 45 个窗口结果
相互独立,而它们显然不独立——第 2 段对动量类是普涨(+133%/+152%/+89%/+42%),
对均值回归是普跌。同一段行情同时影响所有策略,**有效样本量远小于 15**,
证据只会更弱。

**另外两条不该忽略的:**

1. `volatility_adjusted_momentum` 的赢家 `lookback=120` **落在网格边缘**
   (30/60/120),只有一个邻居,而那个邻居(60)的最差窗口是 −1.73%。
   按这个项目自己的"邻域最差"判据,**高原并不成立**,那更像是一根刺。
2. 三段各约两个月,样本本来就短。这个结论说的是"这次研究没能证明它们有效",
   不是"它们一定无效"。

**这一条没有改任何代码。** 它是这套工具第一次被用来回答它被造出来要回答的
那个问题,而诚实的答案是"还没有"。工具是好的——**正是多窗口视图和基础概率
这两件事把两个看起来很漂亮的结果挡了下来**。

---

## 加宽网格找到了"高原",再拉长样本又把它打没了

接上一条。上一条留了两个 caveat,这一条把它们都试了。

**第一步:加宽网格(扫描 #9/#10)。** 上次的赢家
`volatility_adjusted_momentum lookback=120` 落在网格边缘,分不清是高原还是
尖峰。把网格扩成 60/90/120/180/240 之后:

| lookback | 60 | 90 | **120** | **180** | **240** |
|---|---|---|---|---|---|
| 最差窗口 | −1.73% | −27.55% | **+16.31%** | **+13.83%** | **+29.97%** |
| 三段为正 | 2/3 | 2/3 | **3/3** | **3/3** | **3/3** |

**看起来是一片货真价实的连续高原**,不是一根刺。`breakout_momentum` 同样:
30/40/60 三个相邻值都是 3/3 为正。

**但相邻参数不是独立的证据。** 实测同一窗口内逐点收益的相关性:相邻 lookback
之间 **0.79–0.88**,120 与 240 之间 **0.652**。三个相邻取值是"同一个赌注的
三个略微不同的版本",不是三次独立确认。

**而且三段窗口在设计上就产不出显著证据:** 单个策略最好的结果就是 3/3,而
抛硬币拿到 3/3 的概率是 12.5%。**窗口数才是瓶颈。**

**第二步:把样本从 6 个月拉到 13 个月、窗口从 3 段拉到 6 段(扫描 #11)。**
K 线能回溯到 2025-07(资金费只有近 180 天,这段的资金费成本被低估,
覆盖率注记会如实报出来)。结果:

| lookback | 1/6 | 2/6 | 3/6 | 4/6 | 5/6 | 6/6 | 为正 | 抛硬币能这么好的概率 |
|---|---|---|---|---|---|---|---|---|
| **120** | +8.1% | +8.8% | −14.4% | −1.1% | −6.4% | +37.5% | **3/6** | 65.6% |
| **180** | +40.9% | −0.8% | −10.7% | −4.1% | −0.5% | +6.0% | **2/6** | 89.1% |
| 240 | +39.0% | +18.6% | +2.7% | −4.3% | +33.8% | +23.1% | **5/6** | 10.9% |

**那片高原塌了。** 三段研究里 120/180/240 各是 3/3;六段研究里 120 变成 3/6、
180 变成 2/6 —— 基本就是抛硬币。只有 240 还站着(5/6),而即便是它,
**抛硬币拿到 5/6 的概率也有 10.9%**,按任何常规标准都不显著。

**这条是整个研究里最该记住的一句:邻域/高原判据挡得住参数空间的噪声,挡不住
样本区间的噪声。** 只有更多的样本外区间能挡后者。

**同一组参数,重叠的区间,只是切法不同,结论就翻了:**
三段研究里 `lookback=120` 在 2026-03..08 是 +19.53/+32.62/+16.31(三段全正);
六段研究里覆盖大致同一段的 4/6、5/6、6/6 是 −1.1/−6.4/+37.5(一正两负)。

**这个对比不是干净的对照实验,如实标注:** 两次运行的标的池不同(16 个
vs 12 个,后者剔除了上市较晚的 AKE/WLFI/BEAT/BTW)、区间不同、窗口边界不同,
三个变量同时在变,无法归因到单一原因。**能站得住的结论只有一句:那片看起来
连续的高原没有经受住一次更长、切法不同的检验。**

**Scope:** 无代码改动。

---

## 把「纯靠运气的概率」做进样本外视图

**为什么做这个:不是想到的,是被逼出来的。** 这一轮研究里我手算了三次基础
概率,**每一次都推翻了一个"看起来有效"的结论**:

1. 15 个组合里 2 个三段全正 → 纯运气的期望是 2.28 个;
2. 加宽网格后三个相邻值都 3/3 → 相邻参数收益相关性 0.65–0.88,不是三次独立确认;
3. 拉长到六段后 120/180 掉到 3/6、2/6 → 基本就是抛硬币。

一个在研究里反复起决定作用的计算,不该只存在于我的草稿纸上。

**基准概率取这批格点自己的"窗口为正"比例,不写死 50%。** 长仓策略在普涨行情
里本来就该多数窗口为正,拿 50% 当基准会把"市场涨了"读成"策略有效"。用同批
格点的实际比例,问的就变成 **"这组参数比同一段行情里的其他参数更好吗"**。
附带一个正确的副作用:如果每组参数都赚钱,基准趋近 1,于是没有任何一组显得
特别——那正是实情。

**Verification:**
- [x] `sweepGrid.test.ts` 5 条(含用扫描 #11 真实数字复现手算量级的一条)
- [x] `SweepResults.test.tsx` 1 条
- [x] 两道防护还原都会失败(基准写死 0.5 / 一个窗口也硬算)
- [x] **浏览器实测扫描 #11**:240 → **17%**,180 → **93%**,120 → **75%**

**顺带更正我上一条里的一个数。** 上一条写 `lookback=240` 的概率是 **10.9%**
——那是拿 **p=0.5**(抛硬币)算的。工具用的是这次扫描自己的基准
(10/18 = 0.556),得 **17%**。**后者是更诚实的零假设,而且让这个结果显得
更不特别,不是更特别。**

**顺带修掉一个我自己制造的可用性回归。** 之前为了让"相邻两段不重叠"看得见,
给窗口标签加了小时;三段时没问题,**六段横着摆就有约 240 个字符宽,把
「最差窗口」「纯靠运气」这些真正要看的列全挤出了屏幕**。改成表头竖排
(序号 / 起 / 止 三行),完整精度留在 `title` 里,非重叠仍然可核。

写测试时还撞出一处真实的文本歧义:表头的窗口序号(`3/3`)和「几段为正」的
值(`3/3`)现在是一模一样的字符串,`getByText` 直接报"找到多个"。断言改成
限定在单元格里取。

**Scope:** S

---

## 把证据推到极限:回填日线拿到 5.8 年,结论是"这就是加杠杆的做多"

**先解决瓶颈。** 上一条的结论是"窗口数才是瓶颈",而窗口数受历史深度限制
(1 小时线只能回溯 1 万根 ≈ 14 个月)。**关键在于交易所的 1 万根上限是
按周期算的** —— 日线的 1 万根就是 27 年。实测回填之后:

| | 之前 | 之后 |
|---|---|---|
| 有日线的 gateio 合约 | 2 个(BTC/ETH) | **13 个** |
| 8 个主流合约的历史 | 14 个月(小时线) | **5.8–6.8 年** |

**十段样本外(日线,2020-11 → 2026-09,8 个标的):**

| lookback | 为正 | 最差窗口 | 纯靠运气能这么好的概率 |
|---|---|---|---|
| 10 | 7/10 | −39.3% | **46.9%** |
| 20 | 6/10 | −46.1% | **71.4%** |
| 40 | 6/10 | −43.9% | **71.4%** |

**证据量翻了三倍多之后,依然什么都没有。** 而且这个结果是**偏乐观的**:
资金费数据只覆盖最近 180 天,5.8 年里 97% 的时间资金费被算成 0
(降级清单为 8 个标的各报了一条,每个约缺 633 次结算)。永续做多长期通常
是付资金费的,补上只会更差。

**最后一击:把每段窗口的策略收益和「同期持有 BTC」并排放。**

| 窗口 | 区间 | 持有 BTC | 策略 |
|---|---|---|---|
| 1 | 2020-11..2021-06 | +117.8% | +422% |
| 3 | 2022-01..2022-08 | −44.9% | −36% |
| 6 | 2023-10..2024-05 | +128.7% | +136% |
| 7 | 2024-05..2024-12 | +51.8% | +217% |
| 8 | 2024-12..2025-07 | +10.4% | **−39%** |
| 9 | 2025-07..2026-01 | −22.0% | −9% |

**10 段里有 8 段,策略的正负与持有 BTC 完全同步。** 这不是一个有 alpha 的
策略,**它是一个放大了的做多加密货币**:牛市里靠轮进最热的山寨币把 117%
放大到 422%,熊市里跟着一起亏,偶尔(第 8 段)在 BTC 上涨时反而亏 39%
——高跟踪误差的 beta,不是 alpha。

**这也解释了那个基准概率 0.633 是什么:** 它就是"这 5.8 年里加密货币上涨的
窗口比例"。所以"6-7 段为正"这件事本身没有任何信息量 —— 那正是
「纯靠运气」这一列该报出 47%–71% 的原因,它报对了。

**研究结论(到此为止):** 库里 7 个策略,在能拿到的全部历史上、用真实成本、
以样本外的方式检验,**没有任何一个表现出统计上可辨认的 alpha**。最像样的
候选在最强的检验下退化成了 beta。

**这不是工具的失败,是工具在正常工作。** 这一轮里每加一层检验都杀掉了上一层
放过的结论:多窗口杀掉了单次回测的 +117%,基础概率杀掉了"两个三段全正",
更长的样本杀掉了"连续高原",而与基准并排一放,最后那个候选也现了原形。

**Scope:** 无代码改动(数据回填 + 分析)。

---

## 把「跑赢基准」做进样本外视图 —— 上一条的手工分析变成一列

上一条最关键的一步是手工做的:把每段窗口的策略收益与「同期持有 BTC」并排,
才看出那 7/10 段为正只是 beta。**和「纯靠运气」那一列同样的道理:一个反复
起决定作用的比较,不该每次都靠手算。**

**后端:** `SweepPointOut` 加 `start`/`end`。多窗口扫描里每格区间各不相同,
前端要靠它算同期基准。**用 run 自己的区间,不解析窗口标签** —— 标签是给人看
的显示文本,拿它做计算是在埋一颗改文案就炸的雷。

**前端:** `benchmarkReturnBetween()` + 「跑赢基准」列,并且
**「纯靠运气」的口径也跟着改:有基准就按"跑赢基准"算,没有才退回"为正"**。
后者在多数上涨的行情里几乎测不出东西——基准概率会被推到 0.6+,什么都不显著。

**实测(扫描 #12,日线十段):**

| lookback | 几段为正 | **跑赢基准** | 纯靠运气 |
|---|---|---|---|
| 10 | 7/10 | **3/10** | 62% |
| 20 | 6/10 | **3/10** | 62% |
| 40 | 6/10 | **3/10** | 62% |

**三组参数都只在 10 段里的 3 段跑赢了买入持有 —— 也就是说有 7 段跑输。**
"7/10 段为正"这个看着还行的数字,换成 alpha 的口径就是"三分之二的时间不如
直接拿着 BTC"。这一列把上一条的手工结论固化成了表上的一个数。

**过程中撞到一次自己的低级错误:** 加完 `start`/`end` 之后浏览器里那一列全是
"—",我一度去查时间戳格式是不是对不上。**真正的原因是 uvicorn 还跑着旧代码**
—— 接口压根没返回这两个字段。重启之后立刻正常。教训是先确认服务端在跑的是
哪一版,再去怀疑逻辑。

**Scope:** S

**追加:结论列排到明细之前,说明拆成列表。**

十段窗口跑起来之后浏览器里看到的实际情况:「最差窗口 / 跑赢基准 / 纯靠运气」
被逐窗口明细推出了屏幕右侧。**需要横向滚动才看得见的东西,实际上就是没显示**
——而这三列恰恰是这张表唯一该拿来做决定的。把它们排到明细之前,明细往右滚。

同时那段说明也拆了:它是随着三次研究结论一层层长出来的,堆在一个 `<p>` 里
已经变成一堵没人会读的墙,而它解释的正是刚才那三列。改成 `dt/dd`,能扫读、
也和表头对得上。

实测表头顺序:`lookback | 最差窗口 | 跑赢基准 | 纯靠运气 | 最好窗口 | 几段为正 | 1/10 …`

---

## 换个层次找线索:不测策略,测因子 —— 第一个正面结果

前面的结论是"7 个策略都没有可辨认的 alpha"。但**策略 = 因子 + 组合构建 +
成本**,策略不行可能是因子没用,也可能是因子有用而组合构建把它耗光了。
分不开的时候就该往下拆一层:**直接测因子对未来收益的预测力(IC)。**

用 `/api/factor-eval`(RankIC / Spearman),8 个主流合约、日线、
2024-01 → 2026-08、48 小时采样、前瞻 1 期,459–469 个采样点:

| 因子 | RankIC | t | p | 结论 |
|---|---|---|---|---|
| **volatility_20** | **−0.0767** | −3.40 | **0.001** | **显著,且过 Bonferroni** |
| drawdown_20 | +0.0475 | +2.33 | 0.020 | 单独看显著,过不了多重校正 |
| rsi_14 | +0.0364 | +1.92 | 0.056 | 边缘 |
| xs_momentum_20 | +0.0276 | +1.37 | 0.170 | 无证据 |
| xs_momentum_60 | +0.0263 | +1.28 | 0.200 | 无证据 |
| momentum_60 | +0.0258 | +1.25 | 0.213 | 无证据 |
| momentum_20 | +0.0253 | +1.24 | 0.217 | 无证据 |
| volume_ratio_5_20 | −0.0169 | −0.89 | 0.372 | 无证据 |
| price_volume_divergence_20 | +0.0134 | +0.71 | 0.475 | 无证据 |
| vol_regime_5_60 | −0.0007 | −0.04 | 0.969 | 无证据 |

**1. 全部四个动量因子都测不出预测力(p = 0.17–0.22),这和回测结论完全吻合。**
库里 7 个策略里有 5 个是动量族(momentum_rotation / breakout /
trend_filtered / volatility_adjusted / mean_reversion 的反向),它们在样本外
测不出 alpha —— 现在从因子层面看到了同一件事的另一面:**信号本身就不在**。
两条独立路径指向同一个结论,比任何一条单独都可信。

**2. `volatility_20` 是这一轮唯一站得住的发现。** RankIC −0.0767、t = −3.40、
p = 0.001,**在 10 次检验的 Bonferroni 阈值(0.005)下依然显著**。符号是
负的:**低波动预测更高的未来收益** —— 这就是经典的低波动异象。

**3. 但库里的 `low_volatility` 策略在样本外测下来是亏的**(三段研究里最差
窗口 −18.6% 到 −23.5%,只有 1–2 段为正)。**因子有预测力 ≠ 用它构建的策略
能赚钱**:top_n=3 的等权轮动把一个 |IC|≈0.08 的弱信号压缩成三个标的的集中
持仓,再扣掉换手成本,信号就被埋掉了。这恰恰是"往下拆一层"的价值——它把
"这个方向没戏"和"这个方向有戏但实现方式不对"区分开了。

**4. `drawdown_20` 的符号要小心读。** 它的定义是 `close/peak − 1`,是个
**负数**(0 = 就在最高点)。正 IC 意味着**越靠近近期高点、未来收益越高**,
是突破/趋势信号,不是抄底信号。有意思的是"离高点多远"有信号而"过去 20 天
涨了多少"没有——同样是价格路径,取的角度不同,结论不同。

**如实标注两条:**
* IC 幅度很小(|IC| 0.05–0.08),这是真实因子的正常量级,但也意味着信号很弱,
  必须靠分散和低成本去实现,集中持仓 + 高换手会把它吃干净。
* 这次测了 10 个因子,若全部无效,p<0.05 的期望个数是 0.5,实际出现 2 个。
  `volatility_20` 过了 Bonferroni,`drawdown_20` 没过 —— 后者需要独立样本
  再确认,不能直接当成结论。

**Scope:** 无代码改动(用现有的 `/api/factor-eval`)。

---

## 顺着因子的线索往下测:假设被否掉了,但否掉的过程说清楚了机制

上一条给出一个具体假设:**`volatility_20` 有显著 IC,而 `low_volatility`
策略亏钱,差别在组合构建**(top_n=3 的集中持仓 + 每日调仓把弱信号耗光)。
这一条去测它。

**测试一:加大分散、降低换手(扫描 #13,8 个主流合约,日线十段)**

| top_n | rebalance | 为正 | 跑赢持有 BTC | 纯靠运气 |
|---|---|---|---|---|
| 3 | 1d | 5/10 | 5/10 | 68% |
| 3 | 1w | 6/10 | **6/10** | 44% |
| 5 | 1d | 7/10 | 5/10 | 68% |
| 5 | 1w | 6/10 | 5/10 | 68% |

**假设没有被证实。** 整体跑赢比例 21/40 = 52.5%,和抛硬币没区别。降低换手
(1w)确实比每日调仓好一点(6/10 vs 5/10),但远不到显著。

**为什么?查了实际持仓,机制很清楚:**

窗口 1 的 31 次调仓里,**BTC 被选中 90%、ETH 74%**。在一个加密货币的池子里,
**"波动率最低"几乎就等于"BTC 和 ETH"**。也就是说这个策略在结构上约等于
持有 BTC+ETH —— 而那正是基准本身。**因子的横截面 IC 是真的,但长仓 top-N
的实现方式在这个标的池里没有表达它的空间:低波动那一端就是基准。**

**测试二:把 BTC/ETH 从池子里剔掉(扫描 #14,6 个山寨,日线十段)**

持仓构成立刻散开(LINK 71% / BNB 65% / ADA 52% / XRP 32% / SOL 26% /
DOGE 26%),不再是一两个标的独占。但结果**更差**:两组都是 4/10 跑赢,
整体 8/20 = 40%。

**这暴露的是比较口径本身的问题,不是策略的问题。** 2020–2026 这段里山寨整体
跑输 BTC,拿一个纯山寨组合去比"持有 BTC",测的是**"山寨 vs BTC"**,而不是
**"在山寨里选得好不好"**。这个比较回答不了我想问的问题。

**→ 由此确认一个真实的产品缺口:基准标的是写死的 BTC**
(`frontend/src/backtest/benchmark.ts::BENCHMARK_SYMBOL`)。这一点在本 todo
更早的地方就被记过("基准标的仍然是写死的 BTC……把它做成回测配置的一个字段
是下一步"),但当时只是个理论上的不足;**现在它实实在在挡住了一次分析**:
纯山寨策略需要的基准是等权山寨指数,不是 BTC。

**结论:** `volatility_20` 的 IC 是真的,但到目前为止**没有找到一种长仓实现
能把它变成相对基准的超额收益**。两种失败的原因还不一样——池子里有 BTC 时是
"低波动就是基准",没有 BTC 时是"比错了基准"。

**Scope:** 无代码改动(两次定向实验)。

---

## 基准可切换:「等权持有标的池」—— 补上刚刚挡住分析的那块

上一条撞到的墙:纯山寨组合拿去比「持有 BTC」,测到的是"山寨 vs BTC"而不是
"在山寨里选得好不好"。**对一个「从池子里挑几个」的策略,对的基准是等权持有
同一个池子** —— 那样差额里就只剩"挑选"这一件事。

**改动:** `equalWeightReturnBetween()` + 样本外视图上的基准选择器
(持有 BTC / 等权持有标的池)。标的池从任意一个格点的回测详情里取——同一次
扫描的所有格点共用一个池子,不必给扫描接口再加字段。

**Acceptance criteria:**
- [x] **默认仍是「持有 BTC」**,与这个选择器加入之前一致
- [x] 等权 = 开头等额分配、期间不再平衡 → 各标的**毛收益的算术平均** − 1
- [x] **任何一个标的取不到数据就整体返回 null** —— 用剩下的算会悄悄把基准
      换成"等权持有其中能取到数据的那几个",那是另一个东西
- [x] 没开样本外视图时不显示这个选择器(逐格表里没有「跑赢基准」列)

**Verification:**
- [x] `benchmark.test.ts` 4 条 + `SweepResults.test.tsx` 2 条;前端 728 passed
- [x] **浏览器实测扫描 #14(纯山寨低波动),切换基准:**

| 基准 | top_n=2 | top_n=3 |
|---|---|---|
| 持有 BTC | 3/10 | 3/10 |
| **等权持有标的池** | **5/10** | **5/10** |

**换成对的基准之后,结论从"明显跑输"变成"抛硬币"。** 之前那个 3/10 里确实
混着"山寨整体跑输 BTC"这件与策略无关的事。**但 5/10、纯靠运气 62%,依然
没有任何证据表明"挑选"创造了价值** —— 结论不变,只是这次是量对了之后的结论。

**一处如实标注的小出入:** 我手算时 BTC 基准下得到 4/10,界面显示 3/10。原因
是取 K 线的方式不同(手算是 `limit=3000` 一次拉回再过滤,界面是在 [start,end]
内分页拉取),窗口边界上差了一根 bar 就会让某一段翻面。量级结论不受影响,
但这类边界差异值得记着——它说明"跑赢几段"这种整数计数在临界样本上并不稳。

**Scope:** S

**追加:单次回测视图也接上基准选择器 —— 顺带在浏览器里揪出我自己的两个 bug。**

上一条只给扫描视图加了选择器,单次回测视图还写死 BTC —— 两个视图对"基准"是
什么各说各话,而这正是这一整轮反复在修的那类不一致。补上之后,浏览器实测
**等权基准整个是空的**。查下来是**两个叠在一起的 bug,都是我刚写的**:

1. **取数被静默截断。** 我用 `fetchKlines(..., limit=5000, {start, end})` 一发
   了事,而 `load_klines(limit=…)` 取的是**最新的** 5000 根(后端文档字符串
   写着"从最新的一端往回取")。回测 #93 的权益曲线有 10,256 个点,于是只拿到
   了后半段(2026-01-20 起)。`fetchBenchmarkKlines` 本来就是为这件事写的分页
   函数,我却绕开它自己发了一次请求。
2. **长度判据是错的。** 我写的是"几条曲线长度不等就整体放弃",而
   `benchmarkEquityCurve` 里有一句 `if (sorted[cursor].open_time > point.ts)
   continue`——**基准历史还没开始的那些点是被跳过的**,所以各标的上市时间不同
   时,几条曲线天然就不等长。#93 的池子里 SOL 比 BTC 晚上市 11 天,必然触发。

**第二个 bug 逼出了一个真正的建模问题:成分股上市时间不同时,"等权持有标的
池"从哪天算起?** 答案只能是**所有成分都已有价格之后** —— 在最后一个成分上市
之前,这个组合根本没法成立。改成按时间戳求交集,而不是要求长度相等。

**两个 bug 我的单测都没抓住**,因为测试用的是 2 个点的曲线:那么短的序列里
既不会触发 5000 根截断,也不会出现"某标的还没上市"。**是浏览器里对着真实数据
看才发现的。** 已补一条"成分股上市时间不同"的测试。

修复后实测(回测 #93,BTC+SOL,策略总收益 −61.64%):

| | 总收益 | 年化 | 夏普 | 最大回撤 |
|---|---|---|---|---|
| 持有 BTC | −40.36% | −35.69% | −0.8643 | 53.73% |
| 等权持有标的池 | −44.68% | −40.50% | −0.7202 | 65.35% |

策略跑输了**两个**基准 —— 包括"等权拿着它自己那个标的池"。

前端 735 passed。

**再追加:给那两个 bug 各补一条真正抓得住的回归测试。**

上一条如实写了"两个 bug 我的单测都没抓住"。光承认不够,补上:

* **分页那条**(两个视图各一条):判据是"同一个标的被请求了不止一次",也就是
  真的翻了页 —— 这是**行为**,不是实现细节。还原成 `fetchKlines(limit=5000)`
  一发了事,两条都失败。
* **成分股上市时间不同那条**:已在上一条随修复一起补了。

**写这条测试时又踩了同一类坑,值得记下来。** 第一版 fixture 让 K 线从
2024-01-01 开始,而 `detail()` 的权益曲线起点也是 2024-01-01 —— 分页器第一页
就覆盖到了起点,**正确地**只请求了一次,而我把那当成了"没分页"、以为测试挂了。
改成让 K 线从 2024-06-01 才开始(够不到请求起点),分页器才有理由继续翻。

**教训是同一个:短的/太完美的 fixture 测不出只在真实数据尺度上才出现的问题。**
第一次是 2 个点的曲线测不出截断和错位,这次是"第一页就够了"的 fixture 测不出
分页。两次都是**先在浏览器/真实数据里看见,再回头补测试**。

前端 737 passed。

---

## `FundingCarry` 每次只记得两三个合约的费率 —— 一个让 `top_n` 形同虚设的 bug

顺着"资金费套利收了 10 万费率却还是亏"的线索,去试它的多空版
(`allow_short=true`,文档字符串明确写着这会同时做空费率最高的那几个)。
结果发现一个更基础的问题。

**症状:** 多空版在 `top_n=5` 的某个窗口跟裸腿版**收益完全相同**(都是
35.26%)。查下来那一格的**空头权重是 0 个** —— `allow_short` 根本没生效。

**再查一层,问题比这个大:** 标的池 16 个,`top_n` 分别设成 1/3/5,每次调仓的
**非零持仓数中位数都是 2**。也就是说 `top_n` 一直是个摆设。

**根因:** `build_timeline` 把资金费按**时间戳**分组,所以每个 `FundingEvent`
只携带**在那一瞬间结算**的那几个合约;而不同合约的结算周期不同(实测 Gate.io
有 8h/4h/1h,起点也各异),任何时刻通常只有两三个在结算。
`FundingCarry.update_rates()` 拿到之后做的是 `self._rates = dict(rates)`
—— **整个替换**。于是策略在每个时刻只"知道"那两三个合约,`rank()` 也就只给
它们打分,持仓宽度被锁死在两三个;空头腿取的是 `ranked[-top_n:]`,需要打分的
标的数**多于** `top_n` 才有得可空,所以 `top_n` 一大就彻底空不出来。

**引擎那边的注释早就写明了意图:"全字段率,不是只有持仓中的那几个……只把已
持仓标的的费率喂给它会让它永远看不到还没开仓的候选"。** 意图是对的,传过去的
`event.rates` 却本来就只有那一瞬间的几个。**又一次"文档写了、线没接上"。**

**改动:** `update_rates` 改成合并而不是替换(`{**self._rates, **rates}`)。
保留旧值是 point-in-time 安全的——留下的都是**过去**已结算的费率,不是预测;
已下架的标的会在 `rank()` 里被 `ctx.universe` 过滤掉。

**修复前后实测(扫描 #15 → #16,同一份配置):**

| top_n | 持仓数中位(前→后) | 空头权重数(前→后) |
|---|---|---|
| 1 | 2 → **2** | 116–152 → **180** |
| 3 | 2–3 → **6** | 3–54 → **540** |
| 5 | 2–3 → **10** | 0–5 → **900** |

修复后持仓数正好是 `2 × top_n`(多头腿 + 空头腿),空头权重数正好是
`top_n × 180 次调仓`。**`top_n` 和 `allow_short` 终于按文档说的那样工作了。**

**而按文档那样工作之后,它亏得更多**:三段收益从(−38 / −70 / +3)变成
(−41 / −95 / −14),top_n=3/5 也全线走低。之前那些"没那么难看"的数字,是
因为它其实只拿了两个仓位。

**⚠️ 这条要更正我自己更早的一次汇报。** 我在"资金费套利的首次可信回测"里
把 top_n=1/3/5 当作三种不同配置并排列表,还特别点了 `top_n=1` 第三段的
**+117.18%**。**那三行其实跑的是几乎同一个组合(都只持有约 2 个标的)**,
横向比较没有意义。当时的总结论("没有任何一组参数在三段里都活着")不受影响,
而且现在更强了;但"不同 top_n 的对比"那部分是错的。

**Scope:** S(一行修复 + 3 条测试),但影响面不小 —— 它让一个策略的两个参数
从"看起来能调"变成"真的能调"。

**追加:把那个 bug 变成一条覆盖全部策略的一致性检查。**

先查了同类风险有多大:**只有 `FundingCarry` 一个策略的 `rank()` 是从外部注入
的状态(`self._rates`)打分的**,其余六个都直接遍历 `ctx.universe`(而 `ctx`
永远握着完整标的池)。用已有的回测记录逐个核对,`breakout_momentum` /
`low_volatility` / `mean_reversion` / `volatility_adjusted_momentum` 在
top_n=3 下的持仓中位数都是 **3**,没有第二例。**阴性结论,风险是收敛的。**

但这一类会随新策略长出来,所以补一条**按注册表自动展开**的一致性测试。

**判据不是"必须恰好持有 top_n 个"** —— 那会冤枉一批合理行为:趋势过滤类策略
会主动剔除不合格候选,预热不足的标的也拿不到分。真正失守的那条性质是
**"把 top_n 调大,实际持仓宽度要跟着变大"**,这一条对每个策略都该成立,
也正是那个 bug 违反的。

**验证:把 bug 放回去,这条测试当场报出**
`funding_carry:top_n 从 2 调到 6,最大持仓宽度只从 1 变成 1 —— 这个参数没有
真正生效`。七个策略在修好的代码上全部通过。

**写 fixture 时踩的两个坑,都是"测试环境不够真实":**
* 一开始给 400 根小时线(≈16 天),而趋势过滤类策略要的是**日线**
  (`trend_period="1d"`, `trend_lookback=20`)—— 过滤器把所有候选都刷掉,
  一个仓位都开不出来。那不是策略有问题,是 fixture 太短。改成 1600 根(≈66 天)。
* 统一给每个策略传 `lookback`,而 `funding_carry` 根本没有这个参数,注册表
  直接报错拒绝(**它对未知参数是报错而不是静默忽略,这一点是对的**)。
  改成按各策略自己的 `params_schema` 传。
* 资金费也必须给齐、而且**各标的的结算时刻要错开** —— 那既是真实交易所的
  样子,也正是那个 bug 的触发条件;不给的话 `FundingCarry` 一个候选都排不出来,
  测试就退化成"两次都持有 0 个",恒真而无意义。

---

## 把"参数真的生效了吗"这条检查铺到全部声明式参数 —— 揪出一个静默的死配置

上一条只验了 `top_n`。同一个问题对其余几个声明式参数同样成立,逐个实测:

| 参数 | 实测 | 结论 |
|---|---|---|
| `weighting` | equal / inverse_vol / risk_parity 给出**不同**权重 | ✓ 生效 |
| `rebalance` | 1d → 67 次调仓,1w → 10 次 | ✓ 生效 |
| `leverage` | 总敞口/权益的**最大值** 1.0 / 1.8 / 2.7 / 4.7 ≈ 0.94×杠杆 | ✓ 生效 |
| `maker_offset_bps` | **成交 0 笔、降级注记 0 条** | ⚠️ 见下 |

**差点又报一个假 bug。** `leverage=1` 和 `leverage=3` 的**目标权重完全相同**
(都归一化到 1.0),我一度以为它没生效。实际上 `leverage` 是单独传给
`ctx.set_target_weights(..., leverage=...)` 的,在**仓位规模**那一层生效,
不在权重里。看敞口/权益的比值才看得到它,而且比值确实按杠杆缩放。**先量再
下结论**,这已经是这一轮第三次拦住自己了。

**真正的问题是 `maker_offset_bps`。** 策略设了它(改挂限价单)、而引擎的
`limit_resting_bars` 还是默认的 0 时:限价单在下一根开盘价上不能立即成交就被
撤掉,于是**一笔都成不了**。实测 `maker_offset_bps=5` + `limit_resting_bars=0`
→ **成交 0 笔、降级注记 0 条**,回测正常结束,报告一个"收益 0、回撤 0、夏普
算不出来"的结果 —— 看起来不像出错,倒像是"这个策略很保守"。

这个组合在 `RotationStrategy.maker_offset_bps` 的文档字符串里**写着**,但系统
运行时对此一言不发。**又一次"文档写了、系统不说"。**

**改动:** 引擎新增 `_report_never_traded()` —— 有过下单意图却零成交时报一条
降级注记,并在 `limit_resting_bars == 0` 时直接点出最可能的原因。

**判据是"有过下单意图但零成交",不是"零成交"。** 一个信号一直不满足、从头到尾
没给出过目标权重的策略,零成交是它自己的决定,报它只会变成噪声。

**这条前提我一开始没测。** 把它去掉之后,已有的测试**一条都没红** —— 说明
那道防线当时是没人守的。补了一条"从不打分的策略不该被指控"的测试之后,再去掉
前提就会当场失败。

实测三种配置:`maker=None/resting=0` → 242 笔成交、0 注记;
`maker=5/resting=0` → 0 笔成交、**1 条注记**;`maker=5/resting=3` → 53 笔成交、
0 注记。

**Scope:** S

---

## 引擎配置里躺着一个从没起过作用的开关

把"这个参数真的生效吗"这条检查继续往上铺一层,查 `BacktestConfig` 的八个字段
分别是否被读到、是否能从 API 传进来:

| 字段 | 被读取 | API 可传 |
|---|---|---|
| `slippage` / `default_leverage` / `limit_resting_bars` / `fill_requires_trade_through` | ✓ | ✓ |
| `max_deferrals` / `stop_resting_bars` / `liquidity_lookback` | ✓ | ✗(内部默认值,各自有详细文档说明为什么这么定) |
| **`missing_data_threshold`** | **✗ 全仓库零处读取** | ✗ |

**`missing_data_threshold` 从最初一次提交起就是死的。** 有默认值(0.05)、
`git log -S` 显示它跟着 initial commit 一起进来、**全仓库找不到任何一处读它**。
还有一个旁证:`BacktestConfig` 里其余每个字段都写着长长的文档字符串(解释
默认值为什么这么定),**只有它是光的** —— 典型的"占了个位、没实现"。

**这种字段比没有更糟。** 读代码的人看到 `missing_data_threshold = 0.05`,会
合理地以为引擎有一道"缺数据超过 5% 就拦下"的闸;而那道闸根本不存在。真正的
缺数据报告是这一轮里新建的 `app/services/coverage.py`,走降级注记那条路。

**改动:** 删掉它,并补一条**扫描 `BacktestConfig` 全部字段**的测试 ——
声明了却没有任何地方读的字段一律报出来。把字段放回去,这条测试当场失败。

**Scope:** XS,但它关掉的是同一类问题的最后一个已知实例。

**追加:把那条死字段扫描铺到全仓库的 dataclass —— 结果基本是干净的。**

写了一个一次性探针,扫 `app/` 下 151 个文件里全部 `@dataclass` 的字段,找
"声明了但几乎没人用"的。**只揪出两个,而且都比 `missing_data_threshold` 轻**
——它们至少是**被赋过值**的,不是纯粹的空壳:

* `GapFillResult.gaps_before` / `gaps_after`:算出来了、存进去了,但
  `render_gap_fill` 只打印"根数"不打印"处数"。**这是信息丢失,不是死代码。**
  少 100 根 bar,是一次停机造成的一整段、还是散落在 50 个洞里,处理方式完全
  不同;补齐后"还剩 1 处"和"还剩 20 处"同样是两种局面。**已补进报告**,
  并给 `render_gap_fill` 补了三条测试 —— 这个函数此前一条测试都没有。
* `PendingOrder.submitted_at`:被赋值、从不被读。挂单计时用的是另一个字段
  `resting_bars`(计数器),所以它是冗余的。**没有动它**:把它加进
  `CanceledOrder` 的审计记录里确实说得通,但那要改引擎里 7 个构造点,
  为这点收益不成比例;而且它和 `missing_data_threshold` 有本质区别——
  它存的是一个**真实的时间戳**,不会让人误以为存在某条并不存在的策略。

**过程中被自己的测试抓了一次。** 第一次改 `render_gap_fill` 时命令写成
`cd backend && python3 …`,而当时已经在 backend 目录里,`cd` 失败导致 `&&`
短路、**编辑根本没执行**;紧接着的 ruff 检查在未改动的文件上通过了,看起来
一切正常。是新写的那条断言把它抓出来的。

---

## 第一次用像样的数据跑 ML 层 —— 结论与前面完全一致

**先说这个子系统此前的真实状态。** 库里 15 个已完成的模型,全部是玩具规模:
最近一个的 `val_metrics` 是 **训练 43 行 / 验证 12 行**、`folds: 1`、
**`embargo_sufficient: false`**、`ic_summary.sample_periods: 0`(IC 根本算不
出来)。这些数字说明 ML 层从来没有被真正跑过。

**先查了仪表本身是不是可靠的 —— 是。** `embargo_sufficient` 这个标志(训练集
和验证集之间的隔离不够,会漏信息)确实一路传到了前端:
`frontend/src/models/FoldTable.tsx` 里有 `embargoWarning()` 并渲染成
`data-testid="embargo-warning"`。**阴性结论,这一环没问题。**

**然后用现有数据跑了一次真的。** 因子值在库里覆盖 2025-12-31 → 2026-08-24 的
1h,所以不必回填就能拿到远超 43 行的样本:

| | 此前的模型 | 这一次(#21) |
|---|---|---|
| 训练行数 | 43 | **14,417** |
| 验证行数 | 12 | **1,553** |
| 滚动折数 | 1 | **5**(expanding) |
| embargo 充分 | **false** | **true** |

**结果:** r² = **−0.078**(明显差于"直接predict均值")、IC 均值 −0.077、
t = −1.01、p = **0.40**、**5 折里 0 折为正**。

**和前面所有结论完全一致,而且是从第三条独立路径得到的:**

1. 策略层:7 个策略样本外都测不出 alpha,最像样的候选退化成 beta;
2. 因子层:四个动量因子 p = 0.17–0.22,只有 `volatility_20` 显著;
3. **模型层:把六个因子交给 ridge 去组合,样本外 r² 是负的、5 折全负。**

**把弱信号喂给模型并不会凭空长出 alpha。** 单个因子大多没有预测力,组合之后
依然没有 —— 而这次的验证是**有足够 embargo、五折滚动**的,不是之前那种
43 行、单折、embargo 不足的玩具跑法。

**Scope:** 无代码改动(用现有的 ML 训练接口)。

---

## 补测两个此前"数据不够所以没测"的信号族:持仓量与资金费

前面那轮因子 IC 只测了 10 个**价格类**因子,把资金费族和持仓量族排除在外,
理由是当时数据太稀(`funding_rate_3` 只有 630 行 / 4 个合约)。**资金费回填
之后这个理由不成立了**(1515 行 / 19 个合约),持仓量族也有 4846 行 / 18 个
合约。这两族和价格动量是**不同性质的信号**(拥挤度/持仓结构,不是价格路径),
是最有可能带来独立信息的地方,所以补测。

| 信号族 | 因子 | RankIC | t | p | 采样期数 | 平均横截面 |
|---|---|---|---|---|---|---|
| 持仓量 | `oi_change_20` | −0.0265 | −1.06 | 0.292 | **168** | 10.0 |
| 持仓量 | `oi_price_divergence_20` | −0.0011 | −0.04 | 0.967 | **168** | 10.0 |
| 资金费 | `funding_rate_3` | +0.0218 | +0.27 | 0.790 | 45 | 6.7 |
| 资金费 | `funding_momentum_6` | −0.0750 | −0.93 | 0.360 | 45 | 6.7 |

**这两族的结论强度不一样,不能混为一谈:**

* **持仓量族是"测过了,没有"。** 168 个采样期、横截面 10,这个检验的效力是
  够的,而 p = 0.29 / 0.97 —— 没有可辨认的预测力。
* **资金费族是"没测出来",不是"没有"。** 只有 45 个采样期、横截面 6.7,
  这么小的样本本来就很难拒绝原假设;p = 0.79 / 0.36 在这个效力下**说明不了
  什么**。要下结论得等资金费历史再长一些(Gate.io 只给最近 180 天,这是硬
  限制),或者把标的池扩大。

**把"效力不足"说成"没有信号"是这类研究里最常见的自欺**,所以这两行分开写。

**至此,系统里现有的三个信号族全部测过一遍:**
价格类(10 个因子,只有 `volatility_20` 显著)、持仓量类(2 个,无)、
资金费类(2 个,效力不足)。加上策略层和模型层,**同一个结论从五个角度得到
了印证**,而唯一站得住的 `volatility_20` 在组合构建那一步又被"低波动就是 BTC"
消解掉了。

**Scope:** 无代码改动。

---

## 最后一个"数据已经在库里"的信号源:跨交易所基差 —— 也不行,而且差得很远

前面说"要找新信号得引入新数据"。但有一个信号源**不需要引入任何东西**:
BTC/ETH 在 gateio 和 binance 上都有完整的 1h 数据,两者的价差(基差)本身
就是一类经典套利信号。测它不需要任何新采集。

**跨所基差分布(1h 收盘价,各 10,612 个配对样本):**

| 合约 | 均值 | 中位 | p99 | 最大 | **超过往返成本 0.30% 的次数** |
|---|---|---|---|---|---|
| BTC | 0.0077% | 0.0061% | 0.0343% | 0.1458% | **0** |
| ETH | 0.0095% | 0.0073% | 0.0433% | 0.8591% | **1** |

**往返成本怎么算的:** 基差交易是一边做多、另一边做空,再各自平掉 —— 四笔
taker 成交 × 0.075% = **0.30%**(还没算滑点)。

**结论:基差在 21,224 个观测里只有 1 次越过成本线。** 连 p99(0.034%)都比
成本低约 9 倍。这不是"边际上不划算",是**差了一个数量级**。

**但结论的边界要说清楚:这测的是 1h 收盘价的基差。** 真实的跨所套利做的是
**秒级以下**的盘口错位,那种瞬时价差更大、存在时间更短——**本系统没有 tick
或盘口数据,测不了那个层面**,所以上面的结论不能推广成"跨所套利不可行",
只能说"在这套数据的粒度上看不到机会"。

**至此,库里现成的信号源全部检验完毕:**
价格类因子、持仓量、资金费、策略组合、ML 模型、跨所基差 —— **六条路径,
同一个结论。** 再往前走需要的是本系统目前不采集的数据(盘口深度、逐笔成交、
链上流量),那是一个采集层的决定,不是分析层能补上的。

**Scope:** 无代码改动。

---

## 把实时行情采集变成常驻服务 —— 同一个教训的第三次变体

**Problem:** 行情页的「最新价」整列是 `—`,模拟盘的标记价也拿不到实时值。
原因不是代码有问题:`app/cli.py::collect` + `RealtimeCollector` 一直都在,
测试也全过 —— **只是 `docker-compose.yml` 里从来没有它**,它只在有人手动敲
命令时才跑过。

这正是 `PaperTradingDriver` 那个教训的**第三次**变体:
1. `PaperTradingDriver`:写完了、测过了,没人启动 → 模拟盘资金费长期未结算
2. `live_fill_listener`:吸取教训显式声明了服务,但发现 `restart:
   unless-stopped` 挡不住"进程活着、一个订阅都没建起来" → 补了心跳健康检查
3. **实时采集器:两个问题都有** —— 既没进 compose,失效形态也是"进程 Up、
   流断了"

**Plan:** 加 `collector` 服务 + 一条**看数据而不是看进程**的健康检查。

**健康判据比 `live_health` 那套心跳更强一档。** 心跳只能证明"那段代码还在
跑";而采集器本来就把每笔成交写成 `last_trade:{exchange}:{symbol}`(带 `ts`),
直接看这个时间戳新不新,证明的是"**交易所的消息真的进来了**"。不需要另造
一个心跳键。

**判据是"至少有一个订阅的合约最近成交过",不是"每个都新鲜"。** 冷门合约
几分钟没成交是正常的,要求全部新鲜会让健康检查天天在叫 —— 叫到没人看,
比没有检查更糟。而只要流还通着,BTC 每几秒就有成交。

**Verification:**
- [x] `tests/test_collector_health.py`(6 条);fail-closed 那条(时间戳解析
      失败判不健康)还原会失败
- [x] **真实容器实测**:`qt-collector` 起来 → 健康状态从 `starting` 转
      **`healthy`** → Redis 里 BTC 77,275.1 / ETH 2,415.49,时间戳是当下
- [x] **两个方向都验了**:拿一个从没成交过的合约(ZEC)跑健康检查 → 退出码
      **1**;拿当前订阅的合约 → 退出码 **0**

**过程中撞出三件与采集器无关、但会挡住任何人 `docker compose up` 的事:**

1. **compose 用的镜像是三周前的**,里面没有本轮新建的迁移,`qt-migrate` 直接
   `Can't locate revision identified by '0025'` 退出 255。
2. **`docker compose build backend` 不会重建其它服务。** 每个带 `build:` 的
   服务各有自己的镜像(`quant-terminal-migrate` / `-worker` / `-collector`),
   共用同一个 Dockerfile **不等于**共用镜像 —— 我按常识只重建了 backend,
   migrate 仍在用旧镜像,错误一模一样地复现了第二次,查到镜像 ID 对不上才
   反应过来。
3. **`docker compose build`(不带服务名)现在会失败在 `frontend`**:
   `npm run build` 退出码 2。**没有去修**——它与本次改动无关,而且前端在开发
   模式(vite)下跑得好好的;但这意味着**前端镜像现在构建不出来**,如果哪天
   要整套 compose 起,得先解决它。如实记在这里。

**第一版 compose 写法有个转义坑,也记一下:** 我用
`$(for s in $SYMBOLS; do printf " -s %s" "$s"; done)` 去拼重复的 `-s` flag,
compose 当场警告 `"s" variable is not set` 并把 `$s` 替换成空串 —— 那个循环
在容器里根本不会工作。改成直接在环境变量里存**带 `-s` 的完整参数串**
(`COLLECT_FLAGS`),连同 `$$` 转义一起绕开了这层。

**Scope:** S

**追加:采集器一常驻,就把三条用真实 Redis 的测试打红了 —— 这是我引入的。**

`qt-collector` 起来之后全量测试从全绿变成 **3 条失败**
(`test_paper_driver.py::TestRealRedisWiring` 与
`test_paper_engine.py::TestStatelessPriceFallback`)。停掉采集器 → 4 条全过;
起回来 → 又红。**证实是采集器污染,不是代码问题。**

**根因:** `Settings.redis_url` 把逻辑库号写死成 `0`,于是常驻服务持续写
`last_trade:*`/`mark_price:*`,测试往同一批键上写夹具,被覆盖。
**Postgres 那边一直有隔离(测试跑在 `<db>_test` 上),Redis 这边没有。**

**改法就是把同一条隔离补给 Redis:** `Settings` 加 `redis_db`(默认 0),
`conftest.py` 加一个 session 级 fixture 把测试会话切到 **15 号库**
(Redis 默认 16 个库,15 不与任何服务重叠)。

**验证:** 采集器**在跑**的状态下(0 号库 11 个键、15 号库 0 个键),
全量 **2031 passed**。

**这条值得单独记,因为它差点被归错类。** 失败信息看起来完全像代码 bug ——
"标记价没有到达引擎"、"回退到 last_trade 哈希失败";而真实原因是一个刚刚
才常驻起来的后台服务在写同一批键。**测试环境里跑着一个会写共享状态的服务,
它的失败长得和代码缺陷一模一样。**

---

## 修好前端构建,顺带发现我这一轮的 `tsc` 检查一直在检查**零个文件**

**先说最要紧的一条:我这一整轮报的"tsc 干净"全是空的。**

我一直用 `npx tsc --noEmit -p tsconfig.json`,而这个项目的 `tsconfig.json` 是
一个纯 solution 文件:

```json
{ "files": [], "references": [{ "path": "./tsconfig.app.json" }, …] }
```

`files: []` 加上 `-p`,tsc 检查的是**列出来的那些文件**(一个都没有),
`references` 在这种调用方式下根本不会被跟进去。实测:同一时刻
`tsc --noEmit -p tsconfig.json` 退出码 **0**,而真正构建用的 `tsc -b`
报 **13 处错误**。**这个命令从头到尾没有类型检查过任何东西。**

真正的错误全部是我自己造成的:给 `SweepPointOut` 加了 `start`/`end` 之后,
9 处测试夹具没跟着补;`BacktestResults.tsx` 里 `PeriodLine` 的 props 我写成了
`{ ts: string }[]`,而 `simulatedPeriod` 要的是完整的 `EquityPointOut[]`。
**vitest 能过是因为它不做类型检查**,所以 737 个用例全绿也没挡住。

修完 `tsc -b` 0 错误,`npm run build` 通过,前端镜像能构建了。
**以后验证一律用 `npm run build`(= `tsc -b && vite build`),不要再用
`tsc --noEmit -p tsconfig.json`。**

## 整套 compose 起来之后,三个 unhealthy 里两个是健康信号在撒谎

全套起来后:backend / collector / postgres / redis 健康,而
**frontend、worker、live-fill-listener 三个 unhealthy**。逐个查下来性质完全不同:

**1. `frontend` —— 假警报,服务其实是好的。**
容器在 `0.0.0.0:8080` 上监听,宿主机访问映射端口返回 **200**,但镜像里的
`HEALTHCHECK` 打的是 `http://localhost:8080/`。容器 `/etc/hosts` 里 localhost
同时解析到 `127.0.0.1` 和 `::1`,wget 先试 IPv6,而 nginx 只监听 IPv4 →
永远 `Connection refused`。改成 `127.0.0.1` 即可。

**2. `worker` —— 从构造上就不可能通过。**
worker 与 backend 共用镜像,而镜像里烤的 `HEALTHCHECK` 是给 API 写的
(打 `http://localhost:8000/health`);worker 跑的是 `arq`,根本不监听 HTTP。
compose 里 worker 又没有 `healthcheck:` 覆盖,于是**它永远是 unhealthy,
而它其实好好地在消费队列**。

补了 `app/services/worker_health.py`:读 arq 自己每隔一段时间写进 Redis 的
`arq:queue:health-check`(带 TTL,内容是 `j_complete=… queued=…`)。
**判据仍然是"它真的在跑循环"留下的痕迹,不是"进程还在"** —— 与采集器那条
同一条原则。

**3. `live-fill-listener` —— 这条红是对的,不要修。**
`14/14 个实盘账户没有在上报订阅存活`。库里那 14 个实盘账户用的是测试/伪造
凭据,建立不起 WebSocket 订阅,fail-closed 判定不健康**正是设计意图**。
等真实测试网凭据进来它就会转绿。

**为什么前两条值得修,而不是"反正它能用":**
**一个永远红的健康信号比没有信号更糟。** 两个长期 unhealthy 的服务会训练人
直接忽略这一栏,而这一栏里唯一真正有意义的那条(第 3 条)就此被埋掉。修完
之后 `docker compose ps` 里**只剩一条红,而它指着一件真事**。

**最终状态:** 6 个服务 healthy,1 个如实报红;前端 5173 返回 200,
后端 `/health` 返回 `{"status":"ok","db":true,"redis":true}`。

**再追加:采集器常驻之后,测试套出现了两种不同性质的失败,只有第一种是我修掉的。**

**第一种(确定性,已修):键冲突。** 采集器持续写
`last_trade:gateio:BTC/USDT:USDT`,而 `test_paper_engine.py` 的
`real_redis` 夹具用的**正是同一个键名**(`EXCHANGE="gateio"` / `BTC=…`),
两边都在 0 号库。表现是稳定复现的 3 条失败:停采集器 → 全过,起采集器 → 又红。
补上 `redis_db` 隔离(测试走 15 号库)之后这一类消失。**已实测确认隔离生效:**
采集器 `EXISTS last_trade:gateio:BTC/USDT:USDT` 在 DB 0 是 1、DB 15 是 0。

**第二种(间歇性,未修,如实记着):负载下的时序脆弱。** 隔离之后,采集器
在跑时全量仍会**随机**红 1–4 条,而且**每次红的不是同一批**
(`test_paper_api` / `test_paper_engine` / `test_worker_funding_settlement` /
`test_worker_liquidation_sweep` 都出现过);采集器停掉则连续两次 **2034 全过**。

**为什么判断这不是键冲突而是时序问题:** 上面那条 `EXISTS` 已经证明两边在
不同的库;而且如果是数据冲突,失败应该是稳定的同一批,不该每次换人。更像是
采集器持续解析 WebSocket 消息 + 写 Postgres 带来的机器负载,让这些依赖真实
Redis/Postgres 的异步测试里某些时序假设失效。

**没有去修,原因是不想在没查清机制之前乱改测试。** 但这件事必须记下来:
**"跑测试前先 `docker compose stop collector`"不是一个可以靠记忆维持的约定**
—— 它正是这一轮反复在批评的那种"要靠人记得"的东西。真正的修法应该是让这几条
测试不依赖机器负载(或者给它们独立的 Redis/Postgres 实例),那是一件独立的事。

**排查过程中我自己的两次误判,一并记着:**
1. 先怀疑是容器化的 backend/worker/live-fill-listener 抢资源,停掉它们之后
   仍有 3 条红 —— 排除。
2. 查"隔离有没有生效"时,我在**测试跑完之后**去数 15 号库的键数,得到 0,
   一度以为隔离失败。实际上那些键在夹具 teardown 里就被删了,**测量时机本身
   是错的**。改成在测试进程内打印 `settings.redis_url`(得到
   `redis://localhost:6380/15`)才确认隔离是好的。

---

## 把上一条"未查清机制"的间歇失败查到底 —— 是我的隔离有个洞

上一条如实写了"采集器在跑时随机红 1–4 条、每次不同批,没查清机制之前不改"。
这一条查完了,**根因是我自己那个隔离方案有洞,不是负载**。

**关键证据在失败输出的夹具 repr 里:**
`real_redis = <Redis(<Connection(host=localhost,port=6380,db=0)>)>` ——
`db=0`。那个测试连的根本不是我以为的 15 号库。

**根因:** 我第一版写的是
`object.__setattr__(get_settings(), "redis_db", 15)` —— 改的是那个
`lru_cache` 单例。看起来生效(测试里打印 `redis_url` 确实是 `/15`),
但**四个测试文件会调用 `get_settings.cache_clear()`**
(`test_auto_trading_service` / `test_factor_lookup` / `test_worker_auto_trading` /
`test_ml_factor_api`),清完之后 `Settings()` 从环境变量重建 —— 而 `REDIS_DB`
根本没设,于是**悄悄退回 0 号库**,和常驻采集器撞在同一批键上。

**这正好解释了那个"每次红的不是同一批"的现象**:哪些文件受影响,取决于收集
顺序里哪个 `cache_clear()` 先跑。也解释了为什么单文件跑 10 次全过 —— 那时
根本没有 `cache_clear()` 先于它执行。

**最干净的一条证据链**,来自 `test_skips_a_symbol_with_no_mark_price_yet`:
它删掉两个价格键,然后断言"拿不到价格 → settled=0",实际得到 `settled=1`。
因为它连的是 0 号库,**删掉之后采集器在毫秒内又把键写了回去**。

**改法:** 在**任何 `Settings` 被构造之前**写进环境变量
(`os.environ.setdefault("REDIS_DB", "15")` + 一次 `cache_clear()`),
重建也就带得上了。已验证:测试里主动调 `cache_clear()` 之后 `redis_url`
仍是 `/15`。

**顺带修掉一条真的固定 sleep 竞态。** `test_paper_driver.py` 用
`sleep(0.2)` 等 pub/sub 订阅建立、`sleep(0.3)` 等消息投递;负载翻倍
(整套 98s → 198s)时这两个窗口不够用。改成轮询到条件成立,并且因为
**pub/sub 没有回放**,订阅建立前发出去的消息会被丢掉,所以要反复发 ——
相应地断言也必须容忍重复送达(改成比较集合)。负载下连跑 5 次稳定通过。

**最终验证:采集器全程 healthy 在跑,连续三次全量 2034 passed
(102s / 102s / 108s)。** 之前那句"跑测试前先停采集器"的约定不再需要。

**这一条最该记住的:** 我上一条把原因归给了"负载导致的时序脆弱",而真实
原因是隔离没生效。**"看起来像负载问题"是个很容易接受的解释,因为它不需要
再查下去**;真正把它钉死的是失败输出里那个 `db=0` —— 而那行信息在我前几次
只 `tail` 摘要的时候一直被丢掉了。

**追加:给隔离本身加一条自检 —— 因为这次的教训是"隔离失效是无声的"。**

上一条的 bug 坏了整整一段时间,期间**只表现为"偶尔有点 flaky"**,而每一条
失败的报错都长得像功能缺陷(`settled=1 != 0`、`isolated_margin` 对不上)。
根本原因不是那个洞本身有多难发现,是**没有任何一条测试在检查"隔离是不是还
成立"** —— 一个前提条件坏掉之后,只会以别的面貌零散地冒出来。

新增 `tests/test_zz_isolation_selfcheck.py`(`zz` 前缀让它在非随机顺序下排到
最后,验的是"跑完这么多文件、经历过若干次 `cache_clear()` 之后,隔离**依然**
成立"):

* 跑到最后 `redis_db` 仍是 15
* **就地再清一次缓存,隔离仍要成立** —— 原先那版正是死在这里
* **测试绝不能落在 0 号库**(常驻服务在写的那个)
* 环境变量必须是被**赋值**的

最后一条对应另一处收紧:`setdefault` 改成直接赋值。`setdefault` 的语义是
"环境里已经有 `REDIS_DB` 就听它的",而如果哪台机器上恰好有 `REDIS_DB=0`,
隔离就会在那台机器上**静默失效**,刚修掉的 bug 原样复活。**测试隔离不该能被
环境变量顺手关掉。**

**验证:** 把 conftest 退回"改缓存单例"那一版,这几条里**三条当场变红**,
包括最关键的"测试落到了 0 号库"。恢复后全量 **2039 passed**(采集器全程
healthy 在跑)。

---

## 模拟盘自动调仓观察运行 —— 开跑 15 分钟内暴露 4 个真实缺陷

按"先在模拟盘上开自动调仓跑一段时间,看行为是否符合预期,再谈实盘"的思路,
建了账户 198(`自动调仓观察盘`,10 万 USDT,2bps 价差,Gate.io VIP0 费率),
接模型 21(8 个月 · 6 因子 · 5 折滚动,1h,标的池 112 共 16 个合约),
`top_n=3` / 只做多 / 杠杆 1 / 每小时最多调一次 / 三道安全阀全配。

**这不是一次演示,是四个缺陷的发现过程。** 每一个都符合本项目反复出现的
同一种形态:**功能写完了、单测全绿、真实环境里没接上,而且失败是无声的。**

### 缺陷 1 —— 模型产物目录从未挂进任何容器

`docker-compose.yml` 里 backend/worker 只挂了 `./backend/app`,而训练产物写在
`data/ml_models/<id>.joblib`(`app/config.py::model_artifact_dir`)。结果是
**Docker 环境下自动调仓永远加载不到任何模型**:容器里训练出来的随容器消失,
宿主机上训练出来的容器又读不到。第一轮 tick 的审计行是
`模型不可用:...No such file or directory: 'data/ml_models/21.joblib'`。

修复:backend 与 worker 都加 `./backend/data:/app/data`。

### 缺陷 2 —— 采集器写 K 线但从不提交,`--store` 一根也没落过

本项目约定仓储层不提交、由调用方提交(`app/repositories` 里 0 处 `commit`),
而采集器就是这条路径的调用方——它从不提交,`app/cli.py::_run_collect` 又把
session 开着跑到进程结束,`async with session_factory()` 退出时是关闭并回滚。

**无声在哪:** 采集进程连续跑了 9 小时,统计一路显示 `K线 : NN 条`,容器
健康检查全程绿(它看的是 Redis 里的成交新鲜度,而标记价只写 Redis——唯一
进 Postgres 的就是 K 线),`klines` 表里该周期 **0 行**。

**为什么单测没抓到:** `tests/test_realtime_collector.py` 全部用假仓储,
`upsert_klines` 一被调用就算写成功了,假仓储连 session 都没有。

修复:`_store_if_closed` 与断线回补各加一次 `session.commit()`。
测试:假仓储补上会记录提交次数的 `RecordingSession`;新增
`TestKlinesActuallyReachTheDatabase` —— **自带引擎、跨 session 读**,因为
`db_session` fixture 的 `create_savepoint` 会让"提交"和"不提交"看起来一模一样,
在那个夹具里这条断言会退化成永远为真。
实测变异:摘掉提交 → 红;修复前实测 66 根收到 / 0 行落库,修复后 2 根 / 2 行。

### 缺陷 3 —— 一个标的多一根 K 线,整个 universe 塌缩(**已造成一笔方向相反的真实交易**)

`build_panel` 按各标的自己的时间轴外连接,因子取面板**最后一行**。只要有一个
标的比别人多一根线,最后一行就只有它有值,其余全是 NaN,被 `MLFactor.compute`
"任何一个特征缺失就整行不参与预测"正确地剔除——于是全池只剩那一个能打分,
`top_n` 形同虚设,组合 100% 压在它身上。

**实际发生的:** BTC 因上次回填多落一根 1h 线,16 个标的的打分塌缩成只有
BTC 一个,系统全仓买入 BTC(9 万名义,手续费 67.51 USDT)。按共同时刻重新
对齐后,**BTC 在 9 个有数据的标的里排第 7**(−0.00135),第一名是 HYPE
(+0.00432)。**系统做出了一笔与模型判断相反的交易,全程零异常,审计行看上去
完全正常。** 数据参差不是异常情况,是常态(不同交易所、不同回填时间、薄标的
的缺口都会造成)。

修复:`_common_as_of()` 取各标的最新 K 线时间的**中位数**作为共同 as-of
(跑在前面的单个标的拖不动它,落在后面的也拖不动),跑在前面的标的按 as_of
**重新取一遍**——第一版写成"直接截断"是错的,`load_klines` 已按 `lookback+1`
限过量,截断会让它少一根线而变成它自己算不出因子,universe 依然是错的,
只是错的对象换了人(测试当场抓到:"只有 BTC 有分"变成"只有 BTC 没分")。

### 缺陷 4 —— 没有任何东西让 1h K 线前进,而打分不检查数据多旧

worker 的 cron 清单里没有增量回填任务;采集器只落**它配置的那一个周期**的
K 线,而它配的是 `1m`、自动调仓用的是 `1h`。两边对不上,那张表只有人手动
跑 `app.cli backfill` 才会前进——实测停在 **1.5 天前**。而
`load_klines(end=ts, limit=N)` 取的是"最后 N 根",对它们有多旧一无所知,
于是照常打分、照常下单。

修复两处:
* `MAX_SCORE_BAR_AGE_INTERVALS = 3` —— 最新线超过 3 个周期就 `AutoTradingSkipped`,
  把原因写进审计行且**不推进** `last_run_at`(数据一恢复就自动继续)。
  配错的后果从此是"不交易"而不是"乱交易"。
* 采集器周期改 `1h`、标的改成标的池那 16 个(现有 6 个的超集)。切走 `1m`
  不丢任何东西——因为缺陷 2,1m K 线从来就是 0 行。

### 结果

全量 **2042 passed**(2039 + 3 条新用例),三处修复各自变异验证过,
ruff / mypy --strict 干净。回填补齐 1.5 天空洞后 16 个标的全部齐平。

**这次观察运行本身就是最有力的论据:** 全链路单测早就绿了,四个缺陷没有
一个是靠读代码或跑测试发现的,全部来自"让它在真实环境里自己跑一轮"。
在实盘上,缺陷 3 那种"看起来正常、方向相反"的交易是花真钱的。

### 缺陷 5 —— 一个账户的凭据解不开,整轮实盘对账停摆

`_sweep_live_reconciliation` 里 `adapter = make_adapter(account, credentials)` 写在
每账户的 `try` **外面**。构造适配器要解密凭据,而解密会失败(密钥是占位符、
密文是用另一把密钥加的、凭据行损坏)——这个异常直接冲出整个循环,**排在它
后面的实盘账户这一轮全都不会被对账**,而单账户失败本来是设计好要"跳过、
下一轮再试"的(`except` 分支里写得清清楚楚)。

实测:一个占位的 `CREDENTIAL_ENCRYPTION_KEY` 让这个 cron 每 30 秒抛一次未捕获
异常。它不是无关紧要的噪声——实盘自动调仓判定"连接健康"的两条判据里,第一条
就是"`last_verified_at` 足够新",而刷新它的正是这个 cron。

修复:`make_adapter` 挪进 `try`,`finally` 里加 `if adapter is not None`。
测试 `TestOneBrokenAccountDoesNotStopTheSweep`:两个实盘账户,第一个构造失败,
断言第二个的订单**照常对账完成**。变异(挪回 try 外)当场变红。

### 缺陷 6 —— 回填把**未收盘**的 K 线写进历史表,而且永久冻结

`app/services/backfill.py` 里没有任何"只收已收盘 K 线"的过滤,交易所 REST 会把
当前正在形成的那根一起返回。而 `upsert_klines` 用的是
**`ON CONFLICT DO NOTHING`** —— 半成品一旦写进去就**永久冻结,以后任何一次
回填都不会再纠正**。

`app/services/realtime.py::_store_if_closed` 一直守着这条不变量,并把违反它
称为"最隐蔽的未来函数之一":一根会随时间变化的**历史** K 线,回测照样跑得出
曲线,只是那条曲线描述的是一个不存在的市场。**两条写同一张表的路径,只有
采集器那条守规矩。**

实测两半都验了:
* 08:25 回填 BTC,库里 08:00 存成 `close=77287.00 / vol=696.18`;
  十分钟后交易所对同一根给出 `close=77108.70 / vol=1190.58`。
* 重跑回填报告"拉取 33 / 新增 0",库里的值**一字未变**。

**污染规模(近 48 小时窗口,16 个标的,与交易所逐根比对):**
752 根里 **35 根实质性错误(4.7%)**,全部落在"每次回填运行时正在形成的那根"。
最严重的 AKE 09-02 08:00 **只记到真实成交量的 7.2%**,ETH 14.1%,BNB 13.0%。

修复:新增 `_closed_only()`,在 `_store` 这个唯一收口处丢掉未收盘的那根
(KLINE 与 MARK_PRICE_KLINE 两类都过它)。`interval` 解析不出来时保守放行——
不认识周期就无从判断收盘时刻,宁可写进去也不要静默丢数据。
测试两条,**正反两半都要**:未收盘的那根不落库;`now` 推过收盘时刻后它必须
正常落库——否则这个过滤会变成一个静默的数据缺口,比它要修的问题更难发现。

**尚未处理:库里已有的历史污染。** 修复只挡住新的,存量那些错误的行仍在
(`ON CONFLICT DO NOTHING` 决定了它们不会被自然纠正)。要修得删掉再重拉,
属于会动历史数据的操作,留给用户决定。

### 缺陷 7(表述,但会让人把安全阀配错)

`max_notional_per_tick` 的提示语(后端报错 + 前端表单)都写成"目标仓位名义
价值",而代码算的是 `sum(order.qty × mark)`,即**本轮下单成交额**(平仓单 +
建仓单都算)。一轮完整换仓要先平旧仓再建新仓,成交额约为目标仓位的两倍——
按字面理解去配这道阀,第一次换仓就会被拒。

实测:权益 10 万、目标仓位 9 万,一轮换仓成交额 **17.97 万**,被配成 12 万的
阀整单拒绝(阀本身的行为完全正确,是提示语会误导)。后端报错改成"本次调仓
下单成交额 …(平仓+建仓合计,N 笔)",前端标签与说明同步改。

### 修复后的实际运行(账户 198,3 小时自主运行)

| | bug 版(tick 12) | 修复后(tick 14) |
|---|---|---|
| 打出分的标的 | **1 / 16** | **16 / 16** |
| 目标持仓 | 100% BTC | ACE / BEAT / LINK 各 1/3 |
| BTC 真实排名 | — | **16 个里倒数第一**(−0.00201) |

之后 09:35、10:40 各自主调仓一次,持仓轮换到 AKE / H / LINK。
**12 笔成交,累计手续费 302.86 USDT**;权益 99918(交易 +221,手续费 −303,
净 −82)。采集器接管后 1h K 线自动前进,16 个标的齐平。

**每小时一轮、每轮约 100 USDT 手续费 = 每天约 2400 USDT,年化约 88% 的权益。**
这个数量级本身就说明:在没有已验证 alpha 的前提下开全自动,手续费是唯一
确定会发生的事。

### 缺陷 8(未修,已定位)—— Redis pub/sub 不受 `REDIS_DB` 隔离,测试会被真实采集器污染

本轮全量套件里 `test_market_ws.py::test_does_not_receive_wrong_exchange` 单独一条
失败,单跑却通过。**不是 flaky。**

这轮早先建立的测试隔离(`conftest.py` 把 `REDIS_DB` 赋值为 15)保护的是 **key**;
而 `PUBLISH`/`SUBSCRIBE` 在 Redis 里是**全实例的,`SELECT` 对它没有任何作用**。
`quant:mark_price` / `quant:trade` / `quant:kline` 三个频道因此在测试库和生产库
之间完全打通。

**直接验证(不是推断):** 在 DB 15 上 `redis-cli -n 15 subscribe quant:mark_price`,
收到的是采集器发往 DB 0 的真实行情:

```
{"exchange": "gateio", "symbol": "ETH/USDT:USDT", "mark_price": "2369.92", ...}
{"exchange": "gateio", "symbol": "LINK/USDT:USDT", "mark_price": "10.944", ...}
```

那条测试订阅 gateio + BTC 的 mark_price 后断言"收到的第一条 `mark_price` 是
64000",而先到的是采集器推的真实价格。采集器标的从 6 个改成 16 个之后消息速率
上升,撞上的概率也随之变高。

**修法(未做,是一次真实的重构):** 把三个频道名也纳入同一套隔离,例如按
`redis_db` 加前缀(`quant:15:mark_price`),让频道获得和 key 一样的隔离。
代价是 `MARK_PRICE_CHANNEL` 等三个模块级常量要变成惰性求值——`app/api/ws.py`
把它们当 dict 的 key 用、`app/services/paper_driver.py` 拿收到的频道名和它们
比较,这两处的模块级表也要跟着变成惰性构造。共 6 个文件、34 处引用。

**在此之前,判断标准是:** 采集器在跑时看到 `test_market_ws.py` /
`test_paper_driver.py` / `test_realtime_collector.py` 里"收到的第一条消息不对"
这类失败,先想这一条,不要当成功能缺陷去查——这正是上一次隔离失效时浪费掉
时间的形态。

---

## 续:缺陷 8 修复 + 又两个缺陷(9 号是正在花钱的那个)

### 缺陷 8(已修)—— 频道名纳入同一套隔离

`_channel()` 按 `redis_db` 给三个频道加前缀:0 号库保持原样(生产零行为变化、
不需要迁移),其余库带库号。三个裸常量**删掉不再暴露** —— 留一个不带命名
空间的常量在模块里,任何一处忘了包一层就会静默把隔离打穿,而症状还是那副
"偶尔 flaky"的样子。

`app/api/ws.py` 的 `CHANNELS` / `CHANNEL_LABELS` 从模块级常量改成函数:
频道名现在依赖 `REDIS_DB`,而测试夹具是在 import **之后**才改环境变量的,
模块级 dict 在 import 时就固化成没有命名空间的那一套,隔离照样打穿。
`VALID_CHANNEL_LABELS` 保持常量——那是客户端写的短标签,和 Redis 频道名是
两回事。

**实测隔离(采集器在跑):** `redis-cli -n 15 subscribe quant:mark_price:db15`
5 秒收到 **0** 条;同时 `subscribe quant:mark_price`(裸频道)收到 **50** 条。

改的过程中有一条测试写死了字面量 `"quant:trade"` —— 命名空间生效才把它暴露
出来,顺手改掉。

### 缺陷 9 —— 引擎拿陈旧成交价当"当前价",而新鲜的标记价就在旁边

`paper_engine._current_price` 只 `hget` 出 `price` 字段,**从不看时间戳**。
于是成交流死掉之后 key 还在、值还读得出来,引擎就一直用它——只有 key
**不存在**时才回退到标记价,key 存在但**陈旧**时不会。

`app/services/realtime.py` 里就有现成的 `is_stale()`,写入侧的注释还专门写了
这个字段的用途:"时间戳是必需的:消费方要靠它判断数据是否陈旧。没有它就无法
区分'价格没变'和'数据流死了'"。**缺的是消费侧真的去看它。**

**实测(正在发生,不是构造出来的):** 采集器三条流各自独立重连,成交流在
13:56 断了、标记价流还活着,进程照样 Up(健康检查这次抓到了,因为它量的正好
是成交流;之前 K 线流死掉时就没抓到)。15:36 时:

| | 引擎会用的成交价 | 旁边的新鲜标记价 |
|---|---|---|
| BTC | 77018.4 (@13:56) | 77263.1 (@15:36) |
| ETH | 2398.56 (@13:56) | 2393.14 (@15:36) |

15:02 那轮自动调仓把 H/USDT:USDT 成交在 **0.07559**,当时真实标记价
**0.07892** —— 差 **4.4%**。

**顺带发现写入侧的不对称:** 标记价记录带 `received_at`,成交记录只有 `ts`。
`is_stale()` 明确以 `received_at` 为准(两边时钟可能有偏差,真正关心的是
"我方多久没收到新数据了")。给成交记录补上了这个字段。

修复:`_current_price` 改成读整个哈希 → 新鲜的成交价优先 → 陈旧就用新鲜的
标记价 → **两个都陈旧返回 `None`**(`plan_rebalance` 拿不到价就跳过那个标的,
自动调仓少做一笔,而不是按虚构的价格做一笔)。阈值复用
`collector_health.MAX_FEED_AGE`(3 分钟),和健康检查同一个数。

测试三条,**正反两半都要**:陈旧成交让位给新鲜标记价;**新鲜成交仍然优先**
(不能把"拒绝陈旧"做成"永远不用成交价");两个都陈旧就拒绝成交。
两处变异各自杀死对应用例。

顺带修正了一批测试夹具:20 处写 `LAST_TRADE_KEY` 时不带 `received_at`,或者
带一个固定的过去时刻——**假件不忠于生产,测出来的就是一条生产中不存在的
路径**,这轮已经因为同样的原因吃过亏(假仓储没有 session,漏掉的提交永远
看不见)。

### 未修,已定位:长驻引擎的内存缓存没有同一道检查

`PaperTradingDriver` 持有的是**长驻**引擎,`_last_trade`/`_marks` 靠推送更新。
流死掉时缓存会冻结在最后一个值,而 `_current_price` 的开头就是
`if symbol in self._last_trade: return ...` —— 走不到刚加的新鲜度检查。

**没有顺手改,因为 `_marks` 是直接传给内核函数的纯数据**(`kernel_set_leverage`
等,AD-1 边界),改它的类型会波及内核契约。正确做法是另存一份
"各标的缓存价的写入时刻",只在 `_current_price` 里查——是一次独立的改动,
不该混在这一轮里。

自动调仓这条路径**不受影响**:它每轮 `create()` 一个全新引擎,缓存是空的,
价格全部来自刚修好的 Redis 读取路径。受影响的是驱动器长驻那条(强平扫描、
资金费结算)。

### 夹具收口:`seed_last_trade` / `seed_mark_price` 进 conftest

缺陷 9 的新鲜度检查打红了一批既有测试,原因全都一样:各测试文件各写各的行情
夹具,普遍只 `hset(key, "price", p)` 一个字段,或者把逻辑测试时刻同时写进
`ts` 和 `received_at`。而生产里 `RealtimeCollector._consume_trades` 写的是
六个字段,`received_at` 恒等于本地收到的那一刻。

**这不是"修测试去迁就实现",是夹具本来就不忠于生产。** 同一个毛病这轮已经
咬过两次:假仓储没有 `session`,采集器漏掉的提交因此永远看不见;假 Redis
记录没有 `received_at`,"用陈旧价下单"这条路径因此永远测不出来。

所以这次把"一条鲜活的行情记录长什么样"收口到 `tests/conftest.py` 的
`seed_last_trade()` / `seed_mark_price()`,而不是在 8 个调用点各补一句——
下一个写测试的人不会再造一份不忠于生产的假件。

### 关于这一轮的失败列表:我反复只 `tail` 摘要,又把详情丢了

中途有几次全量报了 17 / 21 / 29 条失败,集合每次都不一样、横跨 universe /
screener / backtest_api 这些根本不碰价格的模块。**我同时开了两个 pytest 打
同一个测试库** —— 这轮早先就记过"并发跑 pytest 会产生幻影失败"。
而真正属于我的那部分(夹具不忠于生产)混在里面,靠 `tail -8` 的摘要根本
分不出来,得完整捕获 FAILED 列表逐条看才能分。

### 补完:长驻引擎的内存缓存也过同一道新鲜度检查

上一条留的口子补上了。`_current_price` 开头的缓存捷径
(`if symbol in self._last_trade: return ...`)原本直接把冻结的值当"当前价"
返回,连刚加的 Redis 那道检查都走不到 —— 而 `PaperTradingDriver` 持有的正是
**长驻**引擎,流死掉时这两个 dict 不会报错,只是停在最后一个值上。

**没有改 `_marks` 的类型**,而是另开一个 `_price_learned_at: dict[str, datetime]`
记"本地什么时候学到这条价"。理由是 `_marks` 会原样传给内核函数
(`liquidate` / `kernel_set_leverage` / `validate_order`,AD-1 边界),改它的
形状会波及内核契约;而这里需要的只是"这条缓存有多旧",和内核无关。

判据用**本地学到的时刻**而不是行情自带的 `ts`,与 `realtime.is_stale` 同一个
理由(两边时钟可能有偏差,真正关心的是"我方多久没拿到新数据了");阈值复用
同一个 `MAX_FEED_AGE`,全系统对"行情算不算新鲜"只有一个数。没有记录过写入
时刻的判为不新鲜(fail-closed):拿不准时应该回 Redis 现取,而不是拿一个来路
不明的缓存值去成交。

测试两条,**正反两半**:冻结的缓存让位给 Redis 里的新鲜价;**新鲜的缓存仍然
直接用、不回 Redis**(不能把"缓存会过期"做成"缓存永远不算数"——那是把一个
推送驱动的设计退化成轮询)。两个变异(`if True` / `if False`)各杀死对应的
那一条。

**仍未动:内核那侧的 `_marks` 没有新鲜度概念。** `liquidate()` 拿到的就是
"账户当前已知的全部标记价",里面可能混着陈旧条目。这不能靠"把陈旧的条目
过滤掉"来修 —— `refresh_marks` 的文档字符串已经写明,`_marks` 缺哪个合约,
风险计算就会**静默跳过**那个仓位对 equity/维持保证金的贡献,过滤等于制造
一个更隐蔽的错误。正确的做法应该是在跑强平判定之前先确认这一轮拿到的标记价
是完整且新鲜的,拿不到就整轮跳过 —— 那是 `sweep_liquidations` 那一层的改动,
不是这里。

### 观察盘的 +30% 是假的 —— 我把流动性闸留空了

跑到第 25 轮时权益 130,779(+30.8%,38 笔成交,手续费 504)。**这个数字不能
当结果看。** 我建配置时 `max_bar_participation` 留空,流动性闸因此是关的,
成交假设了无限深度。持仓相对真实市场深度:

| 标的 | 持仓量 | 该小时全市场成交量 | 占比 |
|---|---|---|---|
| H | 580,720 | 486,500 | **119.4%** |
| ACE | 238,221 | 1,239,327 | 19.2% |
| BTW | 80,800 | 831,200 | 9.7% |

**H 那笔仓位比整整一小时的全市场成交量还大。** 这种仓位在真实市场里建不
起来,更不可能建在引擎假设的那个价上。

讽刺的是 `app/services/liquidity_guard.py` 的文档字符串精确预言了这件事:
"AKE 的 1h `quote_volume` 中位数是 8000 美元——这一单是那个市场整整一小时
全部成交额的 208%"。**闸建好了、测过了,而默认是关的,我配的时候留空了。**

这是"每个改变行为的特性默认关闭"这条项目惯例的一个代价:对于一个决定
结果真不真的开关,默认关闭意味着**默认配置产出的是没有意义的数字**。
已把 `max_bar_participation` 配成 0.1(典型 bar 名义额的 10%),后续观察
从这里重新开始计。

**给未来的自己:** 模拟盘上任何漂亮的收益,先问"流动性闸开着吗、仓位占
一根 bar 的百分之多少",再问别的。

### 补完:强平扫描缺任何一个持仓合约的标记价就整轮跳过

上一条点名留下的那件事做完了。`_sweep_liquidations` 原先的守卫是
**"一个合约都拿不到行情才跳过"**:

```python
if not marks:
    continue  # 一个合约的行情都拿不到,这一轮没法判定,跳过
```

于是账户持 3 个仓、只拿到 1 个价时,它会拿着**不完整**的标记价集合去跑全仓
强平判定。而 `PaperTradingEngine.refresh_marks` 的文档字符串正好写明了后果:
`_marks` 缺哪个合约,`account.py` 的风险计算就会**静默跳过**那个仓位对
equity/维持保证金的贡献 —— 少算抵押物还是少算风险,判定结果都可能反过来。

同一个文件里已有的
`test_..._uses_marks_from_all_held_symbols_not_a_partial_set` 钉的是"灌完再判",
**没有人钉"灌不全就别判"** —— 差的正是这一半。

这个洞一直存在,但在 `paper_engine._current_price` 加上新鲜度检查之后**更容易
被踩到**:陈旧行情现在返回 `None`,而不是拿旧价顶上。修一个洞让另一个洞
浮出水面,是这轮反复出现的形态。

**方向选"跳过"而不是"按现有的判"**:强平不可逆,而这个 cron 每分钟跑一次
—— 该强平的晚一轮代价有限;按错误的 equity 误杀一个健康账户,不可逆。

**但停下来必须出声**:新增 `skipped_accounts` 计数 + 一条点名到合约的
warning。它持续不为 0 意味着行情有缺口(某条流死了、某个合约不在采集范围内),
那是要人去看的,不是可以一直安静跳过的常态。返回值多一个键,4 处精确字典
断言跟着更新 —— 新计数器就是契约的一部分。

测试:两个仓位、只抹掉其中一个的行情(老守卫在这里**不会**触发),断言
整个账户被跳过**且两个仓位都原样留着**。变异(退回老守卫)当场变红,
其余 5 条仍绿。

### 修正:开闸不能救回一个已经污染的账户

上一条写的"已把 `max_bar_participation` 配成 0.1,后续观察从这里重新开始计"
**是错的**。开闸之后的第一轮(tick 26)`skipped` 是空的,因为目标仍是同样
那三个标的,订单只是小额再平衡;而已经建起来的超额仓位**闸不会去动它**——
它的设计是"只拦加仓、永不拦减仓",也就同样不会强制减仓。

开闸后的实测占比:

| 标的 | 占该小时全市场成交量 |
|---|---|
| H | **84.7%** |
| ACE | **52.9%** |
| BTW | 9.6% |

账户 198 的权益因此被永久污染:它持有的是一组真实市场里建不起来的仓位,
之后每一轮的盈亏都建立在这个基础上。**闸只能防止新的超额建仓,救不回已经
建成的。**

处理:198 停掉自动调仓、保留历史作证据;新建 **账户 199**(同样配置,
但 `max_bar_participation=0.1` 从第一轮就生效)重新开始观察。

**教训比修正本身重要:** 我先是漏配了一个决定结果真不真的开关,然后又假设
"补上开关"等于"结果从此可信"。安全阀防的是未来的动作,不会回溯清理它没
拦住的那些后果 —— 配错安全阀的代价里,有一部分是不可撤销的。

### 干净账户的第一轮:**三个标的全部被拦,一单没下**

账户 199(闸从第一轮生效)的 tick 27:`order_count = 0`,权益仍是 100,000,
零持仓零成交。三个目标标的全部进 `skipped`:

| 标的 | 下单名义额 | 该标的一根 bar 典型成交额 | 占比 |
|---|---|---|---|
| ACE | 30,013 | 196,366 | 15% |
| BTW | 29,961 | 143,505 | 21% |
| **H** | 30,012 | **36,488** | **82%** |

**这是整个观察实验最重要的结果,而且它是一个可执行性结论,不是收益结论:**
10 万 USDT、1 倍杠杆、top_n=3 的配置下,这个模型选出的标的**全都太薄,一单
都下不出去**。

按各标的的典型 1h 名义成交额倒推"这个策略最多能管多少钱"
(单标的仓位 = 权益 × 0.9 / 3,要求 ≤ 典型 bar 名义额的 10%):

| 若选中 | 可支撑的账户权益 |
|---|---|
| H | **12,245** |
| WLFI | 16,430 |
| LINK | 46,779 |
| ACE | 65,296 |
| BTC / ETH | 4,800 万 / 6,000 万 |

**约束由最薄的那个被选中的标的决定。** 模型偏好薄标的(动量类因子在微盘上
更容易出高分),所以实际可管资金接近表格上端:**一万多美元,不是十万。**

这同时给了 198 那个 +30.8% 一个彻底的解释:**它的全部收益来自闸永远不会
放行的交易。** 不是"收益偏高",是那些交易在真实市场里不存在。

**对"能不能全自动"这个问题,这条比之前任何一条都更直接:** 机制上能;
但在这套模型 + 标的池 + 10 万本金下,开着必要的安全阀跑,系统的正确行为
就是**什么都不做**。想让它有事可做,要么把本金降到一万量级,要么换一个
选得出流动性足够标的的模型 —— 两条都是策略决策,不是工程问题。

---

## 两天后回看观察盘:一个决定性结果 + 两个新缺陷

### 结果:开着流动性闸跑 41 小时,策略跑输市场 8 个百分点

账户 199(闸从第一轮生效)09-02 21:20 → 09-04 14:30,46 轮、20 轮下过单、
32 笔成交、手续费 379。

| 同期(41 小时) | 收益 |
|---|---|
| **策略(199,闸开)** | **−6.26%** |
| 等权 universe | **+1.91%** |
| BTC | **+4.69%** |
| 它当前持有的 AKE | **−16.65%** |

**在一个上涨的市场里亏 6%,而且正好抱着全池最差的那个。** 对照账户 198
(闸关)那个 +30.8% —— 同一个模型、同一个标的池,唯一的差别是订单有没有被
约束到可执行的规模。

顺带修正我上一条的预测:我说过"后续每轮预计都是 0 单",**错了**,46 轮里有
20 轮真的下了单。闸拦住的是超额的那部分,不是全部。

### 生产里确认生效的修复

* **陈旧兜底**:K 线在 09-04 07:00 停更后,10:45–11:05、13:15–13:25、14:30
  等轮次都被正确拦下并记明原因,`last_run_at` 不推进所以每 5 分钟重试。
* **对账不再整轮掀掉**:日志现在是"账户 52 对账失败,**这一轮跳过,下一轮
  再试**",后面的账户照常处理。
* **行情新鲜度检查**:成交流 09-03 03:42 死后,引擎没有拿 35 小时前的成交价,
  而是回退到了仍然活着的标记价。

### 缺陷 11(未解释)—— 陈旧检查有三轮没有生效

K 线冻结在 07:00 之后,大多数轮次被正确拦下,但 **11:10、12:10、13:30 三轮
通过并走完了完整打分**(age 分别是 4:10 / 5:10 / 6:30,全都超过 3 小时上限)。

已经排除的:数据被删(07:00 之后任何合约都没有 1h 线,且 app 里没有删除
路径)、跑的是旧代码(容器内代码含检查,现场调用一次真实 tick 会正确拦下)、
两个 worker(只有一个)、`ts` 取自排队时刻(是执行时刻,`created_at ≈ ts`)。
四轮的 `scores` **逐字节相同**,证明它们用的是同一份冻结数据。

**我解释不了,不打算编一个原因。**

### 缺陷 12 —— `migrate` 服务看不见新增的迁移,而且是静默的

`backend` 挂了 `./backend/alembic`,**唯一职责是跑迁移的 `migrate` 没挂**,
迁移脚本只烤在镜像里。于是"写一个新迁移然后 `docker compose run --rm migrate`"
是一次**静默空操作**:alembic 认为已在 head,退出码 0、日志一切正常,而库里
那一列始终不存在。加 0026 时当场踩到。修复:给 migrate 挂上 alembic 与 app。

### 针对缺陷 11 的改动:审计行记录它看到的行情时刻

`auto_trade_runs` 新增 `data_as_of`(迁移 0026)。**`ts` 是"这一轮什么时候
跑的",`data_as_of` 是"它看到的世界停在什么时候",两者之差就是决策依据有
多旧。** 成功与跳过都写——跳过时它恰恰是跳过的原因本身,所以
`AutoTradingSkipped` 也带上了这个字段。

这不是修好了缺陷 11,是**让下一次可诊断**。这轮查不下去的直接原因就是审计行
里没有这个数字,只能靠推理。`model_id` 当初进这张表是同一个理由,而行情时刻
比模型更该记:它决定了这一轮的决策依据是不是真实的,而且过了就没了。

**给 `data_as_of` 配了测试**(`TestAuditRowRecordsTheDataTimestamp`),成功与
跳过各一条,两处变异各杀死对应的那一条。加一列却不断言它真的被写进去,
就正是这轮反复找到的那个形态本身 —— 写完了、没接上。

### 会话至此的缺陷清单(12 个)

| # | 缺陷 | 形态 |
|---|---|---|
| 1 | 模型产物目录没挂进容器 | 写完没接上 |
| 2 | 采集器写 K 线从不提交 | 写完没接上 |
| 3 | 一个标的多一根线 → universe 塌缩 | **造成过一笔方向相反的交易** |
| 4 | 没东西让 1h K 线前进 + 打分不看数据多旧 | 写完没接上 |
| 5 | 一个坏凭据掀掉整轮对账 | try 边界画错 |
| 6 | 回填写入未收盘线且永久冻结 | 两条写同一张表的路径规矩不一致 |
| 7 | 安全阀提示语会让人配错 | 表述 |
| 8 | pub/sub 不受 `REDIS_DB` 隔离 | 隔离只做了一半 |
| 9 | 用陈旧成交价下单 | 消费侧不看写入侧特意给的时间戳 |
| 10 | 强平判定可能跑在不完整的标记价上 | 守卫只覆盖一半 |
| 11 | 陈旧检查有三轮没生效 | **未解释**,已加 `data_as_of` 让下次可诊断 |
| 12 | `migrate` 看不见新迁移 | 静默空操作 |

另有两条不是代码缺陷但更值得记的:
* **观察盘 +30.8% 是假的** —— 流动性闸默认关闭而我没开;那个闸的文档字符串
  早就精确描述过这个场景。**代码写对了不等于它在起作用。**
* **开闸救不回已经污染的账户** —— 安全阀防的是未来的动作,不回溯清理它没
  拦住的后果。配错安全阀的代价里有一部分不可撤销。

### 缺陷 13(根因)—— `_fan_in` 在所有订阅任务死掉时永久挂起

**本会话四次"行情流永久死亡"是同一个 bug。** `CcxtAdapter._fan_in` 原本是:

```python
while True:
    done = [t for t in tasks if t.done()]   # 只在这里检查
    if done:
        await done[0]
    yield await queue.get()                 # 阻塞在这里
```

那道检查只有在**取到一个元素之后**才会再跑一次。而各合约的订阅共用一条
WebSocket,一次超时会让它们**一起**炸——队列从此再无新元素,`queue.get()`
永久阻塞,检查到不了,异常抛不上去,`RealtimeCollector._supervise` 那个
"永不放弃"的重连循环压根不知道出了事。

注释写的"任一订阅任务异常退出时必须向上抛,交由上层重连"意图完全正确,
实现漏了"所有任务都死了就再也没人来唤醒我"这一半。

**为什么排查了这么久才找到:**
* 退避不是问题(`max_delay` 封顶 60 秒)
* `_supervise` 的重连循环本身是对的
* 现有测试 `test_one_stream_failure_does_not_kill_others` 覆盖的是"一条流死、
  另一条活",而这个 bug 要求**同一条流的全部 pump 一起死**
* 唯一的线索是日志里那句 `Future exception was never retrieved` ——
  pump 的异常没有任何人取走的直接证据,我前几次都当成噪声划过去了

**实测形态**:采集进程 Up 数十小时、容器健康检查绿(它看的是另一条还活着的
流),而 K 线流已经死了 6~35 小时。发生时间:09-02 07:30(K线)、
09-02 13:56(成交)、09-03 03:42(成交)、09-04 08:00(K线)。

修复:把"等队列"和"等订阅任务死掉"放进同一个
`asyncio.wait(..., FIRST_COMPLETED)`。订阅任务一死立刻上抛,哪怕这一轮同时
也取到了元素——丢掉那一个元素可以接受(上层会重连,K 线还有断线回补),
晚一步发现"少订阅了一个合约"不可接受。

测试两条,**正反两半**:所有 pump 死掉时立刻抛(**必须带超时**,因为修复前
的失败形态不是断言不成立而是永远挂住);正常流仍照常出数据(不能把
"检测死亡"做成"什么都收不到")。变异退回旧写法,第一条当场 `TimeoutError`。

**这个 bug 是前面好几条的上游**:K 线停更 → 陈旧兜底拒绝下单 → 观察盘长时间
不交易;成交流停 → 引擎差点拿陈旧价成交(缺陷 9)。修好它,那些安全阀才
回到"兜底"的位置,而不是天天在挡主路。

---

## 缺陷 11 的答案:宿主机上有一个跑了 4 天旧代码的 worker

我之前写"缺陷 11 无法解释,不打算编一个原因"。**现在有答案了,而且它比一个
代码 bug 更糟。**

```
PID 28707  Tue Sep 1 17:05  已运行 3 天+  .venv/bin/arq app.worker.WorkerSettings
PID 92127  Tue Sep 1 12:xx  已运行 3 天+  .venv/bin/uvicorn app.main:app
```

宿主机上有两个 09-01 启动的进程。**Python 在启动时加载模块**,所以它们跑的是
本会话全部改动之前的代码。而 `lsof` 证实:

* arq worker 连着 **localhost:5434**(容器 Postgres 的映射端口)
* 也连着 **localhost:6380**(容器 Redis 的映射端口)

**它和 `qt-worker` 消费同一个 arq 队列、写同一个数据库。**

### 这一次性解释了三件事

1. **缺陷 11** —— 11:10 / 12:10 / 13:30 那三轮"陈旧检查没生效",是宿主机
   worker 跑的:它的代码里**压根没有陈旧检查**(那是 09-02 才加的)。
   代码没问题,是另一个进程在跑旧代码。
2. **`data_as_of` 写不进去** —— 迁移后 13 轮全部为空,旧代码的 `record_run`
   不传这个字段。**新 worker 一轮都没抢到。**
3. **3 秒内两条重复轮次** —— 两个 worker 各跑了一遍。

### 我排查时错在哪

查"是不是两个 worker"时我只跑了 `docker ps`,**只看了容器,没看宿主机**。
在一个既能容器化跑、又能本地 `uv run` 跑的项目里,这是个明显该查的地方,
而我把"没有第二个容器"当成了"没有第二个 worker"。

### 影响范围

**API 那条线没问题**:8000 端口归 Docker,`curl` 打的是容器 backend。

**受影响的是 arq 那条线**:自动调仓、资金费结算、强平扫描、对账 cron。
本会话里所有关于 worker 行为的"生产验证"结论,可信度都要打折——具体哪一轮
由谁跑的,在 `data_as_of` 这一列存在之前无从区分。账户 198 的 +30.8% 与
账户 199 的 −6.26%,都是在这种双 worker 状态下跑出来的。

### 待处理(需要用户确认)

停掉这两个宿主机进程。它们是用户自己启动的、不是我起的,虽然停掉可逆
(重新 `uv run` 即可),但那是用户机器上的进程,不该我替他决定。
在停掉之前,观察盘的任何新数据都不可信。

### 缺陷 14 —— 静默挂住的订阅流:第二种机制

杀掉宿主机 worker 之后,采集器状态给出了一个**干净的自然实验**:

| 流 | 状态 | 代码路径 |
|---|---|---|
| **K 线** | **活着 17 小时** | `_fan_in`(缺陷 13 已修) |
| 成交 | 死于 15:14,已 16.7 小时 | `while True: await watch_*` |
| 标记价 | 同上 | 同上 |

同一个进程、同一次重启,修过的路径活下来了,没修的两条一起死了。

**机制不同**:缺陷 13 是订阅任务死了没人看;这一个是底层 WebSocket **静默**
死亡——不抛异常、不关闭迭代器,只是再也不来消息,裸 `async for` 于是永远挂在
那一次 `__anext__` 上,`_supervise` 这个"永不放弃"的循环压根不知道出了事。

修在 `_supervise` 而不是每个 `watch_*` 里:**一处覆盖全部三条流,也覆盖将来
新增的**。每取一条消息设 `MAX_STREAM_SILENCE` 超时,超时落进同一个重连分支,
`last_error` 记 `TimeoutError`、`reconnects` 会涨——半死不活的状态因此可见。
`finally` 里显式 `aclose()` 迭代器:超时靠取消 `__anext__` 实现,生成器停在
半路,不关会让 WebSocket 连接随每次重连累积泄漏。

阈值与 `collector_health.MAX_FEED_AGE` **共用一个常量**(后者改为从
`realtime` 引用):一边判"这条流该不该重连",一边判"这份行情还能不能用",
两个判断用不同的数,只会让"健康检查说好、实际已经断了"那种缝隙重新出现。

测试正反两条,**必须带超时**(修复前的失败形态是永远挂住)。变异去掉看门狗,
`reconnects=0`,当场变红。

### 缺陷 15 —— 存活信号比健康检查慢 120 倍

杀掉宿主 worker 后,容器 worker 报 unhealthy,而它明明每 30 秒在正常跑
cron。原因是 `arq:queue:health-check` 这个键**根本不存在**。

arq 的 `health_check_interval` 默认 **3600 秒**,键 TTL 是 `interval + 1`;
而 `docker-compose.yml` 里 worker 的健康检查是**每 30 秒轮询、retries 3**,
键缺失 90 秒就判死。**刷新周期是轮询周期的 120 倍,TTL 只留一秒余量** ——
任何一次写入延迟都换来最长一小时的假死报告。

`app/services/worker_health.py` 这个模块存在的理由,是镜像里那条 HTTP 健康
检查对 worker 从构造上永远失败(它不监听 HTTP)。**换来的替代品自己也报不准,
等于没换。**

修复:`WorkerSettings.health_check_interval = 30`。实测生效——键出现了,
TTL 28 秒。

测试钉的是**数量级关系而不是具体数字**:刷新周期必须 ≤ 轮询周期;外加一条
显式断言"没有回退到 arq 默认的 3600"。变异改回 3600,两条同时变红。

### 旧 worker 掩盖了什么

缺陷 14 和 15 都是杀掉那两个宿主进程之后**立刻**暴露的,之前一直被噪声盖住:

* 缺陷 14:成交/标记价流静默死了 16.7 小时 —— 之前两个采集来源交替,看不出
* 缺陷 15:worker 假死 —— 之前两个 worker 都在写那个键,键一直存在

**一个跑着旧代码的重复进程,不只是污染数据,它还会掩盖真实的故障信号。**
这一条比"记得杀掉旧进程"更值得记住:重复进程让系统看起来更健康,而不是
更不健康 —— 所以它不会以"出故障"的形式提醒你它的存在。

---

## 缺陷 16 —— 断线缺口回补是第三个写入者,而它不守规矩

用户授权清理存量污染。**动手前先做只读审计,结果直接暴露了一个新缺陷。**

逐根比对 34,384 根 1h 线:完全一致 33,886、仅精度差 44、**实质性错误 454
(1.3%)**。最严重的几根成交量几乎是零(库里 325 / 真实 517,137),而且
**日期集中在最近几次重连之后** —— 说明污染源还在,不是历史遗留。

查下去:同一张 `klines` 表有**三条**写入路径,而"只收已收盘的线"这条规矩
只有两条遵守。

| 写入路径 | 有没有这道规矩 |
|---|---|
| `RealtimeCollector._store_if_closed`(WS 推送) | ✅ 一直有 |
| `BackfillService._store`(手动回填) | ✅ 缺陷 6 加的 |
| `RealtimeCollector._backfill_gap_after_reconnect`(断线缺口回补) | ❌ |

而 `_store_if_closed` 的文档字符串把违反这条称为"最隐蔽的未来函数之一" ——
**它下面 40 行的同胞方法正在违反它**。规矩写两份,第三个写入者就会漏掉。

修复:把判断收口成 `app/exchanges/retention.py::closed_bars_only`,三条路径
共用一份。放在 `retention.py` 是因为 `INTERVAL_SECONDS` 在那儿,而
`backfill.py` 与 `realtime.py` 都已经 import 它,不会成环;用 `Protocol`
只约束 `open_time` 一个字段,免得这个纯时间工具模块反向依赖领域层。

**新加的流看门狗让这个洞更要命**:重连变频繁了,这条路径被走得更勤。
修一个洞让另一个洞暴露,这是本会话第四次。

### 测试抓到我自己两个错

1. **没传采集器的可注入时钟**,`closed_bars_only` 退回了墙上时钟 —— 而那个
   时钟可注入的理由,注释里就写着"收盘判定依赖'现在几点',挂在墙上时钟上会
   让测试变成掷骰子"。
2. **一条既有用例的假数据不忠于生产**:它让 REST 缺口回补返回落在"现在"
   **之后**的线(`make_klines(NOW, 5)` 配冻结时钟 NOW),而真实回补只会返回
   过去到现在的线。守卫一上线就把它们全判成未收盘 —— 这份假数据存在多久了
   没人知道,因为在此之前没有任何东西检查过它合不合理。

这是本会话第四次因为"假件不忠于生产"而漏掉真实缺陷(前三次:假仓储没有
session、假 Redis 记录没有 `received_at`、假件用固定过去时刻)。

### 数据修复的边界

**只修交易所仍然提供的那些根。** Gate.io 每周期保留 10,000 根,1d 数据最早
到 2019 年,远超保留期 —— 那部分**删掉就再也拉不回来**,会把"一根略有偏差的
线"变成"一个空洞",对回测反而更糟。所以不碰,只在报告里标出来。

修复方式:每个合约一个事务,**先删后插、中间不留空窗**;纯精度差(收盘价
一致、成交量差 < 0.1%)不动。

### 存量污染清理完成(用户授权后执行)

| 表 / 周期 | 扫描 | 已修 |
|---|---|---|
| `klines` 1h | 34,384 | **454** |
| `mark_price_klines` 1h | 33,488 | **60** |
| `klines` 1d | 19,159 | **16** |
| `mark_price_klines` 1d | 19,159 | **17** |
| | | **合计 547 根** |

**另有 7,723 根 1d 数据超出交易所保留期,刻意未碰。** 删掉就再也拉不回来,
把一根偏差 1% 的线换成一个空洞,对回测是净损失。这是这次清理明确的能力
边界,不是遗漏。

修复方式:每个合约一个事务,先删后插、中间不留空窗;只用交易所自己返回的
值覆盖;纯精度差(收盘价一致、成交量差 < 0.1%)不动。

**这个设计在第一次意外时就派上了用场**:标记价那一路因为我的脚本把两张表
当成同构(`mark_price_klines` 没有 `volume` 列)而报错,事务整体回滚,
**该表一行未动**(179,824 行前后不变),没有留下半修复状态。

### 错误分布本身就是根因的独立证据

* `klines` 1h **454** vs `mark_price_klines` 1h **60** —— 7.5 倍。两张表都被
  手动回填写过,但**只有 `klines` 会被断线缺口回补写**。差出来的 394 根全是
  缺陷 16 那条没守规矩的路径贡献的。
* 每个合约 26–30 根,而 CXMT 只有 1 根、CYS 只有 2 根 —— 它们上市晚、经历的
  写入次数少。
* 1d 只有 16/17 根且全部集中在 09-01 00:00 —— 1d 回填统共没跑过几次。

**错误数量精确地正比于写入次数**,三组数据上都成立。不是随机损坏,是每次
写入固定污染当时正在形成的那一根。

### 先审计再动手,不是流程洁癖

我本来只打算删掉已知污染。是比对结果里"最脏的几根日期是**昨天**"这个事实
逼出了缺陷 16 —— 说明污染源还在。**如果当时直接删了重拉,数据会干净几个
小时,然后被下一次重连重新污染,而我会以为已经修好了。**

### 待办:研究结论需要在修复后的数据上重算

`docs/RESEARCH.md` 那个"六条独立路径都没找到 alpha"的结论,是在含 547 根
错误线的数据上算出来的。错误集中在**成交量**而非收盘价,对以收益率为主的
因子影响应该有限 —— 但 `volume_ratio_5_20` 这类量比因子直接吃成交量,当初
唯一"幸存"的候选 `volatility_20` 也可能受高低价影响。

**不替用户断言"结论仍然成立",这需要重算才知道。**

### 检查点 2026-09-07 16:00 柏林 —— 流存活正常,但翻出两件事

**流存活(用户要求盯的部分):全绿**
- 最新 1h K 线 09-07 15:00 柏林(16:00 才收 16:00 那根,属正常)
- 09:54 重启以来连续入库 6 根,缺口 0 处
- 重连 0 次、存储停滞 0 次;三条流 received_at 都是 16:00:4x,与检查时刻同秒
- 存储停滞检查至今**一次都没触发过**,所以仍然只能说"没坏",不能说"已被证明有效"

**发现 A —— 观察盘熔断在 09-06 20:00 柏林真实触发,且触发得对**
`auto_trade_configs.kill_switch_tripped = true`,原因"权益由 107206.22 跌至 95853.49(-10.59%),达日亏上限 10%"。
核对过不是坏数据造成的假摔:当时持仓 AKE 2,265,000 张、开仓价 0.0180,09-06 19:00 柏林价 0.0142(-21%),
单这一笔浮亏 2,265,000 × (0.0142-0.0180) = -8,607,与"权益 96,425 / 钱包 104,885"的浮亏 -8,460 对得上。
之后 AKE 回到 0.0166、WLD 涨 13.6%,现权益 106,025(浮盈 +577)。
**结论:安全阀按设计工作,不是缺陷。** 但自动调仓已停摆约 20 小时,熔断按设计需要人工复位——是否复位是用户的决定。

**发现 B —— live-fill-listener 从 2026-09-01 起就没真正工作过**
容器 healthcheck 一直 unhealthy,日志里 `InsecureCredentialKeyError` 从 09-01 21:08 一路刷到现在(约 28 条/分,
= 14 个遗留 live 账户 × `_sync_listeners` 轮询频率,不是失控循环,5 秒退避是好的)。
根因是 `.env` 里**根本没有 `CREDENTIAL_ENCRYPTION_KEY`**,配置守卫拒绝用仓库占位符加密真实 Secret——守卫本身做对了。
同时 `exchange_credentials` 里躺着 14 行 8 月留下的开发期凭据(账户 52-57 gateio、59-66 okx/bybit),
它们是用占位符密钥加密的,换成真密钥后也解不开,属于必须清掉的垃圾。
这正是 `PaperTradingDriver` 那次"写完测完但没人在跑"的同型问题——只是这次 healthcheck 确实报了 unhealthy,
没人去看而已。**测试网端到端验证开始前必须先解决这两项。**

**已执行(用户授权"全做"):**
1. `openssl rand -hex 32` 生成真随机 `CREDENTIAL_ENCRYPTION_KEY` 写入 `.env`(值不进对话、不进日志;`.env` 已在 `.gitignore`)
2. 删除 14 行失效凭据 + 14 个 8 月遗留 live 账户(52-57、59-66)。删前核对过 orders/fills/positions/
   funding_payments/leverage_changes/liquidation_events/auto_trade_runs/auto_trade_configs/
   account_equity_snapshots/reconciliation_breaks 对这些账户的引用**全部为 0 行**,只有 exchange_credentials 有 14 行。
3. `docker compose up -d`(不是 restart/start——这次配置变了必须重建容器)。
   只重建了 backend/worker/live-fill-listener;**collector 容器 Id 前后一致,采集流全程没断**。

**验证结果:**
- live-fill-listener 由 unhealthy 转 **healthy**,日志只剩"实盘成交监听服务启动",`InsecureCredentialKeyError` 出现 **0 次**(此前 6 天不间断)
- 在 backend 容器里用真实 settings 做加解密往返:通过;密文里不含明文;`credential_encryption_key.startswith('dev-insecure')` 为 False
- 变更后 K 线、标记价流、0 重连 0 停滞 均照旧

**仍未决(明确留给用户):** 账户 200 的熔断没有复位。它是在真实 -10.59% 日亏上触发的,复位等于让自动调仓重新开始下单,属于风险决策,不由我代做。

### 缺陷 20 —— 分页响应的最后一根是交易所给的占位,回填照单全收

**怎么翻出来的:** 上一次 547 根的清理之后我说过"污染源已经堵住"。那句话
建立在一次审计上,而那次审计**每个合约只调了一次 `fetch_klines`** ——
Gate.io 单次最多返回 1999 根,1h 只覆盖了最近约 83 天。更早的行从来没被
比对过,"7,723 根 1d 超出保留期、拉不回来"那个结论也是从同一次调用推出来的。

实测带 `since` 分页:1h 能回到约 400 天前(硬上限 10000 根),1d 能回到
2019-11。**那 7,723 根根本不是拉不回来,是我没试过。** 按真实边界重新
全量比对之后:

| 表 / 周期 | 比对根数 | 实质性错误 |
|---|---|---|
| `klines` 1d | 21,914 | **0** |
| `mark_price_klines` 1d | 21,914 | **0** |
| `klines` 1h | 148,908 | **78** |

1d 全部干净——之前那个"能力边界"是不存在的。

**78 根的形状与根因:** 全是 `open=high=low=close`(等于上一根收盘)、
`volume=0`。同一标的相邻两根之间有 **30 次间隔正好是 1000 小时**,而
`PAGE_LIMIT = 1000`。直接向交易所求证,同一根 XRP 2025-09-18 02:00:

```
排在第 1000 位(页末) → o=h=l=c=3.0917  volume=0
排在第  999 位        → o=3.0918 h=3.0949 l=3.0789 c=3.0938  volume=5557130
页只有 10 根、排第 10  → 又变回 o=h=l=c=3.0917  volume=0
```

页多大都一样:**末位永远是"下一根的空壳"**,不在末位取就是真值。

**为什么 `closed_bars_only` 拦不住:** 它不是正在形成的那一根,是一根早就
收盘的历史线,只是被放在末位时被换成了空壳。两个缺陷长得像,根因完全不同。

**为什么会永久留下:** `upsert_klines` 用 `ON CONFLICT DO NOTHING` ——
假线一旦落库就赢了,之后再怎么回填都改不回来。每翻一页留一根,不同的
历史回填各有各的 1000 小时格子,所以相邻间隔里既有 1000 也有 905+95。

**修复:** `_fetch_backfill_pages` 丢掉每页末位,并把游标**退回到它身上**
而不是它之后,让下一页把它当页内元素重取。只对 K 线做——实测资金费率的
末条在页末和页中取回来一模一样,没有占位这回事,没证据就不顺手一起改。

**测试:** 两个方向都锁住,且都做了变异验证 ——
`usable = batch`(照单全收)→ 红,报出四价相同零成交量的行;
`cursor = last + step`(丢了不重取)→ 红,报出页边界空洞。

**顺带修了假适配器本身。** `FakeAdapter` 过去只吐干净数据,这个缺陷在
测试里**完全看不见**。现在 `with_page_placeholder()` 让每一页都带上占位,
和真交易所一样。这是本会话第五次"假的不像真的,于是真 bug 藏了进去"。

**审计脚本自己也踩了同一个坑。** 第一版 `fetch_all` 把每页末位收进"真值",
于是"库里那根是 0、真值那根也是 0"会被判成完全一致——真正的污染就此漏报。
修正后重跑。

### 缺陷 20 的清理与复核

**修复后全量测试 2071 passed**(三条写入路径全改完之后跑的,不是改之前那次)。

**已替换 65 根**(15 个合约,每合约一个事务、先删后插)。复核同一根:

```
XRP 2025-09-18 02:00  修前 o=h=l=c=3.0917 vol=0
                      修后 o=3.0918 h=3.0949 l=3.0789 c=3.0938 vol=5557130
XRP 2026-01-21 02:00  修前 o=h=l=c=1.8974 vol=0
                      修后 o=1.8977 h=1.9055 l=1.8911 c=1.8961 vol=4730740
```

**剩下的 18 根零成交量线是真的,不是假线。** 全部集中在 ACE / CYS / AKE
这三个流动性极差的小币上。逐根问交易所(刻意让目标根落在页中间、避开末位):

```
ACE 2026-07-11 17:00  第 21/100 位 → o=h=l=c=0.0746  vol=0.00
CYS 2026-07-22 21:00  第 21/100 位 → o=h=l=c=0.3019  vol=0.0
AKE 2025-12-25 01:00  第 21/100 位 → o=h=l=c=0.0003559 vol=0.0
```

**"四价相同 + 零成交量"这个形状本身不是假线的证据** —— 冷门合约真的会有
整小时一笔不成交。判据只能是"和页中间取回来的那一份比对",不能靠形状。
这一点值得记下来:下次谁拿形状去清库,会把真实的静默小时一起删掉。

### 全量审计最终结果(分页版,覆盖面是上一次的约 5 倍)

| 表 / 周期 | 窗口内比对 | 修前实质性错误 | 已替换 | 修后复核 |
|---|---|---|---|---|
| `klines` 1h | 148,912 | 65 | 65 | **0** |
| `mark_price_klines` 1h | 147,856 | 57 | 57 | **0** |
| `klines` 1d | 21,914 | 0 | — | **0** |
| `mark_price_klines` 1d | 21,914 | 0 | — | **0** |

**标记价那 57 根落在和 K 线同一批 1000 小时格子上**(10-29 18:00、
12-10 10:00、01-21 02:00 都对得上)——同一个缺陷、同一次回填、两张表。
标记价没有成交量列,所以假线在这张表里表现为**收盘价偏 1.6%–5.3%**,
形状上看不出异样,只有逐根比对才认得出来。这也说明"靠形状筛"这条路
在标记价表上根本不成立。

**仍无法比对 11,430 根 1h**(早于 2025-08-03,超出交易所 10000 根硬上限)。
这次是真的边界:1h 的 `since` 早于约 400 天就直接 `BadRequest`。和上次
那个"7,723 根 1d 拉不回来"不同——那个是我没试过分页,这个是试过并被拒。

### 历史回测重跑 —— 先得出一个错的结论,再把它拆开

**第一版做法是错的。** 直接拿"当初存下来的指标"和"今天用修好的数据重跑"
比,结果是 325 个里 135 个变了,而且不乏符号翻转
(`calmar 3.03 → -2.49`、`annualized_return -0.88 → +0.83`,最大变动 195%)。

这个量级根本不可能是 122 根线(占 17 万根的 0.07%)造成的。查证据:把
135 个变化的回测按"区间内是否包含被修复的线"分类——**43 个一根都不含**,
变动最大的 15 个里有 4 个属于这一类。**这些回测跑在 8 月到 9 月初的引擎
代码上,这一个月引擎改了不少;这个比对同时混进了代码变化和数据变化,
归因不到数据修复头上。**

**换成同一份代码上的 A/B。** 在一个事务里把那 78 行改回假线(四价=上一根
收盘、量 0),跑一遍;`rollback`,假数据一行不落库;再和真数据那一遍比。
两次之间唯一的差别就是那些线。

```
假线 vs 真线结果完全一样:  234 个
确实被假线改变了:           91 个
全部 363 项差异:中位 0.0019% | 最大 1.9132% | > 1% 的只有 3 项
```

**没有一个符号翻转,没有一条结论被改变。** 最大的一个是
`run 184 total_return: -0.00833 → -0.00849`(1.9%),而它本来就是负收益。

事后核对:那三根抽样行仍是真值,全库"四价相同+零成交量"的 1h 线仍是 18 根
(全是 ACE/CYS/AKE 的真实静默小时),**回滚干净,假数据没有泄漏到库里**。

**这次值得记的不是"影响很小",是"第一版比对给出了一个看起来很惊人、
实际上没有归因能力的数字"。** 135 个变了、符号都翻了——如果就这么报出去,
听上去像"数据污染毁了所有回测"。真实答案是 91 个受影响、中位 0.002%。
区别不在于跑了什么,而在于**有没有把变量控制住**。

### 补审 binance —— 旧脚本把交易所写死了

审计脚本里 `i.exchange='gateio'` 是写死的,于是库里 **21,258 行 binance 1h
和 4,968 行 1d 从来没被比对过**,而 §6 跨所基差正好用的是它。补上之后:

| binance · 表 / 周期 | 比对 | 错误 | 已替换 | 复核 |
|---|---|---|---|---|
| `klines` 1h | 18,872 | 4 | 4 | **0** |
| `klines` 1d | 4,968 | 2 | 2 | **0** |
| `mark_price_klines` 1h | 18,872 | 4 | 4 | **0** |
| `mark_price_klines` 1d | 4,838 | 2 | 2 | **0** |

**binance 这 12 根是另一种形状**:成交量缺 22%–59%(不是 100%),时刻只有
两个(08-06 11:00、08-31 20:00 各两个标的),对应两次回填的收尾——是第一个
缺陷(写入未收盘的半成品)的残留,不是页末占位。binance 一根"四价相同+
零成交量"的线都没有,说明**它的接口不给占位**,这正是 AD-2 说的"交易所
差异是数据":同一份分页代码在两家身上会留下不同形状的伤。

### 结论重算(见 `docs/RESEARCH.md` §7)

134 根全在 1h 上,所以只有 §1、§5、§6 三条路径可能受影响,逐条查过:

* **§1** 45 次回测里 13 次数值有变,**收益符号 0 次翻转**,"三段全正 2 /
  为正 22 段"原样成立
* **§5** 同参数重训模型 23:rmse 0.02291571、r² −0.078129、IC −0.078329,
  和模型 21/22 差在第 6 位小数;r² 与 IC 仍为负
* **§6** 21,224 个配对样本,越过 0.30% 成本线仍是 **1 次**,p99 0.0386%

RESEARCH.md 头部日期已更新,并把"7,723 根超出保留期拉不回来"那两处**原文
划掉并标注更正** —— 不删掉,留着让人看见当初错在哪。

### 拉不回来的那 11,430 根:换个基准去验,结果是干净的

1h 的 `since` 早于约 400 天交易所直接拒绝,所以 2025-08-03 之前那 11,430 根
没法逐根比对。但 **1d 数据是已经逐根验证过干净的**,可以拿它当基准反查:
把每个 UTC 自然日的 24 根 1h 聚合成一根(量求和、高取最大、低取最小、
收盘取当日最后一根),和同一天的 1d 线比。

**先跑对照组验证方法本身**(2025-08-04 之后,1h 已逐根验证干净):

| 区间 | 完整天数 | 量对不上 | 收盘对不上 | 高低对不上 |
|---|---|---|---|---|
| 对照组(1h 已验证干净) | 4,749 | **0** | 49 | **0** |
| 目标(交易所已拉不回来) | 466 | **0** | **0** | **0** |

量和高低两个维度在对照组上是**零误报**,说明这两条判据可信;目标区间在这
两条上也是零。**那 11,430 根虽然没法直接比对,但和已验证的 1d 数据完全自洽。**

### 对照组那 49 天:是交易所自己两条线对不上

差最大 0.37%(ACE 2026-08-06:1h 收 0.1096 / 1d 收 0.1092)。库里 1h 和 1d
两边都逐根验证过是对的,所以嫌疑只能落在交易所。直接问它:

```
ACE 2026-08-06  交易所 1h(23:00) 收盘 0.1096   | 交易所 1d 收盘 0.1092   差 0.3663%
H   2025-12-19  交易所 1h(23:00) 收盘 0.13005  | 交易所 1d 收盘 0.12978  差 0.2080%
BNB 2026-08-25  交易所 1h(23:00) 收盘 693.9    | 交易所 1d 收盘 693.6    差 0.0433%
```

**逐字复现。Gate.io 自己的 1h 末根收盘和同日 1d 收盘就不是同一个数**(约 1%
的天数上),我们两边都存对了。这不是缺陷,是必须知道的事实:**任何混用两种
周期的研究,不能默认"当日最后一根 1h 的收盘 = 当日 1d 的收盘"。**

### 顺带确认:持仓量和资金费率没有页末占位

缺陷 20 的修复只对 K 线生效,理由是"没证据不顺手改"。补上证据:

```
持仓量   末条 08-30 21:00:页末 oi=58047.0042 / 第 21/52 位 oi=58047.0042  一致
资金费率 末条 09-07 16:00:页末 0.000013    / 第 7/7 位   0.000013       一致
```

(持仓量 `limit=50` 返回 51 条只是交易所多给一条,不是多出一个占位。)

### 21 个失败回测查完了 —— 其中一个是真缺口

按异常类型分:`BacktestDataError` 17 个(标的池在请求区间内没有 K 线、
参数不被策略支持),都是探索期的合理失败,报错信息清楚。剩下 2 个
`MissingMarginTiersError` 是真问题:

```
run 98  2026-08-31  BTC/USDT:USDT (binance) 缺少维持保证金档位
run 99  2026-08-31  CXMT/USDT:USDT (gateio) 缺少维持保证金档位
```

**查库:3 个在架合约至今零档位** —— binance 的 BTC/ETH,和 gateio 的 CXMT。
有档位的合约中位 19 档。问交易所:

* **CXMT 现在就给 17 档** —— 库里是 0。已用生产代码路径
  (`InstrumentRepository.upsert_margin_tiers`,不手写 SQL)补上,复核 17 档。
* **binance BTC/ETH 是设计如此**:档位来自签名端点 `/fapi/v1/leverageBracket`,
  采集侧不配凭据。适配器**拒绝返回空档位**而是抛错,这是对的——空档位会让
  强平判定静默失效,比报错危险得多。顺手更新了那段已经过期的文案(它还写着
  "本项目当前不接实盘")。

**CXMT 为什么会漏:** 回填只给"这一轮在跑的 symbol"写档位,而 CXMT 不在采集
的标的列表里,却在某个回测用的标的池里——于是它永远不会被重新取一次。

### 缺陷 21 —— 档位"取回来是空的"不进报告

`tier_errors` 只收**抛异常**的那条路。`fetch_margin_tiers` 成功返回空列表时,
`tiers_written[symbol] = 0`,汇总行上只体现为"档数少了一点",报告里一个字都
没有。而零档位和拉取失败的后果**完全相同**:内核拒绝计算强平,回测直接抛错。

CXMT 在库里躺了近两个月零档位,直到 2026-08-31 一次回测撞上去才暴露。
**报告里少一行字,代价是两个月后才发现。**

修复:新增 `BackfillReport.symbols_without_tiers`,和已有的 `empty_datasets`
(同样是"不抛异常但几乎总意味着出问题")放在同一处、用同一套理由渲染。

两个方向都做了变异验证:
* `return []`(不再报出零档位)→ 红
* `return sorted(self.tiers_written)`(对每个合约都报警)→ 红

第二条不是凑数:**一个对所有合约都成立的警告等于不存在**,这正是本会话
反复踩到的"信号测的不是要测的东西"。

## 2026-09-08 —— 隔夜宕了 2.5 小时,报警响了 2.5 小时没有执行机构

### 现象

11:56 柏林查状态:collector **unhealthy**,K 线停在 09-08 08:00 柏林(3h57m 前)。

拆开看三条流并不一样:

| 流 | 最后一次写入 | 状态 |
|---|---|---|
| 标记价 | 11:57 柏林(实时) | **活着** |
| 成交 | 09:26 柏林 | 死了 2.5 小时 |
| K 线 | 08:00 柏林那根 | 死了 |

### 时间线(UTC)

```
07:26:43  最后一条成交写入 Redis
07:28:58  三条流同时报 RequestTimeout(Gate.io WS ping-pong 超时),各自 0.5s 后重连
07:42:43  标记价流又断一次,重连
07:42:43  最后一次 COMMIT
07:42:43 → 09:59   日志**一个字都没有**,2 小时 16 分
```

### 证据:不是卡在数据库,是卡在 Python 侧

* `pg_stat_activity`:采集器那条连接 **idle 了 2:16:43**,最后一句是 `COMMIT`
  —— 没有阻塞的查询、没有开着的事务。
* `/proc/9/net/tcp`:到交易所 443 的连接**只剩一条**(标记价那条)。成交流和
  K 线流连 socket 都没了,却也没在重连。
* `py-spy dump`:主线程停在 `selectors.select`,事件循环空转等 I/O
  —— 所有任务都挂起了,没有一个在跑。

**具体挂在哪个 await 还没抓到**(py-spy 看不到 asyncio 任务栈)。最可能的是
`_supervise` 的 `finally: await iterator.aclose()` —— 那是我这次会话为了修
连接泄漏加的,**没有超时**;底层 WS 已死时,把 GeneratorExit 抛进停在
`watch_*` 上的生成器可能永远回不来。但这是推断,不是证据。

### 真正该修的三件事(和挂在哪个 await 无关)

1. **`await iterator.aclose()` 没有超时。** `_supervise` 整个设计就是"任何一次
   等待都不能无界",消息那次 await 包了 `wait_for`,善后这次没包。
2. **三条流共用一个 `AsyncSession`,并发调 `_backfill_gap_after_reconnect()`。**
   `asyncio.create_task` 起了三个任务,断线时三个一起调,没有锁。SQLAlchemy 的
   AsyncSession 明确不支持并发使用。而且成交流/标记价流去补 **K 线**缺口本身
   就没有意义。
3. **没有放弃机制,而 unhealthy 没有执行机构。** `while not stop.is_set()` 永远
   重连;容器 `restart: unless-stopped` 只对**进程退出**生效,Docker 不会因为
   unhealthy 重启容器。**健康检查在 07:30 前后就正确地报了 unhealthy,然后报了
   两个半小时,没有任何人或任何东西按下重启。**

第 3 条是这次真正的教训:**这不是"报警没响",是"报警响了但没接执行机构"。**
本会话前面反复出现的是"信号测错了东西",这次是信号对的、没人听。

### 已恢复(先救服务,再改代码)

* `docker compose restart collector` → healthy,成交流恢复实时
* **一个新发现:重启并不会补上停机期间的洞。** `_backfill_gap_after_reconnect`
  依赖进程内的 `_last_stored_bar`,新进程是空的,所以只补"本进程活着时开的洞"。
  停机 3 小时的洞得手动回填。
* 手动 `backfill --since 2026-09-07 -i 1h`:近 24h 缺口 0 处,最新 11:00 柏林。
* 复核回填没有再引入页末假线:四价相同且零成交量的 1h 线仍是 18 根(真静默基线)。

### 三个修复都做了,但过程里有两处我自己先错了

**fix 1 —— `aclose()` 加超时(`STREAM_CLOSE_TIMEOUT = 10s`)。**
`_supervise` 的全部要点是"任何一次等待都不能无界",取消息那次包了 `wait_for`,
善后那次没包。

**但我为它写的用例是假绿的,变异没杀掉它。** 查下来:`wait_for` 超时是靠
**取消**那次 `__anext__` 实现的,生成器收到的是 `CancelledError` 而不是
`GeneratorExit` —— 我的假适配器捕的是后者,压根没触发。

再往下一层更要紧:**如果底层协程不配合取消(吞掉 `CancelledError` 继续
await),`asyncio.wait_for` 自己也会挂住**,因为它要等取消完成。也就是说
`MAX_STREAM_SILENCE` 那道 3 分钟看门狗在这种形态下同样失效。

结论写清楚:**fix 1 只是多一道有界等待,我构造不出证明它修好了 09-08 那次
故障的用例**,因为根因本来就没抓到。假绿的用例已删除 —— 一条测不到自己
声称要测的东西的用例,比没有更糟。

**fix 2 —— 数据库会话只归 K 线流。**
`_supervise` 新增 `on_reconnect` 参数,只有 K 线流传
`_backfill_gap_after_reconnect`。原先三条流断线时都会调它,而它用的是
`self.market_data` 里那**一个** `AsyncSession` —— 三条流是三个
`asyncio.create_task`,同一个端点断线时会一起进来并发使用同一个 session,
SQLAlchemy 明确不支持。何况成交流/标记价流去补 **K 线**缺口本身就没意义。

**修法不是加锁,是取消共享。** 锁的语义是"多个任务安全地共用一个资源",
这里正确的语义是"这个资源只属于一个任务" —— 后者不需要锁,也不会因为将来
有人忘了加锁而回退。

**fix 3 —— 流之外的看门狗,救不回来就退出进程。**
`FATAL_STREAM_SILENCE = 12 分钟`(`MAX_STREAM_SILENCE` 的 4 倍,先给重连
几次机会),判据复用已有的 `stats.last_message_at`,不另造一套状态。触发时
抛 `StreamWatchdogTrippedError`,CLI 接住后**非零退出**,`restart: unless-stopped`
拉起全新的进程和连接。

**这一条修的不是"报警没响",是"报警响了没人听"。** 容器健康检查本来就正确
发现了(判据同样是 3 分钟没成交),09-08 那次它 07:30 前后就报了 unhealthy,
然后报了两个半小时 —— 因为 **Docker 的 `restart` 策略只对进程退出生效,
不会因为 unhealthy 重启容器**。缺的一直是执行机构。

**第二处我先错了的地方:收尾用 `wait_for` 是没用的。**
看门狗喊了停,`run()` 收尾时 `gather` 的正是那些可能取消不掉的任务。我先写成
`wait_for(gather(...), timeout=...)`,实测用例仍然要跑满外层 6 秒超时 ——
因为 `wait_for` 超时后会**再取消一次并等待取消完成**,对赖掉取消的任务等于
无界等待。改用 `asyncio.wait(tasks, timeout=...)`:到点就返回,不追着再取消,
没死透的任务留给进程退出带走。

**这一行没有回归测试,是有意的。** 要测它得造一个赖掉取消的假任务,而那种
任务会把 pytest 进程本身一起挂住(试过,这个用例文件从 5 秒变成跑不完)。
**一条可能挂住测试套件的用例比没有更糟。** 已在代码注释里写明为什么没有。

**变异验证(三条都杀掉):**
* 看门狗只记日志不退出 → 红
* 看门狗对健康采集器也开枪 → 红(反向那一半:会杀进程的开关误触代价是反复重启)
* 成交流也去回补(退回共享 session)→ 红(4 个用例一起红)

全量 **2077 passed**。镜像已重建并 `up -d`,确认容器里跑的是新代码
(`_watchdog` / `SHUTDOWN_TIMEOUT` / `STREAM_CLOSE_TIMEOUT` / `on_reconnect` 都在),
collector healthy,成交流实时。

### 检查点 2026-09-08 21:00 柏林 —— 存储停滞检查第一次开火,而它报错了

**流存活:数据是全的。** 最新 1h K 线 20:00 柏林,近 24h 缺口 **0 处**,
成交与标记价 received_at 都与检查时刻同秒,看门狗击杀 0 次。

**但 8 小时里重连了 26 次**(之前一整天 0–4 次),集中在 15:00–17:00 UTC:

| 流 | 次数 | | 原因 | 次数 |
|---|---|---|---|---|
| 标记价 | 10 | | NetworkError | 22 |
| 成交 | 9 | | RequestTimeout | 3 |
| K线 | 7 | | KlineStorageStalledError | 1 |

### 缺陷 22 —— 停滞检查只认一条写入路径

17:47:29 UTC 那次报的是:

```
KlineStorageStalledError: K 线流仍在推送消息,但已 2:47:26 没有任何一根落库
```

**但那段时间的线一根不少**(BTC 14:00–18:00 UTC 五根齐全,全标的缺口 0 处)。
这是**误报**,而且是我自己两个改动撞出来的:

* 缺陷 19 的修复:`_store_if_closed` 只在 `upsert_klines` **真的插入**时才推进
  `_last_store_at` —— 这条规矩本身是对的,它修的是"反复重推同一根线把时钟
  刷新掉"。
* 但写 `klines` 的路径有**两条**,`_backfill_gap_after_reconnect` 插入之后
  **不推进那个时钟**。

于是:交易所抖动 → 每次重连的缺口回补先把那几根插进去 → WS 流随后推同样的
已收盘线 → `ON CONFLICT DO NOTHING` 返回 0 → 时钟不动 → 两个周期后开火。

**这一条的代价不是多一次重连,是把信号本身作废了。** 一个会在数据完好时开火
的告警,下次真响的时候没人会当回事 —— 而这个检查存在的全部理由,就是上一次
K 线停更 9.5 小时时没有任何东西响。

**修复:** 回补插入成功时同样推进 `_last_store_at`。检查问的是"有没有行真的
进到表里",不是"是哪条代码路径放进去的"。

**变异验证(两个方向):**
* 回补不推进时钟(退回误报那版)→ 红
* 回补跑过就推进、不看有没有插入 → 红(那会让检查永远不响,正是它当初要修的病)

**这是本会话第五次栽在"量的东西不对"上**,前四次分别是:容器健康检查量成交流
(漏掉 K 线流死亡)、`_supervise` 看门狗量消息到达(漏掉存储停滞)、停滞检查
v1 量"调用了 upsert"(漏掉写 0 行)、以及 09-08 那次"报警响了没人听"。
这一次的形态是新的:**信号量对了一半 —— 它只认得两条写入路径中的一条。**

## 2026-09-09 —— 看门狗在生产里第一次开火,并且顶出了下一个问题

### 看门狗按设计工作了

```
07:53 前后  成交流最后一条消息
08:05:45    看门狗:成交流已 0:12:30 没有任何消息(上限 0:12:00),
            重连没能救回来;进程主动退出,交给容器重启
08:05:49    容器拉起新进程(RestartCount 1)
```

**一次同型故障从 2.5 小时压到 12 分半。** 上一次(09-08)是同样的形态,
靠我手动 `docker compose restart` 才结束。

### 缺陷 23 —— 重启补不上它醒来时就已经存在的洞

代价当场就来了:**07:00 UTC 那根缺了**。它 08:00 UTC 才收盘,而流 07:53 就
死了;新进程醒来时既没见过它,也不知道自己该去找它。

根因是昨天就记下来的那条限制,只是当时没修:`_backfill_gap_after_reconnect`
用 `_last_stored_bar` 定回补区间,而那是**进程内状态**,新进程从空的开始,
于是每个 symbol 都拿到 `since=None` 被直接跳过 —— **新进程只补"本进程活着时
开的洞"。**

**看门狗让重启从意外变成常态,重启就不能再是丢数据的时刻。** 一个让故障更
频繁地"恢复"、每次恢复都掉一根线的系统,并不比原来那个卡死两个半小时的好。

**修复:** `RealtimeCollector` 新增 `last_stored_bars` 参数,由 CLI 从库里读
(`InstrumentRepository.last_bar_times`,一次查询不是每个 symbol 一次);
`run()` 在开始订阅**之前**先跑一次回补 —— 那时还没有任何流在跑,数据库会话
只有一个任务在用,不存在缺陷 22 那种并发问题。

**变异验证:**
* 忽略传进来的起点(退回空字典)→ 红
* 去掉"没有起点就跳过"→ 红(3 个用例一起红)

**顺带删掉一行我自己加的空转代码。** 我先在 `run()` 里写了
`if self._last_stored_bar: await self._backfill_gap_after_reconnect()`,
变异测试当场证明那个 `if` 一行都没多挡住 —— 去掉它,反向用例照样绿,因为
`_backfill_gap_after_reconnect` 本来就跳过没有起点的 symbol。**看着更谨慎、
实际是空的判断,变异测试会直接把它照出来。**

### 现场处置

手动回填补上那根;近 30h 缺口 **0 处**,页末假线仍是 18 根(真静默基线,
说明回填没引入新问题)。全量 **2081 passed**,镜像已重建,collector healthy。

**一个诚实的缺口:启动回补这条路径在生产里还没被观察到真的补上过一个洞**
—— 因为我先手动把今天这个洞填了,才重建的镜像。单测和变异都过了,生产里
只能说"跑起来没报错"。
