"""M9 background jobs reliability: durable leases, retries, and callback outcome identity.

Revision ID: 0008_m9_jobs_reliability
Revises: 0007_m8_templates_and_artifacts
Create Date: 2026-11-23 11:10:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.db.base import NAMING_CONVENTION

# revision identifiers, used by Alembic.
revision: str = "0008_m9_jobs_reliability"
down_revision: str | Sequence[str] | None = "0007_m8_templates_and_artifacts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add job lease/retry scheduling columns and callback outcome_id uniqueness."""
    with op.batch_alter_table("jobs", naming_convention=NAMING_CONVENTION) as batch_op:
        batch_op.add_column(
            sa.Column(
                "max_attempts",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("3"),
            )
        )
        batch_op.add_column(sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(
            sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch_op.add_column(
            sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch_op.create_check_constraint(
            op.f("ck_jobs_max_attempts_positive"),
            "max_attempts >= 1",
        )
        batch_op.create_index("ix_jobs_status_next_retry", ["status", "next_retry_at"])
        batch_op.create_index("ix_jobs_status_lease_expires", ["status", "lease_expires_at"])

    with op.batch_alter_table(
        "workflow_callback_events", naming_convention=NAMING_CONVENTION
    ) as batch_op:
        batch_op.add_column(sa.Column("outcome_id", sa.String(length=128), nullable=True))
        batch_op.add_column(sa.Column("attempt_number", sa.Integer(), nullable=True))
        batch_op.create_index(
            "ix_workflow_callback_events_job_outcome",
            ["job_id", "outcome_id"],
        )

    op.create_index(
        "uq_callback_events_processed_outcome",
        "workflow_callback_events",
        ["job_id", "outcome_id"],
        unique=True,
        sqlite_where=sa.text("result_status = 'processed' AND outcome_id IS NOT NULL"),
        postgresql_where=sa.text("result_status = 'processed' AND outcome_id IS NOT NULL"),
    )


def downgrade() -> None:
    """Revert callback outcome_id columns and job retry/lease scheduling columns cleanly."""
    op.drop_index(
        "uq_callback_events_processed_outcome",
        table_name="workflow_callback_events",
    )

    with op.batch_alter_table(
        "workflow_callback_events", naming_convention=NAMING_CONVENTION
    ) as batch_op:
        batch_op.drop_index("ix_workflow_callback_events_job_outcome")
        batch_op.drop_column("attempt_number")
        batch_op.drop_column("outcome_id")

    with op.batch_alter_table("jobs", naming_convention=NAMING_CONVENTION) as batch_op:
        batch_op.drop_index("ix_jobs_status_lease_expires")
        batch_op.drop_index("ix_jobs_status_next_retry")
        batch_op.drop_constraint(op.f("ck_jobs_max_attempts_positive"), type_="check")
        batch_op.drop_column("last_heartbeat_at")
        batch_op.drop_column("lease_expires_at")
        batch_op.drop_column("next_retry_at")
        batch_op.drop_column("max_attempts")

