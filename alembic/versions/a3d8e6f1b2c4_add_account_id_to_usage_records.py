"""add account_id to usage_records

Revision ID: a3d8e6f1b2c4
Revises: 7e4b2f9c1d3a
Create Date: 2026-12-31 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a3d8e6f1b2c4"
down_revision: str | None = "7e4b2f9c1d3a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("usage_records", sa.Column("account_id", sa.String(length=64), nullable=True))
    op.create_index("ix_usage_records_account", "usage_records", ["account_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_usage_records_account", table_name="usage_records")
    op.drop_column("usage_records", "account_id")
