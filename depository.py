"""depository — the Archives Depository's volume format, key custody, device
directory and local cache (library/specs/archives-depository.md §2, slice 2).

**A volume is built, encrypted and decrypted as bytes, never as a file this
module opens itself.** `build_volume` returns an in-memory SQLite file's
serialized bytes (`sqlite3.Connection.serialize`/`deserialize`, stdlib since
3.11); `encrypt_volume` and `decrypt_volume` operate on bytes in and bytes
out. Writing those bytes to the device and reading them back is `DeviceDir`'s
job; caching a decrypted volume locally is `VolumeCache`'s. Keeping the three
concerns separate is what lets a round trip be tested with no filesystem at
all, and the device/cache behaviour be tested with no SQLite or crypto in the
fixture.

**This module does not import `store` at the top level.** `store` resolves
`LIBRARY_DB` at import and refuses when it is unset
(archives-depository.md's catch 4 and `store.resolve_db`'s own docstring) —
a refusal with nothing to do with the depository's key or device. Only
`build_volume`, `row_sha256` and `verify_volume` need `store.
TWO_TIER_SIGNAL_COLUMNS`, so only they import it, lazily, the same seam
`init_cold.py`'s `_main_signals_ddl` uses for the identical reason. `init_
depository.py` never touches a row, so it can create the key and the device
marker with no database configured at all.

**The volume format** (archives-depository.md §2, Handoff): `lzma`, then
AES-256-GCM. Each volume gets its own key, HKDF-SHA256 of the master key
with salt = the volume id and info = `library-depository-v1`. A 96-bit
random nonce. A plaintext header — magic, format version, volume id, key id,
nonce — is bound to the ciphertext as associated data, so a changed header
byte fails the same GCM tag check a changed ciphertext byte does. The key id
is the first 8 bytes of HMAC-SHA256 of the MASTER key over a fixed label —
it names which master key encrypted a volume without revealing it, and
unlike the nonce it does not vary per volume.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import lzma
import os
import shutil
import sqlite3
import stat
from pathlib import Path
from typing import Mapping, Sequence

from cryptography.exceptions import InvalidTag  # noqa: F401  (re-exported for callers)
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

import store_owner

# --- where the device is -----------------------------------------------


def device_dir_setting(environ: Mapping[str, str] | None = None) -> str | None:
    """The device directory this machine names, or `None` when it names
    none ("unconfigured" to every caller).

    `LIBRARY_DEPOSITORY_DIR` wins when it is set and non-empty. Otherwise
    `LIBRARY_DEPOSITORY_DIR_FILE` may name a one-line file holding the
    path. The shipped plists set only the file variable, a home-relative
    path, because the device's mount path belongs to one machine and a
    checked-in template is the same file on every machine. A file that is
    missing, unreadable or blank reads as unconfigured rather than
    raising: `/health`'s depository check calls this outside its own
    try block, and that check must never fail (`app.py`
    `_compute_depository_state`)."""
    env = os.environ if environ is None else environ
    direct = env.get("LIBRARY_DEPOSITORY_DIR")
    if direct:
        return direct
    setting_file = env.get("LIBRARY_DEPOSITORY_DIR_FILE")
    if not setting_file:
        return None
    try:
        text = Path(setting_file).expanduser().read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    lines = text.strip().splitlines()
    value = lines[0].strip() if lines else ""
    return value or None


# --- the volume format -------------------------------------------------

MAGIC = b"LDV1"
FORMAT_VERSION = 1
NONCE_BYTES = 12
KEY_ID_BYTES = 8
VOLUME_ID_BYTES = 26  # a ULID's own length (store.new_ulid)
HKDF_INFO = b"library-depository-v1"
# A fixed label, never a secret and never written to disk itself — only
# HMAC-SHA256(master_key, this)[:8] is. Changing it would change every
# volume's key id without changing what it protects, so it is version-less
# the same way `HKDF_INFO` is: a new meaning gets a new label and a new
# format version, not a mutation of this one.
KEY_ID_LABEL = b"library-depository-key-id-v1"

HEADER_LEN = len(MAGIC) + 1 + VOLUME_ID_BYTES + KEY_ID_BYTES + NONCE_BYTES

# The plan's caps (archives-depository.md §2, Handoff). `MAX_VOLUME_PLAINTEXT_
# BYTES` is enforced by the mover that decides how many rows go in one volume
# (slice 5's `depository_tier.py`), not by `build_volume` itself — this module
# builds whatever volume it is asked to and leaves the splitting decision to
# its caller, the same way `blobs.write_blob` enforces no per-call size cap of
# its own.
MAX_VOLUME_PLAINTEXT_BYTES = 256 * 1024 * 1024
DEFAULT_CACHE_BYTES = 1 * 1024 * 1024 * 1024
DEVICE_FULL_MARGIN = 1.10


class VolumeFormatError(ValueError):
    """A volume id, header or stored value is not shaped the way this
    format requires."""


def _check_volume_id(volume_id: str) -> bytes:
    encoded = volume_id.encode("ascii")
    if len(encoded) != VOLUME_ID_BYTES:
        raise VolumeFormatError(
            f"volume id {volume_id!r} is {len(encoded)} byte(s), not the "
            f"{VOLUME_ID_BYTES} this format's header reserves for it "
            f"(store.new_ulid()'s own length).")
    return encoded


def derive_volume_key(master_key: bytes, volume_id: str) -> bytes:
    """The AES-256-GCM key for one volume: HKDF-SHA256 of the master key,
    salted with the volume's own id (archives-depository.md §2) — so no two
    volumes share a key, and losing one volume's plaintext never helps
    recover another's."""
    _check_volume_id(volume_id)
    hkdf = HKDF(algorithm=hashes.SHA256(), length=32,
                salt=volume_id.encode("ascii"), info=HKDF_INFO)
    return hkdf.derive(master_key)


def key_id_for(master_key: bytes) -> bytes:
    """The 8-byte id a volume's header carries for the master key that
    encrypted it — HMAC-SHA256 of the master key over a fixed label, never
    the key itself (archives-depository.md §2)."""
    return hmac.new(master_key, KEY_ID_LABEL, hashlib.sha256).digest()[:KEY_ID_BYTES]


def _pack_header(volume_id: str, key_id: bytes, nonce: bytes) -> bytes:
    volume_id_bytes = _check_volume_id(volume_id)
    if len(key_id) != KEY_ID_BYTES:
        raise VolumeFormatError(f"key id is {len(key_id)} byte(s), not {KEY_ID_BYTES}")
    if len(nonce) != NONCE_BYTES:
        raise VolumeFormatError(f"nonce is {len(nonce)} byte(s), not {NONCE_BYTES}")
    return (MAGIC + bytes([FORMAT_VERSION]) + volume_id_bytes + key_id + nonce)


class VolumeHeader:
    __slots__ = ("format_version", "volume_id", "key_id", "nonce")

    def __init__(self, format_version: int, volume_id: str, key_id: bytes, nonce: bytes):
        self.format_version = format_version
        self.volume_id = volume_id
        self.key_id = key_id
        self.nonce = nonce


def parse_header(data: bytes) -> VolumeHeader:
    """The header of a volume file — never the plaintext, which stays
    encrypted until `decrypt_volume` checks the GCM tag. Used to find a
    volume's key id and id without decrypting it."""
    if len(data) < HEADER_LEN:
        raise VolumeFormatError(
            f"{len(data)} byte(s) is shorter than this format's "
            f"{HEADER_LEN}-byte header")
    raw = data[:HEADER_LEN]
    magic = raw[:len(MAGIC)]
    if magic != MAGIC:
        raise VolumeFormatError(f"{magic!r} is not this format's magic {MAGIC!r}")
    offset = len(MAGIC)
    format_version = raw[offset]
    offset += 1
    volume_id = raw[offset:offset + VOLUME_ID_BYTES].decode("ascii")
    offset += VOLUME_ID_BYTES
    key_id = raw[offset:offset + KEY_ID_BYTES]
    offset += KEY_ID_BYTES
    nonce = raw[offset:offset + NONCE_BYTES]
    return VolumeHeader(format_version, volume_id, key_id, nonce)


def encrypt_volume(plaintext: bytes, master_key: bytes, volume_id: str) -> bytes:
    """`lzma`-compresses `plaintext`, then AES-256-GCM-encrypts it under a
    key derived for `volume_id` alone, with a fresh random nonce. Returns
    the header followed by the ciphertext (GCM's own appended tag included)
    — exactly what `DeviceDir.write_volume` writes to the device."""
    compressed = lzma.compress(plaintext)
    nonce = os.urandom(NONCE_BYTES)
    key_id = key_id_for(master_key)
    header = _pack_header(volume_id, key_id, nonce)
    volume_key = derive_volume_key(master_key, volume_id)
    ciphertext = AESGCM(volume_key).encrypt(nonce, compressed, header)
    return header + ciphertext


def decrypt_volume(data: bytes, master_key: bytes) -> bytes:
    """The inverse of `encrypt_volume`. Raises `cryptography.exceptions.
    InvalidTag` for a wrong `master_key` or any changed byte of the header
    or ciphertext — GCM's tag check covers both, because the header is
    bound in as associated data rather than merely stored alongside it."""
    header = parse_header(data)
    ciphertext = data[HEADER_LEN:]
    volume_key = derive_volume_key(master_key, header.volume_id)
    compressed = AESGCM(volume_key).decrypt(header.nonce, ciphertext, data[:HEADER_LEN])
    return lzma.decompress(compressed)


# --- building and verifying a volume's own content ----------------------


def row_sha256(row: Mapping[str, object]) -> str:
    """SHA-256 hex digest of the compact JSON array of `row`'s
    `store.TWO_TIER_SIGNAL_COLUMNS` values, in that fixed order
    (archives-depository.md §2, Handoff). A row missing a column reads as
    `None` there, the same way a `SELECT` of a nullable column would."""
    import store

    values = [row.get(c) for c in store.TWO_TIER_SIGNAL_COLUMNS]
    encoded = json.dumps(values, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class VolumeCorrupt(RuntimeError):
    """A volume's own stored hash does not match its own content: a row's
    `row_sha256` against its column values, or a blob's content against the
    `ref` it is stored under."""


def build_volume(rows: Sequence[Mapping[str, object]], blobs: Mapping[str, bytes],
                  *, kind: str, month: str, seq: int, alembic_revision: str) -> bytes:
    """Builds one volume's plaintext SQLite file and returns its serialized
    bytes (archives-depository.md §2, §3 step 2): a `signals` table holding
    `store.TWO_TIER_SIGNAL_COLUMNS` plus a freshly computed `row_sha256`
    for each row, a `blobs` table of `(ref, content)`, and a `volume`
    key-value table naming the format version, kind, month, sequence
    number, column list and the alembic revision this was built at.

    `row_sha256` is computed here from `rows`' own values, never trusted
    from a caller-supplied column — the same reason `blobs.write_blob`
    derives a blob's ref from its own content rather than accepting one.
    A blob whose content does not hash to its own key is refused before
    anything is written, so a mismatched pair can never reach the device.
    """
    import store

    conn = sqlite3.connect(":memory:")
    try:
        cols_ddl = ", ".join(f'"{c}" TEXT' for c in store.TWO_TIER_SIGNAL_COLUMNS)
        conn.execute(f"CREATE TABLE signals ({cols_ddl}, row_sha256 TEXT NOT NULL)")
        conn.execute("CREATE TABLE blobs (ref TEXT PRIMARY KEY, content BLOB NOT NULL)")
        conn.execute("CREATE TABLE volume (key TEXT PRIMARY KEY, value TEXT)")

        col_names = ", ".join(f'"{c}"' for c in store.TWO_TIER_SIGNAL_COLUMNS)
        placeholders = ", ".join("?" for _ in store.TWO_TIER_SIGNAL_COLUMNS)
        insert_sql = (f"INSERT INTO signals ({col_names}, row_sha256) "
                      f"VALUES ({placeholders}, ?)")
        for row in rows:
            values = [row.get(c) for c in store.TWO_TIER_SIGNAL_COLUMNS]
            conn.execute(insert_sql, (*values, row_sha256(row)))

        for ref, content in blobs.items():
            computed = hashlib.sha256(content).hexdigest()
            if computed != ref:
                raise VolumeCorrupt(
                    f"blob {ref!r} does not hash to its own ref "
                    f"(computed {computed!r}) — refusing to build a volume "
                    f"carrying a mismatched blob")
            conn.execute("INSERT INTO blobs (ref, content) VALUES (?, ?)", (ref, content))

        meta = {
            "format_version": str(FORMAT_VERSION),
            "kind": kind,
            "month": month,
            "seq": str(seq),
            "columns": json.dumps(list(store.TWO_TIER_SIGNAL_COLUMNS)),
            "alembic_revision": alembic_revision,
        }
        conn.executemany("INSERT INTO volume (key, value) VALUES (?, ?)", list(meta.items()))
        conn.commit()
        return conn.serialize()
    finally:
        conn.close()


def verify_volume(plaintext: bytes) -> None:
    """Opens a volume's plaintext bytes and confirms every `signals` row's
    stored `row_sha256` matches a fresh hash of its own column values, and
    every `blobs` row's content matches its own `ref`. Raises
    `VolumeCorrupt` naming the first mismatch; returns nothing on success.

    This is the self-check `build_volume`'s own caller runs before
    encrypting (archives-depository.md §3 step 2) and the monthly check
    runs again after decrypting a volume fetched back from the device —
    it never reads anything outside the volume itself, so it catches a
    corrupted row even with no access to the source it came from.
    """
    import store

    conn = sqlite3.connect(":memory:")
    try:
        conn.deserialize(plaintext)
        col_names = ", ".join(f'"{c}"' for c in store.TWO_TIER_SIGNAL_COLUMNS)
        for record in conn.execute(f"SELECT {col_names}, row_sha256 FROM signals"):
            *values, stored_sha = record
            row = dict(zip(store.TWO_TIER_SIGNAL_COLUMNS, values))
            computed = row_sha256(row)
            if computed != stored_sha:
                raise VolumeCorrupt(
                    f"a signals row (id={row.get('id')!r}) stores "
                    f"row_sha256 {stored_sha!r}, which does not match its "
                    f"own column values (computed {computed!r})")
        for ref, content in conn.execute("SELECT ref, content FROM blobs"):
            computed = hashlib.sha256(content).hexdigest()
            if computed != ref:
                raise VolumeCorrupt(
                    f"a blob stored under ref {ref!r} does not hash to its "
                    f"own ref (computed {computed!r})")
    finally:
        conn.close()


# --- key custody ----------------------------------------------------------

MASTER_KEY_BYTES = 32


class KeyRefused(RuntimeError):
    """The depository's key file is not safe to read: a mode wider than
    0600, or an owner other than the account this process is running as
    (archives-depository.md §2)."""


def load_key(path: Path | str) -> bytes:
    """The depository's master key, read from `path` only after refusing a
    mode wider than 0600 or an owner that is not this process's own
    account — read through `store_owner.file_owner`, the same owner lookup
    `store_owner.reexec_as_db_owner` uses, so by the time a scheduled job
    has switched to the database's own owner account, that account is
    exactly the one this check requires
    (archives-depository.md §2: "owned by the account that owns
    LIBRARY_DB")."""
    path = Path(path)
    mode = stat.S_IMODE(os.stat(path).st_mode)
    if mode != 0o600:
        raise KeyRefused(
            f"{path} is mode {oct(mode)}, not 0600 — refusing to read the "
            f"depository's master key from a file reachable by group or "
            f"other.")
    owner = store_owner.file_owner(path)
    me = store_owner.current_username()
    if owner != me:
        raise KeyRefused(
            f"{path} is owned by {owner!r}, not {me!r} — refusing to read "
            f"the depository's master key from a file this account does "
            f"not own.")
    key = path.read_bytes()
    if len(key) != MASTER_KEY_BYTES:
        raise KeyRefused(
            f"{path} holds {len(key)} byte(s), not the "
            f"{MASTER_KEY_BYTES}-byte master key this format requires.")
    return key


# --- the device directory --------------------------------------------------

MARKER_NAME = ".library-depository"


class DeviceReadBackMismatch(RuntimeError):
    """A volume read back from the device does not hash to the bytes this
    process just wrote there."""


class DeviceDir:
    """The Depository's device — a mounted NAS share or USB enclosure,
    mounted by the operator (archives-depository.md §2, slice 0). This
    class only reads and writes within it; it never mounts anything."""

    def __init__(self, path: Path | str):
        self.path = Path(path)

    def marker_path(self) -> Path:
        return self.path / MARKER_NAME

    def marker_id(self) -> str | None:
        """The depository id this device's marker currently names, or
        `None` when the marker is absent or unreadable. Used by
        `depository_tier.py` to register `depository_state` on its first
        run (archives-depository.md §3: "the mover ... registers it on
        its first run"), before there is any recorded id to compare
        `reachable` against."""
        try:
            return self.marker_path().read_text().strip()
        except OSError:
            return None

    def reachable(self, depository_id: str) -> bool:
        """Whether the marker file exists and names `depository_id` — an
        unmounted share's leftover empty directory fails this where a bare
        existence check on `self.path` would not (archives-depository.md
        §2)."""
        try:
            return self.marker_path().read_text().strip() == depository_id
        except OSError:
            return False

    def write_marker(self, depository_id: str) -> bool:
        """Creates the marker file holding `depository_id`, if one is not
        already there. Returns whether this call created it — `init_
        depository.py`'s own idempotent-report convention
        (`store_files.create_private`, `blobs.quarantine_blob`)."""
        marker = self.marker_path()
        try:
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            return False
        try:
            os.write(fd, depository_id.encode("ascii"))
        finally:
            os.close(fd)
        return True

    def full(self, volume_bytes_len: int) -> bool:
        """Whether the device has less free space than `volume_bytes_len`
        plus the plan's 10% margin (archives-depository.md §2)."""
        usage = shutil.disk_usage(self.path)
        return usage.free < volume_bytes_len * DEVICE_FULL_MARGIN

    def volume_path(self, volume_id: str) -> Path:
        return self.path / f"{volume_id}.ldv"

    def _tmp_path(self, volume_id: str) -> Path:
        return self.path / f".{volume_id}.ldv.tmp"

    def write_volume(self, volume_id: str, data: bytes) -> Path:
        """Writes `data` (a volume's encrypted bytes) to a temporary name,
        fsyncs it, renames it to `<volume_id>.ldv`, fsyncs the directory,
        then reads the whole file back and refuses with
        `DeviceReadBackMismatch` if it does not hash to what was written
        (archives-depository.md §2, §3 steps 4-5).

        Unlinks the temporary file itself on a failed write or fsync — an
        ENOSPC mid-write or a dropped share, the two conditions this step
        exists to survive (security-reviewer, PR #391 round 1). This only
        covers a failure this process lives to catch; a kill or power loss
        between `os.open` and the `rename` below still leaves the tmp file
        on the device, which is why `cleanup_stale_tmp_files` exists for
        the *next* run to find it (archives-depository.md §3, "what the
        next run does": "it deletes temporary files")."""
        tmp = self._tmp_path(volume_id)
        dest = self.volume_path(volume_id)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            try:
                os.write(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        os.rename(tmp, dest)
        dir_fd = os.open(self.path, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        readback = self.read_volume(volume_id)
        if hashlib.sha256(readback).hexdigest() != hashlib.sha256(data).hexdigest():
            raise DeviceReadBackMismatch(
                f"{dest} did not read back as the bytes just written to it")
        return dest

    def read_volume(self, volume_id: str) -> bytes:
        """The whole volume file's bytes, read back from the device
        (archives-depository.md §3 step 5's "client cache bypassed" read;
        this process-level read has no cache of its own to bypass — that is
        the OS page cache a real NAS client sits behind, out of this
        module's reach from Python)."""
        return self.volume_path(volume_id).read_bytes()

    def cleanup_stale_tmp_files(self) -> int:
        """Unlinks every `.*.ldv.tmp` leftover a prior `write_volume` call
        did not live to clean up itself — an ENOSPC mid-write, a dropped
        share, or a kill during an unattended daily run
        (archives-depository.md §3, "what the next run does": "it deletes
        temporary files"). Returns how many it removed. A tmp file never
        holds plaintext or key material, only ciphertext already bound to
        a volume id nothing has sealed."""
        removed = 0
        for p in self.path.glob(".*.ldv.tmp"):
            try:
                p.unlink()
            except OSError:
                continue
            removed += 1
        return removed


# --- the local cache ---------------------------------------------------

class CacheCorrupt(RuntimeError):
    """A volume fetched into the cache does not hash to the plaintext
    SHA-256 it was supposed to decrypt into."""


class VolumeCache:
    """The local cache of decrypted volumes
    (`LIBRARY_DEPOSITORY_CACHE_DIR`), bounded by `max_bytes`
    (`LIBRARY_DEPOSITORY_CACHE_BYTES`, default 1 GiB;
    archives-depository.md §2). Evicts the least recently used volume
    first when adding one would pass the cap."""

    def __init__(self, path: Path | str, max_bytes: int = DEFAULT_CACHE_BYTES):
        self.path = Path(path)
        self.max_bytes = max_bytes

    def _entry_path(self, volume_id: str) -> Path:
        return self.path / f"{volume_id}.sqlite"

    def get(self, volume_id: str) -> bytes | None:
        """The cached plaintext for `volume_id`, or `None` when it is not
        cached. Touches the entry's mtime, so eviction order reflects use
        rather than only insertion order."""
        entry = self._entry_path(volume_id)
        try:
            data = entry.read_bytes()
        except FileNotFoundError:
            return None
        os.utime(entry, None)
        return data

    def put(self, volume_id: str, plaintext: bytes, plaintext_sha256: str) -> Path:
        """Caches `plaintext` under `volume_id`, checked against
        `plaintext_sha256` BEFORE it is renamed into place
        (archives-depository.md §2) — a mismatch raises `CacheCorrupt` and
        leaves the cache untouched. Evicts the least recently used entries
        first, including as needed to fit this one, to stay at or under
        `max_bytes`."""
        computed = hashlib.sha256(plaintext).hexdigest()
        if computed != plaintext_sha256:
            raise CacheCorrupt(
                f"volume {volume_id!r} hashes to {computed!r}, not the "
                f"expected {plaintext_sha256!r} — refusing to cache it")
        self.path.mkdir(parents=True, exist_ok=True)
        self._evict_to_fit(len(plaintext))
        dest = self._entry_path(volume_id)
        tmp = self.path / f".{volume_id}.sqlite.tmp"
        tmp.write_bytes(plaintext)
        os.rename(tmp, dest)
        return dest

    def _entries(self) -> list[Path]:
        if not self.path.is_dir():
            return []
        return [p for p in self.path.iterdir()
                if p.is_file() and not p.name.startswith(".")]

    def total_bytes(self) -> int:
        return sum(p.stat().st_size for p in self._entries())

    def _evict_to_fit(self, incoming_bytes: int) -> None:
        entries = sorted(self._entries(), key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in entries) + incoming_bytes
        i = 0
        while total > self.max_bytes and i < len(entries):
            total -= entries[i].stat().st_size
            entries[i].unlink()
            i += 1
