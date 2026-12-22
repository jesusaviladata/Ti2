"""Store how long each backup step took.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-22
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "0013"
down_revision: Union[str, None] = "0012"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("backups", sa.Column("step_timings", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("backups", "step_timings")
