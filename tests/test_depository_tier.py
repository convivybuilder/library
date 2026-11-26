"""depository_tier.py — the mover, `--restore` and `--check`
(library/specs/archives-depository.md §3, slice 5, CQ·279).

Mapped to the build plan's own slice 5 test list:

- The eight-step crash tests ->
  `test_a_crash_at_step_{1..8}_lets_the_next_run_complete_the_move`.
- "A full device ... writes nothing and deletes nothing" ->
  `test_a_full_device_simulated_through_statvfs_writes_and_deletes_nothing`,
  `test_a_full_device_simulated_through_enospc_on_write_writes_and_deletes_nothing`.
- "An unreachable device posts exactly one alert across two runs on the
  same day" -> `test_an_unreachable_device_posts_exactly_one_alert_across_two_runs`.
- "A row that still has vectors is skipped" ->
  `test_a_row_that_still_has_vectors_is_skipped`.
- "A thinned month not yet thinned is skipped" ->
  `test_a_thinned_month_not_yet_thinned_is_skipped`.
- "Restore returns every row of a volume to cold byte-identical, and an
  interrupted restore completes on the next run" ->
  `test_restore_returns_every_row_to_cold_byte_identical`,
  `test_an_interrupted_restore_completes_on_the_next_run`.
- "The check reports one flipped byte" ->
  `test_the_check_reports_one_flipped_byte`.
- "A pass and a concurrent writer get no lock error" ->
  `test_a_move_pass_and_a_concurrent_writer_neither_get_a_lock_error`.

Built on a REAL migrated `main` and a REAL cold file, the same reason
`test_depository_reads.py` is: the catalogue's own columns and the seal
transaction depend on the real schema, not a hand-rolled stand-in.

`store.ORIENT_DB_DEFAULT` is monkeypatched off its real default in every
fixture here — the same precedent `tests/test_reader_credential.py`
already sets — so `attach_cold`'s own `_refuse_orients_path` check never
has to `stat` the operator's real Orient control path.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import struct
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import blobs
import depository
import depository_tier as dt
import discard_sweep
import store
import vectors

REPO = Path(__file__).resolve().parent.parent

OLD = "2020-01-15 00:00:00.000000"
OLD_MONTH = "2020-01"


def _cold_row(sig_id, kind, *, ingested_at=OLD, body="body", meta=None,
             dedup_key=None, refs=None, product="library"):
    return {
        "id": sig_id, "source": "test", "kind": kind, "actor": "someone",
        "ingested_by": "test", "product": product, "stream": None,
        "body": body, "refs": json.dumps(refs or []),
        "meta": json.dumps(meta or {}), "privacy_class": "internal",
        "dedup_key": dedup_key, "produced_at": ingested_at,
        "acting_human": None, "ingested_at": ingested_at,
        "embedded_at": ingested_at,
    }


def _insert_cold(cold_path, row):
    conn = sqlite3.connect(cold_path)
    cols = ",".join(store.TWO_TIER_SIGNAL_COLUMNS)
    placeholders = ",".join("?" for _ in store.TWO_TIER_SIGNAL_COLUMNS)
    conn.execute(f"INSERT INTO signals ({cols}) VALUES ({placeholders})",
                [row[c] for c in store.TWO_TIER_SIGNAL_COLUMNS])
    conn.commit()
    conn.close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = tmp_path / "library.db"
    cold = tmp_path / "cold.db"
    env_vars = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
               "LIBRARY_DB": str(db)}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(REPO), capture_output=True, text=True, env=env_vars)
    assert result.returncode == 0, result.stderr
    result = subprocess.run(
        [sys.executable, "init_cold.py"], cwd=str(REPO),
        capture_output=True, text=True,
        env={**env_vars, "LIBRARY_COLD_DB": str(cold)})
    assert result.returncode == 0, result.stderr

    monkeypatch.setattr(store, "DB_PATH", db)
    monkeypatch.setattr(store, "WRITES_ENABLED", True)
    # Never the real `~/.orient-control/control.db` — see this module's
    # own docstring and `tests/test_reader_credential.py`'s identical
    # precedent.
    monkeypatch.setattr(store, "ORIENT_DB_DEFAULT", tmp_path / "not-orient.db")
    monkeypatch.setenv("LIBRARY_COLD_DB", str(cold))
    monkeypatch.setattr(blobs, "BLOB_DIR", tmp_path / "blobs")

    device_dir = tmp_path / "device"
    device_dir.mkdir()
    key_file = tmp_path / "depository.key"
    master_key = secrets.token_bytes(depository.MASTER_KEY_BYTES)
    key_file.write_bytes(master_key)
    key_file.chmod(0o600)
    cache_dir = tmp_path / "depository-cache"

    monkeypatch.setenv("LIBRARY_DEPOSITORY_DIR", str(device_dir))
    monkeypatch.setenv("LIBRARY_DEPOSITORY_KEY_FILE", str(key_file))
    monkeypatch.setenv("LIBRARY_DEPOSITORY_CACHE_DIR", str(cache_dir))

    depository_id = secrets.token_hex(16)
    depository.DeviceDir(device_dir).write_marker(depository_id)

    return {"db": db, "cold": cold, "device_dir": device_dir,
            "key_file": key_file, "cache_dir": cache_dir,
            "master_key": master_key, "depository_id": depository_id}


def _cold_exists(env, sig_id: str) -> bool:
    conn = sqlite3.connect(env["cold"])
    row = conn.execute("SELECT 1 FROM signals WHERE id = ?", (sig_id,)).fetchone()
    conn.close()
    return row is not None


def _catalogue_rows(env, sig_id: str) -> list[sqlite3.Row]:
    conn = sqlite3.connect(env["db"])
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM depository_catalogue WHERE id = ?", (sig_id,)).fetchall()
    conn.close()
    return rows


def _volumes(env) -> list[sqlite3.Row]:
    conn = sqlite3.connect(env["db"])
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM depository_volumes").fetchall()
    conn.close()
    return rows


def _alert_count(env) -> int:
    conn = sqlite3.connect(env["db"])
    n = conn.execute(
        "SELECT COUNT(*) FROM signals WHERE kind = 'ops-alert'").fetchone()[0]
    conn.close()
    return n


def _fail_once(monkeypatch, name: str) -> list:
    """Monkeypatches `depository_tier.<name>` to raise on its first call
    and run normally on every call after that — one simulated crash,
    followed by this run (or a later one) actually completing the step."""
    real = getattr(dt, name)
    calls: list = []

    def wrapper(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError(f"simulated crash in {name}")
        return real(*a, **k)

    monkeypatch.setattr(dt, name, wrapper)
    return calls


# --- crash tests: one injection per step of §3's eight-step order --------


def test_a_crash_at_step_1_lets_the_next_run_complete_the_move(env, monkeypatch):
    _insert_cold(env["cold"], _cold_row("sig_s1", "changelog"))
    _fail_once(monkeypatch, "_step1_record")

    with pytest.raises(RuntimeError, match="_step1_record"):
        dt.run_move(dry_run=False)
    assert _cold_exists(env, "sig_s1")
    assert _catalogue_rows(env, "sig_s1") == []

    assert dt.run_move(dry_run=False) == 0
    assert not _cold_exists(env, "sig_s1")
    assert len(_catalogue_rows(env, "sig_s1")) == 1


def test_a_crash_at_step_2_lets_the_next_run_complete_the_move(env, monkeypatch):
    _insert_cold(env["cold"], _cold_row("sig_s2", "changelog"))
    _fail_once(monkeypatch, "_step2_build_and_check")

    with pytest.raises(RuntimeError, match="_step2_build_and_check"):
        dt.run_move(dry_run=False)
    assert _cold_exists(env, "sig_s2")
    assert _catalogue_rows(env, "sig_s2") == []
    # A `building` row persists from the abandoned attempt — the next
    # run's own candidate query does not consult it at all.
    assert any(v["state"] == "building" for v in _volumes(env))

    assert dt.run_move(dry_run=False) == 0
    assert not _cold_exists(env, "sig_s2")
    assert len(_catalogue_rows(env, "sig_s2")) == 1


def test_a_crash_at_step_3_unreachable_device_lets_the_next_run_complete_the_move(
        env, monkeypatch):
    """Step 3's own failure mode — the device unreachable — rather than an
    injected exception: nothing is written, and the row completes the move
    once the device is reachable again."""
    _insert_cold(env["cold"], _cold_row("sig_s3", "changelog"))
    monkeypatch.setenv("LIBRARY_DEPOSITORY_DIR",
                       str(env["device_dir"].parent / "no-such-device"))

    assert dt.run_move(dry_run=False) == 0
    assert _cold_exists(env, "sig_s3")
    assert _catalogue_rows(env, "sig_s3") == []

    monkeypatch.setenv("LIBRARY_DEPOSITORY_DIR", str(env["device_dir"]))
    assert dt.run_move(dry_run=False) == 0
    assert not _cold_exists(env, "sig_s3")
    assert len(_catalogue_rows(env, "sig_s3")) == 1


def test_a_crash_at_step_4_lets_the_next_run_complete_the_move(env, monkeypatch):
    _insert_cold(env["cold"], _cold_row("sig_s4", "changelog"))
    _fail_once(monkeypatch, "_step4_write")

    with pytest.raises(RuntimeError, match="_step4_write"):
        dt.run_move(dry_run=False)
    assert _cold_exists(env, "sig_s4")
    assert _catalogue_rows(env, "sig_s4") == []

    assert dt.run_move(dry_run=False) == 0
    assert not _cold_exists(env, "sig_s4")
    assert len(_catalogue_rows(env, "sig_s4")) == 1


def test_a_crash_at_step_5_lets_the_next_run_complete_the_move(env, monkeypatch):
    _insert_cold(env["cold"], _cold_row("sig_s5", "changelog"))
    _fail_once(monkeypatch, "_step5_mark_written")

    with pytest.raises(RuntimeError, match="_step5_mark_written"):
        dt.run_move(dry_run=False)
    assert _cold_exists(env, "sig_s5")
    assert _catalogue_rows(env, "sig_s5") == []
    # The device holds the orphaned volume the abandoned attempt wrote —
    # tolerated by design (§3: "the device may hold ... an orphan volume").
    first_volume = _volumes(env)[0]
    assert depository.DeviceDir(env["device_dir"]).volume_path(
        first_volume["volume_id"]).is_file()

    assert dt.run_move(dry_run=False) == 0
    assert not _cold_exists(env, "sig_s5")
    assert len(_catalogue_rows(env, "sig_s5")) == 1


def test_a_crash_at_step_6_lets_the_next_run_complete_the_move(env, monkeypatch):
    _insert_cold(env["cold"], _cold_row("sig_s6", "changelog"))
    _fail_once(monkeypatch, "_step6_seal")

    with pytest.raises(RuntimeError, match="_step6_seal"):
        dt.run_move(dry_run=False)
    assert _cold_exists(env, "sig_s6")
    assert _catalogue_rows(env, "sig_s6") == []
    assert all(v["state"] != "sealed" for v in _volumes(env))

    assert dt.run_move(dry_run=False) == 0
    assert not _cold_exists(env, "sig_s6")
    assert len(_catalogue_rows(env, "sig_s6")) == 1


def test_a_crash_at_step_7_lets_the_next_run_complete_the_move(env, monkeypatch):
    _insert_cold(env["cold"], _cold_row("sig_s7", "changelog"))
    _fail_once(monkeypatch, "_step7_delete_from_cold")

    with pytest.raises(RuntimeError, match="_step7_delete_from_cold"):
        dt.run_move(dry_run=False)
    # Sealed already — the row is in cold AND the catalogue at once.
    assert _cold_exists(env, "sig_s7")
    assert len(_catalogue_rows(env, "sig_s7")) == 1
    assert _volumes(env)[0]["state"] == "sealed"

    assert dt.run_move(dry_run=False) == 0
    assert not _cold_exists(env, "sig_s7")
    assert len(_catalogue_rows(env, "sig_s7")) == 1


def test_a_crash_at_step_8_lets_the_next_run_complete_the_move(env, monkeypatch):
    content = b"a blob this volume packs"
    ref = hashlib.sha256(content).hexdigest()
    blobs.write_blob(content)
    _insert_cold(env["cold"], _cold_row("sig_s8", "changelog",
                                        meta={"blob_ref": ref}))
    _fail_once(monkeypatch, "_step8_free_blobs")

    with pytest.raises(RuntimeError, match="_step8_free_blobs"):
        dt.run_move(dry_run=False)
    assert not _cold_exists(env, "sig_s8")
    assert len(_catalogue_rows(env, "sig_s8")) == 1
    # Step 8 never ran — the blob is still at its ordinary content-addressed
    # path, not yet quarantined.
    assert blobs.read_blob(ref) == content

    assert dt.run_move(dry_run=False) == 0
    assert len(_catalogue_rows(env, "sig_s8")) == 1
    with pytest.raises(FileNotFoundError):
        blobs.read_blob(ref)


def test_a_crash_at_step_8_with_a_mixed_packed_blob_set_resumes_correctly(
        env, monkeypatch):
    """Reviewer, PR #391 round 1, blocking finding 2: a volume with TWO
    packed blobs, one still referenced by something else at resume time
    and one not, resumed after a crash between step 6 and step 7/8. Resume
    must derive its packed set from `depository_catalogue`'s own
    `blob_ref` column for the volume — provably equal to what the volume
    packed, per
    `test_the_catalogues_blob_refs_equal_what_the_volume_packed` (reviewer
    and security-reviewer, PR #391 round 2) — and must quarantine only
    the blob nothing else needs."""
    kept_content = b"a blob something else still names at resume time"
    freed_content = b"a blob nothing else names at resume time"
    kept_ref = hashlib.sha256(kept_content).hexdigest()
    freed_ref = hashlib.sha256(freed_content).hexdigest()
    blobs.write_blob(kept_content)
    blobs.write_blob(freed_content)
    _insert_cold(env["cold"], _cold_row(
        "sig_mix_1", "changelog", meta={"blob_ref": kept_ref}))
    _insert_cold(env["cold"], _cold_row(
        "sig_mix_2", "changelog",
        ingested_at="2020-01-15 00:00:01.000000",
        meta={"blob_ref": freed_ref}))
    # A live row this batch does not move (a different kind), referencing
    # the SAME blob as sig_mix_1 — still live when this run's step 8 would
    # otherwise run, so that blob must come back from resume still kept.
    _insert_cold(env["cold"], _cold_row(
        "sig_mix_keeper", "model_resolution", meta={"blob_ref": kept_ref}))
    _fail_once(monkeypatch, "_step7_delete_from_cold")

    with pytest.raises(RuntimeError, match="_step7_delete_from_cold"):
        dt.run_move(dry_run=False)
    assert _volumes(env)[0]["state"] == "sealed"
    assert blobs.read_blob(kept_ref) == kept_content
    assert blobs.read_blob(freed_ref) == freed_content

    assert dt.run_move(dry_run=False) == 0
    assert not _cold_exists(env, "sig_mix_1")
    assert not _cold_exists(env, "sig_mix_2")
    # Still referenced by sig_mix_keeper — never quarantined.
    assert blobs.read_blob(kept_ref) == kept_content
    # Nothing else names this one — resume's own step 8 frees it.
    with pytest.raises(FileNotFoundError):
        blobs.read_blob(freed_ref)


def test_the_catalogues_blob_refs_equal_what_the_volume_packed(env):
    """Reviewer and security-reviewer, PR #391 round 2: `_resume_sealed_volumes`
    derives its packed set from `depository_catalogue` rather than reading
    the device, on the strength of this equality. After a real move of a
    batch with a blob two of its own rows share, a blob only one row
    names, and a row with no blob at all, the volume's own `blobs` table
    (read from the device and decrypted, here, the way the removed
    `_volume_blob_refs` used to) and the catalogue's distinct non-null
    `blob_ref` values for that volume must be exactly equal."""
    shared_content = b"a blob two rows in this same batch both name"
    solo_content = b"a blob only one row in this batch names"
    shared_ref = hashlib.sha256(shared_content).hexdigest()
    solo_ref = hashlib.sha256(solo_content).hexdigest()
    blobs.write_blob(shared_content)
    blobs.write_blob(solo_content)
    _insert_cold(env["cold"], _cold_row(
        "sig_eq_1", "changelog", meta={"blob_ref": shared_ref}))
    _insert_cold(env["cold"], _cold_row(
        "sig_eq_2", "changelog",
        ingested_at="2020-01-15 00:00:01.000000",
        meta={"blob_ref": shared_ref}))
    _insert_cold(env["cold"], _cold_row(
        "sig_eq_3", "changelog",
        ingested_at="2020-01-15 00:00:02.000000",
        meta={"blob_ref": solo_ref}))
    _insert_cold(env["cold"], _cold_row(
        "sig_eq_4", "changelog",
        ingested_at="2020-01-15 00:00:03.000000"))

    assert dt.run_move(dry_run=False) == 0
    volume_id = _catalogue_rows(env, "sig_eq_1")[0]["volume_id"]

    conn = sqlite3.connect(env["db"])
    conn.row_factory = sqlite3.Row
    catalogue_refs = {r["blob_ref"] for r in conn.execute(
        "SELECT DISTINCT blob_ref FROM depository_catalogue WHERE "
        "volume_id = ?", (volume_id,)).fetchall() if r["blob_ref"]}
    conn.close()

    ciphertext = depository.DeviceDir(env["device_dir"]).read_volume(volume_id)
    plaintext = depository.decrypt_volume(ciphertext, env["master_key"])
    vol_conn = sqlite3.connect(":memory:")
    try:
        vol_conn.deserialize(plaintext)
        packed_refs = {r[0] for r in
                      vol_conn.execute("SELECT ref FROM blobs").fetchall()}
    finally:
        vol_conn.close()

    assert catalogue_refs == packed_refs == {shared_ref, solo_ref}


def test_a_corrupted_sealed_volume_does_not_stop_an_unrelated_move(env):
    """Reviewer and security-reviewer, PR #391 round 2 blocking finding: a
    sealed volume's own device file is never read by resume any more, so
    a sealed volume whose device bytes are later lost or corrupted cannot
    abort a later real `move()` pass for an unrelated kind or month —
    only `--check` and `--restore` read a sealed volume's device file at
    all once this run is done."""
    _insert_cold(env["cold"], _cold_row("sig_corrupt_flip", "changelog"))
    _insert_cold(env["cold"], _cold_row(
        "sig_corrupt_missing", "changelog",
        ingested_at="2020-02-15 00:00:00.000000"))
    assert dt.run_move(dry_run=False) == 0
    assert len(_volumes(env)) == 2
    flip_volume_id = _catalogue_rows(env, "sig_corrupt_flip")[0]["volume_id"]
    missing_volume_id = _catalogue_rows(
        env, "sig_corrupt_missing")[0]["volume_id"]

    device = depository.DeviceDir(env["device_dir"])
    flip_path = device.volume_path(flip_volume_id)
    data = bytearray(flip_path.read_bytes())
    data[depository.HEADER_LEN] ^= 0xFF  # one flipped byte in the ciphertext
    flip_path.write_bytes(bytes(data))
    device.volume_path(missing_volume_id).unlink()

    # An unrelated kind, eligible on this later run — the two sealed
    # volumes above are now the only "historical" state, exactly what the
    # finding says only grows and is never read again by resume.
    _insert_cold(env["cold"], _cold_row(
        "sig_corrupt_unrelated", "model_resolution"))

    assert dt.run_move(dry_run=False) == 0
    assert not _cold_exists(env, "sig_corrupt_unrelated")
    assert len(_catalogue_rows(env, "sig_corrupt_unrelated")) == 1


# --- blob packing survives a later, independent discard --------------------


def test_an_archived_rows_blob_survives_a_later_discard_sweep_and_restore(
        env, monkeypatch):
    """Reviewer, PR #391 round 1, blocking finding 1's own scenario: two
    rows share a blob. One moves to the Depository; the other is a live
    row of a DIFFERENT kind, independently discarded afterward by an
    ordinary `discard_sweep` pass. The archived row's blob must still be
    readable, both directly and after `--restore`, since this volume
    packed it regardless of the other row's reference (§3's packing
    rule: pack every blob the batch's own rows reference)."""
    content = b"a blob two rows share, one archived, one later discarded"
    ref = hashlib.sha256(content).hexdigest()
    blobs.write_blob(content)
    _insert_cold(env["cold"], _cold_row(
        "sig_share_archive", "changelog", meta={"blob_ref": ref}))
    _insert_cold(env["cold"], _cold_row(
        "sig_share_junk", "junk", meta={"blob_ref": ref}))
    monkeypatch.setattr(vectors, "DISCARDED_SIGNAL_KINDS", frozenset({"junk"}))

    # "junk" has no deposit window, so only sig_share_archive moves here —
    # sig_share_junk is still live, and at THIS instant still references
    # the blob, which is exactly the condition that left it unpacked under
    # the old rule.
    assert dt.run_move(dry_run=False) == 0
    assert not _cold_exists(env, "sig_share_archive")
    volume_id = _catalogue_rows(env, "sig_share_archive")[0]["volume_id"]
    assert blobs.read_blob(ref) == content

    # Now sig_share_junk is discarded on its own, independent pass —
    # `discard_sweep.run`, the same entry point `bin/discard_sweep.py`
    # itself calls, so `library_vectors` is attached the way a real pass
    # attaches it.
    assert discard_sweep.run(dry_run=False) == 0
    assert not _cold_exists(env, "sig_share_junk")

    # The archived row's own blob is still there: it was packed into its
    # volume regardless of sig_share_junk's reference, so discarding
    # sig_share_junk never touches it.
    assert blobs.read_blob(ref) == content

    assert dt.run_restore(volume_id, dry_run=False) == 0
    assert blobs.read_blob(ref) == content


# --- full device: writes nothing, deletes nothing -------------------------


def test_a_full_device_simulated_through_statvfs_writes_and_deletes_nothing(
        env, monkeypatch):
    _insert_cold(env["cold"], _cold_row("sig_full_1", "changelog"))
    monkeypatch.setattr(depository.DeviceDir, "full", lambda self, n: True)

    assert dt.run_move(dry_run=False) == 0

    assert _cold_exists(env, "sig_full_1")
    assert _catalogue_rows(env, "sig_full_1") == []
    device_files = list(env["device_dir"].iterdir())
    assert not any(f.suffix == ".ldv" for f in device_files), (
        "a full device must never receive a written volume")
    assert _alert_count(env) == 1


def test_a_full_device_simulated_through_enospc_on_write_writes_and_deletes_nothing(
        env, monkeypatch):
    _insert_cold(env["cold"], _cold_row("sig_full_2", "changelog"))

    def _enospc(self, volume_id, data):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(depository.DeviceDir, "write_volume", _enospc)

    assert dt.run_move(dry_run=False) == 0

    assert _cold_exists(env, "sig_full_2")
    assert _catalogue_rows(env, "sig_full_2") == []
    device_files = list(env["device_dir"].iterdir())
    assert not any(f.suffix == ".ldv" for f in device_files)
    assert _alert_count(env) == 1


# --- real disk I/O: the tmp file's own failure path and next-run cleanup --


def test_write_volume_unlinks_its_own_tmp_file_on_a_real_write_failure(
        env, monkeypatch):
    """Security-reviewer, PR #391 round 1: a REAL `os.open`/`os.write`
    against the device, not the whole `write_volume` method replaced —
    only `os.fsync` is patched to fail once, so the tmp file this creates
    is a real file on real disk before the failure, exercising
    `DeviceDir.write_volume`'s own unlink-on-failure path for real."""
    device = depository.DeviceDir(env["device_dir"])
    volume_id = store.new_ulid()
    tmp_path = device._tmp_path(volume_id)
    real_fsync = os.fsync
    calls = []

    def _fail_first_fsync(fd):
        calls.append(fd)
        if len(calls) == 1:
            raise OSError(28, "No space left on device")
        return real_fsync(fd)
    monkeypatch.setattr(os, "fsync", _fail_first_fsync)

    with pytest.raises(OSError):
        device.write_volume(volume_id, b"some real bytes on real disk")
    assert not tmp_path.exists()
    assert not device.volume_path(volume_id).exists()


def test_a_leftover_tmp_file_from_a_real_kill_is_deleted_by_the_next_run(
        env):
    """Security-reviewer, PR #391 round 1: a `.ldv.tmp` a prior process did
    not live to clean up (a kill between `os.open` and the `rename`) is a
    real file on real disk here too — `DeviceDir.cleanup_stale_tmp_files`
    is what the NEXT run relies on, since the dead process cannot run its
    own failure path (archives-depository.md §3, "it deletes temporary
    files")."""
    stale = env["device_dir"] / f".{store.new_ulid()}.ldv.tmp"
    stale.write_bytes(b"a fragment from a killed run")
    _insert_cold(env["cold"], _cold_row("sig_tmp_cleanup", "changelog"))

    assert dt.run_move(dry_run=False) == 0

    assert not stale.exists()
    assert not _cold_exists(env, "sig_tmp_cleanup")
    assert len(_catalogue_rows(env, "sig_tmp_cleanup")) == 1


def test_a_stale_building_volume_is_retired_and_rebuilt_on_the_next_run(
        env, monkeypatch):
    """Reviewer, PR #391 round 1, non-blocking finding: a `building` row
    an interrupted step 2/3 left behind — no device file at all, since
    step 4 never ran — is retired by the next run rather than left a
    zombie row forever (archives-depository.md §3, "what the next run
    does")."""
    _insert_cold(env["cold"], _cold_row("sig_stale_building", "changelog"))
    _fail_once(monkeypatch, "_step3_space_and_reachability")

    with pytest.raises(RuntimeError, match="_step3_space_and_reachability"):
        dt.run_move(dry_run=False)
    stale_volume_id = _volumes(env)[0]["volume_id"]
    assert _volumes(env)[0]["state"] == "building"

    assert dt.run_move(dry_run=False) == 0

    assert not any(v["volume_id"] == stale_volume_id for v in _volumes(env))
    assert not _cold_exists(env, "sig_stale_building")
    assert len(_catalogue_rows(env, "sig_stale_building")) == 1


def test_a_stale_written_volume_and_its_orphan_file_are_retired(
        env, monkeypatch):
    """The same recovery as above, for a `written` row — step 4/5 already
    completed, so this one DOES have a device file, an orphan the next
    run must also remove, not just the row (reviewer, PR #391 round 1)."""
    _insert_cold(env["cold"], _cold_row("sig_stale_written", "changelog"))
    _fail_once(monkeypatch, "_step6_seal")

    with pytest.raises(RuntimeError, match="_step6_seal"):
        dt.run_move(dry_run=False)
    stale_volume_id = _volumes(env)[0]["volume_id"]
    assert _volumes(env)[0]["state"] == "written"
    orphan_path = depository.DeviceDir(env["device_dir"]).volume_path(
        stale_volume_id)
    assert orphan_path.is_file()

    assert dt.run_move(dry_run=False) == 0

    assert not orphan_path.exists()
    assert not any(v["volume_id"] == stale_volume_id for v in _volumes(env))
    assert not _cold_exists(env, "sig_stale_written")
    assert len(_catalogue_rows(env, "sig_stale_written")) == 1


# --- unreachable device: exactly one alert across two runs, same day -----


def test_an_unreachable_device_posts_exactly_one_alert_across_two_runs(
        env, monkeypatch):
    _insert_cold(env["cold"], _cold_row("sig_unreach", "changelog"))
    monkeypatch.setenv("LIBRARY_DEPOSITORY_DIR",
                       str(env["device_dir"].parent / "no-such-device"))

    assert dt.run_move(dry_run=False) == 0
    assert dt.run_move(dry_run=False) == 0

    assert _alert_count(env) == 1
    assert _cold_exists(env, "sig_unreach")


# --- the vectors skip ------------------------------------------------------


def test_a_row_that_still_has_vectors_is_skipped(env, monkeypatch, vector_index):
    sqlite_vec = pytest.importorskip("sqlite_vec")
    vector_index(env["db"])
    _insert_cold(env["cold"], _cold_row("sig_vec", "changelog"))

    vconn = sqlite3.connect(vectors.VECTORS_DB_PATH)
    vconn.enable_load_extension(True)
    sqlite_vec.load(vconn)
    vconn.enable_load_extension(False)
    vconn.execute(
        f"INSERT INTO {vectors.VEC_TABLE}(embedding, vault, item_id) "
        "VALUES (?,?,?)",
        (struct.pack(f"{vectors.EMBED_DIM}f", *([0.0] * vectors.EMBED_DIM)),
         vectors.VAULT_ARCHIVES, "sig_vec"))
    vconn.commit()
    vconn.close()

    assert dt.run_move(dry_run=False) == 0

    assert _cold_exists(env, "sig_vec")
    assert _catalogue_rows(env, "sig_vec") == []


# --- the thinned-kind rule --------------------------------------------------


def test_a_thinned_month_not_yet_thinned_is_skipped(env):
    """Two rows of a thinned kind on the same calendar day — necessarily
    the same ISO week bucket — both still in cold: `discard_sweep.py`'s own
    thinning has not caught up with this month yet, so the whole month is
    left alone (archives-depository.md §3)."""
    _insert_cold(env["cold"], _cold_row(
        "sig_thin_1", "activity-outcomes", ingested_at="2020-01-06 00:00:00.000000"))
    _insert_cold(env["cold"], _cold_row(
        "sig_thin_2", "activity-outcomes", ingested_at="2020-01-06 12:00:00.000000"))

    assert dt.run_move(dry_run=False) == 0

    assert _cold_exists(env, "sig_thin_1")
    assert _cold_exists(env, "sig_thin_2")
    assert _catalogue_rows(env, "sig_thin_1") == []
    assert _catalogue_rows(env, "sig_thin_2") == []


def test_an_already_thinned_month_moves(env):
    """The positive control for the test above: one row per ISO week — its
    own week's first and only report — moves normally."""
    _insert_cold(env["cold"], _cold_row(
        "sig_thinned_ok", "activity-outcomes",
        ingested_at="2020-01-06 00:00:00.000000"))

    assert dt.run_move(dry_run=False) == 0

    assert not _cold_exists(env, "sig_thinned_ok")
    assert len(_catalogue_rows(env, "sig_thinned_ok")) == 1


# --- a multi-chunk stop reports what already moved --------------------------


def test_a_multi_chunk_stop_reports_the_chunks_already_moved(
        env, monkeypatch, capsys):
    """Reviewer, PR #391 round 1, suggestion: `VolumeNotReady` partway
    through a multi-chunk kind/month must not drop the chunk(s) that
    already sealed and moved before the one that failed — neither from
    the database (already true) nor from the printed/returned report."""
    for i in range(3):
        _insert_cold(env["cold"], _cold_row(
            f"sig_chunk_{i}", "changelog",
            ingested_at=f"2020-01-01 00:00:{i:02d}.000000"))
    # One row per chunk, so three candidate rows make three volumes.
    monkeypatch.setattr(dt, "MAX_VOLUME_PLAINTEXT_BYTES", 1)

    calls = []

    def _full_from_the_second_chunk_on(self, n):
        calls.append(1)
        return len(calls) > 1
    monkeypatch.setattr(depository.DeviceDir, "full",
                        _full_from_the_second_chunk_on)

    assert dt.run_move(dry_run=False) == 0

    out = capsys.readouterr().out
    assert "moved 1 signal(s)" in out
    assert "moved 3 signal(s)" not in out
    moved = sum(1 for i in range(3) if not _cold_exists(env, f"sig_chunk_{i}"))
    assert moved == 1, (
        "exactly the one chunk that sealed before the device read full "
        "should have actually moved")
    assert _alert_count(env) == 1


# --- restore ----------------------------------------------------------------


def test_restore_returns_every_row_to_cold_byte_identical(env):
    content = b"a blob this volume packs, restored byte for byte"
    ref = hashlib.sha256(content).hexdigest()
    blobs.write_blob(content)
    row = _cold_row("sig_restore", "changelog", body="the exact original body",
                    dedup_key="dk-restore", meta={"blob_ref": ref})
    _insert_cold(env["cold"], row)
    assert dt.run_move(dry_run=False) == 0
    assert not _cold_exists(env, "sig_restore")
    volume_id = _catalogue_rows(env, "sig_restore")[0]["volume_id"]
    blobs.quarantine_blob(ref)  # step 8 already ran; confirm restore refetches it

    assert dt.run_restore(volume_id, dry_run=False) == 0

    conn = sqlite3.connect(env["cold"])
    conn.row_factory = sqlite3.Row
    restored = conn.execute(
        "SELECT * FROM signals WHERE id = ?", ("sig_restore",)).fetchone()
    conn.close()
    assert restored is not None
    assert restored["body"] == row["body"]
    assert restored["dedup_key"] == "dk-restore"
    assert _catalogue_rows(env, "sig_restore") == []
    assert blobs.read_blob(ref) == content

    # The row returns to COLD, not hot (§3: "insert its rows into
    # cold.signals") — exactly where `cold_tier.py`'s own move already
    # registers a dedup_key for a cold-resident row, so `insert_signal`'s
    # dedup check still finds it without a device fetch.
    vconn = sqlite3.connect(env["db"])
    hit = vconn.execute(
        "SELECT signal_id FROM cold_dedup_keys WHERE dedup_key = ?",
        ("dk-restore",)).fetchone()
    vconn.close()
    assert hit == ("sig_restore",)


def test_an_interrupted_restore_completes_on_the_next_run(env, monkeypatch):
    row = _cold_row("sig_restore_int", "changelog", dedup_key="dk-restore-int")
    _insert_cold(env["cold"], row)
    assert dt.run_move(dry_run=False) == 0
    volume_id = _catalogue_rows(env, "sig_restore_int")[0]["volume_id"]

    # Interrupt between restore's step 2 (row back in cold) and step 3 (the
    # registry/catalogue cleanup): patch `_begin_immediate` itself, the
    # first statement of step 3, to blow up.
    real_begin = dt._begin_immediate

    def _boom(conn):
        raise RuntimeError("simulated crash between restore steps 2 and 3")
    monkeypatch.setattr(dt, "_begin_immediate", _boom)

    with pytest.raises(RuntimeError):
        dt.run_restore(volume_id, dry_run=False)
    assert _cold_exists(env, "sig_restore_int")
    # Both tiers hold the row at once — the window the plan's own restore
    # text names ("a row is in both cold and the catalogue").
    assert len(_catalogue_rows(env, "sig_restore_int")) == 1

    monkeypatch.setattr(dt, "_begin_immediate", real_begin)
    assert dt.run_restore(volume_id, dry_run=False) == 0
    assert _cold_exists(env, "sig_restore_int")
    assert _catalogue_rows(env, "sig_restore_int") == []


# --- the monthly check -------------------------------------------------------


def test_the_check_reports_one_flipped_byte(env):
    _insert_cold(env["cold"], _cold_row("sig_check", "changelog"))
    assert dt.run_move(dry_run=False) == 0
    volume_id = _catalogue_rows(env, "sig_check")[0]["volume_id"]

    volume_path = depository.DeviceDir(env["device_dir"]).volume_path(volume_id)
    data = bytearray(volume_path.read_bytes())
    data[depository.HEADER_LEN] ^= 0xFF  # one flipped byte, inside the ciphertext
    volume_path.write_bytes(bytes(data))

    assert dt.run_check() == 0

    conn = sqlite3.connect(env["db"])
    row = conn.execute(
        "SELECT last_check_result FROM depository_volumes WHERE "
        "volume_id = ?", (volume_id,)).fetchone()
    conn.close()
    assert row[0] != "ok"
    assert _alert_count(env) == 1


def test_the_check_passes_an_untouched_volume(env):
    _insert_cold(env["cold"], _cold_row("sig_check_ok", "changelog"))
    assert dt.run_move(dry_run=False) == 0

    assert dt.run_check() == 0

    conn = sqlite3.connect(env["db"])
    row = conn.execute(
        "SELECT last_check_result FROM depository_volumes").fetchone()
    conn.close()
    assert row[0] == "ok"
    assert _alert_count(env) == 0


def test_the_check_posts_one_unreachable_alert_rather_than_one_per_volume(
        env, monkeypatch):
    """Reviewer, PR #391 round 1, non-blocking finding: an unmounted device
    on check day must read the same way it does on move day — one
    accurate "unreachable" alert, never each sealed volume reported as
    individually failing its own integrity check."""
    _insert_cold(env["cold"], _cold_row("sig_check_unreach_1", "changelog"))
    _insert_cold(env["cold"], _cold_row(
        "sig_check_unreach_2", "changelog",
        ingested_at="2020-02-15 00:00:00.000000"))
    assert dt.run_move(dry_run=False) == 0
    assert len(_volumes(env)) == 2

    monkeypatch.setenv("LIBRARY_DEPOSITORY_DIR",
                       str(env["device_dir"].parent / "no-such-device"))

    assert dt.run_check() == 0

    conn = sqlite3.connect(env["db"])
    rows = conn.execute(
        "SELECT last_check_result FROM depository_volumes").fetchall()
    conn.close()
    # Neither volume was individually marked failing — the check never
    # touched them at all once the device itself read unreachable.
    assert all(r[0] is None for r in rows)
    assert _alert_count(env) == 1


# --- lock budget: a move pass beside a concurrent writer -------------------


def test_a_move_pass_and_a_concurrent_writer_neither_get_a_lock_error(env):
    """The same race `test_cold_tier.py`'s own identically-named test
    guards: this pass's step 6 takes `BEGIN IMMEDIATE` on `main`, exactly
    the lock an ordinary hot writer also needs."""
    for i in range(20):
        _insert_cold(env["cold"], _cold_row(
            f"sig_lock_{i:03d}", "changelog",
            ingested_at=f"2020-01-01 00:00:{i:02d}.000000"))

    errors = []
    writes = []
    stop = threading.Event()

    def writer():
        i = 0
        while not stop.is_set():
            try:
                conn = store.connect_rw()
                try:
                    conn.execute(
                        "INSERT INTO signals (id, source, kind, actor, "
                        "ingested_by, product, refs, body, meta, "
                        "privacy_class, ingested_at) VALUES "
                        "(?,?,?,?,?,?,?,?,?,?,?)",
                        (f"sig_live_{i:04d}", "test", "note", "someone",
                         "someone", "library", "[]", "b", "{}", "internal",
                         "2026-09-30 00:00:00.000000"))
                    conn.commit()
                finally:
                    conn.close()
                writes.append(i)
            except sqlite3.OperationalError as e:
                errors.append(str(e))
            i += 1

    t = threading.Thread(target=writer)
    t.start()
    try:
        assert dt.run_move(dry_run=False) == 0
    except sqlite3.OperationalError as e:
        errors.append(str(e))
    finally:
        stop.set()
        t.join(timeout=5)

    assert not errors, f"a concurrent write hit a lock error:\n{errors}"
    assert writes, "the concurrent writer never got a turn — this test proves nothing"
    for i in range(20):
        assert not _cold_exists(env, f"sig_lock_{i:03d}")
