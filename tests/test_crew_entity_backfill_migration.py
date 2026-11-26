"""The crew-entity backfill migration (`cf55f09cad2c`), run for real
(CQ·261, E44's first half — §6.8's entity paragraph).

Driven through the `alembic` CLI, the same pattern
`test_corrections_backfill_migration.py` takes for a data migration:
`PREVIOUS_HEAD` is the revision immediately before this one, the state
every live row is in until it runs.
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PREVIOUS_HEAD = "7a387c788a65"
REVISION = "cf55f09cad2c"


def alembic(*args, db):
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=str(REPO), capture_output=True, text=True,
        env={"PATH": "/usr/bin:/bin", "HOME": str(REPO),
             "LIBRARY_DB": str(db)})


def _registry(db):
    conn = sqlite3.connect(db)
    try:
        return {row[0]: json.loads(row[1]) for row in conn.execute(
            "SELECT slug, entry FROM project_registry")}
    finally:
        conn.close()


def _seed(db):
    conn = sqlite3.connect(db)
    conn.executemany(
        "INSERT INTO project_registry (slug, entry, updated_at, "
        "updated_by) VALUES (?, ?, ?, ?)",
        [
            # Two crews with no `entity` key at all — the state every
            # live row is in before this migration runs.
            ("oldmill", json.dumps({"display": "Old Mill",
                                    "repos": ["oldmill-app"]}),
             "2026-01-01 00:00:00", "test"),
            ("quill", json.dumps({"display": "Quill", "repos": [],
                                  "private": True}),
             "2026-01-01 00:00:00", "test"),
            # A `_`-prefixed metadata entry — skipped, slug alone, even
            # though its own value is not a crew-shaped object.
            ("_scopes", json.dumps({"platform": {}}),
             "2026-01-01 00:00:00", "test"),
        ])
    conn.commit()
    conn.close()


def _upgraded_copy(tmp_path):
    db = tmp_path / "library.db"
    assert alembic("upgrade", PREVIOUS_HEAD, db=db).returncode == 0
    _seed(db)
    copy = tmp_path / "copy.db"
    copy.write_bytes(db.read_bytes())
    result = alembic("upgrade", REVISION, db=copy)
    assert result.returncode == 0, result.stderr
    return copy


def test_upgrade_backfills_null_entity_into_every_crew(tmp_path):
    copy = _upgraded_copy(tmp_path)
    registry = _registry(copy)
    assert registry["oldmill"]["entity"] is None
    assert registry["quill"]["entity"] is None


def test_upgrade_leaves_the_underscore_entry_untouched(tmp_path):
    copy = _upgraded_copy(tmp_path)
    assert _registry(copy)["_scopes"] == {"platform": {}}


def test_upgrade_changes_no_other_key(tmp_path):
    copy = _upgraded_copy(tmp_path)
    registry = _registry(copy)
    assert registry["oldmill"] == {
        "display": "Old Mill", "repos": ["oldmill-app"], "entity": None}
    assert registry["quill"] == {
        "display": "Quill", "repos": [], "private": True, "entity": None}


def test_upgrade_leaves_a_row_that_already_names_an_entity_alone(tmp_path):
    db = tmp_path / "library.db"
    assert alembic("upgrade", PREVIOUS_HEAD, db=db).returncode == 0
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO project_registry (slug, entry, updated_at, "
        "updated_by) VALUES (?, ?, ?, ?)",
        ("harrow", json.dumps({"display": "Harrow", "repos": ["h"],
                               "entity": "acme"}),
         "2026-01-01 00:00:00", "test"))
    conn.commit()
    conn.close()
    copy = tmp_path / "copy.db"
    copy.write_bytes(db.read_bytes())
    assert alembic("upgrade", REVISION, db=copy).returncode == 0
    assert _registry(copy)["harrow"]["entity"] == "acme"


def test_downgrade_removes_the_null_entity_it_added(tmp_path):
    db = tmp_path / "library.db"
    assert alembic("upgrade", PREVIOUS_HEAD, db=db).returncode == 0
    _seed(db)
    assert alembic("upgrade", REVISION, db=db).returncode == 0

    result = alembic("downgrade", PREVIOUS_HEAD, db=db)
    assert result.returncode == 0, result.stderr

    registry = _registry(db)
    assert "entity" not in registry["oldmill"]
    assert "entity" not in registry["quill"]
    assert registry["_scopes"] == {"platform": {}}


def test_downgrade_leaves_a_non_null_entity_in_place(tmp_path):
    db = tmp_path / "library.db"
    assert alembic("upgrade", PREVIOUS_HEAD, db=db).returncode == 0
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO project_registry (slug, entry, updated_at, "
        "updated_by) VALUES (?, ?, ?, ?)",
        ("harrow", json.dumps({"display": "Harrow", "repos": ["h"],
                               "entity": "acme"}),
         "2026-01-01 00:00:00", "test"))
    conn.commit()
    conn.close()
    assert alembic("upgrade", REVISION, db=db).returncode == 0

    result = alembic("downgrade", PREVIOUS_HEAD, db=db)
    assert result.returncode == 0, result.stderr
    assert _registry(db)["harrow"]["entity"] == "acme"
