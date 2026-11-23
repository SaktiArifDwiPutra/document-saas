"""M8 templates and rendered DOCX artifacts with ON DELETE RESTRICT retention protection.

Revision ID: 0007_m8_templates_and_artifacts
Revises: 0006_m6_ai_engine
Create Date: 2026-11-19 10:15:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.db.base import NAMING_CONVENTION

# revision identifiers, used by Alembic.
revision: str = "0007_m8_templates_and_artifacts"
down_revision: str | Sequence[str] | None = "0006_m6_ai_engine"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add docx_render binding columns on jobs and create document_artifacts table."""
    with op.batch_alter_table("jobs", naming_convention=NAMING_CONVENTION) as batch_op:
        batch_op.add_column(sa.Column("target_document_version_id", sa.Uuid(), nullable=True))
        batch_op.add_column(sa.Column("target_template_version_id", sa.Uuid(), nullable=True))
        batch_op.add_column(
            sa.Column("expected_output_object_key", sa.String(length=512), nullable=True)
        )
        batch_op.create_foreign_key(
            "fk_jobs_target_document_version_id",
            "document_versions",
            ["target_document_version_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_foreign_key(
            "fk_jobs_target_template_version_id",
            "template_versions",
            ["target_template_version_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_index(
            "ix_jobs_target_document_version_id",
            ["target_document_version_id"],
        )
        batch_op.create_index(
            "ix_jobs_target_template_version_id",
            ["target_template_version_id"],
        )

    op.create_table(
        "document_artifacts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("document_version_id", sa.Uuid(), nullable=False),
        sa.Column("template_version_id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("storage_object_key", sa.String(length=512), nullable=False),
        sa.Column("filename", sa.String(length=255), nullable=False),
        sa.Column("content_type", sa.String(length=128), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("created_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "size_bytes > 0",
            name="ck_document_artifacts_size_bytes_positive",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_document_artifacts_workspace_id_workspaces"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
            name=op.f("fk_document_artifacts_document_id_documents"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["document_version_id"],
            ["document_versions.id"],
            name=op.f("fk_document_artifacts_document_version_id_document_versions"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["template_version_id"],
            ["template_versions.id"],
            name=op.f("fk_document_artifacts_template_version_id_template_versions"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["jobs.id"],
            name=op.f("fk_document_artifacts_job_id_jobs"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["created_by_user_id"],
            ["users.id"],
            name=op.f("fk_document_artifacts_created_by_user_id_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_document_artifacts")),
        sa.UniqueConstraint("job_id", name=op.f("uq_document_artifacts_job_id")),
        sa.UniqueConstraint(
            "storage_object_key",
            name=op.f("uq_document_artifacts_storage_object_key"),
        ),
    )
    op.create_index(
        op.f("ix_document_artifacts_workspace_id"),
        "document_artifacts",
        ["workspace_id"],
    )
    op.create_index(
        op.f("ix_document_artifacts_document_id"),
        "document_artifacts",
        ["document_id"],
    )
    op.create_index(
        op.f("ix_document_artifacts_document_version_id"),
        "document_artifacts",
        ["document_version_id"],
    )
    op.create_index(
        op.f("ix_document_artifacts_template_version_id"),
        "document_artifacts",
        ["template_version_id"],
    )
    op.create_index(
        "ix_document_artifacts_doc_ver_tpl",
        "document_artifacts",
        ["document_id", "document_version_id", "template_version_id", "created_at"],
    )


def downgrade() -> None:
    """Drop document_artifacts first, then revert jobs render columns cleanly."""
    op.drop_index("ix_document_artifacts_doc_ver_tpl", table_name="document_artifacts")
    op.drop_index(
        op.f("ix_document_artifacts_template_version_id"),
        table_name="document_artifacts",
    )
    op.drop_index(
        op.f("ix_document_artifacts_document_version_id"),
        table_name="document_artifacts",
    )
    op.drop_index(op.f("ix_document_artifacts_document_id"), table_name="document_artifacts")
    op.drop_index(op.f("ix_document_artifacts_workspace_id"), table_name="document_artifacts")
    op.drop_table("document_artifacts")

    with op.batch_alter_table("jobs", naming_convention=NAMING_CONVENTION) as batch_op:
        batch_op.drop_index("ix_jobs_target_template_version_id")
        batch_op.drop_index("ix_jobs_target_document_version_id")
        batch_op.drop_constraint("fk_jobs_target_template_version_id", type_="foreignkey")
        batch_op.drop_constraint("fk_jobs_target_document_version_id", type_="foreignkey")
        batch_op.drop_column("expected_output_object_key")
        batch_op.drop_column("target_template_version_id")
        batch_op.drop_column("target_document_version_id")

