"""The depository M1 migration (`0a2c5874e56c`): `depository_volumes`,
`depository_catalogue` and `depository_state`, run for real
(library/specs/archives-depository.md §3, CQ·275 slice 2).

**Driven through the real `alembic` CLI**, the same reasoning
`test_credential_bindings_migration.py` gives: the parts most likely to be
wrong are that the revision chains onto head and that its DDL actually runs
against SQLite, and an in-process `alembic.command` call would skip both.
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


def _columns(db: Path, table: str) -> set[str]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    finally:
        conn.close()


def test_the_migration_creates_all_three_tables(tmp_path):
    db = tmp_path / "library.db"
    result = alembic("upgrade", "head", env_extra={"LIBRARY_DB": str(db)})
    assert result.returncode == 0, result.stderr

    assert _columns(db, "depository_volumes") == {
        "volume_id", "kind", "month", "seq", "state", "plaintext_sha256",
        "ciphertext_sha256", "ciphertext_bytes", "row_count", "blob_count",
        "key_id", "format_version", "created_at", "sealed_at",
        "last_checked_at", "last_check_result"}
    assert _columns(db, "depository_catalogue") == {
        "id", "source", "kind", "actor", "ingested_by", "product", "stream",
        "refs", "privacy_class", "dedup_key", "produced_at", "acting_human",
        "ingested_at", "embedded_at", "volume_id", "row_sha256", "blob_ref",
        "body_bytes", "meta_bytes"}
    assert _columns(db, "depository_state") == {"key", "value"}


def test_depository_volumes_rejects_a_duplicate_kind_month_seq(tmp_path):
    db = tmp_path / "library.db"
    assert alembic("upgrade", "head",
                   env_extra={"LIBRARY_DB": str(db)}).returncode == 0
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO depository_volumes "
        "(volume_id, kind, month, seq, state, format_version, created_at) "
        "VALUES ('v1', 'changelog', '2027-03', 1, 'building', 1, '2027-03-01')")
    conn.commit()
    try:
        conn.execute(
            "INSERT INTO depository_volumes "
            "(volume_id, kind, month, seq, state, format_version, created_at) "
            "VALUES ('v2', 'changelog', '2027-03', 1, 'building', 1, '2027-03-02')")
        conn.commit()
        raised = False
    except sqlite3.IntegrityError:
        raised = True
    finally:
        conn.close()
    assert raised, "two volumes shared one (kind, month, seq) — the unique constraint is gone"


def test_depository_volumes_rejects_an_unknown_state(tmp_path):
    db = tmp_path / "library.db"
    assert alembic("upgrade", "head",
                   env_extra={"LIBRARY_DB": str(db)}).returncode == 0
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "INSERT INTO depository_volumes "
            "(volume_id, kind, month, seq, state, format_version, created_at) "
            "VALUES ('v1', 'changelog', '2027-03', 1, 'bogus', 1, '2027-03-01')")
        conn.commit()
        raised = False
    except sqlite3.IntegrityError:
        raised = True
    finally:
        conn.close()
    assert raised, "a state outside the four named values was accepted"


def test_depository_catalogue_rejects_a_duplicate_dedup_key(tmp_path):
    db = tmp_path / "library.db"
    assert alembic("upgrade", "head",
                   env_extra={"LIBRARY_DB": str(db)}).returncode == 0
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO depository_catalogue "
        "(id, source, kind, actor, ingested_by, product, refs, "
        "privacy_class, dedup_key, ingested_at, volume_id, row_sha256, "
        "body_bytes, meta_bytes) VALUES "
        "('sig_1', 'test', 'changelog', 'a', 'a', 'library', '[]', "
        "'internal', 'dk1', '2027-03-01', 'v1', 'deadbeef', 0, 0)")
    conn.commit()
    try:
        conn.execute(
            "INSERT INTO depository_catalogue "
            "(id, source, kind, actor, ingested_by, product, refs, "
            "privacy_class, dedup_key, ingested_at, volume_id, row_sha256, "
            "body_bytes, meta_bytes) VALUES "
            "('sig_2', 'test', 'changelog', 'a', 'a', 'library', '[]', "
            "'internal', 'dk1', '2027-03-01', 'v1', 'deadbeef', 0, 0)")
        conn.commit()
        raised = False
    except sqlite3.IntegrityError:
        raised = True
    finally:
        conn.close()
    assert raised, "two catalogue rows shared a dedup_key — the unique constraint is gone"


def test_the_downgrade_drops_all_three_tables(tmp_path):
    db = tmp_path / "library.db"
    assert alembic("upgrade", "head",
                   env_extra={"LIBRARY_DB": str(db)}).returncode == 0
    result = alembic("downgrade", "693daa8fae8f",
                     env_extra={"LIBRARY_DB": str(db)})
    assert result.returncode == 0, result.stderr
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        present = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
            "('depository_volumes', 'depository_catalogue', 'depository_state')")}
    finally:
        conn.close()
    assert present == set()
