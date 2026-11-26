"""item_act_proofs, and the model choice's signing certificate
(platform/contracts/library-protocol §2.2's "Signed item acts", "A proof
is used once")

Revision ID: aacf86ec7f7d
Revises: 684b8d8a4b46
Create Date: 2026-11-13

**ONE NEW TABLE, ONE NEW NULLABLE COLUMN, NO BACKFILL.**

`item_act_proofs` is the single-use record a signed act on `POST
/items/{id}/approve`, `/decline` or `/model` writes in the same
transaction as the act it authorizes: `proof_digest`, the sha256 hex of
the certificate's DER followed by the exact sent envelope bytes, as its
primary key. A second act presenting the same certificate and envelope
conflicts on that key, which `app._record_act_proof` reads as `replayed`
rather than a schema error. Keyed on the certificate and the envelope
rather than on the signature, because an ECDSA signature has a second
valid DER encoding of the same value that would otherwise pass as a new
proof. No foreign key, for `76bfd9912739`'s reason: `store.py` never
enables `PRAGMA foreign_keys`, so a constraint here would claim a
guarantee the service does not keep. No `signed_at` or other column: the
contract's optional pruning by a record's age is not built in this
migration, and nothing here needs one to answer `replayed` correctly.

`issue_items.model_signing_certificate_sha256` is the fifth family member
alongside the four `a8d2c5e91f37` added and `model_set_at`: NULL on every
row today, set to the certificate's fingerprint on a signed set or clear,
and cleared to NULL on an unsigned one. A row predating this migration
reads NULL, which `store.item_dict` already reads as "this choice carries
no recorded certificate" for an unsigned choice.
"""
from alembic import op
import sqlalchemy as sa


revision = 'aacf86ec7f7d'
down_revision = '684b8d8a4b46'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "item_act_proofs",
        sa.Column("proof_digest", sa.String(64), nullable=False),
        sa.PrimaryKeyConstraint("proof_digest", name="pk_item_act_proofs"),
    )
    op.add_column(
        "issue_items",
        sa.Column("model_signing_certificate_sha256", sa.String(64),
                  nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("issue_items") as batch:
        batch.drop_column("model_signing_certificate_sha256")
    op.drop_table("item_act_proofs")
