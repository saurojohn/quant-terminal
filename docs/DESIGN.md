# 加密货币期货量化终端 — 系统设计

> 本文档是实现的唯一依据。`tasks/plan.md` 与 `tasks/todo.md` 从本文档派生。
> 设计有变更时,先改本文档,再改任务。

---

## 1. 范围定义

### 做什么

| 维度 | 决定 |
|---|---|
| 市场 | 加密货币**永续合约(期货)** |
| 合约类型 | **线性合约(USDT 本位)优先**;反向合约(币本位)预留接口,本期不实现 |
| 交易所 | **Gate.io 为主**。架构支持多交易所,Binance 作为第二家(兼作数据交叉验证),Bybit / OKX 后续扩展 |
| 数据回溯 | **由交易所保留期决定,不由我们选择** —— 见下方「数据可得性硬边界」 |
| 策略 | **多标的组合 / 轮动策略**为一等公民,单标的策略是其退化情形 |
| 标的池 | 用户自定义白名单,**典型规模 10-20 个合约**,支持 point-in-time 快照 |
| 杠杆 | **可随时调整**,系统不设硬性上限(仅做"调整后不会立即强平"的安全校验) |
| 成交假设 | **下一根 bar 开盘价成交**(保守,贴近现实) |
| 交易执行 | **回测 + 模拟盘 + 实盘下单**。实盘部分见 README「实盘交易」一节 |
| 用户体系 | **单用户上线,多用户就绪**。数据模型与鉴权层从第一天起按多用户设计 |

### 明确不做(本期)

> **已突破的边界:** "不接实盘下单"曾是本期范围边界,现已实现(凭据加密存储 →
> 幂等下单状态机 → WebSocket 成交监听 → 定时对账 → 自动调仓安全阀)。下面这份
> 名单是**仍然**不做的部分。

- 反向合约(币本位)
- 期权、现货杠杆借贷
- 做市 / 高频策略(架构不针对亚毫秒级延迟优化)

### ⚠️ 数据可得性硬边界(Task 6 实测)

**这是本项目最重要的一条外部约束,决定了回测窗口的上限。**

项目原定"数据自 2024-01-01"(约 950 天)。实测证明 **Gate.io 给不了**:

| 数据 | Gate.io 可回溯 | 限制来源 |
|---|---|---|
| 1h K线 | **~416 天** | `Maximum 10000 points recent`(10000 根 × 周期) |
| 1d K线 | **可回到合约上市日** | 同为 10000 根上限,但日线折算约 27 年,远超合约寿命 |
| **资金费率** | **180 天** | `from time exceeds 180-day limit` |
| 持仓量 | **180 天** | 同上 |

作为对照,Binance 的 1h K线与资金费率都能回到 2019 年。

**决定:守住 Gate.io,缩短窗口。** 理由是**资金费率是交易所特有的经济量**——它由各家自己的订单簿溢价决定,不是可互换的市场数据。DESIGN.md 已指出资金费往往是永续策略盈亏的主导项;拿 Binance 的资金费回测 Gate.io 的策略,会恰好在最关键的盈亏分项上引入系统性偏差,而不是噪声。宁可样本期短,也要保证回测结论能无偏差地迁移到模拟盘。

**由此确定的回测窗口:**

| 用途 | 可用窗口 |
|---|---|
| 完整回测(含真实资金费) | **近 180 天** |
| 1h 价格回测(资金费需假设) | 近 ~416 天 |
| 1d 长周期回测 | **合约上市日起** —— 实测 BTC/ETH 各约 2,450 根(2019-11 至今,近 6.7 年) |

**缓解**:Task 8 的实时采集落地后,自有数据库会持续积累,窗口随时间自然变长——一年后即具备约 1.5 年的自有完整历史。

### 数据规模(据此定优化优先级)

标的池 10-20 个合约,按上述可得窗口:

| 数据 | 单合约行数 | 20 合约总计 |
|---|---|---|
| 1h K线(416 天) | ~10,000 | ~20 万 |
| 1d K线(上市至今) | ~2,450 | ~5 万 |
| 资金费率(180 天) | 540~4,320 | ~2 万 |
| 标记价 1h | ~10,000 | ~20 万 |
| 持仓量 1h(180 天) | ~4,320 | ~8.6 万 |

**结论:数据量比原估计更小(约 54 万行)。** 1h 级别策略的全量面板数据可直接常驻内存。这进一步支持 AD-3 —— 性能不是本项目的主要矛盾,正确性才是。

---

## 2. 关键架构决策

### AD-1: 期货撮合内核由回测与模拟盘共用

回测引擎和模拟盘引擎**共用同一套期货撮合/保证金/强平内核**,两者只在事件来源上不同:

```
                    ┌─────────────────────────┐
历史数据回放  ──────▶│                         │
                    │   FuturesMatchingCore   │──▶ 成交 / 持仓 / 保证金 / 强平
实时行情流    ──────▶│  (纯函数,不含 IO)       │
                    └─────────────────────────┘
```

**理由**:量化系统最常见的失败模式是"回测很好看,实盘对不上"。绝大多数情况下根因是两套独立实现的执行逻辑对手续费、滑点、保证金占用、强平的处理不一致。共用内核从结构上消除这个问题。

**代价**:内核必须是纯函数(输入状态 + 事件 → 输出新状态 + 副作用描述),不能直接读数据库或调 API。这是值得的约束。

### AD-2: 交易所抽象层 + CCXT 作为实现后端

定义自己的 `ExchangeAdapter` 协议,用 CCXT 实现广度覆盖,对 Gate.io(主)与 Binance(次)写原生适配器,覆盖精度敏感的部分:合约规格、**合约乘数**、维持保证金规则、资金费结算周期、maker/taker 费率。

**理由**:直接把 CCXT 当作领域模型会把第三方库的抽象泄漏到整个系统。CCXT 对期货的归一化在合约乘数、保证金模型上各家差异处理得并不彻底,而这些恰恰是期货回测准确性的关键。自己定协议,CCXT 退化为一个可替换的实现细节。

**Gate.io 的特殊性(以下均已在 Task 4 用真实 API 数据实测确认):**

1. **数量以「张」计,非以币计。** Gate.io 期货下单数量是合约张数,每张对应 `quanto_multiplier` 数量的标的。设计上由 `Instrument.contract_size` 吸收,策略层永远以标的数量思考,张数换算由 adapter 负责。

   **实测**:`contractSize` 从 0.0001 到 1000,**横跨 7 个数量级**。更隐蔽的是,以张计的地方不止下单数量——**K 线的 volume 和 `openInterestAmount` 同样是张数**,这两处极易被漏掉。

   > 一个好用的自检:`openInterestValue / openInterestAmount` 应当约等于当时的标记价。换算错一个数量级,这个比值立刻穿帮。

   **⚠️ `X-Gate-Size-Decimal` 请求头(Task 5 发现,必须发)**

   Gate.io 正在把张数字段从整数迁移到小数字符串。**不发这个头,小数张合约的 `order_size_min` 会被静默截断成整数 `0`**——是截断,不是报错。

   受影响的是 15 个 `enable_decimal: true` 的合约,其中包含 **ETH / SOL / XRP / TRX / PEPE** 等主力品种:

   | | 不发头(CCXT 行为) | 发头(真实值) |
   |---|---|---|
   | `order_size_min` | `0` | `"0.1"` |
   | 推出的 ETH 步长 | 0.01 ETH | **0.001 ETH** |

   两个后果:步长**粗 10 倍**;`min_qty` 读成 0 则等于认为任意小的下单都合法——回测会允许不可能的仓位,模拟盘会被交易所拒单。

   **CCXT 完全不解析 `enable_decimal`**(全仓库仅在一段示例注释里出现),因此它对全部 889 个合约都报 `precision.amount = 1.0`。这是"通用适配器够不到、必须由原生适配器补"的最有力实例:实盘对比显示两者在 ETH/SOL/XRP 上的 `qty_step` 与 `min_qty` **6 处不一致,且恰好都差 10 倍**。

   张数步长本身 Gate.io 没有单独字段,由 `order_size_min` 推断(小数张合约实测均为 0.1 张)。这是从 API 行为推断而非文档明文,已在代码中标注,Task 24 模拟盘下单时会实际校验。

2. **维持保证金:两家其实是同一个公式。** 原先以为 Gate.io 的风险限额体系与 Binance 的速算额体系是两套算法,**实测证明不是**——Gate.io 的档位里同样有速算额(字段名为 `deduction`)。

   两家都是同一个分段线性函数:`MM(N) = N × rate(N) − deduction(N)`。

   更进一步:**速算额可以由「分段函数必须连续」推导出来,不需要交易所提供**。在边界 B 处两档必须给出同一个值,于是 `d_{i+1} = B × (rate_{i+1} − rate_i) + d_i`,且 `d_1 = 0`。该推导已用 Gate.io BTC/USDT:USDT 的真实 19 档数据**逐档验证完全一致**。

   这一点有实际价值:CCXT 的统一档位结构**不暴露** `deduction`(只在 `info` 里,且字段名各家不同),但通用适配器仍能算出精确值,而不必退回"假设为 0"——后者会高估维持保证金,让回测中的强平比现实提前发生。

   `MarginModel` 枚举予以保留,因为**来源字段**仍然各家不同,且不能假定所有交易所都遵守连续性。

3. **资金费结算周期按合约读取**,不可硬编码为 8 小时。**实测**:889 个线性永续中 **342 个(38%)不是 8 小时**(339 个 4h、3 个 1h)。这不是长尾特例,而是接近四成的主流情形。

4. **费率有两套值,不要混用。** CCXT 统一层的 `maker`/`taker` 与 `info.maker_fee_rate`/`taker_fee_rate` **并不相同**(BTC/USDT:USDT 实测分别为 0.0002/0.0005 与 −0.0001/0.00075)。前者是账户实际适用的费率档位,后者是合约基准费率。

5. **没有独立的最小名义价值约束。** 全部线性永续的 `limits.cost.min` 均为 `None`,真正起作用的是 `min_qty`。

**Gate.io 优先意味着**:Phase 1 先把 Gate.io 完整打通(合约规格 → 数据回填 → 质量校验),Binance 作为第二家接入,其价值一半在于扩展覆盖,另一半在于**作为 Gate.io 数据的交叉验证基准**。

### AD-3: 事件驱动回测(性能非主要矛盾)

**理由**:期货必须建模强平、保证金约束、资金费结算、随时可变的杠杆。这些是路径依赖的状态机行为,向量化计算无法表达——你不能向量化地表达"因为第 300 根 bar 被强平,后面所有仓位都不存在了"。

**关于性能**:标的池仅 10-20 个、数据量约 54 万行(见 §1 数据规模),1h 级别回测的全量数据可常驻内存,纯 Python 事件循环完全够用。

因此**不预先引入 numba / Cython / Rust 扩展**。参数扫描用进程级并行即可。若后续实测证明是瓶颈,再针对热点优化——但不为假想的性能问题增加复杂度。

### AD-4: 下一根 bar 开盘价成交 —— 结构性执行模型

策略在 bar T **收盘时**做决策,产生的订单在 bar **T+1 开盘价**成交(加滑点)。

```
bar T 收盘  ──▶ on_bar(T) 触发 ──▶ 策略下单 ──▶ 订单进入待成交队列
                                                      │
bar T+1 开盘 ◀────────────────────────────────────────┘
   └──▶ 市价单按 T+1 open 成交
   └──▶ 限价单在 T+1 内按价格触及判定
```

**理由有两层:**

1. **保守且贴近现实。** 你不可能在收盘那一刻用收盘价成交——那个价格只有收盘后才知道。按收盘价成交是回测虚高的经典来源。
2. **结构性消除一类未来函数。** 这个规则由引擎强制,而非策略自觉。策略连"用当根收盘价成交"这个选项都不存在。

**边界情况:** 若 T+1 的 bar 缺失(交易所故障、合约临时暂停),订单保留在队列中顺延到下一根可用 bar;顺延超过 N 根(可配置)则撤单并记录。

### AD-5: 杠杆可随时调整

杠杆不是回测开始时固定的常量,而是**每个仓位的可变状态**,策略可通过 `ctx.set_leverage(symbol, x)` 随时调整。系统不设硬性上限(上限由交易所合约规格 `max_leverage` 决定)。

**必须做的安全校验**:降低杠杆会提高起始保证金占用,提高杠杆会推近强平价。因此调整杠杆时校验:调整后账户不会立即触发强平、可用保证金不为负。校验不通过则拒绝调整并返回原因(与交易所行为一致)。

**回测中必须记录杠杆变化时序**,并纳入绩效报告——"这个策略赚钱是靠 alpha 还是靠临时加杠杆"必须一眼可辨。

### AD-6: 多用户数据模型从第一天起

所有业务表自带 `user_id` 外键,仓储层的每个查询都必须带 `user_id` 作用域。单用户模式下 seed 一个默认用户,鉴权层返回该用户。

**理由**:事后给一个有数据的系统加多租户隔离,是一次涉及全部表、全部查询、全部 API 的高风险迁移。现在多花约 5% 的成本,换掉以后一次痛苦的重构。

### AD-7: 金额与价格一律用 Decimal

价格、数量、余额、保证金、手续费——全部 `Decimal`,数据库用 `NUMERIC`。禁止 float。

**理由**:浮点误差在带杠杆的累计盈亏中会放大,并且会导致"账户余额 -0.0000000001"这类使强平判定失效的边界问题。因子计算等统计场景可以用 float,但资金相关的一律 Decimal。

### AD-8: Point-in-time 标的池快照

标的池(白名单)保存历史快照,而非只存当前状态。回测在时间 T 只能看到 T 时刻该标的池的成分。

**理由**:避免幸存者偏差。如果用今天的标的池回测,你天然排除了期间下架/归零的合约,回测收益会被系统性高估。加密永续合约的下架率不低,这个偏差是实打实的。

### AD-9: 逐仓保证金在成交时自动分配,不是独立的用户动作

逐仓(`MarginMode.ISOLATED`)下,`Position.isolated_margin` 在**每笔成交后**自动重新定靶到 `notional / leverage`,差额在这笔成交的同时于 `wallet_balance` 与 `isolated_margin` 之间转移——开仓/加仓从钱包划入,减仓/平仓释放回钱包,反手(先平后开的复合结果)套进同一条公式自然成立,不按情形单独分支。杠杆调整(AD-5)同理:改杠杆即改变目标保证金,差额随之转移,而不只是改一个 `leverage` 字段。

这条规则由 `app/engine/account.py` 的 `apply_fill_to_account()` 统一实现,回测引擎与模拟盘引擎(AD-1 共用同一内核)的每一处"把成交应用到账户"都必须经过它,不允许各自手写 `wallet_balance` 加减。

**本期明确不做**:交易所通常还允许用户在不改变杠杆的前提下手动追加/减少逐仓保证金——这是一个独立的用户发起动作,本设计文档与任务清单都未覆盖,留作后续按需评估的功能,不要在这条 AD 的实现里顺带塞入。

**理由**:该规则最初完全缺失——`Position.isolated_margin` 从未在开仓路径写入过任何值,逐仓账户的 `used_margin`/`margin_ratio`/杠杆安全校验因此对逐仓模式形同虚设(全仓不受影响,因为全仓的已用保证金按标记价实时重算,不依赖这个字段)。回测引擎与模拟盘引擎当时各自独立踩了同一个坑——`apply_fill` 之后手动拼 `wallet_balance`、从未触碰 `isolated_margin`——这正是 AD-1"内核由两者共用"要防止的那类分叉,只是这次分叉发生在**编排层各自遗漏同一件事**,而不是内核公式本身不一致。

---

## 3. 技术栈

| 层 | 选型 | 理由 |
|---|---|---|
| 后端 | Python 3.12 + FastAPI | 量化生态(pandas/numpy/scipy)在 Python;FastAPI 原生 async + WebSocket |
| 撮合内核 | 纯 Python + Decimal | 正确性优先;数据量小,不需要编译加速(AD-3) |
| 交易所接入 | 自定义 `ExchangeAdapter` 协议,CCXT 为后端 | 见 AD-2 |
| 数据库 | PostgreSQL + TimescaleDB 扩展 | 时序压缩与 `time_bucket` 好用。**注意:本项目数据量下普通 Postgres 也够,Timescale 是便利而非必需**,不应为它引入部署复杂度 |
| 缓存 / 消息 | Redis (pub/sub) | 实时行情广播 |
| 任务队列 | arq(轻量,基于 Redis) | 回测任务异步执行、数据回填。规模小,不上 Celery |
| 前端 | React 18 + TypeScript + Vite | — |
| 图表 | `lightweight-charts` (TradingView 开源版) | K线渲染性能好、体积小、API 稳定 |
| 前端状态 | TanStack Query + Zustand | 服务端状态与本地状态分离 |
| 部署 | docker-compose(本地开发) | 本期不做云部署 |

---

## 4. 领域模型

### 4.1 合约 (Instrument)

期货的合约规格远比现货复杂,是整个系统正确性的地基。

```python
@dataclass(frozen=True)
class Instrument:
    id: int
    exchange: str                    # "gateio" | "binance" | ...
    symbol: str                      # 规范化: "BTC/USDT:USDT"
    raw_symbol: str                  # 交易所原始: "BTC_USDT" (gate) / "BTCUSDT" (binance)
    contract_type: ContractType      # LINEAR_PERP | INVERSE_PERP | LINEAR_FUTURES
    base: str                        # "BTC"
    quote: str                       # "USDT"
    settle: str                      # "USDT" (线性) | "BTC" (反向)

    # 交易规则 —— 下单前必须校验
    tick_size: Decimal               # 价格最小变动
    qty_step: Decimal                # 数量最小变动
    min_qty: Decimal
    min_notional: Decimal
    contract_size: Decimal           # ★ 合约乘数 / quanto_multiplier
                                     #   Gate.io: 1 张 = contract_size 个标的
                                     #   Binance U本位: 通常为 1
                                     #   策略层始终以「标的数量」思考,张数换算由 adapter 负责

    # 保证金
    max_leverage: int
    margin_model: MarginModel        # TIERED_DEDUCTION (Binance) | RISK_LIMIT (Gate.io)
    margin_tiers: list[MarginTier]

    # 资金费
    funding_interval_hours: int      # 8 | 4 | 1,按合约而定,不可硬编码

    # 生命周期 —— point-in-time 回测必需
    status: InstrumentStatus         # TRADING | DELISTED
    listed_at: datetime
    delisted_at: datetime | None


@dataclass(frozen=True)
class MarginTier:
    notional_floor: Decimal
    notional_cap: Decimal
    maintenance_margin_rate: Decimal
    maintenance_amount: Decimal      # 速算额。两家都有(Gate.io 字段名为 deduction);
                                     # CCXT 不暴露时可由档位连续性推导,见 AD-2
    max_leverage: int
```

**规范化 symbol 格式**:采用 CCXT 风格 `BASE/QUOTE:SETTLE`,如 `BTC/USDT:USDT`。全局唯一标识为 `(exchange, symbol)`。跨交易所同一标的通过 `(base, quote, contract_type)` 关联——这是交叉验证数据质量的基础。

### 4.2 市场数据

| 表 | 内容 | 为什么必需 |
|---|---|---|
| `klines` | OHLCV + 成交额 + 成交笔数 | 基础行情 |
| `funding_rates` | 资金费率历史 + 结算时刻 | **永续持仓成本的主要来源**,缺了回测就是错的 |
| `mark_prices` | 标记价 + 指数价 | 未实现盈亏与强平判定用标记价,**不是**最新成交价 |
| `open_interest` | 持仓量历史 | 重要因子来源 |

**关于标记价**:很多业余回测直接用收盘价算未实现盈亏和强平,这在剧烈行情下会产生显著偏差(交易所用标记价正是为了防止插针爆仓)。本系统存储真实标记价序列;在标记价数据缺失的历史区间,降级为收盘价并**在回测报告中显式标注该降级**。

### 4.3 交易核心

```python
@dataclass
class Account:
    id: int
    user_id: int
    mode: AccountMode                # BACKTEST | PAPER
    settle_currency: str             # "USDT"
    wallet_balance: Decimal          # 钱包余额(已实现盈亏结算后)
    margin_mode: MarginMode          # CROSS | ISOLATED
    position_mode: PositionMode      # ONE_WAY (首期) | HEDGE (预留)

    # 派生值(不落库,由内核实时计算)
    # equity             = wallet_balance + Σ unrealized_pnl
    # used_margin        = Σ position initial_margin + Σ open_order margin
    # available          = equity - used_margin
    # maintenance_margin = Σ adapter.maintenance_margin(position notional)


@dataclass
class Position:
    account_id: int
    instrument_id: int
    side: PositionSide               # LONG | SHORT (单向模式下由 qty 符号表达)
    qty: Decimal                     # 以标的数量计,非张数
    entry_price: Decimal             # 持仓均价
    leverage: int                    # ★ 可变,策略可随时调整 (AD-5)
    isolated_margin: Decimal | None  # 逐仓模式下的独立保证金
    realized_pnl: Decimal
    cum_funding: Decimal             # 累计资金费,单独记账便于归因


@dataclass
class Order:
    id: int
    account_id: int
    instrument_id: int
    side: OrderSide                  # BUY | SELL
    type: OrderType                  # MARKET | LIMIT | STOP_MARKET | STOP_LIMIT | TAKE_PROFIT
    qty: Decimal
    price: Decimal | None
    stop_price: Decimal | None
    reduce_only: bool
    time_in_force: TimeInForce       # GTC | IOC | FOK | POST_ONLY
    status: OrderStatus              # NEW | PARTIALLY_FILLED | FILLED | CANCELED | REJECTED | EXPIRED
    client_order_id: str             # 幂等键
    created_at_bar: datetime         # ★ 下单所在 bar,用于强制 T+1 开盘成交 (AD-4)


@dataclass
class Fill:
    order_id: int
    price: Decimal
    qty: Decimal
    fee: Decimal
    fee_rate: Decimal
    is_maker: bool
    realized_pnl: Decimal
    ts: datetime


@dataclass
class FundingPayment:                # 独立记账,不混入 Fill
    account_id: int
    instrument_id: int
    funding_time: datetime
    rate: Decimal
    position_qty: Decimal
    mark_price: Decimal
    amount: Decimal                  # 负数 = 支付,正数 = 收取


@dataclass
class LeverageChange:                # ★ AD-5:杠杆变更需可审计
    account_id: int
    instrument_id: int
    ts: datetime
    from_leverage: int
    to_leverage: int
```

### 4.4 期货核心机制(实现必须覆盖)

这一节是撮合内核的验收标准来源。

**1) 保证金**
```
notional           = |qty| × mark_price          ← ⚠️ 没有 contract_size
initial_margin     = notional / leverage
maintenance_margin = tiered(spec.margin_tiers, notional)   ← app/domain/margin.py 纯函数
```

> **⚠️ 名义价值里没有合约乘数,这是刻意的。** `Position.qty` 已经是**标的数量**——
> 张数换算在适配器边界就完成了。再乘一次 `contract_size` 会让敞口差整整一个
> `contract_size` 倍(Gate.io BTC 合约的乘数是 0.0001,即差 10000 倍)。
> 合约乘数只用于两处:与交易所交换订单时的张数换算,以及下单前的数量精度校验。
>
> Task 12 实测踩过这个坑:`0.1 BTC @ 64000` 算出来是 `0.64 USDT` 而不是 `6400 USDT`。
> 更值得记的是**测试没抓到它**——因为断言写的是实现算出来的数字。此后内核测试
> 一律锚在外部事实上("0.1 个 BTC 在 64000 就是 6400 美元敞口"),而非代码输出。

维持保证金按档位分级计算。Task 4 实测证明 Gate.io 与 Binance **用的是同一个公式**
(`mmr × notional − maintenance_amount`,Gate 的"速算额"可由档位边界连续性反推),
因此它是**领域逻辑而非交易所逻辑**,放在 `app/domain/margin.py`;档位数据随
`InstrumentSpec` 传入内核(AD-2:内核零交易所耦合)。档位缺失时明确报错而非
返回 0——后者会让强平判定永不触发。

**2) 杠杆调整 (AD-5)**

策略可随时调整任一仓位的杠杆。调整时:
```
新 initial_margin = notional / 新 leverage
校验: 调整后 available_margin >= 0
校验: 调整后 未触发强平不变量
```
两项校验任一不通过 → 拒绝调整并返回原因。调整成功则记录 `LeverageChange`。

**3) 强平判定**

不平铺一条容易写错的公式,而是维护一个不变量,由内核在每次标记价更新时检查:

```
逐仓:  position_margin + unrealized_pnl < maintenance_margin  →  该仓位强平
全仓:  equity < Σ maintenance_margin(all positions)          →  按交易所规则依次强平
```

强平价通过求解该不变量的临界点得到,而非硬编码公式。强平后账户余额可能为负(穿仓),内核需支持并记录该状态,不能静默截断为 0。

**4) 资金费结算**
```
funding_payment = position_notional(按标记价) × funding_rate
funding_rate > 0  →  多头支付空头
```
在每个结算时刻(按合约的 `funding_interval_hours`,**不是**固定 8 小时)对当时持仓结算。回测中这是独立的事件类型,与 bar 事件在同一时间轴上按时间戳有序处理。

**5) 手续费**

maker / taker 费率不同。在 AD-4 的 T+1 开盘成交模型下:市价单一律 taker;限价单若在 T+1 开盘即可成交则 taker,挂单后在后续 bar 内被触及则 maker。该规则在回测报告中声明。

**6) 持仓模式**

首期实现**单向模式(one-way)**:同一合约只有净持仓。双向模式(hedge)预留接口,后续实现。

---

## 5. 核心接口

### 5.1 交易所适配器

```python
class ExchangeAdapter(Protocol):
    name: str

    # --- 元数据 ---
    async def fetch_instruments(self) -> list[Instrument]: ...
    async def fetch_margin_tiers(self, symbol: str) -> list[MarginTier]: ...

    # --- 历史数据 ---
    async def fetch_klines(self, symbol: str, interval: str,
                           since: datetime, limit: int) -> list[Kline]: ...
    async def fetch_funding_history(self, symbol: str,
                                    since: datetime, limit: int) -> list[FundingRate]: ...
    async def fetch_mark_price_klines(self, symbol: str, interval: str,
                                      since: datetime, limit: int) -> list[Kline]: ...
    async def fetch_open_interest_history(self, symbol: str,
                                          since: datetime) -> list[OpenInterest]: ...

    # --- 实时流 ---
    def watch_trades(self, symbols: list[str]) -> AsyncIterator[Trade]: ...
    def watch_mark_price(self, symbols: list[str]) -> AsyncIterator[MarkPrice]: ...
    def watch_klines(self, symbols: list[str], interval: str) -> AsyncIterator[Kline]: ...

    # --- 规则(精度敏感,原生适配器必须覆盖) ---
    def round_price(self, symbol: str, price: Decimal) -> Decimal: ...
    def round_qty(self, symbol: str, qty: Decimal) -> Decimal: ...
    def to_contracts(self, symbol: str, qty: Decimal) -> Decimal:    # 标的数量 → 张数
    def from_contracts(self, symbol: str, contracts: Decimal) -> Decimal:
    def maintenance_margin(self, symbol: str, notional: Decimal) -> Decimal: ...
    def fee_rates(self, symbol: str) -> tuple[Decimal, Decimal]:     # (maker, taker)
```

实现顺序:`GateioAdapter`(主,原生)→ `BinanceAdapter`(次,原生,兼作交叉验证)→ `CcxtAdapter`(通用兜底,用于快速接入其他交易所)。

新增交易所 = 新增一个类,系统其余部分零改动。

### 5.2 策略接口

策略天生是**组合级**的——它看到整个标的池,而不是单个标的。单标的策略是标的池大小为 1 的特例。

```python
class Strategy(Protocol):
    def on_start(self, ctx: Context) -> None: ...
    def on_bar(self, ctx: Context) -> None: ...
    def on_fill(self, ctx: Context, fill: Fill) -> None: ...
    def on_funding(self, ctx: Context, payment: FundingPayment) -> None: ...
    def on_liquidation(self, ctx: Context, event: LiquidationEvent) -> None: ...


class Context:
    now: datetime
    universe: list[Instrument]            # T 时刻的 point-in-time 标的池
    bars: BarView                         # ctx.bars["BTC/USDT:USDT"].close
    history: HistoryView                  # ctx.history(symbol, "close", lookback=60) -> np.ndarray
    portfolio: PortfolioView

    # 下单 —— 全部在 T+1 开盘成交 (AD-4),策略无法选择当根收盘成交
    def order(self, symbol: str, qty: Decimal, **kw) -> Order: ...
    def set_target_weights(self, weights: dict[str, Decimal]) -> list[Order]: ...
    def set_leverage(self, symbol: str, leverage: int) -> bool: ...   # AD-5,失败返回 False
```

**关键防护:无未来函数。** 两道结构性保证,都不依赖策略作者自觉:
1. `ctx.history` 只暴露 `<= ctx.now` 的数据,由数据视图层在结构上保证。
2. 所有订单在 T+1 开盘成交(AD-4),策略连"用当根收盘价成交"的选项都没有。

有专门的测试:构造一个"只有能看到未来才能盈利"的策略,断言它无法盈利。

### 5.3 轮动策略基类

轮动/组合策略是本项目的核心用例,所以给它一个声明式的基类——策略作者只写打分逻辑,调仓的脏活由引擎处理。

```python
class RotationStrategy(Strategy):
    rebalance: str                        # "1d" | "1w" | "4h" | cron 表达式
    top_n: int
    weighting: Weighting                  # EQUAL | INVERSE_VOL | RISK_PARITY | SCORE_PROPORTIONAL
    leverage: Decimal                     # 目标组合杠杆,可在 rank() 中动态调整 (AD-5)
    allow_short: bool

    def rank(self, ctx: Context) -> dict[str, float]:
        """横截面打分。返回 symbol -> score,引擎取 top_n 并按 weighting 分配权重。"""
        ...

    # 引擎自动完成:打分 → 选 top_n → 计算目标权重 → 与当前持仓求差
    #              → 生成调仓订单(考虑 contract_size / qty_step / min_notional / 可用保证金)
    #              → 订单在下一根 bar 开盘成交
```

调仓的订单生成(`Rebalancer`)是独立且可单测的组件:目标权重 + 当前持仓 + 合约规则 → 订单列表。这里是业余实现最常出错的地方(忽略合约乘数、最小下单量、保证金不足、调仓顺序导致中途爆保证金),所以单独拎出来做成一等公民。

### 5.4 因子接口

```python
class Factor(Protocol):
    name: str
    description: str
    lookback: int                         # 需要的历史 bar 数

    def compute(self, panel: Panel) -> pd.Series:
        """panel: 多标的 × 时间 × 字段的面板数据。返回 symbol -> 因子值。"""
```

内置因子:动量(多周期)、波动率、成交量比、持仓量变化、**资金费率**(本身就是加密永续的强因子)、价量背离、RSI。

因子评价工具:IC / RankIC 时序、分层回测(quantile portfolios)、因子衰减曲线、因子相关性矩阵。这些让因子分析从"算个数"变成"能判断因子有没有用"。

> 标的池仅 10-20 个,横截面样本量小 —— IC 的统计显著性天然偏弱。因子评价报告必须**同时给出样本量与置信区间**,避免在小截面上过度解读。

---

## 6. 数据模型 (PostgreSQL)

```
users(id, email, password_hash, created_at)                     ← 单用户模式下仅一行

instruments(id, exchange, symbol, raw_symbol, contract_type, base, quote, settle,
            tick_size, qty_step, min_qty, min_notional, contract_size,
            max_leverage, margin_model, funding_interval_hours,
            status, listed_at, delisted_at)
            UNIQUE(exchange, symbol)

margin_tiers(instrument_id, tier, notional_floor, notional_cap,
             maintenance_margin_rate, maintenance_amount, max_leverage)

-- 时序表 (TimescaleDB hypertable, 按 open_time 分区)
klines(instrument_id, interval, open_time, open, high, low, close,
       volume, quote_volume, trades)                            PK(instrument_id, interval, open_time)
mark_price_klines(instrument_id, interval, open_time, open, high, low, close)
funding_rates(instrument_id, funding_time, rate, mark_price)    PK(instrument_id, funding_time)
open_interest(instrument_id, ts, oi, oi_value)

-- 标的池 (point-in-time)
universes(id, user_id, name, description, created_at)
universe_snapshots(universe_id, effective_from, instrument_ids)

-- 因子
factor_values(instrument_id, factor_name, ts, value, rank_pct)

-- 账户与交易 (回测与模拟盘共用结构, 由 accounts.mode 区分)
accounts(id, user_id, mode, name, settle_currency, wallet_balance,
         margin_mode, position_mode, created_at)
positions(account_id, instrument_id, side, qty, entry_price, leverage,
          isolated_margin, realized_pnl, cum_funding)
orders(id, account_id, instrument_id, side, type, qty, price, stop_price,
       reduce_only, time_in_force, status, client_order_id,
       created_at_bar, created_at, updated_at)
fills(id, order_id, price, qty, fee, fee_rate, is_maker, realized_pnl, ts)
funding_payments(account_id, instrument_id, funding_time, rate,
                 position_qty, mark_price, amount)
leverage_changes(account_id, instrument_id, ts, from_leverage, to_leverage)
liquidation_events(account_id, instrument_id, ts, qty, price, loss)

-- 回测
strategies(id, user_id, name, code_ref, params_schema)
backtest_runs(id, user_id, strategy_id, universe_id, params, start, end,
              initial_capital, fee_config, slippage_config,
              status, error, created_at, finished_at)
backtest_results(run_id, metrics_json, equity_curve, trades_ref, degradation_notes)
```

**所有带 `user_id` 的表在仓储层强制作用域过滤。** 通过一个基类 Repository 实现,禁止绕过。

---

## 7. 回测引擎架构

### 统一事件时间轴

多标的组合回测的核心难点是**时间轴对齐**。引擎维护一个按时间戳排序的合并事件队列:

```
时间 →
  ├─ BarClose(BTC, 09:00)    ┐
  ├─ BarClose(ETH, 09:00)    ├─ 同一时刻所有标的 bar 收齐后,触发一次 on_bar
  ├─ BarClose(SOL, 09:00)    ┘   策略下单 → 进入待成交队列
  │
  ├─ BarOpen(*, 10:00)          → ★ 待成交队列在此按开盘价成交 (AD-4)
  ├─ MarkPriceUpdate(...)       → 更新未实现盈亏,检查强平
  ├─ FundingSettle(BTC, 16:00)  → 结算资金费
  ├─ BarClose(*, 10:00)         → 触发下一次 on_bar
  └─ ...
```

**必须正确处理的边界情况:**

| 情况 | 处理 |
|---|---|
| 标的在回测期间才上市 | 上市前不出现在 `ctx.universe`,`ctx.bars` 中无该标的 |
| 标的中途下架 | 下架时刻强制平仓,记录该事件,后续从标的池移除 |
| 单个标的数据缺失 | 该 bar 标记为缺失,策略可见但不可交易 |
| **T+1 bar 缺失导致订单无法成交** | 订单顺延至下一根可用 bar;顺延超过 N 根则撤单并记录 |
| 不同交易所数据延迟差异 | 统一按 UTC 对齐到 bar 收盘时刻 |
| 调仓时保证金不足 | `Rebalancer` 按优先级缩减订单,记录未达成的目标权重 |

### 绩效指标

基础:总收益、年化收益、夏普、索提诺、最大回撤、最大回撤持续时间、Calmar、胜率、盈亏比、换手率。

**期货特有(必须单独列出)**:
- 资金费累计支出/收入(常常是永续策略盈亏的主导项)
- 手续费累计
- 强平次数与强平损失
- 最大保证金占用率
- **杠杆使用时序**(AD-5:杠杆可变,必须能看出收益是靠 alpha 还是靠加杠杆)

盈亏归因:`总盈亏 = 价格盈亏 − 手续费 − 资金费 − 强平损失`。这个分解让"策略到底靠什么赚钱"一目了然。

---

## 8. 前端信息架构

```
┌────────────────────────────────────────────────────────┐
│  顶栏: 交易所切换 | 全局标的选择器 | 账户切换 | 用户    │
├────────┬───────────────────────────────────────────────┤
│ 侧边栏 │                                               │
│ 看盘   │              主内容区                          │
│ 回测   │                                               │
│ 模拟盘 │                                               │
│ 选股   │                                               │
│ 标的池 │                                               │
│ 因子   │                                               │
└────────┴───────────────────────────────────────────────┘
```

- **看盘**:跨交易所标的列表(实时价/涨跌/**资金费率+倒计时**/持仓量)+ K线图 + 指标
- **回测**:策略参数 + 标的池选择 + 权益曲线 + 绩效指标 + **盈亏归因** + **杠杆时序** + 调仓明细
- **模拟盘**:下单面板(杠杆滑块/保证金模式/预估强平价)+ 持仓(含强平价)+ 挂单 + 成交 + 资金费流水
- **选股**:因子筛选构建器 + 结果表(热力标注)
- **标的池**:白名单管理,支持历史快照查看
- **因子**:因子库 + IC 分析(含样本量与置信区间)+ 分层回测

深色主题,数字用等宽字体保证对齐——终端类产品的基本要求。

---

## 9. 主要风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| 期货撮合内核(保证金/强平/资金费)实现有误 | **极高** — 所有回测结论作废 | 内核纯函数化 + 最高测试覆盖 + 用交易所真实历史数据**对账验证**(非自测) |
| **Gate.io 合约乘数(张 vs 币)换算错误** | **极高** — 全部仓位数量级错误 | `contract_size` 抽象 + `to_contracts`/`from_contracts` 双向可逆 property test + 与交易所返回值对账 |
| Gate.io 与 Binance 保证金模型差异被内核吸收 | 高 | `maintenance_margin()` 只在 adapter 实现;内核中**零**交易所常量硬编码,有专门检查 |
| Gate.io API 文档/生态不如 Binance 成熟 | 中 | 原生适配器每个字段对照官方文档逐项验证;Binance 数据作为交叉验证基准 |
| 历史数据质量问题(缺口/错价) | 高 | 数据校验层:缺口检测、异常价格检测、**跨交易所交叉验证** |
| 幸存者偏差导致回测虚高 | 中 | point-in-time 标的池快照(AD-8) |
| 小截面(10-20 标的)导致因子 IC 统计不显著却被过度解读 | 中 | 因子报告强制给出样本量与置信区间 |
| 杠杆可变被策略滥用,回测虚高 | 中 | 强制记录杠杆时序并在报告中展示,收益归因需能区分 alpha 与杠杆 |
| 项目范围过大,进度失控 | 高 | 严格按 Phase 推进,每个 Checkpoint 必须有可运行可演示的成果 |

**已通过范围决策消解的风险**:回测性能(标的池小、数据量约 54 万行 → AD-3 不引入编译加速);数据回填工作量(实测 3 合约 × 4 类数据约 83 秒,20 合约规模完全可控)。

**新增风险(Task 6 实测)**:**回测样本期比原计划短得多** —— 含真实资金费的完整回测只有近 180 天。缓解手段是 Task 8 的实时采集持续积累自有数据,以及用日线(可回到合约上市日)做长周期验证;但短期内,任何依赖长样本的结论(如跨越多轮牛熊的稳健性)都无法用完整数据支撑,须在回测报告中明确标注。

---

## 10. 待确认问题(非阻塞)

1. **K线主周期**:策略主要跑 1h 还是 1d?若需要 1m 级别,数据量增大约 60 倍(仍可控,但回填时间显著增加)。**建议先回填 1h + 1d,1m 按需补**。
2. **默认风控**:是否需要在系统层设置单标的最大仓位占比、组合总杠杆软性告警?(AD-5 已定不设硬性上限,但软性告警仍可能有价值)
3. **滑点模型**:固定 bps、按成交量比例、还是按买卖价差?**建议先用固定 bps,可配置**。
4. **Bybit / OKX 何时接入**:目前排在 Gate.io / Binance 之后,无明确时间点。
