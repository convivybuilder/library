#!/usr/bin/env python3.11
"""depository_tier — moves a cold signal past its kind's deposit window into
an encrypted volume on the Archives Depository's device, and the reverse
(library/specs/archives-depository.md §3, slice 5).

Source of truth: `vectors.DEPOSIT_WINDOW_DAYS`, copied from the retention
decision's amendment. Only a kind listed there is ever moved; the five kinds
with an unbounded lookback, and every kind the decision keeps in cold
outright, are never candidates (§1's own table).

**Unconfigured reads as a no-op, never a refusal.** When the device
directory (`LIBRARY_DEPOSITORY_DIR`, or the one-line file
`LIBRARY_DEPOSITORY_DIR_FILE` names), `LIBRARY_DEPOSITORY_KEY_FILE` or
`LIBRARY_DEPOSITORY_CACHE_DIR` is unset — slice 0's device not yet
mounted, or the operator has not recorded its path — this prints a line
and exits 0, moving nothing and posting no alert. `store._depository_env`
already reads that combination as "unconfigured" for every read route;
this is the same reading applied to the mover.

**The eight-step move order** (§3): record, build-and-check, space-and-
reachability, write, read-back, seal, delete-from-cold, free-blobs. Each
step's own function names where a row can be read if the process stops
there — see `_process_volume`'s docstring for the full mapping. Nothing
here persists a batch's row membership outside the process: every row a
batch would have moved is still sitting in `cold.signals`, unharmed, until
step 7 actually removes it, so the ordinary candidate query rebuilds the
same rows fresh, under a new id and sequence number, on the next pass. A
volume abandoned before it sealed does not simply sit there, though: the
NEXT real pass's `_resume_incomplete_volumes` retires its
`depository_volumes` row and its device file before rebuilding anything,
and `DeviceDir.cleanup_stale_tmp_files` deletes any leftover
`.<volume_id>.ldv.tmp` first — exactly the next-run recovery the plan's
"what the next run does" describes.

**The "still has vectors" skip is one scan of the vault's index per
(kind, month) batch**, against `library_vectors.item_id IN (...)`, not
per row — the same reason `discard_sweep.py`'s own vector delete batches
by `IN (...)` rather than one `DELETE` per id (that index has no column
for `item_id`, so each lookup is a full scan).

**Blob packing embeds every blob a batch's rows reference** — never only
the ones nothing else references at that instant — and `discard_sweep.
_blob_ref_of`/`_blob_still_referenced` decide afterward, at step 8, which
of those can actually be quarantined, now reading `depository_catalogue`
too so an archived row's own blob is never freed out from under it.

    LIBRARY_DB=<path> LIBRARY_COLD_DB=<path> LIBRARY_VECTORS_DB=<path> \\
        LIBRARY_BLOB_DIR=<path> LIBRARY_DEPOSITORY_DIR_FILE=<path> \\
        LIBRARY_DEPOSITORY_KEY_FILE=<path> LIBRARY_DEPOSITORY_CACHE_DIR=<path> \\
        .venv/bin/python depository_tier.py --dry-run
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import sqlite3
import sys

import blobs
import depository
import discard_sweep
import store
import store_owner
import vectors

# The plan's own cap (archives-depository.md §2, Handoff): a volume splits
# into the next sequence number above this many bytes of plaintext body+meta.
MAX_VOLUME_PLAINTEXT_BYTES = depository.MAX_VOLUME_PLAINTEXT_BYTES

# The alembic revision string `depository.build_volume` stamps into a fresh
# volume's own `volume` table — read from the live database at the top of
# each run rather than hard-coded, so a volume always names the schema it
# was actually built against.
_ALEMBIC_VERSION_SQL = "SELECT version_num FROM main.alembic_version"

CATALOGUE_COLUMNS = tuple(
    c for c in store.TWO_TIER_SIGNAL_COLUMNS if c not in ("body", "meta"))

ALERT_SOURCE = "depository-tier"
ALERT_KIND = "ops-alert"
ALERT_PRODUCT = "library"
ALERT_STREAM = "depository"

# How many times `_execute_retrying_busy` tries the seal's `BEGIN IMMEDIATE`
# before the pass fails — the same constant, and the same reasoning,
# `cold_tier.BEGIN_ATTEMPTS` and `discard_sweep.BEGIN_ATTEMPTS` already carry
# for the identical shape (a `BEGIN IMMEDIATE` on `main` contending with a
# live writer). Duplicated here rather than shared, deliberately, for the
# same reason those two modules give for duplicating it between themselves.
BEGIN_ATTEMPTS = 3


def _execute_retrying_busy(conn, sql: str, params=()) -> sqlite3.Cursor:
    for attempt in range(1, BEGIN_ATTEMPTS + 1):
        try:
            return conn.execute(sql, params)
        except sqlite3.OperationalError as e:
            code = getattr(e, "sqlite_errorcode", None)
            busy = code is not None and code & 0xFF == sqlite3.SQLITE_BUSY
            if not busy or attempt == BEGIN_ATTEMPTS:
                raise


def _begin_immediate(conn) -> None:
    _execute_retrying_busy(conn, "BEGIN IMMEDIATE")


def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None)


def _now_iso() -> str:
    return _now().isoformat(" ")


def _cutoff(window_days: int) -> str:
    """`ingested_at` older than this has passed `window_days` — the same
    naive-UTC `isoformat(" ")` comparison `cold_tier._cutoff` uses."""
    return (_now() - _dt.timedelta(days=window_days)).isoformat(" ")


def _next_month(month: str) -> str:
    year, mon = (int(p) for p in month.split("-"))
    return f"{year + 1}-01" if mon == 12 else f"{year}-{mon + 1:02d}"


def _month_eligible(month: str, cutoff: str) -> bool:
    """Whether the calendar month `month` ('YYYY-MM') has fully passed
    `cutoff` — its own LAST instant, not merely its earliest row (§3: "a
    month is eligible when its last instant ... is older than its kind's
    window"). The first instant of the next month is a safe stand-in for
    "this month's last instant": every row this month could ever hold has
    `ingested_at` strictly before it."""
    return f"{_next_month(month)}-01 00:00:00" <= cutoff


def _eligible_months(conn, kind: str, cutoff: str) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT substr(ingested_at, 1, 7) AS month FROM cold.signals "
        "WHERE kind = ?", (kind,)).fetchall()
    return sorted(r["month"] for r in rows if _month_eligible(r["month"], cutoff))


def _month_is_thinned(conn, kind: str, month: str) -> bool:
    """Whether every cold row of `kind` in `month` is already its ISO
    week's first report — the thinned-kind rule (§3: "it never deposits a
    copy the thinning rule would discard"). A bucket with more than one
    surviving row means `discard_sweep.py`'s own thinning pass has not yet
    caught up with this month, so the whole month is left for a later run
    rather than moved with a non-first copy still in it."""
    rows = conn.execute(
        "SELECT ingested_at FROM cold.signals WHERE kind = ? AND "
        "substr(ingested_at, 1, 7) = ?", (kind, month)).fetchall()
    buckets: dict[tuple[int, int], int] = {}
    for r in rows:
        bucket = discard_sweep._week_bucket(r["ingested_at"])
        buckets[bucket] = buckets.get(bucket, 0) + 1
    return all(n == 1 for n in buckets.values())


def _ids_with_vectors(ids: list[str]) -> set[str]:
    """Every id in `ids` that still has `library_vectors` rows — one scan of
    the vault's index, on its own read-only connection (§3: "one scan of
    the vault's index per batch, because item_id has no index"; vectors.py
    §1: some unembedded kinds still have old vector rows nothing has swept
    yet)."""
    if not ids:
        return set()
    conn = vectors.connect(store.DB_PATH)
    try:
        placeholders = ",".join("?" * len(ids))
        rows = conn.execute(
            f"SELECT DISTINCT item_id FROM {vectors.VEC_TABLE} WHERE "
            f"vault = ? AND item_id IN ({placeholders})",
            (vectors.VAULT_ARCHIVES, *ids)).fetchall()
        return {r[0] for r in rows}
    finally:
        conn.close()


def _candidate_rows(conn, kind: str, month: str) -> list[sqlite3.Row]:
    """Every cold row of `kind` in calendar `month`, oldest first, minus any
    row `_ids_with_vectors` still finds in the index."""
    cols = ",".join(store.TWO_TIER_SIGNAL_COLUMNS)
    rows = conn.execute(
        f"SELECT {cols} FROM cold.signals WHERE kind = ? AND "
        "substr(ingested_at, 1, 7) = ? ORDER BY ingested_at, id",
        (kind, month)).fetchall()
    if not rows:
        return []
    skip = _ids_with_vectors([r["id"] for r in rows])
    return [r for r in rows if r["id"] not in skip]


def _chunk_by_byte_cap(rows: list[sqlite3.Row]) -> list[list[sqlite3.Row]]:
    """Splits `rows` into volume-sized chunks, never crossing
    `MAX_VOLUME_PLAINTEXT_BYTES` of `body`+`meta` and never splitting a
    single row across two chunks (§3)."""
    chunks: list[list[sqlite3.Row]] = []
    current: list[sqlite3.Row] = []
    total = 0
    for r in rows:
        size = len(r["body"] or "") + len(r["meta"] or "")
        if current and total + size > MAX_VOLUME_PLAINTEXT_BYTES:
            chunks.append(current)
            current, total = [], 0
        current.append(r)
        total += size
    if current:
        chunks.append(current)
    return chunks


def _next_seq(conn, kind: str, month: str) -> int:
    row = conn.execute(
        "SELECT MAX(seq) AS m FROM depository_volumes WHERE kind = ? AND "
        "month = ?", (kind, month)).fetchone()
    return (row["m"] or 0) + 1


def _current_alembic_revision(conn) -> str:
    row = conn.execute(_ALEMBIC_VERSION_SQL).fetchone()
    return row[0] if row is not None else ""


class VolumeNotReady(Exception):
    """The device could not take a volume this run — unreachable or full
    (§3 step 3). Nothing was written for this volume; the batch's rows are
    still exactly where they were in cold."""

    def __init__(self, state: str):
        super().__init__(state)
        self.state = state


def _step1_record(conn, volume_id: str, kind: str, month: str, seq: int) -> None:
    """Step 1: insert the `building` row. Every row named by `rows` is
    still in cold alone, both before and after this step."""
    conn.execute(
        "INSERT INTO depository_volumes (volume_id, kind, month, seq, "
        "state, format_version, created_at) VALUES (?,?,?,?,'building',?,?)",
        (volume_id, kind, month, seq, depository.FORMAT_VERSION, _now_iso()))
    conn.commit()


def _step2_build_and_check(conn, kind: str, month: str, seq: int,
                           row_dicts: list[dict], blob_bytes: dict[str, bytes],
                           key: bytes, volume_id: str) -> tuple[bytes, bytes]:
    """Step 2: build the volume's plaintext in memory, re-hash every row and
    blob against its own stored hash (`verify_volume`), then encrypt and
    decrypt it back and compare. Returns `(plaintext, ciphertext)`. Rows are
    still in cold alone; nothing is written anywhere but this process's own
    memory."""
    alembic_revision = _current_alembic_revision(conn)
    plaintext = depository.build_volume(
        row_dicts, blob_bytes, kind=kind, month=month, seq=seq,
        alembic_revision=alembic_revision)
    depository.verify_volume(plaintext)
    ciphertext = depository.encrypt_volume(plaintext, key, volume_id)
    if depository.decrypt_volume(ciphertext, key) != plaintext:
        raise depository.VolumeCorrupt(
            f"volume {volume_id!r} did not decrypt back to the plaintext "
            f"it was just encrypted from")
    return plaintext, ciphertext


def _step3_space_and_reachability(device: "depository.DeviceDir",
                                  depository_id: str, ciphertext_len: int
                                  ) -> None:
    """Step 3: raises `VolumeNotReady` and returns without touching
    anything further if the device cannot take this volume. Rows are still
    in cold alone, exactly as after step 1."""
    if not device.reachable(depository_id):
        raise VolumeNotReady("unreachable")
    if device.full(ciphertext_len):
        raise VolumeNotReady("full")


def _step4_write(device: "depository.DeviceDir", volume_id: str,
                 ciphertext: bytes) -> None:
    """Step 4/5: write, then read back and compare — `DeviceDir.write_volume`
    does both (archives-depository.md §2, §3 steps 4-5), raising
    `DeviceReadBackMismatch` rather than returning on a mismatch. An
    `OSError` here (ENOSPC on the actual write, a race against `full()`'s
    own check) is this step's own failure, not a different one: nothing on
    the device, in `main` or in `cold` has changed yet. The device may hold
    a temporary file or an orphan volume afterward either way; rows are
    still in cold alone."""
    try:
        device.write_volume(volume_id, ciphertext)
    except OSError:
        raise VolumeNotReady("full")


def _step5_mark_written(conn, volume_id: str, plaintext: bytes,
                        ciphertext: bytes, row_count: int, packed_refs: list,
                        key: bytes) -> None:
    """Step 5: records the write's own hashes and flips the state to
    `written`. Rows are still in cold alone."""
    conn.execute(
        "UPDATE depository_volumes SET state = 'written', "
        "plaintext_sha256 = ?, ciphertext_sha256 = ?, ciphertext_bytes = ?, "
        "row_count = ?, blob_count = ?, key_id = ? WHERE volume_id = ?",
        (hashlib.sha256(plaintext).hexdigest(),
         hashlib.sha256(ciphertext).hexdigest(), len(ciphertext), row_count,
         len(packed_refs), depository.key_id_for(key).hex(), volume_id))
    conn.commit()


def _step6_seal(conn, volume_id: str, rows: list[sqlite3.Row],
                row_dicts: list[dict], row_sha: dict[str, str],
                ids: list[str]) -> None:
    """Step 6: the catalogue insert, the registry cleanup and the state
    flip, together in one `BEGIN IMMEDIATE` on main (§3). Afterward the
    rows are in cold AND the catalogue at once — reads already take cold
    first."""
    _begin_immediate(conn)
    for r, d in zip(rows, row_dicts):
        conn.execute(
            f"INSERT INTO depository_catalogue "
            f"({','.join(CATALOGUE_COLUMNS)}, volume_id, row_sha256, "
            f"blob_ref, body_bytes, meta_bytes) VALUES "
            f"({','.join('?' * len(CATALOGUE_COLUMNS))}, ?, ?, ?, ?, ?)",
            (*(d[c] for c in CATALOGUE_COLUMNS), volume_id, row_sha[r["id"]],
             discard_sweep._blob_ref_of(r["meta"]),
             len(r["body"] or ""), len(r["meta"] or "")))
    if ids:
        placeholders = ",".join("?" * len(ids))
        conn.execute(
            f"DELETE FROM cold_dedup_keys WHERE signal_id IN ({placeholders})",
            ids)
    conn.execute(
        "UPDATE depository_volumes SET state = 'sealed', sealed_at = ? "
        "WHERE volume_id = ?", (_now_iso(), volume_id))
    conn.commit()


def _step7_delete_from_cold(conn, ids: list[str]) -> None:
    """Step 7: the rows leave `cold.signals`. Idempotent — a no-op for an
    id already gone, which is what lets a resumed run re-run this safely."""
    if not ids:
        return
    placeholders = ",".join("?" * len(ids))
    conn.execute(f"DELETE FROM cold.signals WHERE id IN ({placeholders})", ids)
    conn.commit()


def _step8_free_blobs(conn, packed_refs: list[str], removed_ids: set[str]
                      ) -> None:
    """Step 8: any packed blob no hot or cold row outside this batch still
    references is quarantined, never unlinked outright — the same race
    `discard_sweep.py`'s own quarantine closes. Idempotent: `quarantine_blob`
    reports `False`, rather than raising, for a ref already quarantined or
    already gone."""
    for ref in packed_refs:
        if not discard_sweep._blob_still_referenced(conn, ref, removed_ids):
            blobs.quarantine_blob(ref)


def _process_volume(conn, device: "depository.DeviceDir", key: bytes,
                    depository_id: str, *, kind: str, month: str, seq: int,
                    volume_id: str, rows: list[sqlite3.Row]) -> None:
    """The eight-step move for one volume's worth of rows (§3), steps 1-8
    named in order below. Raises `VolumeNotReady` at step 3 if the device
    cannot take it — callers treat that as "stop this run", not a per-row
    failure.

    A volume that never reaches step 6 is abandoned by THIS process —
    nothing here deletes its `depository_volumes` row or its device file.
    The next real pass's `_resume_incomplete_volumes` retires both before
    rebuilding anything, but even without that, the rows this volume would
    have carried stay in cold (unharmed) until step 7, so the next run's
    candidate query finds the SAME rows and builds a fresh volume under a
    new id and sequence number: no row is ever lost, skipped or moved
    twice. A volume that reaches step 6 but not step 7/8 is finished by
    `_resume_sealed_volumes` at the start of the next run.
    """
    ids = [r["id"] for r in rows]
    removed = set(ids)
    # Packs every blob this batch's rows reference, whether or not some
    # OTHER row references it too (reviewer, PR #391 round 1): a blob
    # excluded from packing because another row referenced it at this
    # instant is permanently unrecoverable the moment that other row is
    # later discarded, since nothing else ever embeds its content into a
    # volume. Packing a blob another live row also uses costs space, not
    # correctness — the only sound rule is to pack what the batch needs
    # and let step 8 below decide, AFTER the seal, whether anything
    # outside the batch still needs it too.
    packed_refs = sorted({ref for r in rows
                          if (ref := discard_sweep._blob_ref_of(r["meta"]))})
    blob_bytes = {ref: blobs.read_blob(ref) for ref in packed_refs}
    row_dicts = [dict(r) for r in rows]
    row_sha = {r["id"]: depository.row_sha256(d)
              for r, d in zip(rows, row_dicts)}

    _step1_record(conn, volume_id, kind, month, seq)
    plaintext, ciphertext = _step2_build_and_check(
        conn, kind, month, seq, row_dicts, blob_bytes, key, volume_id)
    _step3_space_and_reachability(device, depository_id, len(ciphertext))
    _step4_write(device, volume_id, ciphertext)
    _step5_mark_written(conn, volume_id, plaintext, ciphertext, len(rows),
                        packed_refs, key)
    _step6_seal(conn, volume_id, rows, row_dicts, row_sha, ids)
    _step7_delete_from_cold(conn, ids)
    _step8_free_blobs(conn, packed_refs, removed)


def _finish_sealed_volume(conn, volume_id: str, ids: list[str],
                          packed_refs: list[str]) -> None:
    """Steps 7 and 8 for one already-sealed volume — the rows' cold delete
    and the packed blobs' quarantine. Idempotent in every piece: called
    both right after a fresh seal and again, on a later run, for a volume a
    crash left sealed with its cold delete or its blob quarantine still
    outstanding (§3's "what the next run does")."""
    _step7_delete_from_cold(conn, ids)
    _step8_free_blobs(conn, packed_refs, set(ids))


def _resume_sealed_volumes(conn) -> None:
    """§3's "it completes step 7 for any sealed volume whose rows are still
    in cold" — run at the start of every real pass, before any new volume
    is built, so a crash between step 6's commit and step 7/8 of a PRIOR
    run is finished before this run starts anything new. A volume already
    fully finished (rows gone, blobs already resolved) costs one empty
    `DELETE` and a referenced-check that finds nothing to quarantine —
    a local SQL lookup, no device I/O, run unconditionally on every pass.

    The packed set comes from `depository_catalogue`'s own `blob_ref`
    column for this volume, not from a device read. `_step6_seal` inserts
    `discard_sweep._blob_ref_of(r["meta"])` for each row it catalogues —
    the same expression `_process_volume` uses to build `packed_refs`
    before the seal — so the catalogue's distinct non-null `blob_ref`
    values for a volume are exactly what that volume packed
    (`test_the_catalogues_blob_refs_equal_what_the_volume_packed` pins
    this equality). Reading the device here instead, as round 1's fix
    did, re-decrypts every sealed volume ever written on every real
    pass forever — sealed volumes are never deleted (§3), so that cost
    only grows — and nothing between that read and `main()` catches a
    corrupt or missing OLD volume, so it would abort today's move for
    every kind
    (`test_a_corrupted_sealed_volume_does_not_stop_an_unrelated_move`
    pins that it no longer can)."""
    sealed = conn.execute(
        "SELECT volume_id FROM depository_volumes WHERE state = 'sealed'"
    ).fetchall()
    for v in sealed:
        volume_id = v["volume_id"]
        cat_rows = conn.execute(
            "SELECT id, blob_ref FROM depository_catalogue WHERE "
            "volume_id = ?", (volume_id,)).fetchall()
        ids = [r["id"] for r in cat_rows]
        packed_refs = sorted({r["blob_ref"] for r in cat_rows if r["blob_ref"]})
        _finish_sealed_volume(conn, volume_id, ids, packed_refs)


def _resume_incomplete_volumes(conn, device: "depository.DeviceDir") -> None:
    """§3's "it re-verifies any `building` or `written` volume from step 4
    onward, and rebuilds it under a new id if the volume is missing or
    fails." The rows a `building` or `written` volume would have carried
    never left `cold.signals` — step 7 is what removes them, and nothing
    before step 6 reaches it — so the ordinary candidate query already
    rebuilds them fresh, under a new id and sequence number, later in this
    same pass. What is left to do here is retire the abandoned attempt: its
    `depository_volumes` row and its device file, if either exists, so
    they do not sit forever as a zombie row the monthly check never reads
    (`check_volumes` only selects `state = 'sealed'`) and stale bytes
    counting against `full()`'s margin (reviewer, PR #391 round 1).

    The schema's CHECK on `state` has no fifth value to flip an abandoned
    row to instead of deleting it, and only a SEALED volume is one the
    Library never deletes from the device (§3) — a `building` or `written`
    one never finished becoming one."""
    incomplete = conn.execute(
        "SELECT volume_id FROM depository_volumes WHERE state IN "
        "('building', 'written')").fetchall()
    for v in incomplete:
        volume_id = v["volume_id"]
        conn.execute(
            "DELETE FROM depository_volumes WHERE volume_id = ?",
            (volume_id,))
        conn.commit()
        try:
            os.unlink(device.volume_path(volume_id))
        except OSError:
            pass


class KindMonthReport:
    def __init__(self, kind: str, month: str):
        self.kind = kind
        self.month = month
        self.moved = 0

    def line(self, *, dry_run: bool) -> str:
        verb = "would move" if dry_run else "moved"
        return (f"depository_tier: {self.kind} {self.month}: {verb} "
               f"{self.moved} signal(s) to the Depository")


def _move_kind_month(conn, device, key, depository_id, kind: str, month: str,
                     report: "KindMonthReport", *, dry_run: bool) -> None:
    """Mutates `report.moved` as each chunk actually completes, rather than
    returning a finished report, so a caller that catches `VolumeNotReady`
    partway through a multi-chunk kind/month still has an accurate count of
    the chunk(s) that sealed and moved before the one that failed
    (reviewer, PR #391 round 1, suggestion)."""
    rows = _candidate_rows(conn, kind, month)
    if not rows:
        return
    if dry_run:
        report.moved = len(rows)
        return
    seq = _next_seq(conn, kind, month)
    for chunk in _chunk_by_byte_cap(rows):
        volume_id = store.new_ulid()
        _process_volume(conn, device, key, depository_id, kind=kind,
                        month=month, seq=seq, volume_id=volume_id,
                        rows=chunk)
        report.moved += len(chunk)
        seq += 1


def move(conn, device, key, depository_id, *, dry_run: bool
        ) -> list[KindMonthReport]:
    """One pass: every eligible (kind, month), each at its own window,
    ordered by kind then month so the report is reproducible. Stops the
    whole pass, without raising, the first time a volume cannot be written
    (`VolumeNotReady`) — the device issue is the device's, not this one
    kind's, so there is nothing a later kind in the same run could do that
    this one could not."""
    if not dry_run:
        device.cleanup_stale_tmp_files()
        _resume_incomplete_volumes(conn, device)
        _resume_sealed_volumes(conn)
    reports = []
    for kind, window_days in sorted(vectors.DEPOSIT_WINDOW_DAYS.items()):
        cutoff = _cutoff(window_days)
        for month in _eligible_months(conn, kind, cutoff):
            if kind in vectors.THINNED_KINDS and not _month_is_thinned(
                    conn, kind, month):
                continue
            report = KindMonthReport(kind, month)
            try:
                _move_kind_month(conn, device, key, depository_id, kind,
                                 month, report, dry_run=dry_run)
            except VolumeNotReady as e:
                reports.append(report)
                if not dry_run:
                    _post_alert(e.state, f"the depository device is "
                               f"{e.state} — writing {kind} {month} "
                               f"stopped, nothing was written or deleted")
                return reports
            reports.append(report)
    return reports


# --- restore ---------------------------------------------------------------


def restore_volume(conn, device, key, volume_id: str, *, dry_run: bool) -> int:
    """`--restore <volume_id>`: the reverse of the move, for one volume
    (§3). Returns the row count restored (or that would be, on a dry run).

    Reads the row list from the VOLUME ITSELF, never from
    `depository_catalogue` — the catalogue is exactly what step 3 below
    deletes, so an interrupted restore that already cleared it must still
    be able to find its own rows again on the next run, and the volume's
    own `signals` table is the one place they are guaranteed to still be.
    """
    vrow = conn.execute(
        "SELECT * FROM depository_volumes WHERE volume_id = ?",
        (volume_id,)).fetchone()
    if vrow is None:
        raise ValueError(f"no such volume: {volume_id!r}")
    if vrow["state"] not in ("sealed", "restored"):
        raise ValueError(
            f"volume {volume_id!r} is in state {vrow['state']!r}, not "
            f"'sealed' or 'restored' — nothing to restore")

    ciphertext = device.read_volume(volume_id)
    if hashlib.sha256(ciphertext).hexdigest() != vrow["ciphertext_sha256"]:
        raise depository.DeviceReadBackMismatch(
            f"volume {volume_id!r} does not hash to its recorded ciphertext")
    plaintext = depository.decrypt_volume(ciphertext, key)
    depository.verify_volume(plaintext)
    if hashlib.sha256(plaintext).hexdigest() != vrow["plaintext_sha256"]:
        raise depository.VolumeCorrupt(
            f"volume {volume_id!r} decrypted to a plaintext that does not "
            f"match its recorded hash")

    vol_conn = sqlite3.connect(":memory:")
    vol_conn.row_factory = sqlite3.Row
    try:
        vol_conn.deserialize(plaintext)
        cols = ",".join(store.TWO_TIER_SIGNAL_COLUMNS)
        rows = vol_conn.execute(f"SELECT {cols} FROM signals").fetchall()
        blob_rows = vol_conn.execute("SELECT ref, content FROM blobs").fetchall()
    finally:
        vol_conn.close()

    if dry_run:
        return len(rows)

    # Step 1: blobs back first, write_blob's own content-addressed
    # short-circuit makes this idempotent on a resumed restore.
    for ref, content in blob_rows:
        blobs.write_blob(content)

    # Step 2: rows back to cold, skipping ids already there (a resumed
    # restore's own prior attempt, or a row the operator restored by hand).
    col_list = ",".join(f'"{c}"' for c in store.TWO_TIER_SIGNAL_COLUMNS)
    placeholders = ",".join("?" for _ in store.TWO_TIER_SIGNAL_COLUMNS)
    for r in rows:
        values = [r[c] for c in store.TWO_TIER_SIGNAL_COLUMNS]
        conn.execute(
            f"INSERT INTO cold.signals ({col_list}) SELECT {placeholders} "
            f"WHERE NOT EXISTS (SELECT 1 FROM cold.signals WHERE id = ?)",
            (*values, r["id"]))
    conn.commit()

    # Step 3: the registry and the catalogue, together, on main.
    _begin_immediate(conn)
    for r in rows:
        if r["dedup_key"]:
            conn.execute(
                "INSERT OR IGNORE INTO cold_dedup_keys (dedup_key, signal_id) "
                "VALUES (?, ?)", (r["dedup_key"], r["id"]))
    conn.execute(
        "DELETE FROM depository_catalogue WHERE volume_id = ?", (volume_id,))
    conn.execute(
        "UPDATE depository_volumes SET state = 'restored' WHERE "
        "volume_id = ?", (volume_id,))
    conn.commit()
    return len(rows)


# --- the monthly check ------------------------------------------------------


def check_volumes(conn, device, key) -> list[tuple[str, str]]:
    """`--check`: every sealed volume, re-verified end to end against the
    device (§3). Returns `[(volume_id, result)]`, `result` being `"ok"` or
    a bounded description of the first mismatch found."""
    sealed = conn.execute(
        "SELECT volume_id, ciphertext_sha256, plaintext_sha256 FROM "
        "depository_volumes WHERE state = 'sealed'").fetchall()
    results = []
    now = _now_iso()
    failed = []
    for v in sealed:
        volume_id = v["volume_id"]
        try:
            ciphertext = device.read_volume(volume_id)
            if hashlib.sha256(ciphertext).hexdigest() != v["ciphertext_sha256"]:
                raise depository.VolumeCorrupt(
                    "ciphertext does not match its recorded hash")
            plaintext = depository.decrypt_volume(ciphertext, key)
            depository.verify_volume(plaintext)
            if hashlib.sha256(plaintext).hexdigest() != v["plaintext_sha256"]:
                raise depository.VolumeCorrupt(
                    "plaintext does not match its recorded hash")
            result = "ok"
        except (OSError, depository.VolumeFormatError, depository.InvalidTag,
               depository.VolumeCorrupt) as exc:
            result = f"{type(exc).__name__}: {exc}"
            failed.append(volume_id)
        conn.execute(
            "UPDATE depository_volumes SET last_checked_at = ?, "
            "last_check_result = ? WHERE volume_id = ?",
            (now, result, volume_id))
        conn.commit()
        results.append((volume_id, result))
    if failed:
        _post_alert("check-failed",
                   f"the monthly check found {len(failed)} failing "
                   f"volume(s): {', '.join(sorted(failed))}")
    return results


# --- alerts ------------------------------------------------------------------


def _alert_dedup_key(state: str, now: _dt.datetime) -> str:
    """One alert per state per UTC calendar day (archives-depository.md
    §3: "dedup_key = depository-<state>-<UTC date>"), the same shape
    `bin/cert_expiry_check.py`'s own `alert_dedup_key` uses."""
    return f"depository-{state}-{now.date().isoformat()}"


def _post_alert(state: str, detail: str) -> None:
    now = _dt.datetime.now(_dt.timezone.utc)
    row = {
        "id": f"sig_{store.new_ulid()}",
        "source": ALERT_SOURCE,
        "kind": ALERT_KIND,
        "actor": ALERT_SOURCE,
        "ingested_by": ALERT_SOURCE,
        "acting_human": None,
        "product": ALERT_PRODUCT,
        "stream": ALERT_STREAM,
        "body": store.clip(detail, store.MAX_TEXT),
        "refs": json.dumps({}),
        "meta": json.dumps({}),
        "privacy_class": "internal",
        "dedup_key": _alert_dedup_key(state, now),
        "produced_at": store.parse_timestamp(now.isoformat()),
    }
    try:
        store.insert_signal(row, lambda _ex: True)
    except store.WritesDisabled as e:
        print(f"depository_tier: alert for state {state!r} not recorded: "
             f"{e}", file=sys.stderr)


# --- device setup, resolved once per run ------------------------------------


def _lookup_depository_id(conn, device: "depository.DeviceDir") -> str | None:
    """`depository_state`'s own `depository_id`, or — when nothing is
    recorded yet — whatever the device's own marker currently names.
    Read-only: safe on the read-only connection a dry run opens. Returns
    `None` when neither names one — an unreachable or not-yet-initialised
    device."""
    row = conn.execute(
        "SELECT value FROM depository_state WHERE key = ?",
        (store.DEPOSITORY_ID_STATE_KEY,)).fetchone()
    if row is not None:
        return row["value"]
    return device.marker_id()


def _ensure_depository_id(conn, device: "depository.DeviceDir") -> str | None:
    """`_lookup_depository_id`, additionally REGISTERING the device's
    marker into `depository_state` on this process's first run if nothing
    is recorded yet (archives-depository.md §3: "the mover ... registers
    it on its first run"). Writes, so only ever called on a real run's
    writable connection."""
    row = conn.execute(
        "SELECT value FROM depository_state WHERE key = ?",
        (store.DEPOSITORY_ID_STATE_KEY,)).fetchone()
    if row is not None:
        return row["value"]
    marker_id = device.marker_id()
    if marker_id is None:
        return None
    conn.execute(
        "INSERT INTO depository_state (key, value) VALUES (?, ?)",
        (store.DEPOSITORY_ID_STATE_KEY, marker_id))
    conn.commit()
    return marker_id


def run_move(*, dry_run: bool) -> int:
    env = store._depository_env()
    if env is None:
        print("depository_tier: the Archives Depository is not configured "
             "— nothing to do")
        return 0
    device_dir, key_file, _cache_dir, _cache_bytes = env
    device = depository.DeviceDir(device_dir)
    conn = store.connect() if dry_run else store.connect_rw()
    try:
        store.attach_cold(conn, readonly=dry_run)
        depository_id = (_lookup_depository_id(conn, device) if dry_run
                         else _ensure_depository_id(conn, device))
        if depository_id is None or not device.reachable(depository_id):
            print("depository_tier: the depository device is unreachable "
                 "— nothing moved")
            if not dry_run:
                _post_alert("unreachable",
                           "the depository device is unreachable — no "
                           "signal was moved or deleted")
            return 0
        key = depository.load_key(key_file)
        for report in move(conn, device, key, depository_id, dry_run=dry_run):
            print(report.line(dry_run=dry_run))
        return 0
    finally:
        conn.close()


def run_restore(volume_id: str, *, dry_run: bool) -> int:
    env = store._depository_env()
    if env is None:
        print("depository_tier: the Archives Depository is not configured "
             "— nothing to do", file=sys.stderr)
        return 1
    device_dir, key_file, _cache_dir, _cache_bytes = env
    device = depository.DeviceDir(device_dir)
    key = depository.load_key(key_file)
    conn = store.connect() if dry_run else store.connect_rw()
    try:
        store.attach_cold(conn, readonly=dry_run)
        n = restore_volume(conn, device, key, volume_id, dry_run=dry_run)
        verb = "would restore" if dry_run else "restored"
        print(f"depository_tier: {verb} {n} signal(s) from {volume_id} to cold")
        return 0
    finally:
        conn.close()


def run_check() -> int:
    env = store._depository_env()
    if env is None:
        print("depository_tier: the Archives Depository is not configured "
             "— nothing to do")
        return 0
    device_dir, key_file, _cache_dir, _cache_bytes = env
    device = depository.DeviceDir(device_dir)
    conn = store.connect_rw()
    try:
        # The same reachability gate `run_move` applies before touching
        # anything — without it, an ordinary unmounted device day has
        # EVERY sealed volume's own `device.read_volume()` raise
        # `FileNotFoundError`, each reported as that one volume
        # individually failing its own integrity check, rather than the
        # single accurate "device unreachable" this posts instead
        # (reviewer, PR #391 round 1). `run_restore` has no such loop —
        # it names one volume an operator already chose, so the same
        # `FileNotFoundError` there is an ordinary, correctly-scoped
        # answer about that one volume.
        depository_id = _lookup_depository_id(conn, device)
        if depository_id is None or not device.reachable(depository_id):
            print("depository_tier: the depository device is unreachable "
                 "— nothing checked")
            _post_alert("unreachable",
                       "the depository device is unreachable — the "
                       "monthly check did not run")
            return 0
        key = depository.load_key(key_file)
        results = check_volumes(conn, device, key)
        failed = 0
        for volume_id, result in results:
            print(f"depository_tier: {volume_id}: {result}")
            if result != "ok":
                failed += 1
        print(f"depository_tier: checked {len(results)} volume(s), "
             f"{failed} failing")
        return 0
    finally:
        conn.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="report what would move or restore without "
                             "writing")
    parser.add_argument("--restore", metavar="VOLUME_ID", default=None,
                        help="return every row of VOLUME_ID to cold")
    parser.add_argument("--check", action="store_true",
                        help="re-verify every sealed volume against the "
                             "device")
    raw_args = sys.argv[1:] if argv is None else list(argv)
    args = parser.parse_args(argv)
    # Runs this pass as LIBRARY_DB's own owner when that differs from the
    # invoking user (company/decisions/0025 point 5) — a no-op on the
    # single-account install, where it always already is.
    try:
        switched = store_owner.reexec_as_db_owner(
            store.DB_PATH, os.path.abspath(__file__), raw_args)
    except store_owner.OwnerSwitchRefused as ex:
        print(f"depository_tier: {ex}", file=sys.stderr)
        return 1
    if switched is not None:
        return switched
    if args.check:
        return run_check()
    if args.restore:
        return run_restore(args.restore, dry_run=args.dry_run)
    return run_move(dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
