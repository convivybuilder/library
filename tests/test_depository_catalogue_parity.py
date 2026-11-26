"""`depository_catalogue`'s columns stay in step with `signals`' own, minus
`body` and `meta` (library/specs/archives-depository.md §3: "any migration
that alters `signals` must alter `depository_catalogue` the same way").

**Read from a real migrated database, at head** — never from `store.
SIGNAL_COLUMNS`/`TWO_TIER_SIGNAL_COLUMNS` compared against a hand-written
set of catalogue names, which would drift the moment either table's actual
schema changed without this test's own expectation changing with it. A
future migration that adds a column to `signals` without a matching one on
`depository_catalogue` fails this test, because the shared-name set it
computes from `signals`' own `PRAGMA table_info` would then include a name
`depository_catalogue` does not have.
"""
from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# The two columns a catalogue row never carries — the whole reason the
# catalogue exists alongside `signals` rather than being a second copy of it
# (archives-depository.md §2: "a catalogue table ... keeps every column of a
# moved row except `body` and `meta`").
EXCLUDED_FROM_CATALOGUE = {"body", "meta"}

# What the catalogue carries that `signals` does not — recorded at deposit
# time rather than read from a live row (archives-depository.md §3).
CATALOGUE_ONLY_COLUMNS = {"volume_id", "row_sha256", "blob_ref", "body_bytes", "meta_bytes"}


def alembic(*args, env_extra=None):
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=str(REPO), capture_output=True, text=True,
        env={"PATH": "/usr/bin:/bin", "HOME": str(REPO), **(env_extra or {})})


def _columns(db: Path, table: str) -> set[str]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    finally:
        conn.close()


def test_the_catalogue_carries_every_signals_column_except_body_and_meta(tmp_path):
    db = tmp_path / "library.db"
    result = alembic("upgrade", "head", env_extra={"LIBRARY_DB": str(db)})
    assert result.returncode == 0, result.stderr

    signals_columns = _columns(db, "signals")
    catalogue_columns = _columns(db, "depository_catalogue")

    expected_shared = signals_columns - EXCLUDED_FROM_CATALOGUE
    assert expected_shared <= catalogue_columns, (
        f"depository_catalogue is missing {expected_shared - catalogue_columns} "
        f"signals column(s) — a migration touched signals without touching "
        f"depository_catalogue")
    assert catalogue_columns - expected_shared == CATALOGUE_ONLY_COLUMNS, (
        f"depository_catalogue carries unexpected column(s) "
        f"{catalogue_columns - expected_shared - CATALOGUE_ONLY_COLUMNS}")
    assert not (EXCLUDED_FROM_CATALOGUE & catalogue_columns), (
        "depository_catalogue carries body or meta, which it must never store")
