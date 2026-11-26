"""a call slip and a library card carry an entity

Revision ID: 684b8d8a4b46
Revises: cf55f09cad2c
Create Date: 2026-11-09 22:13:12.458084

CQ·265, E45's second half. §2.7: "A library card carries the entity of the
credential whose checkout minted its slip." `call_slips.mint` already
carries `crew` from the checkout credential through to `library_cards.issue`
this same way (`7a387c788a65`); this adds the column each table needs to
carry `entity` the same way, alongside it.

**ADDITIVE, TWO NULLABLE COLUMNS, NO BACKFILL.** A slip or card minted
before this migration ran has nothing to write to a column it has never
heard of; `None` on both is exactly what "that credential had none" means
for a credential this install resolves no entity for today (§2.7: "every
credential today"). `op.add_column` renders SQLite's native `ADD COLUMN`,
matching `7a387c788a65`'s own reasoning.

`op.batch_alter_table` on the downgrade, for the same reason
`7a387c788a65` gives: standard SQLite has no `DROP COLUMN` version worth
depending on, and recreating the table costs nothing worth saving on a
downgrade this rare.
"""
from alembic import op
import sqlalchemy as sa


revision = '684b8d8a4b46'
down_revision = 'cf55f09cad2c'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("call_slips", sa.Column("entity", sa.String(64), nullable=True))
    op.add_column("library_cards", sa.Column("entity", sa.String(64), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("library_cards") as batch:
        batch.drop_column("entity")

    with op.batch_alter_table("call_slips") as batch:
        batch.drop_column("entity")
