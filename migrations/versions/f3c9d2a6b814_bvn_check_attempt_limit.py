"""bvn check attempt limit

Counts failed BVN identity checks per customer, so correcting details and
retrying cannot be used to guess the identity behind someone else's BVN.

Revision ID: f3c9d2a6b814
Revises: e5b1a7c3d920
Create Date: 2026-12-18

"""
import sqlalchemy as sa
from alembic import op

revision = 'f3c9d2a6b814'
down_revision = 'e5b1a7c3d920'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('kycs', sa.Column('bvn_check_failures', sa.Integer(),
                                    nullable=False, server_default='0'))
    op.add_column('kycs', sa.Column('bvn_check_failed_at', sa.DateTime(),
                                    nullable=True))


def downgrade():
    op.drop_column('kycs', 'bvn_check_failed_at')
    op.drop_column('kycs', 'bvn_check_failures')
