"""标的池管理 API 的请求/响应模型(Task 26)。

成分统一按 `(exchange, symbol)` 收发,不是内部的 `instrument_id`——
`instrument_id` 是数据库自增主键,对前端和用户毫无意义,而 symbol 才是
用户实际认知和挑选合约的方式。API 层负责在两者之间转换。
"""

from datetime import datetime

from pydantic import BaseModel, Field


class InstrumentRef(BaseModel):
    exchange: str
    symbol: str


class UniverseCreate(BaseModel):
    name: str = Field(min_length=1)
    description: str | None = None
    members: list[InstrumentRef] = Field(min_length=1, max_length=2000)
    effective_from: datetime | None = None
    """不填则取提交时刻——标的池从"现在"开始生效是最常见的用法。"""


class UniversePatch(BaseModel):
    name: str | None = None
    description: str | None = None


class UniverseMembershipUpdate(BaseModel):
    members: list[InstrumentRef] = Field(min_length=1, max_length=2000)
    effective_from: datetime | None = None


class UniverseOut(BaseModel):
    id: int
    name: str
    description: str | None
    created_at: datetime


class UniverseDetailOut(UniverseOut):
    members: list[InstrumentRef]
    """当前(提交请求这一刻)生效的成分——不是"从未变过"的意思,只是最新快照。"""


class UniverseSnapshotOut(BaseModel):
    effective_from: datetime
    members: list[InstrumentRef]
