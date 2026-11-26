"""depository_volumes, depository_catalogue and depository_state: the
Archives Depository's M1 (CQ·275, library/specs/archives-depository.md §3)

Revision ID: 0a2c5874e56c
Revises: 693daa8fae8f
Create Date: 2026-11-17

**Additive only, and it carries no auto-apply marker**, so the deploy
watcher (library#235) applies this within about five minutes of merging,
the same as any ordinary migration. The Phase 3 drop-migration stage is a
different epic's different migration and is not this one.

**`depository_catalogue` carries every column of `store.
TWO_TIER_SIGNAL_COLUMNS` except `body` and `meta`**, plus `volume_id`,
`row_sha256`, `blob_ref` and the two byte counts the storage report reads
(archives-depository.md §3). Column types mirror `signals`' own
(`0b1e7c4a9d52`'s baseline, `67e87ed76f03`'s `acting_human`) rather than a
fresh guess, because this table's whole reason to exist is to answer the
same filters and the same list order `signals` does, for a row that no
longer lives there. `dedup_key` is UNIQUE here too, for the same reason it
is on `signals`: deduplication must still refuse a second write under one
key once the first has moved to the Depository.

**From this migration on, any later migration that alters `signals` must
alter `depository_catalogue` the same way, minus `body` and `meta`**
(archives-depository.md §3) — `tests/test_depository_catalogue_parity.py`
is the parity test that fails CI when one is touched without the other.

**No foreign key from `depository_catalogue` to `depository_volumes`**, for
`76bfd9912739`'s reason, restated here because it is the first thing a
reviewer of a new child table reaches for: `store.py` never enables
`PRAGMA foreign_keys`, so a constraint here would claim a guarantee this
service does not keep.

**`depository_volumes`' CHECK on `state`** is the same singleton-style
constraint `693daa8fae8f`'s `deck_theme_palette` uses for its own
`id = 1` — a value outside the four the mover's own state machine uses
(archives-depository.md §3's eight-step move) is refused by the schema
itself rather than by application code alone.
"""
from alembic import op
import sqlalchemy as sa

revision = '0a2c5874e56c'
down_revision = '693daa8fae8f'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "depository_volumes",
        sa.Column("volume_id", sa.String(26), primary_key=True),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("month", sa.String(7), nullable=False),
        sa.Column("seq", sa.Integer, nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("plaintext_sha256", sa.String(64)),
        sa.Column("ciphertext_sha256", sa.String(64)),
        sa.Column("ciphertext_bytes", sa.Integer),
        sa.Column("row_count", sa.Integer),
        sa.Column("blob_count", sa.Integer),
        sa.Column("key_id", sa.String(16)),
        sa.Column("format_version", sa.Integer, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("sealed_at", sa.DateTime),
        sa.Column("last_checked_at", sa.DateTime),
        sa.Column("last_check_result", sa.String(20)),
        sa.CheckConstraint(
            "state IN ('building', 'written', 'sealed', 'restored')",
            name="ck_depository_volumes_state"),
        sa.UniqueConstraint("kind", "month", "seq",
                            name="uq_depository_volumes_kind_month_seq"),
    )

    op.create_table(
        "depository_catalogue",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("source", sa.String(40), nullable=False),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("actor", sa.String(200), nullable=False),
        sa.Column("ingested_by", sa.String(200), nullable=False),
        sa.Column("product", sa.String(64), nullable=False),
        sa.Column("stream", sa.String(200)),
        sa.Column("refs", sa.JSON, nullable=False),
        sa.Column("privacy_class", sa.String(20), nullable=False),
        sa.Column("dedup_key", sa.String(300)),
        sa.Column("produced_at", sa.DateTime),
        sa.Column("acting_human", sa.String(200)),
        sa.Column("ingested_at", sa.DateTime, nullable=False),
        sa.Column("embedded_at", sa.DateTime),
        sa.Column("volume_id", sa.String(26), nullable=False),
        sa.Column("row_sha256", sa.String(64), nullable=False),
        sa.Column("blob_ref", sa.String(64)),
        sa.Column("body_bytes", sa.Integer, nullable=False),
        sa.Column("meta_bytes", sa.Integer, nullable=False),
        sa.UniqueConstraint("dedup_key", name="uq_depository_catalogue_dedup_key"),
    )
    op.create_index("ix_depository_catalogue_kind_ingested_at",
                    "depository_catalogue", ["kind", "ingested_at"])
    op.create_index("ix_depository_catalogue_ingested_at_id",
                    "depository_catalogue", ["ingested_at", "id"])
    op.create_index("ix_depository_catalogue_product",
                    "depository_catalogue", ["product"])

    op.create_table(
        "depository_state",
        sa.Column("key", sa.String(100), primary_key=True),
        sa.Column("value", sa.Text),
    )


def downgrade() -> None:
    op.drop_table("depository_state")
    op.drop_index("ix_depository_catalogue_product", table_name="depository_catalogue")
    op.drop_index("ix_depository_catalogue_ingested_at_id", table_name="depository_catalogue")
    op.drop_index("ix_depository_catalogue_kind_ingested_at", table_name="depository_catalogue")
    op.drop_table("depository_catalogue")
    op.drop_table("depository_volumes")
