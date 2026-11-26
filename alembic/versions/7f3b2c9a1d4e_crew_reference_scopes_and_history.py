"""crew_reference_scopes and crew_reference_scope_history: the operator's
per-crew read scope on /reference/*, and its audit trail
(platform/decisions/0107, library's read-scope slice 1, CQ·282)

Revision ID: 7f3b2c9a1d4e
Revises: 0a2c5874e56c
Create Date: 2026-11-18

**TWO NEW TABLES, NO ANTECEDENT IN THE PROJECT REGISTRY.** `reference_scope`
stays off `project_registry.entry` on purpose: platform/decisions/0107 says
the operator sets a crew's scope in one lightweight step, and the registry
row is also what `load_project_registry.py --replace` overwrites wholesale
from the install's registry file (CQ·250's own refusal). A scope living in
that JSON blob would be erased by the next `--replace`. This table is the
operator's field living beside the registry rather than inside it, the same
way `crew_profiles` and `tool_policy` sit beside rows they describe rather
than inside them.

**`crew_reference_scopes` is state to read and overwrite, not an event to
append** — one row per crew slug, upserted in place by `PUT`, deleted by
`DELETE` (both routes land in this slice). `scope` is the whole
`{"projects": [...]}` or `{"all": true}` object as one JSON document,
matching the shape the route receives and `GET /registry` serves back; there
is no reason to normalise it into rows when nothing reads less than the
whole object. No foreign key to `project_registry`, for `693daa8fae8f`'s
reason restated here: `store.py` never enables `PRAGMA foreign_keys`, and
this migration does not assume the registry is populated.

**`crew_reference_scope_history` is the append-only trail beside it**,
matching the `tool_policy`/`tool_policy_events` shape `c68fdb59edfc` set: the
current-state table answers "what scope does this crew have now" in one
lookup, and the history table answers "how did it get this way". `before`
and `after` are each the whole JSON scope object or `NULL` — `NULL` on
`before` records a crew that had no scope row yet, `NULL` on `after` records
a `DELETE`. `id` doubles as `tool_policy_events.id` already does: a
monotonic version number costing nothing beyond the primary key SQLite
already keeps.

**`slug` is a free-standing primary key, not a foreign key to
`project_registry`.** The route this slice adds validates a `PUT`'s
`projects` list against the knowledge index's own `docs.project` values, not
against the registry or against this table's own prior contents, so nothing
here needs the registry to already hold a row for the slug.
"""
from alembic import op
import sqlalchemy as sa

revision = "7f3b2c9a1d4e"
down_revision = "0a2c5874e56c"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "crew_reference_scopes",
        sa.Column("slug", sa.String(200), primary_key=True, autoincrement=False),
        sa.Column("scope", sa.Text, nullable=False),
        sa.Column("set_by", sa.String(200), nullable=False),
        sa.Column("set_at", sa.DateTime, nullable=False),
    )
    op.create_table(
        "crew_reference_scope_history",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("slug", sa.String(200), nullable=False),
        sa.Column("before", sa.Text, nullable=True),
        sa.Column("after", sa.Text, nullable=True),
        sa.Column("actor", sa.String(200), nullable=False),
        sa.Column("at", sa.DateTime, nullable=False),
    )
    op.create_index("ix_crew_reference_scope_history_slug",
                     "crew_reference_scope_history", ["slug"])


def downgrade() -> None:
    op.drop_index("ix_crew_reference_scope_history_slug",
                   table_name="crew_reference_scope_history")
    op.drop_table("crew_reference_scope_history")
    op.drop_table("crew_reference_scopes")
