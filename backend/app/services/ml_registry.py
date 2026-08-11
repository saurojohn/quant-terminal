"""按 `model_id` 加载已训练模型,构造成 `MLFactor`(允许 IO,不属于内核)。

**归属校验在这里做,不是在调用方补一遍**——`MLModelRunRepository` 继承
`ScopedRepository`,`get_by_id` 天然按 `user_id` 过滤,跨用户访问直接拿到
`None` 而不是别人的模型行,`app.services.factor_lookup` 因此不需要再自己
重复一次归属检查。
"""

import asyncio
import logging

import joblib
from sqlalchemy.ext.asyncio import AsyncSession

from app.factors.ml import MLFactor, Predictor
from app.models.ml import MLModelStatus
from app.repositories.ml_model import MLModelRunRepository

logger = logging.getLogger(__name__)


class MLModelNotAvailableError(ValueError):
    """模型不存在、不属于当前用户、还没训练成功,或状态是 COMPLETED 但
    模型文件读不出来(比如被误删、磁盘故障)——四种情况调用方都应该当成
    "这个因子名不存在"处理,不该分开暴露,否则等于告诉猜测者"这个 id
    存在,只是还没训完"这类额外信息。
    """


async def load_ml_factor(session: AsyncSession, user_id: int, model_id: int) -> MLFactor:
    repo = MLModelRunRepository(session, user_id)
    run = await repo.get_by_id(model_id)
    if run is None:
        raise MLModelNotAvailableError(f"模型 {model_id} 不存在")
    if run.status is not MLModelStatus.COMPLETED or run.artifact_path is None:
        raise MLModelNotAvailableError(f"模型 {model_id} 尚未训练完成")

    # `joblib.load` 是阻塞的磁盘 IO——丢进 `asyncio.to_thread`,不让加载
    # 一个模型文件卡住同一事件循环上其它并发请求。
    #
    # **`status=COMPLETED` 不保证文件真的还在**——DB 行与磁盘文件是两份
    # 独立状态,磁盘那份可能因为运维误操作、卷迁移等原因跟数据库对不上
    # (实测复现过一次:测试套件一个已修复的清理 bug 删掉了真实开发环境
    # 的产出文件,DB 行还留着 COMPLETED)。这里把"文件读不出来"也归到
    # `MLModelNotAvailableError`,不让它以 500 的形式一路冒泡——否则
    # `resolve_all_factors` 遍历这个用户全部已完成模型时,一个坏掉的模型
    # 会连带打断其它完全无关模型、甚至全部内核静态因子的读取。
    try:
        model: Predictor = await asyncio.to_thread(joblib.load, run.artifact_path)
    except (OSError, EOFError) as exc:
        raise MLModelNotAvailableError(f"模型 {model_id} 的模型文件读取失败:{exc}") from exc
    return MLFactor(
        model_id=run.id,
        feature_factor_names=tuple(run.feature_factor_names),
        model=model,
    )
