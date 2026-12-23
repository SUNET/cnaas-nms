"""Persist executable references for the job-table scheduler inbox.

Revision ID: f83d9a601b42
Revises: e668b1485836
"""

import sqlalchemy as sa

from alembic import op

revision = "f83d9a601b42"
down_revision = "e668b1485836"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("job", sa.Column("callable_path", sa.Unicode(length=512), nullable=True))


def downgrade():
    op.drop_column("job", "callable_path")
