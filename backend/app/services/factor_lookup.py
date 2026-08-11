"""因子动态解析:内核静态注册表 ∪ 当前用户已训练完成的 ML 模型。

`app/factors/registry.py` 保持不动——ML 模型是按用户训练、运行时才存在
的,硬塞进内核的静态字典意味着内核要做 IO,违反 AD-1。这一层做"先试
内核注册表,找不到再按 `ml_model_{id}` 这个命名约定试 ML 模型"的合并
查找。

**这是整个 ML 因子链路里唯一的越权把关点**——`factor_values` 表本身没有
`user_id`(市场衍生数据全用户共享),ML 因子的归属完全靠这里转手给
`app.services.ml_registry.load_ml_factor`(经 `ScopedRepository` 过滤)
做用户校验。任何新端点如果绕开 `resolve_factor`/`resolve_all_factors`
直接查 `ml_registry`/因子存储,就会让用户 A 靠猜 `ml_model_{id}` 读到
用户 B 训练的模型产出。
"""

import logging
import re

from sqlalchemy.ext.asyncio import AsyncSession

from app.factors.base import Factor
from app.factors.registry import UnknownFactorError, get_factor, list_factors
from app.repositories.ml_model import MLModelRunRepository
from app.services.ml_registry import MLModelNotAvailableError, load_ml_factor

logger = logging.getLogger(__name__)

_ML_FACTOR_NAME = re.compile(r"^ml_model_(\d+)$")


async def resolve_factor(session: AsyncSession, user_id: int, name: str) -> Factor:
    try:
        return get_factor(name)
    except UnknownFactorError:
        pass

    match = _ML_FACTOR_NAME.match(name)
    if match is None:
        raise UnknownFactorError(f"未知因子 {name!r}")

    try:
        return await load_ml_factor(session, user_id, int(match.group(1)))
    except MLModelNotAvailableError as exc:
        # 统一成 UnknownFactorError——调用方(API 层)本来就把它当 422 处理,
        # 不需要为"模型存在但没训完"这类信息另开一条分支,也不该让调用方
        # 借着不同的异常类型间接判断出"这个 id 是不是存在过"。
        raise UnknownFactorError(str(exc)) from exc


async def resolve_all_factors(session: AsyncSession, user_id: int) -> list[Factor]:
    completed = await MLModelRunRepository(session, user_id).list_completed()
    ml_factors: list[Factor] = []
    for run in completed:
        try:
            ml_factors.append(await load_ml_factor(session, user_id, run.id))
        except MLModelNotAvailableError as exc:
            # 这是"浏览全部因子"的场景,不是"我明确要这一个"——一个模型
            # 加载失败(状态是 COMPLETED 但文件读不出来)不该连带打断这个
            # 用户其它完全无关模型、乃至全部内核静态因子的可见性。跳过并
            # 记一条 warning,不是没人该知道(同 `paper_engine.py` 缺标记
            # 价持仓那条 warning 一个道理)。
            logger.warning("模型 %d 加载失败,已从因子列表中跳过:%s", run.id, exc)
    return list_factors() + ml_factors
