"""merchant test mode: test keys, test webhook, livemode on charges

Revision ID: a7d4e2c9b615
Revises: f3c9d2a6b814
Create Date: 2026-12-18

Existing charges and deliveries are live: they were all made with live keys.
"""
from alembic import op
import sqlalchemy as sa

revision = 'a7d4e2c9b615'
down_revision = 'f3c9d2a6b814'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('merchants') as batch:
        batch.add_column(sa.Column('test_public_key', sa.String(), nullable=True))
        batch.add_column(sa.Column('test_secret_key_hash', sa.String(), nullable=True))
        batch.add_column(sa.Column('test_secret_key_preview', sa.String(), nullable=True))
        batch.add_column(sa.Column('test_webhook_url', sa.String(), nullable=True))
        batch.add_column(sa.Column('test_webhook_secret', sa.String(), nullable=True))
        batch.create_unique_constraint('uq_merchants_test_public_key', ['test_public_key'])
        batch.create_unique_constraint('uq_merchants_test_secret_key_hash', ['test_secret_key_hash'])

    with op.batch_alter_table('charges') as batch:
        batch.add_column(sa.Column('livemode', sa.Boolean(), nullable=False,
                                   server_default=sa.true()))
        batch.drop_constraint('uq_charges_merchant_reference', type_='unique')
        batch.create_unique_constraint('uq_charges_merchant_mode_reference',
                                       ['merchant_id', 'livemode', 'reference'])

    with op.batch_alter_table('webhook_deliveries') as batch:
        batch.add_column(sa.Column('livemode', sa.Boolean(), nullable=False,
                                   server_default=sa.true()))


def downgrade():
    # Test charges would collide with live ones on the old constraint.
    op.execute('DELETE FROM webhook_deliveries WHERE livemode = false')
    op.execute('DELETE FROM charges WHERE livemode = false')

    with op.batch_alter_table('webhook_deliveries') as batch:
        batch.drop_column('livemode')

    with op.batch_alter_table('charges') as batch:
        batch.drop_constraint('uq_charges_merchant_mode_reference', type_='unique')
        batch.create_unique_constraint('uq_charges_merchant_reference',
                                       ['merchant_id', 'reference'])
        batch.drop_column('livemode')

    with op.batch_alter_table('merchants') as batch:
        batch.drop_constraint('uq_merchants_test_secret_key_hash', type_='unique')
        batch.drop_constraint('uq_merchants_test_public_key', type_='unique')
        for column in ('test_webhook_secret', 'test_webhook_url',
                       'test_secret_key_preview', 'test_secret_key_hash',
                       'test_public_key'):
            batch.drop_column(column)
