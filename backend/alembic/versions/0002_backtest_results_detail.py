"""backtest_results 补充明细字段 + 两个幂等写入用的唯一约束(Task 21)。

`0001` 建表时只留了 `metrics_json`(绩效报告)、`equity_curve`、
`degradation_notes`——没有存逐笔成交与逐次调仓。Task 21 的回测任务 API
要求结果里含"成交明细表"和"调仓明细可按时间查看"(`tasks/todo.md` Task 21/22
验收项),而这两项数据量在本项目的规模(单用户、标的池 10-20 个)下不大,
直接存 JSONB 远比引入对象存储简单——`trades_ref` 那个"外部引用路径"字段
留着不动,不强行复用成语义不符的用途。

两个唯一约束是同一批加的,原因相同:`StrategyRepository.get_or_create_builtin`
与 `UniverseRepository.get_or_create_adhoc` 都需要"先查后插"变成真正幂等的
`ON CONFLICT`,而 `0001` 没给 `(user_id, code_ref)` / `(user_id, name)`
建索引,先查后插在并发下不是原子的。

Revision ID: 0002
Revises: 0001
Create Date: 2026-08-07

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("backtest_results", sa.Column("fills_json", JSONB(), nullable=True))
    op.add_column("backtest_results", sa.Column("rebalances_json", JSONB(), nullable=True))

    op.create_unique_constraint(
        "uq_strategies_user_code_ref", "strategies", ["user_id", "code_ref"]
    )
    op.create_unique_constraint("uq_universes_user_name", "universes", ["user_id", "name"])


def downgrade() -> None:
    op.drop_constraint("uq_universes_user_name", "universes", type_="unique")
    op.drop_constraint("uq_strategies_user_code_ref", "strategies", type_="unique")
    op.drop_column("backtest_results", "rebalances_json")
    op.drop_column("backtest_results", "fills_json")
