"""合约元数据的幂等写入。

合约是**全用户共享**的客观数据(与行情同理),不带 `user_id` 作用域。

与行情不同,这里用 `ON CONFLICT DO UPDATE`:合约规格**会变**——交易所会调整
tick_size、扩大杠杆上限、把合约标记为下架。历史 K 线收盘后不变,合约规格却
是活的,应当跟随最新值。
"""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import delete, func, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import ContractType, InstrumentStatus
from app.domain.instruments import Instrument
from app.domain.instruments import MarginTier as MarginTierValue
from app.models.instrument import Instrument as InstrumentRow
from app.models.instrument import MarginTier as MarginTierRow
from app.models.market_data import Kline as KlineRow

_MUTABLE_COLUMNS = (
    "raw_symbol",
    "contract_type",
    "base",
    "quote",
    "settle",
    "tick_size",
    "qty_step",
    "min_qty",
    "min_notional",
    "contract_size",
    "max_leverage",
    "margin_model",
    "funding_interval_hours",
    "status",
    "listed_at",
    "delisted_at",
)


class InstrumentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def upsert_many(self, instruments: Sequence[Instrument]) -> dict[str, int]:
        """写入/更新合约,返回 {symbol: instrument_id}。

        返回 id 映射是因为四张行情表都以 `instrument_id` 为外键,回填服务
        必须先拿到 id 才能写数据。
        """
        if not instruments:
            return {}

        rows = [
            {
                "exchange": i.exchange,
                "symbol": i.symbol,
                "raw_symbol": i.raw_symbol,
                "contract_type": i.contract_type,
                "base": i.base,
                "quote": i.quote,
                "settle": i.settle,
                "tick_size": i.tick_size,
                "qty_step": i.qty_step,
                "min_qty": i.min_qty,
                "min_notional": i.min_notional,
                "contract_size": i.contract_size,
                "max_leverage": i.max_leverage,
                "margin_model": i.margin_model,
                "funding_interval_hours": i.funding_interval_hours,
                "status": i.status,
                "listed_at": i.listed_at,
                "delisted_at": i.delisted_at,
            }
            for i in instruments
        ]

        insert_statement = pg_insert(InstrumentRow).values(rows)
        statement = insert_statement.on_conflict_do_update(
            index_elements=["exchange", "symbol"],
            set_={col: getattr(insert_statement.excluded, col) for col in _MUTABLE_COLUMNS},
        )
        await self.session.execute(statement)

        exchange = instruments[0].exchange
        symbols = [i.symbol for i in instruments]
        result = await self.session.execute(
            select(InstrumentRow.symbol, InstrumentRow.id).where(
                InstrumentRow.exchange == exchange, InstrumentRow.symbol.in_(symbols)
            )
        )
        return {symbol: instrument_id for symbol, instrument_id in result.all()}

    async def upsert_margin_tiers(
        self, instrument_id: int, tiers: Sequence[MarginTierValue]
    ) -> int:
        """写入某个合约的维持保证金档位,返回写入的档数。

        **档位必须落库,否则整个撮合内核在数据库这条路径上是不可用的。**
        内核在档位缺失时会明确抛 `MissingMarginTiersError` 而不是返回 0
        (Task 12 的刻意选择:返回 0 会让强平判定永不触发),所以"表是空的"
        不会被静默容忍,而是让回测直接跑不起来。

        用**先删后插**而不是 `ON CONFLICT DO UPDATE`:交易所会调整档位的
        **数量**(合并/拆分档位),按主键 upsert 只会更新重合的那几档,
        把多出来的旧档留在表里,形成一份新旧混杂、边界不连续的档位表——
        而档位边界的连续性正是强平价可解的前提(见 `app/domain/margin.py`)。
        """
        await self.session.execute(
            delete(MarginTierRow).where(MarginTierRow.instrument_id == instrument_id)
        )
        if not tiers:
            return 0

        rows = [
            {
                "instrument_id": instrument_id,
                "tier": index,
                "notional_floor": tier.notional_floor,
                "notional_cap": tier.notional_cap,
                "maintenance_margin_rate": tier.maintenance_margin_rate,
                "maintenance_amount": tier.maintenance_amount,
                "max_leverage": tier.max_leverage,
            }
            for index, tier in enumerate(tiers, start=1)
        ]
        await self.session.execute(pg_insert(MarginTierRow).values(rows))
        return len(rows)

    # ------------------------------------------------------------------
    # 读取 —— 供行情 API(Task 9)与回测引擎使用
    # ------------------------------------------------------------------

    async def list_instruments(
        self,
        *,
        exchange: str | None = None,
        contract_type: ContractType | None = None,
        status: InstrumentStatus | None = None,
    ) -> list[Instrument]:
        """按筛选条件列出合约,不含保证金档位(那是单独一次查询,见 `get_by_symbol`)。

        列表接口不带档位:档位是每个合约 10-20 行的明细数据,列出上百个合约时
        一起拉取纯属浪费——UI 列表只需要合约本身的字段。
        """
        statement = select(InstrumentRow)
        if exchange is not None:
            statement = statement.where(InstrumentRow.exchange == exchange)
        if contract_type is not None:
            statement = statement.where(InstrumentRow.contract_type == contract_type)
        if status is not None:
            statement = statement.where(InstrumentRow.status == status)

        # **按 (symbol, exchange) 排,不能只按 symbol。** 同一个 symbol 会在
        # 多家交易所上出现(库里 BTC/USDT:USDT 与 ETH/USDT:USDT 各有两条),
        # 只按 symbol 排时并列行的先后由堆内物理顺序决定,而合约同步走
        # `on_conflict_do_update` 每次都会重写全部行、把元组挪位。于是"集合
        # 完全没变、顺序变了"是常态,前端任何依赖这个顺序的东西都会莫名抖动。
        result = await self.session.execute(
            statement.order_by(InstrumentRow.symbol, InstrumentRow.exchange)
        )
        return [self._to_domain(row, margin_tiers=[]) for row in result.scalars()]

    async def mark_delisted(
        self, delistings: Sequence[tuple[int, datetime]]
    ) -> int:
        """把这些合约标成已下架,并记下**停止交易的时刻**。

        只改 `status` 和 `delisted_at`,不动别的字段——下架的合约仍然要能被
        历史回测正常读到(它在自己活着的那段区间里是完全正常的标的),把它的
        元数据抹掉反而会让那段历史不可回测。
        """
        if not delistings:
            return 0
        for instrument_id, delisted_at in delistings:
            await self.session.execute(
                update(InstrumentRow)
                .where(InstrumentRow.id == instrument_id)
                .values(status=InstrumentStatus.DELISTED, delisted_at=delisted_at)
            )
        return len(delistings)

    async def last_bar_times(
        self, instrument_ids: Sequence[int], interval: str = "1h"
    ) -> dict[int, datetime]:
        """每个合约最后一根 K 线的时刻 —— 下架时刻的最佳近似。"""
        if not instrument_ids:
            return {}
        result = await self.session.execute(
            select(KlineRow.instrument_id, func.max(KlineRow.open_time))
            .where(
                KlineRow.instrument_id.in_(list(instrument_ids)),
                KlineRow.interval == interval,
            )
            .group_by(KlineRow.instrument_id)
        )
        return {row[0]: row[1] for row in result.all()}

    async def get_by_id(self, instrument_id: int) -> Instrument | None:
        """按主键取单个合约,**含**保证金档位——同 `get_by_symbol` 的取舍。

        供回测任务用:标的池快照(`UniverseSnapshot`)存的是 `instrument_id`
        而不是 `(exchange, symbol)`,只按 symbol 查找的 `get_by_symbol`
        不够用。
        """
        result = await self.session.execute(
            select(InstrumentRow).where(InstrumentRow.id == instrument_id)
        )
        row = result.scalar_one_or_none()
        if row is None:
            return None
        return self._to_domain(row, margin_tiers=await self._load_tiers(row.id))

    async def get_by_ids(self, instrument_ids: Sequence[int]) -> dict[int, Instrument]:
        """`get_by_id` 的批量版本——2 条查询取回任意多个合约(含档位),
        不是 `len(instrument_ids)` 条。`PaperTradingEngine.create()` 曾经
        对每个持有的合约都单独调一次 `get_by_id`(每次内部还要再查一次
        档位表,相当于 2N 条查询),持仓越多的账户、`GET /accounts` 遍历
        账户列表时越明显。不存在的 id 直接从返回字典里缺席,不抛异常——
        调用方（`create()`）本来就要处理"合约元数据被删了"这种情况。
        """
        if not instrument_ids:
            return {}
        ids = list(instrument_ids)
        rows_result = await self.session.execute(
            select(InstrumentRow).where(InstrumentRow.id.in_(ids))
        )
        rows = list(rows_result.scalars())

        tiers_by_instrument: dict[int, list[MarginTierValue]] = {row.id: [] for row in rows}
        tiers_result = await self.session.execute(
            select(MarginTierRow)
            .where(MarginTierRow.instrument_id.in_(ids))
            .order_by(MarginTierRow.instrument_id, MarginTierRow.tier)
        )
        for t in tiers_result.scalars():
            tiers_by_instrument[t.instrument_id].append(
                MarginTierValue(
                    notional_floor=t.notional_floor,
                    notional_cap=t.notional_cap,
                    maintenance_margin_rate=t.maintenance_margin_rate,
                    maintenance_amount=t.maintenance_amount,
                    max_leverage=t.max_leverage,
                )
            )

        return {
            row.id: self._to_domain(row, margin_tiers=tiers_by_instrument[row.id]) for row in rows
        }

    async def resolve_ids(
        self, pairs: Sequence[tuple[str, str]]
    ) -> dict[tuple[str, str], int]:
        """`(exchange, symbol)` 批量解析成 `instrument_id`,只取主键,不带
        规格/档位——给只需要 id 去联表查别的时序数据的调用方用(比如行情
        列表的资金费率/持仓量批量端点),没必要为了一个 id 把整个
        `Instrument` 领域对象(含档位)都组装出来。未知的 `(exchange,
        symbol)` 直接从返回字典里缺席,不报错。
        """
        if not pairs:
            return {}
        result = await self.session.execute(
            select(InstrumentRow.exchange, InstrumentRow.symbol, InstrumentRow.id).where(
                tuple_(InstrumentRow.exchange, InstrumentRow.symbol).in_(pairs)
            )
        )
        return {(exchange, symbol): instrument_id for exchange, symbol, instrument_id in result.all()}

    async def get_by_symbol(self, exchange: str, symbol: str) -> Instrument | None:
        """按 (exchange, symbol) 取单个合约,**含**保证金档位。

        下单校验、保证金计算都需要档位,所以单条查询默认带上;这与
        `list_instruments` 故意不带档位的取舍互补。
        """
        result = await self.session.execute(
            select(InstrumentRow).where(
                InstrumentRow.exchange == exchange, InstrumentRow.symbol == symbol
            )
        )
        row = result.scalar_one_or_none()
        if row is None:
            return None
        return self._to_domain(row, margin_tiers=await self._load_tiers(row.id))

    async def _load_tiers(self, instrument_id: int) -> list[MarginTierValue]:
        tiers_result = await self.session.execute(
            select(MarginTierRow)
            .where(MarginTierRow.instrument_id == instrument_id)
            .order_by(MarginTierRow.tier)
        )
        return [
            MarginTierValue(
                notional_floor=t.notional_floor,
                notional_cap=t.notional_cap,
                maintenance_margin_rate=t.maintenance_margin_rate,
                maintenance_amount=t.maintenance_amount,
                max_leverage=t.max_leverage,
            )
            for t in tiers_result.scalars()
        ]

    @staticmethod
    def _to_domain(row: InstrumentRow, *, margin_tiers: list[MarginTierValue]) -> Instrument:
        return Instrument(
            id=row.id,
            exchange=row.exchange,
            symbol=row.symbol,
            raw_symbol=row.raw_symbol,
            contract_type=row.contract_type,
            base=row.base,
            quote=row.quote,
            settle=row.settle,
            tick_size=row.tick_size,
            qty_step=row.qty_step,
            min_qty=row.min_qty,
            min_notional=row.min_notional,
            contract_size=row.contract_size,
            max_leverage=row.max_leverage,
            margin_model=row.margin_model,
            margin_tiers=margin_tiers,
            funding_interval_hours=row.funding_interval_hours,
            status=row.status,
            listed_at=row.listed_at,
            delisted_at=row.delisted_at,
        )
