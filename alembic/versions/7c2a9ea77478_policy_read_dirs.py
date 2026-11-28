"""policy_read_dirs: extra read directories per (agent, crew) combination
(Library-Protocol 1.5, CQ·289)

Revision ID: 7c2a9ea77478
Revises: a2f6c9d1e8b3
Create Date: 2026-11-26

agentctl's run setup can grant a dispatched worker extra read directories
(`run_sandbox.read_allowlist`'s `extra_read_dirs`), but had no source for
them beyond declared sibling repositories, which refused a photo-captioning agent a
read of its own photos under its archive directory. This is that
source: one row per (agent, crew, path), set by a person through Orient.

**Keyed by agent and crew only, with no model.** The read need belongs to
the crew-and-agent combination running the work, not to which model that
combination happens to be dispatched with, unlike `tool_policy`'s four-part
key.

**A NEW TABLE THIS SERVICE OWNS OUTRIGHT**, matching `tool_policy`
(`c68fdb59edfc`)'s own reasoning: there is no Orient antecedent here, so
`op.create_table` is the right tool rather than the raw DDL the baseline
uses for a table carried over from Orient's shadow.

**Its own history rides on `tool_policy_events`, not a second events
table.** An add or a removal writes a row there with `model` empty and
`target` set to the path, so `store.policy_version()` — already `MAX(id)`
on that one table — moves on a read-directory change exactly as it does on
a tool-policy change, and the full history of both lives in one place.

ADDITIVE: a new table only. Nothing already stored changes shape.
"""
from alembic import op
import sqlalchemy as sa

revision = "7c2a9ea77478"
down_revision = "a2f6c9d1e8b3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "policy_read_dirs",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("agent", sa.String(64), nullable=False),
        sa.Column("crew", sa.String(64), nullable=False),
        sa.Column("path", sa.String(1024), nullable=False),
        sa.Column("created_by", sa.String(200), nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.UniqueConstraint("agent", "crew", "path",
                             name="uq_policy_read_dirs_combination"),
    )
    op.create_index("ix_policy_read_dirs_lookup", "policy_read_dirs",
                     ["agent", "crew"])


def downgrade() -> None:
    op.drop_index("ix_policy_read_dirs_lookup", table_name="policy_read_dirs")
    op.drop_table("policy_read_dirs")
