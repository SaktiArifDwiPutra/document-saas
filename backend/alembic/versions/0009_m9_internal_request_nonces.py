"""M9 durable internal request_nonce persistence for non-callback Backend endpoints.

Revision ID: 0009_m9_internal_request_nonces
Revises: 0008_m9_jobs_reliability
Create Date: 2026-12-01 09:38:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0009_m9_internal_request_nonces"
down_revision: str | Sequence[str] | None = "0008_m9_jobs_reliability"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create durable internal_request_nonces table with expiration index."""
    op.create_table(
        "internal_request_nonces",
        sa.Column("nonce", sa.String(length=128), nullable=False),
        sa.Column("canonical_path", sa.String(length=256), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("nonce", name=op.f("pk_internal_request_nonces")),
    )
    op.create_index(
        "ix_internal_request_nonces_expires_at",
        "internal_request_nonces",
        ["expires_at"],
    )


def downgrade() -> None:
    """Drop internal_request_nonces table and expiration index cleanly."""
    op.drop_index("ix_internal_request_nonces_expires_at", table_name="internal_request_nonces")
    op.drop_table("internal_request_nonces")

