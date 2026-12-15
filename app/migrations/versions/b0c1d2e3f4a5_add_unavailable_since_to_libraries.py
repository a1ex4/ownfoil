"""Add unavailable_since to libraries

Revision ID: b0c1d2e3f4a5
Revises: a9b0c1d2e3f4

Set while a library's root cannot be reached, null otherwise.
"""
from alembic import op
import sqlalchemy as sa


revision = 'b0c1d2e3f4a5'
down_revision = 'a9b0c1d2e3f4'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('libraries', sa.Column('unavailable_since', sa.DateTime(), nullable=True))


def downgrade():
    op.drop_column('libraries', 'unavailable_since')
