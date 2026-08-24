"""行情数据的读写。

**幂等靠数据库主键保证,不靠应用层判重。** 四张时序表的主键都以
(instrument_id, [interval,] 时间列) 构成,`ON CONFLICT DO NOTHING` 因此天然
幂等——重复回填同一区间不会产生重复行,也不需要先查再写(那既慢又有竞态)。

选 DO NOTHING 而非 DO UPDATE:历史 K 线一旦收盘就不再变化,交易所若返回了
不同的值,那是数据质量问题,应该由 Task 7 的校验层发现并报警,而不是被
一次静默覆盖抹掉痕迹。
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Any, cast

from sqlalchemy import CursorResult, Executable, desc, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.market_data import FundingRate, Kline, OpenInterestPoint
from app.models.market_data import FundingRate as FundingRateRow
from app.models.market_data import Kline as KlineRow
from app.models.market_data import MarkPriceKline as MarkPriceKlineRow
from app.models.market_data import OpenInterest as OpenInterestRow


def _unique(instrument_ids: Sequence[int]) -> list[int]:
    """保序去重。

    `unnest(ARRAY[...])` 会为重复的 id 各跑一次 LATERAL,于是同一个合约的
    序列被追加两遍——单标的版本不会有这个行为(它一次只查一个)。批量与
    单点必须逐条等价,所以在进 SQL 之前先去重。
    """
    return list(dict.fromkeys(instrument_ids))


class MarketDataRepository:
    """行情时序数据的写入。

    不带 `user_id` 作用域——行情是**全用户共享**的客观数据,不属于任何用户
    (对比 `ScopedRepository`,那是给用户直属资源用的)。
    """

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _execute_returning_rowcount(self, statement: Executable) -> int:
        """执行 DML 并返回受影响行数。

        `AsyncSession.execute` 的静态返回类型是 `Result`(无 `rowcount`),
        但 DML 运行时返回的是 `CursorResult`。这里显式收窄一次,免得四个
        写入方法各写一遍 cast。
        """
        result = cast("CursorResult[Any]", await self.session.execute(statement))
        return result.rowcount

    async def upsert_klines(
        self, instrument_id: int, interval: str, klines: Sequence[Kline]
    ) -> int:
        """写入 K 线,返回**实际新增**的行数(不含被 DO NOTHING 跳过的)。"""
        if not klines:
            return 0
        rows = [
            {
                "instrument_id": instrument_id,
                "interval": interval,
                "open_time": k.open_time,
                "open": k.open,
                "high": k.high,
                "low": k.low,
                "close": k.close,
                "volume": k.volume if k.volume is not None else 0,
                "quote_volume": k.quote_volume if k.quote_volume is not None else 0,
                "trades": k.trades if k.trades is not None else 0,
            }
            for k in klines
        ]
        statement = (
            pg_insert(KlineRow)
            .values(rows)
            .on_conflict_do_nothing(index_elements=["instrument_id", "interval", "open_time"])
        )
        return await self._execute_returning_rowcount(statement)

    async def upsert_mark_price_klines(
        self, instrument_id: int, interval: str, klines: Sequence[Kline]
    ) -> int:
        if not klines:
            return 0
        rows = [
            {
                "instrument_id": instrument_id,
                "interval": interval,
                "open_time": k.open_time,
                "open": k.open,
                "high": k.high,
                "low": k.low,
                "close": k.close,
            }
            for k in klines
        ]
        statement = (
            pg_insert(MarkPriceKlineRow)
            .values(rows)
            .on_conflict_do_nothing(index_elements=["instrument_id", "interval", "open_time"])
        )
        return await self._execute_returning_rowcount(statement)

    async def upsert_funding_rates(
        self, instrument_id: int, rates: Sequence[FundingRate]
    ) -> int:
        if not rates:
            return 0
        rows = [
            {
                "instrument_id": instrument_id,
                "funding_time": r.funding_time,
                "rate": r.rate,
                "mark_price": r.mark_price if r.mark_price is not None else 0,
            }
            for r in rates
        ]
        statement = (
            pg_insert(FundingRateRow)
            .values(rows)
            .on_conflict_do_nothing(index_elements=["instrument_id", "funding_time"])
        )
        return await self._execute_returning_rowcount(statement)

    async def upsert_open_interest(
        self, instrument_id: int, points: Sequence[OpenInterestPoint]
    ) -> int:
        if not points:
            return 0
        rows = [
            {
                "instrument_id": instrument_id,
                "ts": p.ts,
                "oi": p.oi,
                "oi_value": p.oi_value if p.oi_value is not None else 0,
            }
            for p in points
        ]
        statement = (
            pg_insert(OpenInterestRow)
            .values(rows)
            .on_conflict_do_nothing(index_elements=["instrument_id", "ts"])
        )
        return await self._execute_returning_rowcount(statement)

    # ------------------------------------------------------------------
    # 读取 —— 供数据质量校验(Task 7)与回测引擎使用
    # ------------------------------------------------------------------

    async def load_klines(
        self,
        instrument_id: int,
        interval: str,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> list[Kline]:
        """按时间升序读取 K 线。

        `limit` 存在时**从最新的一端往回取** `limit` 根,再按时间升序返回——
        图表分页加载("拖动加载更早的历史")要的是"离 `end` 最近的 N 根",
        不是"从 `start` 开始的前 N 根"。两者在数据量超过 `limit` 时是不同的
        结果集,选错方向会让前端拿到一段无关的旧历史。
        """
        statement = select(KlineRow).where(
            KlineRow.instrument_id == instrument_id, KlineRow.interval == interval
        )
        if start is not None:
            statement = statement.where(KlineRow.open_time >= start)
        if end is not None:
            statement = statement.where(KlineRow.open_time <= end)

        if limit is not None:
            statement = statement.order_by(desc(KlineRow.open_time)).limit(limit)
            result = await self.session.execute(statement)
            rows = list(result.scalars())[::-1]
        else:
            result = await self.session.execute(statement.order_by(KlineRow.open_time))
            rows = list(result.scalars())

        return [
            Kline(
                open_time=row.open_time,
                open=row.open,
                high=row.high,
                low=row.low,
                close=row.close,
                volume=row.volume,
                quote_volume=row.quote_volume,
                trades=row.trades,
            )
            for row in rows
        ]

    async def load_funding_rates(
        self,
        instrument_id: int,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> list[FundingRate]:
        """按时间升序读取资金费率。`limit` 同样取**最新**的一端,理由同 `load_klines`。

        `end` 是 Task 27 因子引擎补的:point-in-time 计算因子值时,"最新"
        必须是**截止某个历史时刻**的最新,不能是数据库里真正最新的一条——
        否则用 T 时刻的因子值回测,会悄悄看见 T 之后才发生的资金费结算,
        是数据层面的未来函数,比策略逻辑里的未来函数更隐蔽。
        """
        statement = select(FundingRateRow).where(FundingRateRow.instrument_id == instrument_id)
        if start is not None:
            statement = statement.where(FundingRateRow.funding_time >= start)
        if end is not None:
            statement = statement.where(FundingRateRow.funding_time <= end)

        if limit is not None:
            statement = statement.order_by(desc(FundingRateRow.funding_time)).limit(limit)
            result = await self.session.execute(statement)
            rows = list(result.scalars())[::-1]
        else:
            result = await self.session.execute(statement.order_by(FundingRateRow.funding_time))
            rows = list(result.scalars())

        return [
            FundingRate(funding_time=row.funding_time, rate=row.rate, mark_price=row.mark_price)
            for row in rows
        ]

    async def load_open_interest(
        self,
        instrument_id: int,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> list[OpenInterestPoint]:
        """按时间升序读取持仓量历史。图表副图画曲线用;与 `load_latest_open_interest`
        (列表页只要最新一个点)是互补的两个读法,理由同 klines/funding-rates
        的 list vs latest 拆分。

        `end` 同 `load_funding_rates`——Task 27 因子引擎做 point-in-time
        计算时需要限定"截止某个历史时刻",不能读到该时刻之后才产生的数据。
        """
        statement = select(OpenInterestRow).where(OpenInterestRow.instrument_id == instrument_id)
        if start is not None:
            statement = statement.where(OpenInterestRow.ts >= start)
        if end is not None:
            statement = statement.where(OpenInterestRow.ts <= end)

        if limit is not None:
            statement = statement.order_by(desc(OpenInterestRow.ts)).limit(limit)
            result = await self.session.execute(statement)
            rows = list(result.scalars())[::-1]
        else:
            result = await self.session.execute(statement.order_by(OpenInterestRow.ts))
            rows = list(result.scalars())

        return [
            OpenInterestPoint(ts=row.ts, oi=row.oi, oi_value=row.oi_value) for row in rows
        ]

    async def load_latest_open_interest(self, instrument_id: int) -> OpenInterestPoint | None:
        """最近一次持仓量记录。行情列表页展示用,与 `load_latest_funding_rate` 同构。"""
        result = await self.session.execute(
            select(OpenInterestRow)
            .where(OpenInterestRow.instrument_id == instrument_id)
            .order_by(desc(OpenInterestRow.ts))
            .limit(1)
        )
        row = result.scalar_one_or_none()
        if row is None:
            return None
        return OpenInterestPoint(ts=row.ts, oi=row.oi, oi_value=row.oi_value)

    async def load_latest_funding_rate(self, instrument_id: int) -> FundingRate | None:
        """最近一次已结算的资金费率。用于列表页展示"当前费率"。"""
        result = await self.session.execute(
            select(FundingRateRow)
            .where(FundingRateRow.instrument_id == instrument_id)
            .order_by(desc(FundingRateRow.funding_time))
            .limit(1)
        )
        row = result.scalar_one_or_none()
        if row is None:
            return None
        return FundingRate(funding_time=row.funding_time, rate=row.rate, mark_price=row.mark_price)

    async def load_latest_open_interest_for(
        self, instrument_ids: Sequence[int]
    ) -> dict[int, OpenInterestPoint]:
        """`load_latest_open_interest` 的批量版本——一条 `DISTINCT ON` 查询
        取回任意多个合约各自最新一条持仓量,不是 `len(instrument_ids)` 条。

        代码审查发现:前端行情列表(`MarketList.tsx`)曾经对每个展示中的
        合约都单独轮询一次这个数据(`useQueries` 按合约数量展开),Gate.io
        一家就有 889 个线性永续,意味着每 30 秒就是 889 次独立 HTTP 请求——
        这条批量查询是解决方案的后端一半。
        """
        if not instrument_ids:
            return {}
        result = await self.session.execute(
            select(OpenInterestRow)
            .distinct(OpenInterestRow.instrument_id)
            .where(OpenInterestRow.instrument_id.in_(instrument_ids))
            .order_by(OpenInterestRow.instrument_id, desc(OpenInterestRow.ts))
        )
        return {
            row.instrument_id: OpenInterestPoint(ts=row.ts, oi=row.oi, oi_value=row.oi_value)
            for row in result.scalars()
        }

    async def load_klines_for(
        self,
        instrument_ids: Sequence[int],
        interval: str,
        limit: int,
        end: datetime | None = None,
    ) -> dict[int, list[Kline]]:
        """`load_klines(limit=...)` 的批量版本:一次查回多个合约各自最新的
        `limit` 根,按时间升序。

        **存在的理由是每请求的固定开销,不是 SQL 本身慢。** 行情列表页对
        当前展示的每个合约各发一次请求(`useQueries` 扇出),21 个合约就是
        21 次往返;实测走真实仓储层、预热过 prepared statement 之后,
        逐个查 337.6ms,一次 LATERAL 查完 100.6ms。浏览器那边还要再叠上
        「每个源最多 6 条并发连接」的排队。

        用 `LATERAL` 而不是窗口函数:`row_number() OVER (PARTITION BY ...)`
        要先把每个合约的**全部**历史排一遍再截断,而 LATERAL 是每个合约各走
        一次索引取前 N 行——在这张按 (instrument_id, interval, open_time)
        建了主键的表上,后者能直接走索引倒序取 N 行就停。
        """
        if not instrument_ids or limit <= 0:
            return {}

        # `end` 是 point-in-time 计算的要害(见 `load_funding_rates` 的
        # 文档字符串):截止某个历史时刻的"最新",不是库里真正最新的一条。
        # 批量版本漏掉它就是一条数据层面的未来函数,而且比策略逻辑里的
        # 更隐蔽——因子值看着完全正常。
        statement = text(
            """
            SELECT iid AS q_instrument_id, k.*
            FROM unnest(CAST(:ids AS bigint[])) AS iid
            CROSS JOIN LATERAL (
                SELECT * FROM klines
                WHERE instrument_id = iid AND interval = :interval
                  AND (CAST(:end_ts AS timestamptz) IS NULL OR open_time <= CAST(:end_ts AS timestamptz))
                ORDER BY open_time DESC
                LIMIT :limit
            ) k
            """
        )
        result = await self.session.execute(
            statement,
            {
                "ids": _unique(instrument_ids), "interval": interval,
                "limit": limit, "end_ts": end,
            },
        )

        by_instrument: dict[int, list[Kline]] = {}
        for row in result.mappings():
            by_instrument.setdefault(row["q_instrument_id"], []).append(
                Kline(
                    open_time=row["open_time"],
                    open=row["open"], high=row["high"], low=row["low"], close=row["close"],
                    volume=row["volume"], quote_volume=row["quote_volume"], trades=row["trades"],
                )
            )
        # LATERAL 内部是倒序取的,翻回升序——与 `load_klines` 的约定一致。
        for klines in by_instrument.values():
            klines.reverse()
        return by_instrument

    async def load_funding_rates_for(
        self, instrument_ids: Sequence[int], limit: int, end: datetime | None = None
    ) -> dict[int, list[FundingRate]]:
        """`load_funding_rates(limit=..., end=...)` 的批量版本,与
        `load_klines_for` 同构、同一个理由(因子引擎逐标的 4 次串行 await)。"""
        if not instrument_ids or limit <= 0:
            return {}
        result = await self.session.execute(
            text(
                """
                SELECT iid AS q_instrument_id, f.*
                FROM unnest(CAST(:ids AS bigint[])) AS iid
                CROSS JOIN LATERAL (
                    SELECT * FROM funding_rates
                    WHERE instrument_id = iid
                      AND (CAST(:end_ts AS timestamptz) IS NULL
                           OR funding_time <= CAST(:end_ts AS timestamptz))
                    ORDER BY funding_time DESC
                    LIMIT :limit
                ) f
                """
            ),
            {"ids": _unique(instrument_ids), "limit": limit, "end_ts": end},
        )
        by_instrument: dict[int, list[FundingRate]] = {}
        for row in result.mappings():
            by_instrument.setdefault(row["q_instrument_id"], []).append(
                FundingRate(
                    funding_time=row["funding_time"], rate=row["rate"],
                    mark_price=row["mark_price"],
                )
            )
        for series in by_instrument.values():
            series.reverse()
        return by_instrument

    async def load_open_interest_for(
        self, instrument_ids: Sequence[int], limit: int, end: datetime | None = None
    ) -> dict[int, list[OpenInterestPoint]]:
        """`load_open_interest(limit=..., end=...)` 的批量版本。"""
        if not instrument_ids or limit <= 0:
            return {}
        result = await self.session.execute(
            text(
                """
                SELECT iid AS q_instrument_id, o.*
                FROM unnest(CAST(:ids AS bigint[])) AS iid
                CROSS JOIN LATERAL (
                    SELECT * FROM open_interest
                    WHERE instrument_id = iid
                      AND (CAST(:end_ts AS timestamptz) IS NULL
                           OR ts <= CAST(:end_ts AS timestamptz))
                    ORDER BY ts DESC
                    LIMIT :limit
                ) o
                """
            ),
            {"ids": _unique(instrument_ids), "limit": limit, "end_ts": end},
        )
        by_instrument: dict[int, list[OpenInterestPoint]] = {}
        for row in result.mappings():
            by_instrument.setdefault(row["q_instrument_id"], []).append(
                OpenInterestPoint(ts=row["ts"], oi=row["oi"], oi_value=row["oi_value"])
            )
        for series in by_instrument.values():
            series.reverse()
        return by_instrument

    async def load_latest_funding_rates_for(
        self, instrument_ids: Sequence[int]
    ) -> dict[int, FundingRate]:
        """`load_latest_funding_rate` 的批量版本,与
        `load_latest_open_interest_for` 同构、同一个理由。"""
        if not instrument_ids:
            return {}
        result = await self.session.execute(
            select(FundingRateRow)
            .distinct(FundingRateRow.instrument_id)
            .where(FundingRateRow.instrument_id.in_(instrument_ids))
            .order_by(FundingRateRow.instrument_id, desc(FundingRateRow.funding_time))
        )
        return {
            row.instrument_id: FundingRate(
                funding_time=row.funding_time, rate=row.rate, mark_price=row.mark_price
            )
            for row in result.scalars()
        }
