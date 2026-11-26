"""The `crew_reference_scopes`/`crew_reference_scope_history` migration
(platform/decisions/0107, library's read-scope slice 1, CQ·282): what it
builds, run for real.

**Driven through the real `alembic` CLI**, the same reasoning
`test_project_registry_migration.py` gives: the parts most likely to be
wrong are that the revision chains onto head and that its DDL actually
runs against SQLite, and an in-process `alembic.command` call would skip
both. Schema-only, so there is no data to assert here beyond the tables
and their shape.
"""
from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def alembic(*args, env_extra=None):
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=str(REPO), capture_output=True, text=True,
        env={"PATH": "/usr/bin:/bin", "HOME": str(REPO), **(env_extra or {})})


def test_the_migration_creates_both_tables_at_head(tmp_path):
    db = tmp_path / "library.db"
    result = alembic("upgrade", "head", env_extra={"LIBRARY_DB": str(db)})
    assert result.returncode == 0, result.stderr

    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        scopes_cols = {row[1] for row in conn.execute(
            "PRAGMA table_info(crew_reference_scopes)")}
        history_cols = {row[1] for row in conn.execute(
            "PRAGMA table_info(crew_reference_scope_history)")}
    finally:
        conn.close()
    assert scopes_cols == {"slug", "scope", "set_by", "set_at"}
    assert history_cols == {"id", "slug", "before", "after", "actor", "at"}


def test_the_slug_column_is_the_primary_key_on_crew_reference_scopes(tmp_path):
    db = tmp_path / "library.db"
    assert alembic("upgrade", "head",
                   env_extra={"LIBRARY_DB": str(db)}).returncode == 0
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO crew_reference_scopes (slug, scope, set_by, set_at) "
        "VALUES ('oldmill', '{}', 'x', '2026-11-18')")
    conn.commit()
    raised = False
    try:
        conn.execute(
            "INSERT INTO crew_reference_scopes (slug, scope, set_by, set_at) "
            "VALUES ('oldmill', '{}', 'y', '2026-11-18')")
        conn.commit()
    except sqlite3.IntegrityError:
        raised = True
    finally:
        conn.close()
    assert raised, "two rows shared a slug — the primary key is gone"


def test_the_history_table_allows_several_rows_per_slug(tmp_path):
    db = tmp_path / "library.db"
    assert alembic("upgrade", "head",
                   env_extra={"LIBRARY_DB": str(db)}).returncode == 0
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO crew_reference_scope_history "
        "(slug, before, after, actor, at) "
        "VALUES ('oldmill', NULL, '{}', 'x', '2026-11-18')")
    conn.execute(
        "INSERT INTO crew_reference_scope_history "
        "(slug, before, after, actor, at) "
        "VALUES ('oldmill', '{}', NULL, 'y', '2026-11-18')")
    conn.commit()
    count = conn.execute(
        "SELECT COUNT(*) FROM crew_reference_scope_history "
        "WHERE slug = 'oldmill'").fetchone()[0]
    conn.close()
    assert count == 2


def test_the_downgrade_drops_both_tables(tmp_path):
    db = tmp_path / "library.db"
    assert alembic("upgrade", "head",
                   env_extra={"LIBRARY_DB": str(db)}).returncode == 0
    result = alembic("downgrade", "0a2c5874e56c",
                     env_extra={"LIBRARY_DB": str(db)})
    assert result.returncode == 0, result.stderr
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        present = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('crew_reference_scopes', "
            "'crew_reference_scope_history')")}
    finally:
        conn.close()
    assert present == set()


def test_upgrade_downgrade_upgrade_is_idempotent(tmp_path):
    """The exact cycle the PR body's manual check against a copy of the
    live database also runs."""
    db = tmp_path / "library.db"
    assert alembic("upgrade", "head",
                   env_extra={"LIBRARY_DB": str(db)}).returncode == 0
    assert alembic("downgrade", "-1",
                   env_extra={"LIBRARY_DB": str(db)}).returncode == 0
    result = alembic("upgrade", "head", env_extra={"LIBRARY_DB": str(db)})
    assert result.returncode == 0, result.stderr

    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        present = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('crew_reference_scopes', "
            "'crew_reference_scope_history')")}
    finally:
        conn.close()
    assert present == {"crew_reference_scopes", "crew_reference_scope_history"}
