"""admin audit logs

Every staff change to a customer's identity or bank account is recorded with
who made it and why.

Revision ID: e5b1a7c3d920
Revises: d82c6f1a4b70
Create Date: 2026-12-10

"""
import sqlalchemy as sa
from alembic import op

revision = 'e5b1a7c3d920'
down_revision = 'd82c6f1a4b70'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'admin_audit_logs',
        sa.Column('id', sa.UUID(as_uuid=True), nullable=False),
        sa.Column('action', sa.String(), nullable=False),
        sa.Column('changes', sa.Text(), nullable=False),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('admin_id', sa.UUID(as_uuid=True), nullable=False),
        sa.Column('user_id', sa.UUID(as_uuid=True), nullable=False),
        sa.ForeignKeyConstraint(['admin_id'], ['admins.id']),
        sa.ForeignKeyConstraint(['user_id'], ['users.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_admin_audit_logs_user_id', 'admin_audit_logs',
                    ['user_id'])


def downgrade():
    op.drop_index('ix_admin_audit_logs_user_id',
                  table_name='admin_audit_logs')
    op.drop_table('admin_audit_logs')
