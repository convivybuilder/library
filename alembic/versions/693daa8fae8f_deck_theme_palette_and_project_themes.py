"""deck_theme_palette and deck_project_themes: each project's Deck theme
name, and Deck's palette for the ten catalog theme names (CQ·272,
platform/contracts/library-protocol §6.10)

Revision ID: 693daa8fae8f
Revises: aacf86ec7f7d
Create Date: 2026-11-15

**Two new tables, no antecedent in Orient's control database** — no client
calls §6.10's routes yet, so there is no prior schema here to drift away
from, the same reasoning `9c1c4f2b8a3e` and `f71949b78df4` give.

**`deck_theme_palette` is a single row, enforced by the schema**, the same
shape `b59b16050865`'s `bootstrap_record` uses: `id` is `PRIMARY KEY CHECK
(id = 1)`. Unlike that table, this one is replaced rather than written once
— `PUT /themes/palette` upserts the one row in place (`ON CONFLICT (id) DO
UPDATE`), so the constraint is what makes a second logical write an update
of the same row rather than a second one, whatever the calling code does.
`themes` is the whole ten-name catalog as one JSON document, matching the
shape the route receives and serves; there is no reason to break it into
one row per catalog name when nothing reads less than the whole document
and `digest` already covers it as a unit. `digest` is the Library's own
SHA-256 of `themes`, stored rather than computed on every read, so `GET
/themes/palette` serves it with no recomputation and a writer can compare
its own digest before sending a PUT that would change nothing.

**`deck_project_themes` is one row per project slug, upserted in place**,
the same shape `9c1c4f2b8a3e`'s `black_box_registrations` uses for a crew
that re-registers: `PUT /projects/{slug}/theme` overwrites the named
project's own row rather than appending one. No foreign key to
`project_registry`, for `76bfd9912739`'s reason: `store.py` never enables
`PRAGMA foreign_keys`, so a constraint here would claim a guarantee the
service does not keep, and the project registry is a table this service
reads, not one this migration may assume is even populated yet.

No `_events` table beside either one: nothing in §6.10 reads "how did this
theme or this palette change over time", so there is no history to carry
the way `tool_policy_events` carries one for `tool_policy`.
"""
from alembic import op
import sqlalchemy as sa

revision = "693daa8fae8f"
down_revision = "aacf86ec7f7d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "deck_theme_palette",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("catalog", sa.String(64), nullable=False),
        sa.Column("themes", sa.Text, nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("updated_at", sa.DateTime, nullable=False),
        sa.Column("updated_by", sa.String(200), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_deck_theme_palette_singleton"),
    )
    op.create_table(
        "deck_project_themes",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("slug", sa.String(200), nullable=False, unique=True),
        sa.Column("theme", sa.String(16), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("updated_at", sa.DateTime, nullable=False),
        sa.Column("updated_by", sa.String(200), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("deck_project_themes")
    op.drop_table("deck_theme_palette")
