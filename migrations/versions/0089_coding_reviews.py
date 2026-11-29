"""A Code Factory's reviews run on the billing credential unless the chairman
turns on reviewing with the coding key.

Revision ID: 0089
Revises: 0088
"""
import sqlalchemy as sa

from yaaf.core.migration_ops import add_column_if_missing

revision = "0089"
down_revision = "0088"
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_column_if_missing("projects", sa.Column(
        "coding_reviews", sa.Boolean, nullable=False, server_default=sa.false()))


def downgrade() -> None:
    from alembic import op

    op.drop_column("projects", "coding_reviews")
