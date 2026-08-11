# Quant Terminal

加密货币**永续合约**量化终端:标的池管理 → 因子选股 → 轮动策略回测 → 模拟盘运行 → 实时看盘,全部围绕 Gate.io(主)/ Binance(次)两家交易所展开。

> **范围边界(务必先读):** 仅永续合约(线性 / USDT 本位),仅回测 + 模拟盘,**不接实盘下单、不动真实资金**。单用户可直接用,鉴权层已按多用户设计(见下文「鉴权模式」)。完整的设计决策与理由见 [`docs/DESIGN.md`](docs/DESIGN.md) —— 本文档只讲"怎么跑起来、怎么扩展",不重复设计依据。

---

## 目录

- [架构速览](#架构速览)
- [技术栈](#技术栈)
- [快速开始 — Docker(推荐,验证一次完整回测)](#快速开始--docker推荐验证一次完整回测)
- [快速开始 — 本地开发](#快速开始--本地开发)
- [鉴权模式](#鉴权模式)
- [数据回填](#数据回填)
- [策略开发指南](#策略开发指南)
- [因子开发指南](#因子开发指南)
- [测试 / 代码检查](#测试--代码检查)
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
- 交易所访问统一走自定义的 `ExchangeAdapter` 协议,Gate.io / Binance 各有原生适配器覆盖精度敏感的部分(合约乘数、保证金档位、资金费结算周期),新增交易所不改动系统其余部分。
- 提交回测是"落库 + 入队"就立即返回,真正的计算在 `arq worker` 里异步跑——**worker 进程不启动,回测永远停在 `pending`**,这是本地开发和 Docker 部署都需要注意的一点。同一个 worker 进程还跑两个 `cron` 定时任务:`settle_paper_funding`(每 5 分钟一轮,给持有仓位的模拟盘账户结算资金费)和 `sweep_liquidations`(每分钟一轮,按最新标记价补一次强平判定)——不启动 worker 的后果不只是回测卡住,模拟盘的资金费结算和强平判定也都不会运行。

完整领域模型、每条架构决策的理由、Gate.io/Binance 实测踩过的坑,见 [`docs/DESIGN.md`](docs/DESIGN.md)。

## 技术栈

| 层 | 选型 |
|---|---|
| 后端 | Python 3.12 + FastAPI + SQLAlchemy(async) |
| 数据库 | PostgreSQL 17 + TimescaleDB 扩展 |
| 缓存 / 队列 | Redis + arq |
| 交易所接入 | 自定义 `ExchangeAdapter` 协议,CCXT 兜底,Gate.io / Binance 原生适配器 |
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
  uv run python -m app.cli collect --exchange gateio -s BTC/USDT:USDT --seconds 0   # 0 = 一直跑
  ```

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

---

## 生产部署(docker-compose)

根目录的 `docker-compose.yml` 面向"单机生产部署"场景(非云原生编排):

- **健康检查**:`postgres`/`redis` 用各自原生的健康检查命令;`backend`/`frontend` 镜像内置 `HEALTHCHECK`(分别探测 `/health` 端点和 nginx 根路径)。`backend`/`worker` 都 `depends_on: migrate: condition: service_completed_successfully`——保证任何一个长驻服务都不会在迁移跑完之前连库。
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
不能,这是明确的范围边界,不是当前阶段未实现——见文档开头「范围边界」和 `docs/DESIGN.md` §1「明确不做」。

**支持哪些交易所?**
Gate.io(主)、Binance(次,同时用作数据交叉验证基准)。新增交易所只需实现 `ExchangeAdapter` 协议,不改动系统其余部分,但精度敏感字段(合约乘数、保证金档位、资金费结算周期)建议写原生适配器而非只依赖 CCXT 通用层——原因见 `docs/DESIGN.md` AD-2 里 Gate.io 的实测案例。
