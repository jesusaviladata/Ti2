"""Store the approved properties, retention and schedule of agent cleanup.

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-22
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "0014"
down_revision: Union[str, None] = "0013"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    for name in ("cleanup_settings", "cleanup_state"):
        op.add_column(
            "remote_servers",
            sa.Column(name, postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        )


def downgrade() -> None:
    for name in ("cleanup_state", "cleanup_settings"):
        op.drop_column("remote_servers", name)
