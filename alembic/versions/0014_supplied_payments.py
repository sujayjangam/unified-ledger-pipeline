"""Who supplied the money when someone outside the family paid an "All in SGD" line.

Revision ID: 0014_supplied_payments
Revises: 0013_trip_fx_rates
Create Date: 2027-01-01
"""
from alembic import op
import sqlalchemy as sa

revision = '0014_supplied_payments'
down_revision = '0013_trip_fx_rates'
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Additive only: old paybacks keep a NULL link, and no balance reads the new table."""
    op.create_table(
        'supplied_payments',
        sa.Column('id', sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column('trip_id', sa.BigInteger(), sa.ForeignKey('trips.id'), nullable=False),
        # supplied_by handed the money to `to`; `for` is a member of the family that owed it.
        sa.Column('supplied_by_participant_id', sa.BigInteger(), sa.ForeignKey('participants.id'), nullable=False),
        sa.Column('for_participant_id', sa.BigInteger(), sa.ForeignKey('participants.id'), nullable=False),
        sa.Column('to_participant_id', sa.BigInteger(), sa.ForeignKey('participants.id'), nullable=False),
        sa.Column('cents', sa.BigInteger(), nullable=False),
        sa.Column('currency', sa.Text(), nullable=False),
        sa.Column('date', sa.Date(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('entered_by_participant_id', sa.BigInteger(), sa.ForeignKey('participants.id')),
        sa.Column('idempotency_key', sa.Text(), nullable=False),
        sa.CheckConstraint('cents > 0', name='ck_supplied_payments_positive'),
        sa.CheckConstraint('supplied_by_participant_id <> for_participant_id', name='ck_supplied_payments_not_self'),
        sa.CheckConstraint('supplied_by_participant_id <> to_participant_id',
                           name='ck_supplied_payments_not_receiver'),
        sa.UniqueConstraint('idempotency_key', name='uq_supplied_payments_idempotency_key'),
    )
    # One card saves several paybacks (one per debt), all paid with the same supplied money.
    op.add_column('settlements', sa.Column('supplied_payment_id', sa.BigInteger(),
                                           sa.ForeignKey('supplied_payments.id')))


def downgrade() -> None:
    """Forget who supplied the money; every payback stays."""
    op.drop_column('settlements', 'supplied_payment_id')
    op.drop_table('supplied_payments')
