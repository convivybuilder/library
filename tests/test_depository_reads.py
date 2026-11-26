"""Depository slice 3: reads at version 1 — by id, by blob, acks, dedup
and references, and `/health`'s depository field (library/specs/archives-
depository.md §3, CQ·277).

Mapped to the plan's slice 3 test list:

- "A row placed in the catalogue and a volume by a test helper reads
  byte-identical by id and by blob" ->
  `test_a_read_by_id_and_by_blob_returns_the_archived_row_byte_identical`,
  `test_a_read_by_blob_falls_back_to_the_volume_once_the_local_copy_is_gone`
- "With the device directory missing, a read by id answers 503 while
  lists, facets, acks and dedup answer correctly" ->
  `test_an_unreachable_device_answers_503_by_id_while_lists_facets_acks_and_dedup_still_answer`
- "A `POST /signals` with an archived row's `dedup_key` returns that
  signal and leaves the device's files byte-identical" ->
  `test_post_signals_dedup_key_matching_an_archived_row_returns_it_and_never_touches_the_device`
- "The out-of-scope and customer-wall 404s on an archived id never fetch
  the volume" ->
  `test_an_out_of_scope_archived_id_is_404_without_fetching_the_volume`,
  `test_a_customer_class_archived_id_without_the_capability_is_404_without_fetching_the_volume`
- "`/health` reads 200 with the field in each state" ->
  `test_health_reports_the_depository_field_in_each_state`

Two more, beyond the plan's own list, for the other two sites "what it
changes" names — covered here because neither is exercised anywhere else
once the catalogue arm is involved: `_signal_filters`'s `unreferenced_by`
source, and `storage_report`'s `depository` tier.

Two more again, from round 1 of this PR's own review: a cold-attach
failure must not pre-empt the catalogue lookup in `_readable_signal`
(reviewer) — `test_a_cold_attach_failure_still_serves_an_archived_row_
by_id`, `test_a_cold_attach_failure_still_serves_an_archived_rows_blob`,
`test_a_cold_attach_failure_with_no_catalogue_row_still_answers_the_
cold_unavailable_503` — and a volume-fetch failure's raw exception text
must not reach the 503 body (security-reviewer) —
`test_a_volume_fetch_failure_answers_a_fixed_503_with_no_leaked_path_
or_account`, covering all four of `_depository_volume_plaintext`'s
wrapped causes.

Three more, from round 2 of this PR's own review: `lifespan`'s seed call
must not hang startup on a hung device check the way the refresh loop is
already bounded against (reviewer) —
`test_a_hung_device_check_at_startup_does_not_hang_lifespan_and_reports_
the_timeout_state`; the fixed 503 must carry no exception text at all,
closing the gap where `depository_signal_by_id`'s own "does not contain
signal" case still leaked a volume and signal id (reviewer's suggestion)
— `test_a_volume_that_fetches_but_lacks_the_catalogues_id_answers_the_
fixed_503`, and the four round 1 fixed-503 tests updated for the tighter
wording; and a truncated or malformed volume header must answer the
documented 503 rather than an uncaught 500 (security-reviewer's
suggestion) — `test_a_volume_truncated_inside_its_header_answers_the_
fixed_503`.

Built on a REAL migrated `main` and a REAL cold file, the same reason
`test_archives_cold_tier_reads.py` and `test_archived_signal_lists.py` are:
the three-arm source and the catalogue's own columns depend on the real
schema. Slice 3 never runs the mover (slice 5), so a volume is built,
encrypted and written to the device directly through `depository.py`'s own
functions, and its `depository_volumes`/`depository_catalogue` rows are
seeded directly — standing in for a mover that has already sealed it,
exactly as `test_archived_signal_lists.py`'s own fixture does for the
catalogue alone.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app as libapp
import blobs
import depository
import identity
import projects
import protocol
import storage_report
import store

REPO = Path(__file__).resolve().parent.parent

AGENT = "agent-token-fennick"
CUSTOMER_READER = "customer-reader-token-fennick"
CLIENT = "orient-token"

REGISTRY = {
    "_meta": {},
    "fennick": {"repos": []},
    "marlow": {"repos": []},
}


def _h(token=AGENT, version="1.1"):
    return {"Authorization": f"Bearer {token}", protocol.HEADER: version}


def _row(sig_id, *, body, meta, dedup_key=None, product="fennick",
        kind="changelog", privacy_class="internal",
        ingested_at="2027-03-01 00:00:00"):
    return {
        "id": sig_id, "source": "test", "kind": kind, "actor": "someone",
        "ingested_by": "agentctl", "product": product, "stream": None,
        "body": body, "refs": "[]", "meta": json.dumps(meta),
        "privacy_class": privacy_class, "dedup_key": dedup_key,
        "produced_at": ingested_at, "acting_human": None,
        "ingested_at": ingested_at, "embedded_at": None,
    }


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

    tokens = tmp_path / "api-tokens.json"
    tokens.write_text(json.dumps({
        AGENT: {"name": "fennick-agent", "products": ["fennick"]},
        CUSTOMER_READER: {"name": "fennick-customer-reader",
                          "products": ["fennick"], "kind": "customer_reader"},
    }))
    client_tokens = tmp_path / "client-tokens.json"
    client_tokens.write_text(json.dumps({
        CLIENT: {"name": "orient", "products": ["fennick"]},
    }))

    monkeypatch.setattr(store, "DB_PATH", db)
    monkeypatch.setattr(store, "WRITES_ENABLED", True)
    monkeypatch.setattr(identity, "TOKENS", tokens)
    monkeypatch.setattr(identity, "CLIENT_TOKENS", client_tokens)
    monkeypatch.setenv("LIBRARY_COLD_DB", str(cold))

    registry = tmp_path / "projects.json"
    registry.write_text(json.dumps(REGISTRY))
    monkeypatch.setattr(projects, "REGISTRY_PATH", registry)
    projects.reload()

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
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO depository_state (key, value) VALUES (?, ?)",
                (store.DEPOSITORY_ID_STATE_KEY, depository_id))
    conn.commit()
    conn.close()

    info = {"db": db, "cold": cold, "device_dir": device_dir,
            "key_file": key_file, "cache_dir": cache_dir,
            "master_key": master_key, "depository_id": depository_id}
    yield info
    projects.reload()


def _seal_volume(info, rows, blob_map=None, *, volume_id=None,
                 kind="changelog", month="2027-03", seq=1):
    """Builds, encrypts and writes one volume to the device, then inserts
    its `depository_volumes` row (`state='sealed'`) and a
    `depository_catalogue` row for each of `rows` — standing in for the
    mover (slice 5), the same way `test_archived_signal_lists.py`'s own
    fixture stands in for it for the catalogue alone."""
    blob_map = blob_map or {}
    volume_id = volume_id or store.new_ulid()
    plaintext = depository.build_volume(
        rows, blob_map, kind=kind, month=month, seq=seq,
        alembic_revision="0a2c5874e56c")
    ciphertext = depository.encrypt_volume(
        plaintext, info["master_key"], volume_id)
    depository.DeviceDir(info["device_dir"]).write_volume(volume_id, ciphertext)

    conn = sqlite3.connect(info["db"])
    try:
        conn.execute(
            "INSERT INTO depository_volumes (volume_id, kind, month, seq, "
            "state, plaintext_sha256, ciphertext_sha256, ciphertext_bytes, "
            "row_count, blob_count, key_id, format_version, created_at, "
            "sealed_at) VALUES (?,?,?,?,'sealed',?,?,?,?,?,?,1,?,?)",
            (volume_id, kind, month, seq,
             hashlib.sha256(plaintext).hexdigest(),
             hashlib.sha256(ciphertext).hexdigest(), len(ciphertext),
             len(rows), len(blob_map),
             depository.key_id_for(info["master_key"]).hex(),
             "2027-03-02 00:00:00", "2027-03-02 00:00:00"))
        for row in rows:
            meta_obj = json.loads(row["meta"] or "{}")
            conn.execute(
                "INSERT INTO depository_catalogue (id, source, kind, actor, "
                "ingested_by, product, stream, refs, privacy_class, "
                "dedup_key, produced_at, acting_human, ingested_at, "
                "embedded_at, volume_id, row_sha256, blob_ref, body_bytes, "
                "meta_bytes) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (row["id"], row["source"], row["kind"], row["actor"],
                 row["ingested_by"], row["product"], row["stream"],
                 row["refs"], row["privacy_class"], row["dedup_key"],
                 row["produced_at"], row["acting_human"], row["ingested_at"],
                 row["embedded_at"], volume_id, depository.row_sha256(row),
                 meta_obj.get("blob_ref"), len(row["body"] or ""),
                 len(row["meta"] or "")))
        conn.commit()
    finally:
        conn.close()
    return volume_id


# --- by id and by blob, byte-identical ----------------------------------


def test_a_read_by_id_and_by_blob_returns_the_archived_row_byte_identical(env):
    content = b"the archived blob's exact original bytes"
    ref = hashlib.sha256(content).hexdigest()
    row = _row("sig_arch_1", body="the archived body, byte for byte",
               meta={"blob_ref": ref}, dedup_key="dk-1")
    _seal_volume(env, [row], {ref: content})

    client = TestClient(libapp.app)
    r = client.get("/signals/sig_arch_1", headers=_h())
    assert r.status_code == 200
    body = r.json()
    assert body["body"] == row["body"]
    assert body["meta"] == {"blob_ref": ref}
    assert body["id"] == "sig_arch_1"
    assert "archived" not in body  # byte-identical to a live row's own shape

    r = client.get("/signals/sig_arch_1/blob", headers=_h())
    assert r.status_code == 200
    assert r.text == content.decode("utf-8")


def test_a_read_by_blob_falls_back_to_the_volume_once_the_local_copy_is_gone(
        env):
    """`get_signal_blob` reads the local blob store first; this pins the
    fallback for when the local copy is already gone (quarantined and
    discarded, archives-depository.md §3 step 8) — the ordinary case once
    a kind has been moved for a while, since the local copy is never
    written back once moved."""
    content = b"only ever stored in the volume, never locally"
    ref = hashlib.sha256(content).hexdigest()
    row = _row("sig_arch_2", body="body", meta={"blob_ref": ref})
    _seal_volume(env, [row], {ref: content})
    # No `blobs.write_blob` call — confirms the local store never held it.

    client = TestClient(libapp.app)
    r = client.get("/signals/sig_arch_2/blob", headers=_h())
    assert r.status_code == 200
    assert r.text == content.decode("utf-8")


# --- unreachable device: 503 by id, everything else still answers --------


def test_an_unreachable_device_answers_503_by_id_while_lists_facets_acks_and_dedup_still_answer(
        env, monkeypatch):
    row = _row("sig_arch_3", body="archived body", meta={},
               dedup_key="dk-unreachable")
    _seal_volume(env, [row])

    # Unreachable, not merely full or busy: the marker this id was sealed
    # under no longer lives where the client looks.
    monkeypatch.setenv("LIBRARY_DEPOSITORY_DIR",
                       str(env["device_dir"].parent / "no-such-device"))

    client = TestClient(libapp.app)
    r = client.get("/signals/sig_arch_3", headers=_h())
    assert r.status_code == 503
    assert "Depository" in r.json()["error"]

    r = client.get("/signals", params={"archived": "include"}, headers=_h())
    assert r.status_code == 200
    by_id = {s["id"]: s for s in r.json()["signals"]}
    assert by_id["sig_arch_3"]["archived"] is True
    assert "body" not in by_id["sig_arch_3"]

    r = client.get("/signals/facets", params={"archived": "include"},
                   headers=_h())
    assert r.status_code == 200
    assert r.json()["total"] >= 1

    r = client.get(
        "/signals/acks",
        params=[("signal_id", "sig_arch_3"),
               ("acting_human", "operator@example.com")],
        headers=_h(CLIENT, version="1"))
    assert r.status_code == 200
    assert r.json()["acked"] == []  # visible — present and simply un-acked

    r = client.post(
        "/signals",
        json={"source": "test", "kind": "changelog", "actor": "someone",
             "product": "fennick", "body": "a fresh submission",
             "dedup_key": "dk-unreachable"},
        headers=_h(version="1"))
    assert r.status_code == 200
    assert r.json()["idempotent"] is True
    assert r.json()["archived"] is True
    assert r.json()["id"] == "sig_arch_3"


# --- a cold-attach failure does not pre-empt the catalogue ---------------


def test_a_cold_attach_failure_still_serves_an_archived_row_by_id(
        env, monkeypatch):
    """`_readable_signal` used to answer the cold-tier 503 on a hot miss
    whenever cold could not be attached, before it ever looked at the
    catalogue — so an already-archived row, fully readable from the
    catalogue and its volume, failed only because `cold.db` happened to
    be unreachable (reviewer, PR #388 round 1). Deleting the cold file
    reproduces the same `attach_cold_or_reason` failure
    `test_archives_cold_tier_reads.py` uses for the dedup path."""
    content = b"the archived blob's exact original bytes"
    ref = hashlib.sha256(content).hexdigest()
    row = _row("sig_arch_cold_fail", body="archived body, cold unreachable",
               meta={"blob_ref": ref}, dedup_key="dk-cold-fail")
    _seal_volume(env, [row], {ref: content})
    env["cold"].unlink()

    client = TestClient(libapp.app)
    r = client.get("/signals/sig_arch_cold_fail", headers=_h())
    assert r.status_code == 200
    body = r.json()
    assert body["body"] == row["body"]
    assert body["id"] == "sig_arch_cold_fail"


def test_a_cold_attach_failure_still_serves_an_archived_rows_blob(
        env, monkeypatch):
    """Same failure, through `GET /signals/{id}/blob`, which reaches the
    catalogue only through `_readable_signal` too."""
    content = b"the archived blob's exact original bytes"
    ref = hashlib.sha256(content).hexdigest()
    row = _row("sig_arch_cold_fail_blob", body="body", meta={"blob_ref": ref})
    _seal_volume(env, [row], {ref: content})
    env["cold"].unlink()

    client = TestClient(libapp.app)
    r = client.get("/signals/sig_arch_cold_fail_blob/blob", headers=_h())
    assert r.status_code == 200
    assert r.text == content.decode("utf-8")


def test_a_cold_attach_failure_with_no_catalogue_row_still_answers_the_cold_unavailable_503(
        env, monkeypatch):
    """A row in neither hot nor the catalogue must still answer the
    ordinary cold-unavailable 503 — the catalogue lookup only widens what
    answers successfully, it never turns a genuine cold failure into a
    404."""
    env["cold"].unlink()

    client = TestClient(libapp.app)
    r = client.get("/signals/sig_nowhere_at_all", headers=_h())
    assert r.status_code == 503
    assert "archive tier is unavailable" in r.json()["error"]


# --- POST /signals dedup: the catalogue's own fields, device untouched ----


def test_post_signals_dedup_key_matching_an_archived_row_returns_it_and_never_touches_the_device(
        env):
    row = _row("sig_arch_4", body="the real archived body",
              meta={"note": "only in the volume"}, dedup_key="dk-4")
    volume_id = _seal_volume(env, [row])
    volume_path = depository.DeviceDir(env["device_dir"]).volume_path(volume_id)
    before = volume_path.read_bytes()

    client = TestClient(libapp.app)
    r = client.post(
        "/signals",
        json={"source": "test", "kind": "changelog", "actor": "someone",
             "product": "fennick", "body": "whatever this caller sent",
             "dedup_key": "dk-4"},
        headers=_h(version="1"))
    assert r.status_code == 200
    body = r.json()
    assert body["idempotent"] is True
    assert body["id"] == "sig_arch_4"
    assert body["archived"] is True
    # The operator's ruling (archives-depository.md §6 decision 3): the catalogue's
    # own fields, body null, meta {}, never the volume's real content.
    assert body["body"] is None
    assert body["meta"] == {}
    assert "dedup_key" not in body
    assert "embedded_at" not in body

    assert volume_path.read_bytes() == before, (
        "the device's own file changed — the dedup reply touched the "
        "volume, which the contract forbids")


def test_post_signals_dedup_key_matching_an_archived_row_never_calls_depository_signal_by_id(
        env, monkeypatch):
    """The same rule, pinned at the call boundary rather than only by its
    observable effect: nothing on this path may even attempt to open the
    volume."""
    row = _row("sig_arch_5", body="body", meta={}, dedup_key="dk-5")
    _seal_volume(env, [row])

    def _explode(*a, **k):
        raise AssertionError(
            "the dedup reply for an archived row must never fetch the volume")
    monkeypatch.setattr(store, "depository_signal_by_id", _explode)

    client = TestClient(libapp.app)
    r = client.post(
        "/signals",
        json={"source": "test", "kind": "changelog", "actor": "someone",
             "product": "fennick", "body": "x", "dedup_key": "dk-5"},
        headers=_h(version="1"))
    assert r.status_code == 200
    assert r.json()["archived"] is True


# --- scope and the customer wall: 404 before any volume fetch -------------


def test_an_out_of_scope_archived_id_is_404_without_fetching_the_volume(
        env, monkeypatch):
    row = _row("sig_arch_other_product", body="not fennick's", meta={},
              product="marlow")
    _seal_volume(env, [row])

    def _explode(*a, **k):
        raise AssertionError("an out-of-scope id must never reach the volume")
    monkeypatch.setattr(store, "depository_signal_by_id", _explode)

    client = TestClient(libapp.app)
    r = client.get("/signals/sig_arch_other_product", headers=_h(AGENT))
    assert r.status_code == 404


def test_a_customer_class_archived_id_without_the_capability_is_404_without_fetching_the_volume(
        env, monkeypatch):
    row = _row("sig_arch_customer", body="customer content", meta={},
              privacy_class="customer")
    _seal_volume(env, [row])

    def _explode(*a, **k):
        raise AssertionError(
            "a customer-class id refused by the wall must never reach the "
            "volume")
    monkeypatch.setattr(store, "depository_signal_by_id", _explode)

    client = TestClient(libapp.app)
    r = client.get("/signals/sig_arch_customer", headers=_h(AGENT))
    assert r.status_code == 404


def test_a_customer_class_archived_id_with_the_capability_still_reaches_the_volume(
        env):
    """The wall is what withholds it above, not some other reason: a
    caller holding `signal.customer` reaches the volume fine, exactly as
    it would for a live customer-class row."""
    row = _row("sig_arch_customer_ok", body="customer content", meta={},
              privacy_class="customer")
    _seal_volume(env, [row])

    client = TestClient(libapp.app)
    r = client.get("/signals/sig_arch_customer_ok", headers=_h(CUSTOMER_READER))
    assert r.status_code == 200
    assert r.json()["body"] == "customer content"


# --- a volume-fetch failure's raw exception text never reaches the 503 --

# `_readable_signal` and `get_signal_blob` answer this exact text for every
# `DepositoryUnavailable` cause, with no exception text appended — not even
# the already-bounded wording `_depository_volume_plaintext` itself raises
# (security-reviewer, PR #388 round 2, tightening round 1's own fix, which
# still appended that bounded text to the response).
_FIXED_VOLUME_FETCH_503 = "the archive's Depository is unavailable"


def test_a_volume_fetch_os_error_answers_the_fixed_503_with_no_leaked_path(
        env, capsys):
    row = _row("sig_arch_oserror", body="x", meta={})
    volume_id = _seal_volume(env, [row])
    depository.DeviceDir(env["device_dir"]).volume_path(volume_id).unlink()

    client = TestClient(libapp.app)
    r = client.get("/signals/sig_arch_oserror", headers=_h())
    assert r.status_code == 503
    assert r.json()["error"] == _FIXED_VOLUME_FETCH_503
    assert str(env["device_dir"]) not in r.text
    assert str(env["cache_dir"]) not in r.text
    assert str(env["key_file"]) not in r.text

    err = capsys.readouterr().err
    assert "FileNotFoundError" in err
    assert volume_id in err


def test_a_volume_fetch_key_refused_answers_the_fixed_503_with_no_leaked_path_or_account(
        env, capsys):
    row = _row("sig_arch_keyrefused", body="x", meta={})
    _seal_volume(env, [row])
    env["key_file"].chmod(0o644)

    client = TestClient(libapp.app)
    r = client.get("/signals/sig_arch_keyrefused", headers=_h())
    assert r.status_code == 503
    assert r.json()["error"] == _FIXED_VOLUME_FETCH_503
    assert str(env["key_file"]) not in r.text
    assert str(env["device_dir"]) not in r.text
    assert str(env["cache_dir"]) not in r.text

    err = capsys.readouterr().err
    assert "KeyRefused" in err
    assert str(env["key_file"]) in err


def test_a_volume_fetch_cache_corrupt_answers_the_fixed_503_with_no_leaked_path(
        env, capsys):
    row = _row("sig_arch_cachecorrupt", body="x", meta={})
    volume_id = _seal_volume(env, [row])
    conn = sqlite3.connect(env["db"])
    conn.execute("UPDATE depository_volumes SET plaintext_sha256 = ? "
                "WHERE volume_id = ?", ("0" * 64, volume_id))
    conn.commit()
    conn.close()

    client = TestClient(libapp.app)
    r = client.get("/signals/sig_arch_cachecorrupt", headers=_h())
    assert r.status_code == 503
    assert r.json()["error"] == _FIXED_VOLUME_FETCH_503
    assert str(env["cache_dir"]) not in r.text
    assert str(env["device_dir"]) not in r.text
    assert str(env["key_file"]) not in r.text

    err = capsys.readouterr().err
    assert "CacheCorrupt" in err
    assert volume_id in err


def test_a_volume_fetch_device_readback_mismatch_answers_the_fixed_503_with_no_leaked_path(
        env, monkeypatch, capsys):
    """`DeviceReadBackMismatch` is `write_volume`'s own exception, never
    raised on this read path today — caught here anyway, by the same
    tuple `_depository_volume_plaintext` already names, so a monkeypatch
    stands in for a cause this slice's own code cannot yet produce."""
    row = _row("sig_arch_readback", body="x", meta={})
    _seal_volume(env, [row])

    def _explode(self, volume_id):
        dest = self.path / f"{volume_id}.ldv"
        raise depository.DeviceReadBackMismatch(
            f"{dest} did not read back as the bytes just written to it")
    monkeypatch.setattr(depository.DeviceDir, "read_volume", _explode)

    client = TestClient(libapp.app)
    r = client.get("/signals/sig_arch_readback", headers=_h())
    assert r.status_code == 503
    assert r.json()["error"] == _FIXED_VOLUME_FETCH_503
    assert str(env["device_dir"]) not in r.text
    assert str(env["cache_dir"]) not in r.text
    assert str(env["key_file"]) not in r.text

    err = capsys.readouterr().err
    assert "DeviceReadBackMismatch" in err
    assert str(env["device_dir"]) in err


def test_a_volume_truncated_inside_its_header_answers_the_fixed_503(
        env, capsys):
    """`decrypt_volume` raises `depository.VolumeFormatError` through
    `parse_header` on a malformed or truncated header, before GCM
    verification ever runs — not in `_depository_volume_plaintext`'s
    except tuple before this fix, so it reached the caller as an
    uncaught 500 instead of the documented 503 (security-reviewer, PR
    #388 round 2)."""
    row = _row("sig_arch_truncated", body="x", meta={})
    volume_id = _seal_volume(env, [row])
    volume_path = depository.DeviceDir(env["device_dir"]).volume_path(volume_id)
    volume_path.write_bytes(volume_path.read_bytes()[:depository.HEADER_LEN - 1])

    client = TestClient(libapp.app)
    r = client.get("/signals/sig_arch_truncated", headers=_h())
    assert r.status_code == 503
    assert r.json()["error"] == _FIXED_VOLUME_FETCH_503
    assert str(env["device_dir"]) not in r.text
    assert str(env["cache_dir"]) not in r.text
    assert str(env["key_file"]) not in r.text

    err = capsys.readouterr().err
    assert "VolumeFormatError" in err
    assert volume_id in err


# --- depository_signal_by_id's own "does not contain signal" case -------


def test_a_volume_that_fetches_but_lacks_the_catalogues_id_answers_the_fixed_503(
        env, monkeypatch, capsys):
    """`store.depository_signal_by_id` raises its own `DepositoryUnavailable`
    when the volume it fetched does not contain the id the catalogue named
    — a condition today's code cannot produce (slice 5, the mover, does
    not exist yet), reproduced here with a monkeypatch that answers a
    volume lacking the row. Before this fix the raise's own text named
    both the volume and signal id, and both reached the response body
    through `_readable_signal`'s `{exc}` interpolation (reviewer, PR #388
    round 2)."""
    row = _row("sig_arch_missing_in_volume", body="x", meta={})
    volume_id = _seal_volume(env, [row])

    real = store.depository_signal_by_id

    def _lies_about_the_id(signal_id, vol_id):
        return real("no-such-id-in-the-volume", vol_id)
    monkeypatch.setattr(store, "depository_signal_by_id", _lies_about_the_id)

    client = TestClient(libapp.app)
    r = client.get("/signals/sig_arch_missing_in_volume", headers=_h())
    assert r.status_code == 503
    assert r.json()["error"] == _FIXED_VOLUME_FETCH_503
    assert volume_id not in r.text
    assert "sig_arch_missing_in_volume" not in r.text
    assert "no-such-id-in-the-volume" not in r.text

    err = capsys.readouterr().err
    assert volume_id in err
    assert "no-such-id-in-the-volume" in err


# --- /health's depository field, in each state ----------------------------


def test_health_reports_the_depository_field_in_each_state(env, monkeypatch):
    client = TestClient(libapp.app)

    monkeypatch.delenv("LIBRARY_DEPOSITORY_DIR", raising=False)
    libapp._depository_state_check()
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["depository"]["state"] == "unconfigured"

    monkeypatch.setenv("LIBRARY_DEPOSITORY_DIR", str(env["device_dir"]))
    libapp._depository_state_check()
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()["depository"]
    assert body["state"] == "reachable"
    assert body["checked_at"] is not None

    monkeypatch.setenv("LIBRARY_DEPOSITORY_DIR",
                       str(env["device_dir"].parent / "no-such-device"))
    libapp._depository_state_check()
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["depository"]["state"] == "unreachable"

    monkeypatch.setenv("LIBRARY_DEPOSITORY_DIR", str(env["device_dir"]))
    monkeypatch.setattr(depository.DeviceDir, "full", lambda self, n: True)
    libapp._depository_state_check()
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["depository"]["state"] == "full"


def test_health_depository_field_defaults_to_unconfigured_before_any_check(
        monkeypatch):
    """Before `lifespan` ever seeds it — the same "not yet checked" default
    `_readiness_cache`'s own absence gives — a bare `TestClient` that never
    ran `lifespan` still gets a defined, 200 answer."""
    monkeypatch.setattr(libapp, "_depository_cache", None)
    client = TestClient(libapp.app)
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["depository"] == {"state": "unconfigured", "checked_at": None}


def test_a_hung_device_check_at_startup_does_not_hang_lifespan_and_reports_the_timeout_state(
        env, monkeypatch):
    """`lifespan`'s seed call used to run `_depository_state_check` with no
    timeout, unlike `_depository_refresh_loop`'s own bounded call for the
    identical check — the hung SMB `stat` archives-depository.md §3 names
    the bound for would hang the whole app's startup (reviewer, PR #388
    round 2)."""
    monkeypatch.setattr(libapp, "_DEPOSITORY_CHECK_TIMEOUT_SECONDS", 0.05)

    def _hang(self, depository_id):
        time.sleep(2.0)
        return True
    monkeypatch.setattr(depository.DeviceDir, "reachable", _hang)

    async def _run():
        async with libapp.lifespan(libapp.app):
            pass

    start = time.monotonic()
    asyncio.run(_run())
    elapsed = time.monotonic() - start
    assert elapsed < 1.0, "lifespan waited for the hung device check"

    client = TestClient(libapp.app)
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["depository"]["state"] == "unreachable"


# --- unreferenced_by: an archived decision retires a live proposal -------


def test_unreferenced_by_is_retired_by_an_archived_decision(env):
    """`_signal_filters`'s `unreferenced_by` ref-source now includes the
    catalogue arm (archives-depository.md §3): an archived
    `proposal_decision` must still retire the live `proposal` it settled,
    exactly as a cold one already does."""
    conn = sqlite3.connect(env["db"])
    conn.execute(
        "INSERT INTO signals (id, product, source, kind, actor, "
        "ingested_by, body, meta, privacy_class, refs, ingested_at) VALUES "
        "('prop_live', 'fennick', 'co', 'proposal', 'someone', 'someone', "
        "'still live', '{}', 'internal', '[]', "
        "'2026-08-02 01:00:00.000000')")
    conn.execute(
        "INSERT INTO signals (id, product, source, kind, actor, "
        "ingested_by, body, meta, privacy_class, refs, ingested_at) VALUES "
        "('prop_settled', 'fennick', 'co', 'proposal', 'someone', "
        "'someone', 'settled', '{}', 'internal', '[]', "
        "'2026-08-02 02:00:00.000000')")
    conn.commit()
    conn.close()
    decision_row = _row(
        "dec_archived", body="approve",
        meta={}, product="fennick", kind="proposal_decision")
    decision_row["refs"] = json.dumps({"proposal": "prop_settled"})
    _seal_volume(env, [decision_row])

    client = TestClient(libapp.app)
    body = client.get(
        "/signals?kind=proposal&unreferenced_by=proposal_decision",
        headers=_h()).json()
    assert [s["id"] for s in body["signals"]] == ["prop_live"]
    assert body["total"] == 1


# --- storage_report's depository tier -------------------------------------


def test_storage_report_depository_tier_sums_the_catalogues_own_bytes(env):
    row = _row("sig_report_1", body="x" * 100, meta={"k": "v" * 10})
    _seal_volume(env, [row])

    conn = sqlite3.connect(env["db"])
    conn.row_factory = sqlite3.Row
    try:
        sizes = storage_report.tier_sizes(conn)
    finally:
        conn.close()
    expected = len(row["body"]) + len(row["meta"])
    assert sizes[storage_report.TIER_DEPOSITORY] == expected
