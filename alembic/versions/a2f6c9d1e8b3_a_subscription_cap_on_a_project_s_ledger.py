"""a subscription cap on a project's ledger, read against the non-enforceable
total alone

Revision ID: a2f6c9d1e8b3
Revises: 7f3b2c9a1d4e
Create Date: 2026-11-22

platform/decisions/0109: on 2026-11-20 a run spent $0.7482 on the
subscription lane against a $0.05 hard cap, and nothing fired, because
`NON_ENFORCEABLE_LEDGER_LANES` keeps subscription spend out of the
enforceable total every other cap reads. A human may now set a separate
`subscription_cap_usd_micro` on a ledger, settable through `PUT /ledgers`
alongside the existing caps and under the same human-only rule. It reads
`store.ledger_subscription_total` — the day's entries whose lane is in
`NON_ENFORCEABLE_LEDGER_LANES`, combined — never the enforceable total the
other caps read, and nothing adds the two.

**ADDITIVE: one nullable column, nothing else.** No existing column, index,
row shape or constraint on `ledgers` changes, matching `f8c1f89ef65c`'s own
reasoning for the same shape of change — `ADD COLUMN` is native SQLite and
needs no batch mode on the way up.

**Not among `warn_usd_micro`, `soft_cap_usd_micro`, `hard_cap_usd_micro`.**
Those three are thresholds against the enforceable total, checked in that
order and enforced non-decreasing. A subscription cap bounds a different
total entirely, so it takes no part in that ordering (`store.upsert_ledger`'s
docstring carries the fuller reasoning) — the same exclusion
`per_run_cap_usd_micro` already has, though unlike that cap this one DOES
change a ledger's reported state and does refuse a checkout once reached.

Existing rows get NULL, matching every other nullable cap column: a project
no human has given a subscription cap keeps its subscription spend recorded
and unenforced, exactly as it is today.
"""
from alembic import op
import sqlalchemy as sa


revision = 'a2f6c9d1e8b3'
down_revision = '7f3b2c9a1d4e'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ledgers",
                  sa.Column("subscription_cap_usd_micro", sa.BigInteger,
                            nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("ledgers") as batch:
        batch.drop_column("subscription_cap_usd_micro")
