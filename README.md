# Quant Terminal

加密货币**永续合约**量化终端:标的池管理 → 因子选股 → 轮动策略回测 → 模拟盘运行 → 实盘下单 → 实时看盘,覆盖 Gate.io / Binance / OKX / Bybit 四家交易所。

> **范围边界(务必先读):** 仅永续合约(线性 / USDT 本位)。回测 + 模拟盘 + **实盘下单**——实盘部分会动真实资金,开启前请通读下文「实盘交易」一节。单用户可直接用,鉴权层已按多用户设计(见下文「鉴权模式」)。完整的设计决策与理由见 [`docs/DESIGN.md`](docs/DESIGN.md) —— 本文档只讲"怎么跑起来、怎么扩展",不重复设计依据。

---

## 目录

- [架构速览](#架构速览)
- [技术栈](#技术栈)
- [快速开始 — Docker(推荐,验证一次完整回测)](#快速开始--docker推荐验证一次完整回测)
- [快速开始 — 本地开发](#快速开始--本地开发)
- [鉴权模式](#鉴权模式)
- [数据回填](#数据回填)
- [策略开发指南](#策略开发指南)
- [参数扫描与滚动验证](#参数扫描与滚动验证)
- [选股筛选表达式](#选股筛选表达式)
- [因子开发指南](#因子开发指南)
- [测试 / 代码检查](#测试--代码检查)
- [实盘交易](#实盘交易)
- [可观测性](#可观测性)
- [盈亏归因与流水导出](#盈亏归因与流水导出)
- [对账差异台账](#对账差异台账)
- [数据库备份](#数据库备份)
- [生产部署(docker-compose)](#生产部署docker-compose)
- [FAQ](#faq)

---

## 架构速览

```
┌──────────────┐   REST + WS   ┌──────────────┐        ┌──────────────┐
│   前端 (SPA)  │◀─────────────▶│   FastAPI    │───────▶│  PostgreSQL  │
│ React + Vite │                │   后端        │        │ (+Timescale) │
└──────────────┘                └──────┬───────┘        └──────────────┘
                                        │ 入队回测任务
                                        ▼
                                 ┌──────────────┐        ┌──────────────┐
                                 │  arq worker  │◀──────▶│    Redis     │
                                 │ (异步执行回测) │        │ (队列+行情广播)│
                                 └──────────────┘        └──────────────┘
```

- **回测引擎与模拟盘引擎共用同一套期货撮合内核**(保证金 / 强平 / 资金费),两者只在事件来源上不同——历史数据回放 vs 实时行情流。这是本项目最核心的架构决策(`docs/DESIGN.md` AD-1),目的是消除"回测好看、实盘对不上"这一量化系统最常见的失败模式。
- 交易所访问统一走自定义的 `ExchangeAdapter` 协议,Gate.io / Binance / OKX / Bybit 各有原生适配器覆盖精度敏感的部分(合约乘数、保证金档位、资金费结算周期),新增交易所不改动系统其余部分。
- 提交回测是"落库 + 入队"就立即返回,真正的计算在 `arq worker` 里异步跑——**worker 进程不启动,回测永远停在 `pending`**,这是本地开发和 Docker 部署都需要注意的一点。同一个 worker 进程还跑三个 `cron` 定时任务:`settle_paper_funding`(每 5 分钟一轮,给持有仓位的模拟盘账户结算资金费)、`sweep_liquidations`(每分钟一轮,按最新标记价补一次强平判定)、`sweep_live_reconciliation`(每 30 秒一轮,给实盘账户对账——见下一条)——不启动 worker 的后果不只是回测卡住,模拟盘的资金费结算/强平判定、实盘账户的对账兜底也都不会运行。
- **实盘账户(`AccountMode.LIVE`)的成交/订单状态同步依赖一个独立的常驻进程** `app/live_fill_listener.py`,不是 `arq worker` 的一部分——WebSocket 订阅需要长期存活的连接,cron 那种"跑完就退出"的模型天生不适合。**不启动这个进程,实盘账户下的单成交后,本地看到的订单/成交记录不会更新**(`sweep_live_reconciliation` 这个 cron 是它断线期间的安全网,不是替代——两者都不跑的话,实盘账户的本地状态会永久停在下单那一刻)。Docker 部署对应 `live-fill-listener` 服务;本地开发见下方启动命令。

完整领域模型、每条架构决策的理由、四家交易所实测踩过的坑,见 [`docs/DESIGN.md`](docs/DESIGN.md)。

## 技术栈

| 层 | 选型 |
|---|---|
| 后端 | Python 3.12 + FastAPI + SQLAlchemy(async) |
| 数据库 | PostgreSQL 17 + TimescaleDB 扩展 |
| 缓存 / 队列 | Redis + arq |
| 交易所接入 | 自定义 `ExchangeAdapter` 协议,CCXT 兜底,Gate.io / Binance / OKX / Bybit 原生适配器 |
| 前端 | React 19 + TypeScript + Vite,状态用 TanStack Query(服务端)+ Zustand(本地) |
| 图表 | lightweight-charts |
| 包管理 | 后端 `uv`,前端 `npm` |

---

## 快速开始 — Docker(推荐,验证一次完整回测)

前置要求:Docker + Docker Compose。

```bash
git clone <this-repo> && cd quant-terminal
cp .env.example .env   # 默认值可直接用于本地试跑,无需修改
docker compose up -d --build migrate backend worker frontend
```

`postgres`/`redis` 会先自动拉起并等健康检查通过,`migrate` 一次性跑完 `alembic upgrade head` 后退出(退出码 0 是正常现象,不是失败),`backend`/`worker`/`frontend` 随后启动。

```bash
# 确认都起来了
docker compose ps
curl http://localhost:8000/health   # {"status":"ok","db":true,"redis":true}
```

浏览器打开 `http://localhost:5173`。种子用户已在迁移后自动可用(单用户模式,免登录)。

**跑通一次完整回测**(先回填数据,否则策略无历史可算):

```bash
# 在宿主机跑 CLI,连到 docker-compose 暴露的 5432/6379 端口
cd backend
cp .env.example .env   # 本地 CLI 走这份配置,不是容器内部的环境变量
uv sync
uv run python -m app.cli backfill --exchange gateio -s BTC/USDT:USDT -s ETH/USDT:USDT --since 2025-06-01
```

> **⚠️ 实测踩过的坑:** 请求区间会被交易所保留期自动钳制(见下方「数据回填」一节),`--since` 只是**期望**起点,不是实际起点——`backfill` 命令的输出会打印真正生效的起点(如 `实际起点: 2025-06-15`)。**提交回测时,`start` 必须晚于这个实际起点**,否则会以 `标的池里没有任何合约在请求的时间区间内有 K 线数据` 失败。用今天往前数几天这类"肯定在窗口内"的区间最保险。

然后在前端「回测」页选择策略(如"动量轮动")、勾选刚回填的两个标的、设置时间区间(落在上面打印的实际起点之后)与初始资金,提交后到「回测」结果页可看到权益曲线、绩效指标与盈亏归因。或直接用 API 提交(见下方 curl 示例,已实测验证可跑通完整的"提交 → worker 拾取 → 计算完成 → 查询结果"链路)。

停止:`docker compose down`(不加 `-v`,数据卷保留;见「生产部署」一节的持久化说明)。

---

## 快速开始 — 本地开发

前置要求:Python 3.12、[uv](https://docs.astral.sh/uv/)、Node 22、Docker(仅用于起 Postgres/Redis)。

```bash
git clone <this-repo> && cd quant-terminal

# 1. 起 Postgres + Redis(本地开发不需要把 backend/worker/frontend 也放进容器)
docker compose up -d postgres redis

# 2. 后端
cd backend
cp .env.example .env
uv sync
uv run alembic upgrade head
uv run python -m app.cli seed          # 幂等,创建/确认默认用户
uv run uvicorn app.main:app --reload --port 8000 &
uv run arq app.worker.WorkerSettings &  # 不启动这个,回测会一直停在 pending
uv run python -m app.live_fill_listener &  # 实盘账户的实时成交监听——不启动这个,实盘账户的成交/订单状态不会被系统看到

# 3. 前端(新终端)
cd frontend
cp .env.example .env.local   # VITE_API_BASE_URL 默认指向 http://localhost:8000
npm ci
npm run dev
```

打开 `http://localhost:5173`。回填数据、提交回测的步骤与上面 Docker 一节相同(`uv run python -m app.cli backfill ...`)。

**API 直接提交回测的例子**(等价于前端表单提交的内容):

```bash
# start/end 换成你自己 backfill 报告打印的实际起点之后的区间——下面这两个
# 日期只是示例占位符,原样复制大概率会因为早于实际数据起点而失败(见上方⚠️)。
curl -X POST http://localhost:8000/api/backtests \
  -H "Content-Type: application/json" \
  -d '{
    "strategy_key": "momentum_rotation",
    "strategy_params": {"top_n": 2, "lookback": 30},
    "exchange": "gateio",
    "symbols": ["BTC/USDT:USDT", "ETH/USDT:USDT"],
    "interval": "1h",
    "start": "<你的实际起点之后>T00:00:00Z",
    "end": "<起点之后 1-2 周>T00:00:00Z",
    "initial_capital": "10000",
    "leverage": 1,
    "fee_config": {"maker_fee": "0.0002", "taker_fee": "0.0005"}
  }'
# → {"id": 1, "status": "pending", ...}

curl http://localhost:8000/api/backtests/1   # 轮询直到 status 变成 completed
```

注意:提交时给的 `symbols` 会由后端自动生成一个 ad-hoc 标的池(point-in-time 快照),不需要提前手工建标的池——手工建标的池是给「选股」「因子分析」这类需要复用/查看历史成分的场景用的,见前端「标的池」页。

---

## 鉴权模式

由 `AUTH_MODE` 控制,默认 `single`:

- **`single`**(默认):所有接口不检查 token,直接返回种子默认用户。适合单人本地使用,前端不显示登录页。
- **`multi`**:接口要求 `Authorization: Bearer <token>`(WebSocket 走 `?token=` 查询参数,浏览器无法给 WS 握手加自定义头)。切换前**必须**把 `JWT_SECRET` 换成真随机值(`.env.example` 里的占位符不能带进 `multi` 模式——启动时会校验,沿用占位符会直接拒绝启动,不是等出问题才发现)。切换方法:改 `.env` / `backend/.env` 里的 `AUTH_MODE=multi` 并重启后端,前端会自动出现登录/注册页。

多用户模式下每个用户的标的池、账户、回测严格按 `user_id` 隔离(仓储层强制作用域过滤,见 `docs/DESIGN.md` AD-6)。`/api/auth/login`/`register` 各自按 IP 限流(10 次/5 分钟、5 次/1 小时),超限返回 429。

---

## 数据回填

```bash
uv run python -m app.cli backfill \
  --exchange gateio \
  --symbol BTC/USDT:USDT --symbol ETH/USDT:USDT \
  --since 2025-01-01 \
  --interval 1h --interval 1d
```

- 重复运行是幂等的,已有数据不会重复写入。
- 请求区间超出交易所保留期会被自动钳制——**Gate.io 的资金费率/持仓量只能回溯 180 天,1h K线约 416 天**,这是交易所侧的硬限制,不是本项目的实现缺陷,详见 `docs/DESIGN.md` §1「数据可得性硬边界」。回填报告会明确标注实际起点。
- 数据质量检查(缺口 / OHLC 逻辑 / 离群值 / 跨交易所价差):

  ```bash
  uv run python -m app.cli quality --exchange gateio -s BTC/USDT:USDT --cross-check binance
  ```

- 实时行情采集(成交 / 标记价 / K线 → Redis + 数据库,断线自动重连并回补缺口):

  ```bash
  uv run python -m app.cli collect --exchange gateio -s BTC/USDT:USDT --interval 1h --seconds 0
  ```

  **`--interval` 只落这一个周期的 K 线,而且它是 K 线表唯一的实时来源** ——
  worker 的 cron 里没有增量回填任务,这个周期之外的 K 线只有人手动跑
  `backfill` 才会前进。自动调仓按 `auto_trade_configs.interval` 打分,两边
  必须配成同一个周期;配错的后果是那张表悄悄停止更新
  (`app/services/auto_trading.py::MAX_SCORE_BAR_AGE_INTERVALS` 会因此拒绝
  下单,所以是"不交易"而不是"乱交易",但仍然要配对)。docker-compose 里由
  `COLLECT_INTERVAL` / `COLLECT_FLAGS` 控制。

  历史空洞(比如采集器停机期间)要靠 `backfill` 补:采集器的断线回补是从
  "最后一根已落库的线"往后算的,进程刚启动时那个值是空的,补不了历史。

---

## 策略开发指南

策略是**组合级**的——`rank()` 每次调仓时给整个标的池打分,引擎自动完成"取 top_n → 按权重方案分配 → 与当前持仓求差 → 生成调仓订单"。单标的策略只是标的池大小为 1 的特例,不需要特殊处理。

### 完整示例:布林带均值回归轮动

以下是一个从零实现、注册、可在前端选中的完整策略,不是骨架片段:

`backend/app/strategies/examples.py`(或新建独立模块,只要被 `registry.py` 导入到即可):

```python
from collections.abc import Mapping
from decimal import Decimal

import numpy as np

from app.backtest.context import Context
from app.strategies.rotation import RotationStrategy
from app.strategies.weighting import Weighting


class BollingerMeanReversion(RotationStrategy):
    """布林带均值回归:价格偏离 N 日均线越远(以标准差衡量)且方向向下,
    打分越高——做多"跌得最狠、偏离均值最多"的标的,押注均值回归。

    与动量策略的信号方向相反,组合里同时跑两者是常见的对冲手法,但这里
    只演示单一策略的写法。
    """

    rebalance = "1d"
    top_n = 3
    weighting = Weighting.EQUAL
    leverage = Decimal(1)
    lookback = 20

    def rank(self, ctx: Context) -> Mapping[str, float]:
        scores: dict[str, float] = {}
        for symbol in ctx.universe:
            closes = ctx.history(symbol, "close", lookback=self.lookback)
            if len(closes) < self.lookback:
                continue  # 数据不足就不给分,不用不完整窗口凑数字
            mean = float(np.mean(closes))
            std = float(np.std(closes))
            if std <= 0:
                continue  # 价格恒定:停牌或数据问题,不参与打分
            z_score = (float(closes[-1]) - mean) / std
            scores[symbol] = -z_score  # 偏离越负(跌得越多),打分越高
        return scores
```

在 `backend/app/strategies/registry.py` 里注册(唯一需要改动的既有文件):

```python
from app.strategies.examples import BollingerMeanReversion  # 加到已有的 import 里

REGISTRY: dict[str, StrategyDescriptor] = {
    # ... 已有条目 ...
    "bollinger_mean_reversion": StrategyDescriptor(
        key="bollinger_mean_reversion",
        display_name="布林带均值回归",
        description="做多偏离均线最多的标的,押注价格回归均值。",
        cls=BollingerMeanReversion,
        params={
            **_common_params(BollingerMeanReversion),
            "lookback": ParamField(
                "int", BollingerMeanReversion.lookback, "计算均值/标准差所需的历史 bar 数"
            ),
        },
    ),
}
```

完成。前端「回测」页的策略下拉框、参数表单会自动出现这个策略(`params_schema()` 驱动动态表单,不需要改前端代码)。写一个测试锚定"跌得最多的标的分数最高"这类外部事实(而非断言实现自己算出来的数字),放进 `backend/tests/test_rotation.py` 同类测试旁边即可。

### 关键约束(容易踩的坑)

- **类属性 vs 实例属性**:`rebalance`/`top_n`/`weighting`/`leverage`/`allow_short` 必须声明成**类属性**。`RotationStrategy.__init__` 在构造那一刻就用它们建好了调度器等内部状态;如果在 `__init__` 之外的地方才赋值,配置会看起来生效、实际不生效。
- **打分只能用 `ctx.history()`**,它结构上只暴露 `<= ctx.now` 的数据——不存在"不小心用到未来数据"的写法。
- **数据不足要跳过,不要给默认分(如 0 分)**。给 0 分会让新上市、什么都还没发生的标的排在所有下跌标的前面,是系统性偏向新标的的噪声。

---

## 参数扫描与滚动验证

两个都是为了同一件事:**不要把一次幸运的结果当成一个有效的策略。**

### 参数扫描(回测页 → 模式选「参数扫描」)

给若干策略参数各填一行取值(逗号分隔),展开成笛卡尔积,每个组合跑一次
完整回测。上限 64 个组合——每个点都是一次完整回测,三个参数各取五档就是
125 次,提交的人多半没意识到自己按下的是这么大一个按钮,所以在提交时就拒绝
并把组合数报出来。

结果表一行一个网格点,可以换排序指标。**默认不替你挑"最好"的那一格**:
参数扫描最容易犯的错就是挑出收益最高的一格然后过拟合到它上面,所以夏普/
索提诺/Calmar/最大回撤放在同一个下拉里,换个指标看看第一名还是不是同一格
只要一次点击。

网格点不会污染「历史回测」列表——一次扫描能生成几十行只差一格参数的 run,
混进去会把真正单独提交的回测全部挤走。

### 超参网格搜索(模型页 → 新建搜索)

与参数扫描同一形状,扫的是**模型超参**而不是策略参数:每个网格点都是一行
普通的训练任务,由现有的 `train_model` 执行,进度从子任务实时算。网格点同样
不进「历史模型」列表——一次 3×3 会产出 9 行,几次之后列表就全是它们了。

**超参名在提交时就校验。** 此前 `hyperparams` 是原样塞给 sklearn 的,写错
一个字母(`alpah=1.0`)要等 worker 跑到构造模型那一步才抛 `TypeError`,把
一整条 Python traceback 存进 `ml_models.error`——提交、等待、回来看到失败、
点开一堆堆栈,而这件事在提交那一刻就已经确定会失败了。现在返回 422:

```
ridge 不认识这些超参:'alpah'(是不是想写 'alpha'?)。
可选:alpha, copy_X, fit_intercept, max_iter, positive, random_state, solver, tol
```

有效参数名是问 sklearn 自己要的(`get_params()`),不在代码里抄一份——抄下来
的清单会随 sklearn 升级悄悄过时,而过时的方向恰好最糟:新版本支持的参数被
我们拒掉,用户没法用还看不出为什么。**只校验名字不校验取值**:取值范围是
sklearn 自己的事,在这里复刻一份既容易写错,又会在 sklearn 放宽限制时变成
假阳性。

结果表默认按 **IC 均值**排序而不是误差类指标:预测收益的模型,真正要紧的是
横截面排序能力,RMSE 最小的模型完全可能排不出任何有用的顺序。

**差异不到 5% 时会明说"这多半是噪声"。** 这条是看着真实结果加的——三个
alpha 的 RMSE 是 0.0025238 / 0.0025168 / 0.0025169,差在小数点后第五位,而
表格会把它们排出一二三名,看起来像分出了胜负。同一批结果按 R² 排则不出这条
提示,因为 R² 从 -0.0039 到 +0.0017,alpha=0.01 是负的(比直接预测均值还差)
——那是真实的差别。**两个指标对"到底有没有差别"给出不同答案,面板把两者都
如实呈现,不替你选一个。**

### 滚动样本外验证(模型页 → 折数 ≥ 2)

在此之前,一个模型只在固定窗口训练一次、在固定窗口评估一次,拿到的"样本外
表现"是**一个窗口的一次观测**——分不出"模型有效"和"那段行情碰巧适合它"。

Walk-forward 把验证区间切成 K 段,每段都用它之前的数据训练、在它自己身上
评估,得到 K 个互相独立的观测。**折数 = 1 与切分前逐字等价**,不是"关掉了
这个功能"——单折就是把整个验证区间当成一段。

- **训练窗口**:`累积扩张`(每折都用上全部历史)或 `定长滑动`(只用最近一段)。
  取舍是实打实的:滑动丢掉了远期历史,但如果市场结构变了,远期历史本来就是
  在教模型一件已经不成立的事。
- **隔离带(embargo)**:标签取自未来若干根 bar,所以训练窗口末尾那几根的
  答案落在测试窗口内部。`val_start - train_end` 这个间隔就是隔离带,会被套用到
  每一折;不足 `target_horizon` 根 bar 时结果页会给一条显眼的警告——那意味着
  下面所有指标都偏乐观。
- **折数上限 12**。切得太碎之后每折只剩几个横截面,IC 的样本量小到算出来的
  数没有意义。成本大致与折数成正比而不是成倍——特征矩阵只组装一遍,多出来的
  只是几次 `fit`。
- 结果页给的是**各折 IC 全为正 / 过半为正 / 不足半数**这样一句话的结论,加上
  各折 IC 均值的标准差。**这两个数才是相对单窗口验证多出来的信息**:平均 IC
  0.05 可能来自五折都 0.05,也可能来自四折 0 加一折 0.25,而后者在单窗口
  验证下长得跟前者一模一样。

> **落盘的模型是最后一折训练出来的那个**(它见过的数据最新,拿去做实时预测
> 时这是唯一说得通的选择),但**报出来的指标绝不是它在自己训练区间上的表现**
> ——那些数字来自各折各自的样本外测试窗口。这两件事分开是这个功能的重点:
> 用最新的模型预测,用没作弊的数字判断它值不值得信。

---

## 选股筛选表达式

选股页勾上「用表达式」之后,筛选条件可以写成一行式子。**旧的结构化条件只能
把一个因子和一个常数比**,而下面这些是量化选股里最基本的表达,此前一个都
写不出来:

```
momentum_7 / volatility_20 > 2                  风险调整后的动量
momentum_7 > momentum_20                        短期动量强于中期
funding_rate_3 * 3 > momentum_7                 持仓成本吃掉了趋势
(momentum_7 > 0 and rank(volatility_20) < 0.3) or funding_rate_3 < -0.001
                                                两套互不相同的入场理由
```

第三类是永续合约特有的(资金费直接决定持仓成本);第四类那种嵌套形状在旧的
全局 `and`/`or` 下根本表达不出来。

支持 `+ - * /`、括号、`and / or / not`、`> >= < <= == !=`,以及取横截面分位的
`rank(因子名)`。

几条不显眼但会改变结果的规则:

- **除零判"算不出来",不返回无穷。** 无穷会悄悄通过 `> 100` 这类条件,让一个
  分母恰好为 0 的标的出现在"风险调整动量最高"的结果里,而那纯粹是它的波动率
  没算出来。因子缺失、非有限结果同理,一律判不满足——静默放行会让"筛选"这个
  动作失去意义。
- **`or` 不做短路。** 短路会让 `A or B` 在 A 缺数据时直接判 False,哪怕 B 明明
  成立——而 `or` 的语义恰恰是"任一成立即可"。
- **`==` 是近似相等**(`math.isclose`)。因子值是浮点数,写 `== 0` 的人要的是
  "约等于 0"。
- **单独一个数值表达式不构成条件**,`momentum_7 + 1` 在解析期就被拒绝。

实现是一个手写的递归下降解析器,**绝不用 `eval()`**——表达式来自用户输入,
`eval` 意味着任意代码执行。词法上只认识因子名、数字、运算符、括号和白名单里
的 `rank(...)`:没有属性访问、没有下标、没有其它函数调用。

模式由「用表达式」这个开关显式切换,**不靠"表达式非空就用它"推断**——那样
清空输入框会静默退回条件模式,而用户以为自己只是删了几个字。

---

## 因子开发指南

因子只有一个契约方法:`compute(panel) -> pd.Series`(横截面,`symbol -> 因子值`),`name`/`description`/`lookback` 是自描述元数据。新增因子**只需要写一个类 + 在注册表加一行**,不改动批量计算或落库逻辑。

### 完整示例:成交量 Z-Score 因子

`backend/app/factors/library.py`(或新建模块):

```python
from dataclasses import dataclass

import numpy as np
import pandas as pd

from app.factors.panel import Panel


@dataclass(frozen=True)
class VolumeZScore:
    """当前成交量相对过去 `lookback` 根的 z-score——衡量"这一根的量有多反常",
    正值表示放量超出近期常态,可用作突破/异动信号的过滤条件。
    """

    lookback: int = 20

    @property
    def name(self) -> str:
        return f"volume_zscore_{self.lookback}"

    @property
    def description(self) -> str:
        return f"当前成交量相对过去 {self.lookback} 根均量/标准差的 z-score"

    def compute(self, panel: Panel) -> pd.Series:
        volume = panel.volume
        if len(volume.index) <= self.lookback:
            return pd.Series(float("nan"), index=panel.symbols)  # 数据不足:全 NaN,不硬算
        window = volume.iloc[-self.lookback :]
        mean = window.mean()
        std = window.std()
        z = (volume.iloc[-1] - mean) / std
        return z.replace([np.inf, -np.inf], float("nan"))
```

在 `backend/app/factors/registry.py` 里加一行:

```python
from app.factors.library import VolumeZScore  # 加到已有 import 里

FACTORS: dict[str, Factor] = {
    f.name: f
    for f in (
        # ... 已有条目 ...
        VolumeZScore(lookback=20),
    )
}
```

完成。前端「因子」页的因子库列表、选股筛选器、IC 分析都会自动识别这个新因子——它们只认 `Factor` 协议,不知道具体因子有多少个。**数据不足时务必返回全 NaN**(如上例),而不是用不完整窗口凑一个看似正常、实则偏差很大的值。

---

## 测试 / 代码检查

```bash
# 后端(在 backend/ 目录下)
uv run pytest -q
uv run ruff check app tests
uv run mypy app --strict

# 前端(在 frontend/ 目录下)
npm run test
npm run build     # tsc -b && vite build,类型检查 + 生产构建
npm run lint
```

CI(`.github/workflows/ci.yml`)在每次 push / PR 上跑上面全部六道门。后端测试
用 GitHub Actions 的 service containers 起真实的 TimescaleDB + Redis——本项目
的测试从 Task 3 起就刻意不用 SQLite/mock 替代数据库(`tests/conftest.py` 直接
跑 alembic 迁移建 schema),CI 里也不做降级。

---

## 实盘交易

**这一节讲的是会动真实资金的部分。** 开之前请确认你理解下面每一条。

### 开一个实盘账户

从前端「模拟盘」页的账户选择器切到「实盘」标签,填交易所、API Key/Secret、
费率,勾选「测试网」。**`is_testnet` 是必填项而不是带默认值的开关**——这是
刻意的:主网和测试网的差别是"亏的是不是真钱",不该由一个默认值替你决定。

- **API Key 不经过任何日志/响应体**。存储是 Fernet 对称加密(`CREDENTIAL_ENCRYPTION_KEY`),
  `GET` 类响应里没有任何凭据字段。
- **OKX 还要填 passphrase**(创建 API Key 时自己设的第三个要素),表单只在
  选中 OKX 时显示它。另外三家的 API Key 没有这个字段。
- 建完点「测试连接」——它只调 `fetch_balance`,不下单。连不通的 Key 现在
  发现,比自动调仓熔断时才发现好。

### 必须常驻的两个进程

| 进程 | 不跑的后果 |
|---|---|
| `arq worker` | 回测/训练任务不执行;对账 cron 不跑 |
| `app.live_fill_listener` | **实盘成交后本地订单/成交记录永远不更新** |

`sweep_live_reconciliation`(worker 里的 cron)是监听进程断线期间的安全网,
**不是替代品**——两者都不跑的话,实盘账户的本地状态会永久停在下单那一刻。
Docker 部署里两者都是独立服务且 `restart: unless-stopped`。

### 手动下单要过一道二次确认

实盘账户在下单面板点「下单」不会直接提交,先弹一个写明交易所 / 合约 /
方向 / 数量的确认框——点确认才真的发出去。模拟盘没有这一步。

**自动调仓不走这道关卡**(那是它的定义:无人值守),所以它的约束全在下面
「自动调仓的安全阀」那一节,不要指望这个弹窗拦住自动化。

### 下单为什么不会重复

`create_order` 遇到网络超时时结果是**未知的**——订单可能已经在交易所成立,
只是响应没回来。所以这条路径不做盲目重试:

1. 下单前用生成好的 `client_order_id` 落一行 `SUBMITTING` 本地订单
2. 调一次 `place_order`,**绝不自动重试**
3. 超时后用同一个 `client_order_id` 查一次:查到就采用,确认没有才允许用
   同一个 id 重试一次(交易所对重复 client id 会报错,这是第二道保险)
4. 查询本身也失败 → 标 `SUBMISSION_UNKNOWN`,**就此打住,不再自动做任何事**

第 4 种状态必须有人去看,这也是 `qt_live_orders_submitted_total{outcome="submission_unknown"}`
值得单独配告警的原因。

### 自动调仓的安全阀

实盘账户比模拟盘多几道闸,任一条不满足就整个 tick 跳过并置位熔断。

**实盘开启自动调仓必须填齐这三个字段**,少任何一个 API 直接 422;即便绕过 API 直接写库,`AutoTradeRepository.list_enabled()` 也会把这个账户排除在调仓队列之外(并由每轮扫描打一条警告——**被排除不能是无声的**,否则用户会以为它还在跑):

| 字段 | 约束的是 |
|---|---|
| `max_notional_per_tick` | 单次调仓的名义价值上限。超过时**整单拒绝、不做部分执行** |
| `max_drawdown_pct` | 相对历史权益高点的回撤上限 |
| `max_daily_loss_pct` | 滚动 24 小时(不是自然日)亏损上限 |

**前一个和后两个不是同一类东西。** `max_notional_per_tick`(以及 `leverage_cap`/`margin_buffer`)约束的都是"单次 tick 能做多大动作",**没有一条会因为账户在亏钱而停手**——少了后两条,一个持续给出错误方向的模型可以每小时亏一轮、连亏几十轮,全程零异常、零告警,`auto_trade_runs` 每行还都写着 `error=None`。滚动 24 小时而不是自然日,是为了不留下"跨过午夜就重新计数"这个洞。

其余几道:

- 最近一次确认「这把 Key 还能连上交易所」的时间超过 **5 分钟** → 熔断(不拿一把可能已失效的 Key 空转到出问题才发现)。对账 cron 每轮成功都会刷新这个时间戳,所以正常运行时它不会过期——**它过期本身就说明有别的东西已经坏了**
- WebSocket 监听不健康或对账连续失败 → 熔断(**断开连接本身就是异常,不是"当作一切正常继续下单"**)

### 挂单调仓(`maker_offset_bps`,可选,默认关闭)

调仓此前**永远下市价单**,每一份成交的名义价值都按 taker 计费。账户实测费率
是 maker **-0.0001(返佣)** vs taker **+0.00075**,两者差 0.00085——而手续费
恰恰是盈亏归因里最常见的那个"最大拖累"。

填了偏移基点之后,调仓改下 post-only 限价单,挂在标记价 ± 该基点数处。真实
Gate.io 行情(BTC/ETH,2026-07-08 → 08-22,10 万本金,6h 调仓一次)两次回测:

| | 成交 | 挂单成交 | 手续费 | 总收益 |
|---|---|---|---|---|
| 市价 | 81 | 0 | **+3694** | **−1.19%** |
| 挂单 5bp | 75 | 75 | **−466**(返佣) | **+4.77%** |

**代价是可能不成交**:这一轮没调到目标权重(上面少成交了 6 笔),下一轮会从
**实际持仓**重新算,所以偏差不累积,但"目标权重"与"实际权重"的差距比市价
调仓时大。

**回测要开两个开关,只开一个会看起来像"这个策略不行"。** 策略参数里的
`maker_offset_bps` 决定**挂多远**,滑点配置里的「挂单可挂几根 bar」
(`limit_resting_bars`)决定**挂多久**——后者默认 0,表示限价单在下一根开盘价
上不能立即成交就撤掉。只填前者的话,挂单永远来不及成交,回测会显示成从来
没交易过。两个开关分处策略与执行环境两层,是因为"挂多远"是策略的决定,
"挂多久"是执行环境的性质。

实盘那一侧还多做一件事:**每轮调仓前先撤掉上一轮自己挂的单。** 上一轮没成交
的单还在盘口,不撤就会和这一轮的单同时在场,两边都成交就是双倍仓位。为此
`orders` 有一列 `source`:

- **只撤 `auto_trade` 的单。** "撤掉这个账户所有未完结的单"会把你自己在界面上
  挂的限价单一起撤掉,那是在毁掉你的意图。`emergency` 单独一个取值,因为撤
  调仓单绝不该把一笔正在执行的紧急平仓也撤掉。
- **`SUBMITTING` / `SUBMISSION_UNKNOWN` 不撤。** 前者这笔单在交易所那边存不
  存在是未知的,拿一个可能不存在的 id 去撤单只会得到错误,而真正的风险是它
  其实已经成立、撤单又失败,于是我们以为撤掉了;后者是整个下单状态机里唯一
  一个刻意停下来等人的状态,这条规矩不因为多了个挂单调仓而破例。
- 单笔撤单失败不中断整轮(那会连带触发熔断,而其余的单都撤干净了),但**会
  留痕**——盘口上还挂着一笔这一轮没算进去的单,那正是双倍仓位的来源。

### 最低分门槛(`min_score`,可选,默认关闭)

**top-N 排名永远会挑满一个组合,哪怕模型对全池所有标的都是负预测。** 这不是推测:给调仓记录加上打分留痕之后,对真实账户跑的第一次 tick 就撞上了——全池两个标的分别是 `-0.0011308` 和 `-0.0012330`,模型认为两个都要跌,而策略照样 100% 做多了其中"没那么差"的那个。没有门槛,策略在没有机会的行情里会一直满仓换手,而手续费恰恰是盈亏归因里最常见的那个"最大拖累"。

设了门槛之后:**没通过门槛的名额留成现金,不摊给通过的那几个**。三个名额只有一个够格时给它 100% 而不是 1/3,等于把"机会变少了"读成"信心变强了"——那会让门槛在最不该加杠杆的时候加杠杆。门槛对多空对称(做空要求分数低于门槛的相反数)。

门槛该定在多少不用猜:配置表单下方会拿这个账户自己的历史打分回放各个候选门槛,给出「多少轮会空仓 / 平均敞口降到多少」。回放走的是实盘那条代码路径本身,不是另写一份近似算法。少于 5 轮带打分的记录时它什么都不显示——一两轮历史回答不了这个问题,给一张看起来有依据的表比不给更糟。

---

## 可观测性

- **`GET /health`** — 依赖探针。数据库或 Redis 断了返回 **503**(不是 200 带
  一句 `"degraded"`):这个端点的读者是编排器/负载均衡器,它们只看状态码。
- **`GET /metrics`** — Prometheus 文本格式。指标选取标准是"实盘出问题时我需要
  知道什么",详见 `app/observability/metrics.py` 的模块文档字符串。最需要建
  告警的是 `qt_live_orders_submitted_total{outcome="submission_unknown"}`——
  它意味着"可能已经在交易所成立了一笔我们不确定的订单",数值大于 0 就必须
  有人去看。`METRICS_ENABLED=false` 可关闭该端点。
- **结构化日志** — 设 `LOG_FORMAT=json` 输出单行 JSON,`account_id` 之类的
  字段可以被日志采集器直接查询,不必 `grep "账户 51"`(那会同时匹配 510、
  1051)。默认 `text`,本地开发更好读。
- **告警通知** — 熔断、`SUBMISSION_UNKNOWN`、持仓对账偏差这类"必须有人看一眼"
  的事件会推一条通知。两个可选目标,配了才启用:

  | 环境变量 | 说明 |
  |---|---|
  | `NOTIFY_TELEGRAM_BOT_TOKEN` + `NOTIFY_TELEGRAM_CHAT_ID` | 两个都填才算启用——只填一半是配置写了一半,不该当成已启用去发一个必然失败的请求 |
  | `NOTIFY_WEBHOOK_URL` | POST 一个 `{level, title, body}` JSON |

  **通知层的失败绝不会影响交易**:发不出去最多是少收到一条消息,所有异常
  就地吞掉。为了"保证送达"引入队列/重试反而是给交易路径新增故障面。
  一个目标都没配时不发起任何网络请求(绝大多数部署不配通知,不能让它们
  每次熔断都白等一个连接超时)。

  **持仓对账偏差只在第一次出现(或核销后差额变了)时通知一次**,不是每轮
  都发。对账 cron 每 30 秒跑一轮,而一个真实的偏差**永远不会自己消失**
  ——本地流水里那笔缺失的成交本来就不存在,补不回来。每轮都发的话同一条
  告警一天 2880 次,告警于是变成背景噪音,真正新出现的偏差反而淹没在里面。
  详见下面的对账台账。

---

## 盈亏归因与流水导出

**回测早就能回答"靠什么赚钱",真金白银的账户此前不能。** 账户面板上只有一个
"权益 98,432";账户一个月回撤 3%,查不出这 3% 是长期净多头被资金费慢性放血、
每小时调仓一次的手续费磨损、还是模型真的看错了方向——而三者的处理完全相反
(拉长持仓周期 / 调大 `min_weight_change` 少动手 / 重训模型)。

「盈亏归因」区块把权益变动拆成**价格盈亏 / 手续费 / 资金费**三项,并按合约
列出各自的净贡献。符号约定与 `app/backtest/metrics.py::compute_report` **逐字
一致**(`realized_pnl` 是毛价格盈亏,`fee` 正数表示成本,资金费 `amount` 正数
表示收到),所以这份实盘归因可以直接和当初那份回测报告并排比较——两边各有
一套定义的话,"实盘比回测差"永远说不清是策略退化还是口径不同。

三项全为正(账户纯赚)时不会硬挑一个"最大拖累"。

### 成交流水导出 CSV

页面上的成交表是给人扫一眼的:按四位小数截位显示,也不可能一次铺开几千行。
要和交易所账单逐笔对、或者算一年的手续费总额,用「导出 CSV」——**它按所选
区间重新拉一份,不是屏幕上那 200 行**。

- 数值一律按 API 给的 `Decimal` 字符串原样写出,不过 `Number()`:这份文件的
  用途恰恰是"精确到分"
- 带 UTF-8 BOM,否则 Excel 按系统本地编码猜,中文表头是乱码
- 单次上限 5000 笔,**取满时会明确告诉你被截断了**——一份被悄悄截断的对账
  文件比没有这个功能更糟,因为它看起来是完整的

### 调仓决策留痕

`auto_trade_runs` 逐轮记录模型对**全池**每个标的打的分(不只是被选中的那几个)
以及打分的 `model_id`。没有它,审计行只能回答"这一轮买了什么",答不出"为什么
是它"——落选的分同样要留,不然看不出第 4 名和第 3 名到底差了多少,而那正是
决定 `min_score` 该定在哪的依据。

调仓记录表里的「打分」列会在模型对全池都给出负预测时打一个「全池最高分为负」
的角标。**这是一条事实陈述,不是"信心"的度量**——曾经写过一版用
`edge / dispersion` 算信心的指标,后来发现它衡量的根本不是信心:top-N 取的是
样本里最大的那几个,而任何样本的最大值本来就必然高于均值,哪怕分数完全是
掷骰子掷出来的。那个比值主要由 `top_n` 和池子大小决定,给纯噪声也会判"有
信心",于是整个删掉了。

---

## 对账差异台账

**本地成交流水累加出来的持仓,和交易所的真实持仓对不上。** 差额说明有仓位
变化没经过本系统——交易所侧强平/ADL,或者你自己在交易所 App 上手工平了仓。
那笔变化不会产生任何本地 `Fill` 行,于是流水里留下一个**永久的**缺口,而
盈亏归因、税务记录、"这个策略到底赚没赚"全都建立在那份流水上。

模拟盘/实盘面板上的「对账差异」区块列出未处理的差异,每条带着「从什么时候
开始对不上」——那一列直接圈定了要去交易所翻哪一段流水。

核销时**必须写清楚查下来是什么原因**(空说明点不动按钮):一条没写理由的
核销在台账上等于没有,三个月后没人记得当初为什么认了它,而台账存在的全部
意义就在那个时候。

两处容易被误解的地方:

- **核销不修改任何财务数据。** 没人知道那笔缺失的变化是什么价格、什么手续费、
  什么时间发生的,凭空补一行成交就是编造账目。核销记录的是"人看过、认了"。
- **核销的是当时那个差额,不是这个合约。** 差额没变就不再通知,一变就重新
  报——"我接受这个已知的 -1.5 ETH 缺口,但它要是变了得告诉我"。少了这条,
  一次核销就等于永久静音这个合约,在已知缺口之上又发生的新事再也没人会知道。
- 差异自行消失(两边重新对上)记为 `disappeared` 而不是 `acknowledged`,两者
  必须分得清:前者只是"这一轮对上了",完全不代表有人弄明白过发生了什么。
  记录**不删除**——历史上那段缺口真实存在过。

---

## 数据库备份

行情数据丢了可以重新回填,但**订单/成交/资金费流水/强平记录是不可重建的**
——交易所的历史查询窗口有限,过了就永久丢失;接了实盘之后这些还是财务记录。

```bash
./scripts/backup_db.sh              # 备份到 ./backups/,默认保留 14 天
./scripts/backup_db.sh --verify     # 备份 + 恢复到临时库逐表比对行数
BACKUP_DIR=/mnt/nas ./scripts/backup_db.sh
```

**建议至少跑一次 `--verify`**:备份脚本"跑通了"只证明 `pg_dump` 没报错,证明
不了那个 `.gz` 真能还原出可用的库——这个库用了 TimescaleDB hypertable,恢复
路径比普通 Postgres 复杂(`--verify` 会连 hypertable 结构一起校验,不只比行数)。

恢复时会看到几条 TimescaleDB 相关的 `ERROR`,是 `--clean` 在空库上执行 DROP
的无害噪音,不影响结果——脚本头部的注释有完整说明。

---

## 生产部署(docker-compose)

根目录的 `docker-compose.yml` 面向"单机生产部署"场景(非云原生编排):

- **健康检查**:`postgres`/`redis` 用各自原生的健康检查命令;`backend`/`frontend` 镜像内置 `HEALTHCHECK`(分别探测 `/health` 端点和 nginx 根路径)。`backend`/`worker` 都 `depends_on: migrate: condition: service_completed_successfully`——保证任何一个长驻服务都不会在迁移跑完之前连库。
- **`live-fill-listener` 的健康检查判据是"每个该被监听的实盘账户都在上报订阅存活",不是"进程还在"**——这个服务最危险的失效模式是进程活着但一个订阅都没建立起来(凭据全部解密失败、交易所整体不可达),`restart: unless-stopped` 对这种状态完全无能为力,只检查进程存活的健康检查会一路报绿。实测复现过:6 个账户全部建立监听失败,容器 Up,外部零感知。判据实现见 `app/services/live_health.py`。
- **重启策略**:`postgres`/`redis`/`backend`/`worker`/`frontend` 均为 `restart: unless-stopped`;`migrate` 是一次性任务,`restart: "no"`(它退出码 0 是预期状态,不该被重启策略当成故障重跑)。
- **数据卷持久化**:`pgdata`/`redisdata` 是具名卷,`docker compose down`(不加 `-v`)或容器重启都不会丢数据——只有显式 `docker compose down -v` 才会删除卷。已实测验证:重启 `postgres` 容器后数据行数不变,`backend` 自动重连恢复正常。
- **构建参数**:`frontend` 镜像在构建期把 `VITE_API_BASE_URL` 打进产物(Vite 环境变量是构建期常量,不是运行期读取)。默认假设后端发布在宿主机 `${API_PORT:-8000}`,自定义部署改 `.env` 里的 `API_PORT` 或用 `--build-arg` 覆盖。

```bash
cp .env.example .env    # 生产部署前务必改掉 POSTGRES_PASSWORD;若启用 AUTH_MODE=multi,同时必须改掉 JWT_SECRET
docker compose up -d --build
docker compose logs -f backend worker   # 观察启动日志
```

单独重跑一次迁移(比如手动排查迁移问题,不想把整套服务都重启一遍):

```bash
docker compose run --rm migrate
```

---

## FAQ

**回测提交后一直停在 `pending`?**
`worker` 服务没启动。回测计算在 `arq` worker 进程里异步执行,`POST /api/backtests` 只负责校验、落库、入队,不会自己跑完计算。本地开发确认 `uv run arq app.worker.WorkerSettings` 有在跑;Docker 部署确认 `docker compose ps` 里 `worker` 是 `Up` 状态。

**回测报错"未知合约"?**
先跑一次 `backfill`(见「数据回填」一节)——合约元数据(`instruments` 表)是回填流程的一部分,提交回测前对应交易所/symbol 必须已在库里存在。

**能回测多久的历史?**
取决于用到的数据类型和交易所侧的保留期限制,不是本项目的选择。Gate.io 资金费率/持仓量只能回溯 **180 天**,1h K线约 **416 天**,1d K线可回到合约上市日。完整细节(含 Binance 对照)见 `docs/DESIGN.md` §1。

**为什么 `docker-compose.yml` 里 `postgres`/`redis` 也发布了端口到宿主机?**
方便本地 CLI(`uv run python -m app.cli backfill ...`)和调试工具直接连接容器里的数据库/Redis,而不必进容器执行命令。生产部署如果不需要外部直连,可以去掉这两处 `ports` 映射,容器间通信不依赖它。

**能不能接实盘下单?**
能。凭据加密存储、幂等下单状态机、WebSocket 成交监听、定时对账、自动调仓安全阀都已实现,见「实盘交易」一节。**但请先在测试网上跑通再考虑主网**——这不是客套话,`is_testnet` 是建账户时的必填项正是为了逼你做一次明确选择。

**支持哪些交易所?**
Gate.io、Binance、OKX、Bybit,四家都支持行情 + 实盘下单。新增交易所只需实现 `ExchangeAdapter` 协议,不改动系统其余部分,但精度敏感字段建议写原生适配器而非只依赖 CCXT 通用层——四家各自踩到的坑见各适配器的模块文档字符串,其中最要命的一类是:

| | 下单数量单位 | 线性永续数 | 资金费周期分布(2026-08-16 实测) |
|---|---|---|---|
| Gate.io | **张**(`quanto_multiplier`) | 919 | 575 个 8h / 342 个 4h / 2 个 1h |
| Binance | 标的数量 | 862 | 417 个 8h / 444 个 4h / 1 个 1h |
| OKX | **张**(`ctVal`) | 431 | 231 个 8h / 200 个 4h |
| Bybit | 标的数量 | 786 | 375 个 8h / 409 个 4h / 2 个 1h |

**四家没有一家可以假设"资金费 8 小时结算一次"**——8 小时的占比在 48%~63% 之间,
没有一家过得了"绝大多数"这个门槛。张数 / 标的数量也是两两对半分。这两条都属于"写错了不报错、只是数字悄悄错掉"的类型,内核里有一个纯度扫描器(`tests/test_kernel_has_no_exchange_hardcoding.py`)专门拦截把这类交易所参数写死进内核的代码。
