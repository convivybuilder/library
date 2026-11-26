"""depository.py — the Archives Depository's volume format, key custody,
device directory and local cache (library/specs/archives-depository.md §2,
CQ·275 slice 2)."""
from __future__ import annotations

import hashlib
import json
import lzma
import os
import sqlite3
from pathlib import Path

import pytest

import depository
import store

BODY_MARKER = "body-for-row-{}-marker-9f3a7c2b1d"


def _row(i: int, *, blob_ref: str | None = None) -> dict:
    return {
        "id": f"sig_{i:03d}deadbeefdeadbeefdeadbeefd",
        "source": "test",
        "kind": "changelog",
        "actor": "someone",
        "ingested_by": "agentctl",
        "product": "library",
        "stream": None,
        "body": BODY_MARKER.format(i),
        "refs": "[]",
        "meta": json.dumps({"blob_ref": blob_ref} if blob_ref else {}),
        "privacy_class": "internal",
        "dedup_key": f"dk-{i}",
        "produced_at": "2027-03-01 00:00:00",
        "acting_human": None,
        "ingested_at": "2027-03-01 00:00:00",
        "embedded_at": None,
    }


def _blob(content: bytes) -> tuple[str, bytes]:
    return hashlib.sha256(content).hexdigest(), content


# --- build_volume / row_sha256 / verify_volume --------------------------


def test_row_sha256_is_a_hash_of_the_compact_json_array_of_column_values():
    row = _row(1)
    expected = hashlib.sha256(json.dumps(
        [row.get(c) for c in store.TWO_TIER_SIGNAL_COLUMNS],
        separators=(",", ":"), ensure_ascii=True).encode("utf-8")).hexdigest()
    assert depository.row_sha256(row) == expected


def test_build_volume_round_trips_rows_and_blobs():
    rows = [_row(1), _row(2)]
    ref, content = _blob(b"some blob content")
    plaintext = depository.build_volume(
        rows, {ref: content}, kind="changelog", month="2027-03", seq=1,
        alembic_revision="0a2c5874e56c")

    depository.verify_volume(plaintext)  # raises on any mismatch

    conn = sqlite3.connect(":memory:")
    try:
        conn.deserialize(plaintext)
        cols = ", ".join(f'"{c}"' for c in store.TWO_TIER_SIGNAL_COLUMNS)
        got_rows = conn.execute(
            f"SELECT {cols}, row_sha256 FROM signals ORDER BY id").fetchall()
        assert len(got_rows) == 2
        for i, got in enumerate(got_rows, start=1):
            *values, sha = got
            row = dict(zip(store.TWO_TIER_SIGNAL_COLUMNS, values))
            assert row["id"] == _row(i)["id"]
            assert sha == depository.row_sha256(row)
        got_blob = conn.execute(
            "SELECT ref, content FROM blobs").fetchone()
        assert got_blob == (ref, content)
        meta = dict(conn.execute("SELECT key, value FROM volume"))
        assert meta["kind"] == "changelog"
        assert meta["month"] == "2027-03"
        assert meta["seq"] == "1"
        assert meta["alembic_revision"] == "0a2c5874e56c"
    finally:
        conn.close()


def test_build_volume_refuses_a_blob_whose_content_does_not_match_its_ref():
    rows = [_row(1)]
    with pytest.raises(depository.VolumeCorrupt):
        depository.build_volume(
            rows, {"not-the-real-hash": b"content"}, kind="changelog",
            month="2027-03", seq=1, alembic_revision="0a2c5874e56c")


def test_verify_volume_raises_on_a_tampered_row_hash():
    plaintext = depository.build_volume(
        [_row(1)], {}, kind="changelog", month="2027-03", seq=1,
        alembic_revision="0a2c5874e56c")
    conn = sqlite3.connect(":memory:")
    try:
        conn.deserialize(plaintext)
        conn.execute("UPDATE signals SET row_sha256 = 'tampered'")
        conn.commit()
        tampered = conn.serialize()
    finally:
        conn.close()
    with pytest.raises(depository.VolumeCorrupt):
        depository.verify_volume(tampered)


# --- encrypt_volume / decrypt_volume -------------------------------------


def test_the_full_round_trip_of_rows_and_blobs_through_encryption():
    ref, content = _blob(b"encrypted blob content")
    rows = [_row(1, blob_ref=ref), _row(2)]
    plaintext = depository.build_volume(
        rows, {ref: content}, kind="changelog", month="2027-03", seq=1,
        alembic_revision="0a2c5874e56c")
    master_key = os.urandom(32)
    volume_id = store.new_ulid()

    ciphertext = depository.encrypt_volume(plaintext, master_key, volume_id)
    decrypted = depository.decrypt_volume(ciphertext, master_key)

    assert decrypted == plaintext
    depository.verify_volume(decrypted)


def test_a_wrong_key_raises_invalid_tag():
    plaintext = depository.build_volume(
        [_row(1)], {}, kind="changelog", month="2027-03", seq=1,
        alembic_revision="0a2c5874e56c")
    master_key = os.urandom(32)
    wrong_key = os.urandom(32)
    volume_id = store.new_ulid()
    ciphertext = depository.encrypt_volume(plaintext, master_key, volume_id)
    with pytest.raises(depository.InvalidTag):
        depository.decrypt_volume(ciphertext, wrong_key)


def test_a_flipped_ciphertext_byte_raises_invalid_tag():
    plaintext = depository.build_volume(
        [_row(1)], {}, kind="changelog", month="2027-03", seq=1,
        alembic_revision="0a2c5874e56c")
    master_key = os.urandom(32)
    volume_id = store.new_ulid()
    ciphertext = bytearray(depository.encrypt_volume(plaintext, master_key, volume_id))
    ciphertext[-1] ^= 0xFF
    with pytest.raises(depository.InvalidTag):
        depository.decrypt_volume(bytes(ciphertext), master_key)


def test_the_device_file_contains_no_sqlite_or_lzma_magic_or_any_rows_body(tmp_path):
    rows = [_row(1)]
    plaintext = depository.build_volume(
        rows, {}, kind="changelog", month="2027-03", seq=1,
        alembic_revision="0a2c5874e56c")
    master_key = os.urandom(32)
    volume_id = store.new_ulid()
    ciphertext = depository.encrypt_volume(plaintext, master_key, volume_id)

    device = depository.DeviceDir(tmp_path)
    device.write_volume(volume_id, ciphertext)
    on_disk = device.volume_path(volume_id).read_bytes()

    lzma_magic = lzma.compress(b"")[:6]
    assert b"SQLite format 3" not in on_disk
    assert lzma_magic not in on_disk
    assert BODY_MARKER.format(1).encode("ascii") not in on_disk


# --- load_key ---------------------------------------------------------


def test_load_key_reads_a_well_formed_key(tmp_path):
    path = tmp_path / "depository.key"
    key = os.urandom(32)
    path.write_bytes(key)
    path.chmod(0o600)
    assert depository.load_key(path) == key


def test_load_key_refuses_a_mode_wider_than_0600(tmp_path):
    path = tmp_path / "depository.key"
    path.write_bytes(os.urandom(32))
    path.chmod(0o644)
    with pytest.raises(depository.KeyRefused):
        depository.load_key(path)


def test_load_key_refuses_an_owner_other_than_the_current_account(tmp_path, monkeypatch):
    path = tmp_path / "depository.key"
    path.write_bytes(os.urandom(32))
    path.chmod(0o600)
    real_stat = os.stat

    def fake_stat(p, *a, **kw):
        st = real_stat(p, *a, **kw)
        if Path(p) == path:
            return os.stat_result((
                st.st_mode, st.st_ino, st.st_dev, st.st_nlink,
                999999, st.st_gid, st.st_size, st.st_atime,
                st.st_mtime, st.st_ctime))
        return st

    monkeypatch.setattr(os, "stat", fake_stat)
    with pytest.raises(depository.KeyRefused):
        depository.load_key(path)


# --- DeviceDir -----------------------------------------------------------


def test_device_dir_reachable_checks_the_markers_own_id(tmp_path):
    device = depository.DeviceDir(tmp_path)
    assert device.reachable("dep-1") is False
    assert device.write_marker("dep-1") is True
    assert device.reachable("dep-1") is True
    assert device.reachable("some-other-id") is False


def test_device_dir_write_marker_is_idempotent(tmp_path):
    device = depository.DeviceDir(tmp_path)
    assert device.write_marker("dep-1") is True
    assert device.write_marker("dep-2") is False
    assert device.reachable("dep-1") is True


def test_device_dir_marker_id_reads_what_write_marker_wrote(tmp_path):
    device = depository.DeviceDir(tmp_path)
    assert device.marker_id() is None
    device.write_marker("dep-1")
    assert device.marker_id() == "dep-1"


def test_device_dir_marker_id_is_none_for_an_unmounted_directory(tmp_path):
    device = depository.DeviceDir(tmp_path / "no-such-device")
    assert device.marker_id() is None


def test_device_dir_full_checks_free_space_against_the_margin(tmp_path, monkeypatch):
    device = depository.DeviceDir(tmp_path)
    usage = type("Usage", (), {"total": 1000, "used": 0, "free": 1000})()
    monkeypatch.setattr(depository.shutil, "disk_usage", lambda _p: usage)
    assert device.full(900) is False
    assert device.full(1000) is True


def test_device_dir_write_volume_round_trips_and_reads_back(tmp_path):
    device = depository.DeviceDir(tmp_path)
    data = b"some ciphertext bytes" * 10
    dest = device.write_volume("vol123", data)
    assert dest == device.volume_path("vol123")
    assert device.read_volume("vol123") == data
    assert not (tmp_path / ".vol123.ldv.tmp").exists()


def test_device_dir_write_volume_unlinks_its_tmp_file_on_a_real_failure(
        tmp_path, monkeypatch):
    """Security-reviewer, PR #391 round 1: an ENOSPC or dropped-share
    failure this process lives to catch — `os.fsync` raising, here — must
    not leave the tmp file it already wrote for real."""
    device = depository.DeviceDir(tmp_path)
    tmp_path_for_volume = device._tmp_path("vol_fail")

    def _raise(fd):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(os, "fsync", _raise)

    with pytest.raises(OSError):
        device.write_volume("vol_fail", b"real bytes written before fsync fails")
    assert not tmp_path_for_volume.exists()
    assert not device.volume_path("vol_fail").exists()


def test_device_dir_cleanup_stale_tmp_files_removes_only_tmp_files(tmp_path):
    """archives-depository.md §3, "what the next run does": "it deletes
    temporary files" — exactly `.<volume_id>.ldv.tmp`, never a sealed
    `.ldv` file or anything else in the directory."""
    device = depository.DeviceDir(tmp_path)
    (tmp_path / ".vol_a.ldv.tmp").write_bytes(b"fragment a")
    (tmp_path / ".vol_b.ldv.tmp").write_bytes(b"fragment b")
    device.write_marker("some-depository-id")
    device.write_volume("vol_sealed", b"a real sealed volume's bytes")

    removed = device.cleanup_stale_tmp_files()

    assert removed == 2
    assert not (tmp_path / ".vol_a.ldv.tmp").exists()
    assert not (tmp_path / ".vol_b.ldv.tmp").exists()
    assert device.marker_path().exists()
    assert device.volume_path("vol_sealed").exists()


# --- VolumeCache ---------------------------------------------------------


def test_cache_put_then_get_round_trips(tmp_path):
    cache = depository.VolumeCache(tmp_path / "cache", max_bytes=10_000)
    data = b"plaintext volume bytes"
    sha = hashlib.sha256(data).hexdigest()
    cache.put("vol1", data, sha)
    assert cache.get("vol1") == data


def test_cache_refuses_a_file_that_fails_its_hash(tmp_path):
    cache = depository.VolumeCache(tmp_path / "cache", max_bytes=10_000)
    with pytest.raises(depository.CacheCorrupt):
        cache.put("vol1", b"plaintext", "0" * 64)
    assert cache.get("vol1") is None


def _stamp(cache, volume_id: str, when: float) -> None:
    """Sets an entry's mtime explicitly, so eviction order in a test does
    not depend on how much real wall-clock time elapsed between two
    `put`/`get` calls — a gap that can be smaller than the filesystem's own
    mtime resolution."""
    os.utime(cache._entry_path(volume_id), (when, when))


def test_cache_evicts_the_least_recently_used_to_stay_under_its_cap(tmp_path):
    # Each volume is 20 bytes; a cap of 45 fits two at once but not three,
    # so the third `put` must evict exactly one.
    cache = depository.VolumeCache(tmp_path / "cache", max_bytes=45)
    for i in range(1, 4):
        data = f"vol-{i}-data".encode("ascii") * 2
        cache.put(f"vol{i}", data, hashlib.sha256(data).hexdigest())
        _stamp(cache, f"vol{i}", 1_000_000_000 + i * 100)

    assert cache.total_bytes() <= 45
    # vol1 has the oldest mtime, stamped before vol2's or vol3's; it's gone.
    assert cache.get("vol1") is None
    # vol2 and vol3 both fit under the cap; neither was evicted.
    assert cache.get("vol2") is not None
    assert cache.get("vol3") is not None


def test_cache_get_touches_mtime_so_a_recent_read_survives_eviction(tmp_path):
    cache = depository.VolumeCache(tmp_path / "cache", max_bytes=45)
    data1 = b"vol-1-data" * 2
    data2 = b"vol-2-data" * 2
    cache.put("vol1", data1, hashlib.sha256(data1).hexdigest())
    _stamp(cache, "vol1", 1_000_000_100)
    cache.put("vol2", data2, hashlib.sha256(data2).hexdigest())
    _stamp(cache, "vol2", 1_000_000_200)
    # Touches vol1's mtime to the real current time, far past either
    # stamp above, so it is now the more recently used of the two.
    cache.get("vol1")

    data3 = b"vol-3-data" * 2
    cache.put("vol3", data3, hashlib.sha256(data3).hexdigest())

    assert cache.get("vol2") is None
    assert cache.get("vol1") is not None
    assert cache.get("vol3") is not None


# --- device_dir_setting: where the device is -------------------------------


def test_device_dir_setting_reads_the_direct_variable_first(tmp_path):
    setting = tmp_path / "depository-dir"
    setting.write_text("/from/the/file\n", encoding="utf-8")
    assert depository.device_dir_setting({
        "LIBRARY_DEPOSITORY_DIR": "/direct",
        "LIBRARY_DEPOSITORY_DIR_FILE": str(setting),
    }) == "/direct"


def test_device_dir_setting_reads_the_first_line_of_the_setting_file(tmp_path):
    setting = tmp_path / "depository-dir"
    setting.write_text("  /mnt/device  \n# ignored\n", encoding="utf-8")
    assert depository.device_dir_setting(
        {"LIBRARY_DEPOSITORY_DIR_FILE": str(setting)}) == "/mnt/device"


@pytest.mark.parametrize("contents", [None, "", "   \n\n"])
def test_a_missing_or_blank_setting_file_reads_as_unconfigured(tmp_path, contents):
    setting = tmp_path / "depository-dir"
    if contents is not None:
        setting.write_text(contents, encoding="utf-8")
    assert depository.device_dir_setting(
        {"LIBRARY_DEPOSITORY_DIR_FILE": str(setting)}) is None


def test_an_unreadable_setting_file_reads_as_unconfigured_rather_than_raising(tmp_path):
    """/health's depository check calls this outside its own try block."""
    setting = tmp_path / "depository-dir"
    setting.mkdir()  # a directory: read_text raises IsADirectoryError
    assert depository.device_dir_setting(
        {"LIBRARY_DEPOSITORY_DIR_FILE": str(setting)}) is None


def test_neither_variable_reads_as_unconfigured():
    assert depository.device_dir_setting({}) is None


def test_store_depository_env_takes_the_device_from_the_setting_file(tmp_path, monkeypatch):
    setting = tmp_path / "depository-dir"
    setting.write_text(f"{tmp_path / 'device'}\n", encoding="utf-8")
    monkeypatch.delenv("LIBRARY_DEPOSITORY_DIR", raising=False)
    monkeypatch.setenv("LIBRARY_DEPOSITORY_DIR_FILE", str(setting))
    monkeypatch.setenv("LIBRARY_DEPOSITORY_KEY_FILE", str(tmp_path / "key"))
    monkeypatch.setenv("LIBRARY_DEPOSITORY_CACHE_DIR", str(tmp_path / "cache"))
    env = store._depository_env()
    assert env is not None
    assert env[0] == tmp_path / "device"
