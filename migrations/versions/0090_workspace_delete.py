"""A stopped project's workspace can be deleted: when the chairman asked, and
when the runner did.

Revision ID: 0090
Revises: 0089
"""
import sqlalchemy as sa

from yaaf.core.migration_ops import add_column_if_missing

revision = "0090"
down_revision = "0089"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for name in ("workspace_delete_requested_at", "workspace_deleted_at"):
        add_column_if_missing("projects", sa.Column(name, sa.DateTime(timezone=True)))


def downgrade() -> None:
    from alembic import op

    op.drop_column("projects", "workspace_deleted_at")
    op.drop_column("projects", "workspace_delete_requested_at")
