"""add email_verified to users and the usage_records table

Revision ID: 7e4b2f9c1d3a
Revises: 5d2c9e7a41b6
Create Date: 2026-12-26 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "7e4b2f9c1d3a"
down_revision: str | None = "5d2c9e7a41b6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("email_verified", sa.Boolean(), server_default=sa.false(), nullable=False))
    # Accounts that existed before verification was introduced keep signing in.
    op.execute(sa.text("UPDATE users SET email_verified = :yes").bindparams(yes=True))

    op.create_table(
        "usage_records",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("user_id", sa.String(length=64), nullable=True),
        sa.Column("subject_type", sa.String(length=32), nullable=False),
        sa.Column("subject_id", sa.String(length=64), nullable=True),
        sa.Column("scope_id", sa.String(length=64), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("model", sa.String(length=128), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_usage_records_created_at", "usage_records", ["created_at"])
    op.create_index("ix_usage_records_user_id", "usage_records", ["user_id"])
    op.create_index("ix_usage_records_scope_id", "usage_records", ["scope_id"])
    op.create_index("ix_usage_records_subject", "usage_records", ["subject_type", "subject_id"])


def downgrade() -> None:
    op.drop_index("ix_usage_records_subject", table_name="usage_records")
    op.drop_index("ix_usage_records_scope_id", table_name="usage_records")
    op.drop_index("ix_usage_records_user_id", table_name="usage_records")
    op.drop_index("ix_usage_records_created_at", table_name="usage_records")
    op.drop_table("usage_records")
    op.drop_column("users", "email_verified")
