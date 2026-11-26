"""every crew entry in the project registry carries an entity

Revision ID: cf55f09cad2c
Revises: 7a387c788a65
Create Date: 2026-11-09 04:24:00.000000

CQ·261, E44's first half (issue_01M6YYRJNMJHGKW3N9D9PHG5E0): §6.8's entity
paragraph (platform/decisions/0099 item 7) says `GET /registry` carries
`entity` on every crew entry, the crew's entity or `null` for one nobody
has assigned. This is the data half of that: every row `project_registry.py`
already holds when this runs predates `entity` entirely, so this writes
`"entity": null` into every one that lacks the key.

**ONE JSON KEY, NOT A COLUMN.** `project_registry.entry` is a crew's whole
row serialised as JSON (`da38780cfabd`'s own docstring: "SQLite has no
native object type and `project_registry.py` serialises and parses at the
Python layer rather than through a second schema definition here"), so this
migration reads each row back into Python, adds the one key, and writes the
row back whole — the same shape `register_crew` and `patch_crew` already
store a row in, not a second schema definition of `entity` here.

**EVERY TOP-LEVEL KEY NOT STARTING WITH `_` IS A CREW; THE REST IS REGISTRY
METADATA** (`_scopes`, `_meta`, `_kb_legacy`, and so on, `validate_document`'s
own split) — this migration touches only the former. A `_`-prefixed entry's
own value is not always a JSON object (`_kb_legacy` is a list), so it is
skipped by its slug alone, before anything tries to parse it as a crew row.

**A ROW THAT ALREADY NAMES `entity` IS LEFT EXACTLY AS IT IS.** Nothing in
this item assigns a crew to an entity — "the operator assigns each existing crew its
entity; the Library assigns none" (the epic's own specification) — so the
only rows this migration ever has to touch are the ones with no `entity`
key at all, which on the day this was written is every one of them.

**`updated_at` AND `updated_by` ARE UNTOUCHED.** This is a schema-shaped
backfill, not an edit a person or a credential made, and `project_registry_
edits` gets no row for it — the same reasoning the corrections backfill
(`e18a2c4f9b06`) gives for writing no `issue_comments`/`issue_events` row:
nothing in this item's scope reads "how did this row get its `entity`."

**THE DOWNGRADE REMOVES A NULL `entity` AND LEAVES A NON-NULL ONE.** A row
this migration itself nulled goes back to having no `entity` key, exactly
its pre-upgrade shape; a row some write gave a real entity after this
migration ran is left alone, because downgrading the schema is not a
reason to erase an assignment the operator made.

**ROW-ITERATING, SO IT RUNS ONLY AGAINST A REAL CONNECTION** — the same
split `d70d450ef8c7` and `e18a2c4f9b06` both take: `alembic upgrade head
--sql` renders this revision with no database to read, so a loop over
`conn.execute(...)` would meet `None` rather than a result; both functions
below return immediately under that preview rather than attempt it.
"""
from __future__ import annotations

import json

from alembic import op
import sqlalchemy as sa

revision = "cf55f09cad2c"
down_revision = "7a387c788a65"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_context().as_sql:
        return
    conn = op.get_bind()
    rows = conn.execute(
        sa.text("SELECT slug, entry FROM project_registry")).fetchall()
    for slug, entry in rows:
        if slug.startswith("_"):
            continue
        unit = json.loads(entry)
        if not isinstance(unit, dict) or "entity" in unit:
            continue
        unit["entity"] = None
        conn.execute(
            sa.text("UPDATE project_registry SET entry = :entry "
                    "WHERE slug = :slug"),
            {"entry": json.dumps(unit), "slug": slug})


def downgrade() -> None:
    if op.get_context().as_sql:
        return
    conn = op.get_bind()
    rows = conn.execute(
        sa.text("SELECT slug, entry FROM project_registry")).fetchall()
    for slug, entry in rows:
        if slug.startswith("_"):
            continue
        unit = json.loads(entry)
        if (not isinstance(unit, dict) or "entity" not in unit
                or unit["entity"] is not None):
            continue
        del unit["entity"]
        conn.execute(
            sa.text("UPDATE project_registry SET entry = :entry "
                    "WHERE slug = :slug"),
            {"entry": json.dumps(unit), "slug": slug})
