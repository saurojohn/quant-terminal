"""OKX/Bybit 接入(功能 #8):凭据表补 passphrase 列。

**为什么单独一列而不是塞进现有字段**:OKX 的签名需要 key + secret +
passphrase 三个要素,另外三家只要两个。可空列让"这家不需要"(NULL)和
"用户忘了填"(空串)保持可区分——把两者混成同一个值,排查 OKX 鉴权失败
时就没有任何线索可循。

列名与另外两个保持同一后缀 `_encrypted`,提醒读者这里存的是 Fernet 密文
而不是明文,读取必须走 `decrypt_secret`。

Revision ID: 0015
Revises: 0014
Create Date: 2026-08-16

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "exchange_credentials",
        sa.Column("api_passphrase_encrypted", sa.String(length=512), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("exchange_credentials", "api_passphrase_encrypted")
