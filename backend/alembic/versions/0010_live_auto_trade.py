"""实盘 Phase 4 — 自动调仓的实盘专属安全阀。

`auto_trade_configs.max_notional_per_tick`:实盘账户开自动调仓的必填安全阀
(API 层强制,模拟盘账户留 NULL 即可,不强制)——任何一次 tick 的目标仓位
名义价值超过它就整单拒绝,不做部分执行。

`exchange_credentials.last_verified_at`:这把凭据最近一次被确认能正常
连上交易所的时间——`POST /api/live-accounts/{id}/test-connection` 成功时
更新,`sweep_live_reconciliation` 对账 cron 每轮成功也会更新(等价于一次
免费的连接健康探测)。`app/worker.py::_run_auto_trading` 用它做实盘账户的
tick 前置检查:这个时间戳过期(默认 5 分钟)就直接熔断,不再往下跑
——这是同一个字段服务两个目的(用户主动测试 + 系统自动健康探测),不是
两个独立概念凑巧同名。

Revision ID: 0010
Revises: 0009
Create Date: 2026-08-12

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "auto_trade_configs", sa.Column("max_notional_per_tick", sa.Numeric(20, 8), nullable=True)
    )
    op.add_column(
        "exchange_credentials",
        sa.Column("last_verified_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("exchange_credentials", "last_verified_at")
    op.drop_column("auto_trade_configs", "max_notional_per_tick")
