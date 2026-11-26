"""Receiving the Reference Room over the listener, for a Library running in
its own account (library/specs/reference-room-sync-over-the-listener).

`agentctl kb sync` sends the knowledge repository as a `git bundle` and the
knowledge index as newline-delimited JSON rows, so this process never opens
a SQLite file `agents` wrote and never runs git against a repository
`agents` built — the same reason `reference.connect()` insists on
`mode=ro` and `merge_admission` never fetches. `app.py`'s three
`/reference/sync*` routes stream a request body into a private temporary
file and call into this module from a threadpool; this module never touches
the ASGI layer and takes only paths and bytes already on disk.

`reference.INDEX_DB` and `reference.KB_REPO` are read through the
`reference` module at call time, never imported by name — both are test
fixtures' favourite monkeypatch targets, and a `from reference import
INDEX_DB` binds the value `reference.py` held at import, not the one a test
or a later call installs.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import merge_admission
import reference
import store_files

# Generous relative to `merge_admission.GIT_TIMEOUT_SECONDS` (30s, for a
# plumbing read of a local checkout): a bundle fetch reads the bundle file
# itself off disk and can carry tens of megabytes, so it is bounded on its
# own rather than sharing a budget sized for `show-ref`/`cat-file`. Bounded
# at all for the same reason `reference.GIT_LOG_TIMEOUT_SECONDS` is: a hung
# `git` process must not hold this route's worker open indefinitely.
GIT_FETCH_TIMEOUT_SECONDS = 120

ORIGIN_MAIN_REF = "refs/remotes/origin/main"
_MAIN_REFSPEC = f"{ORIGIN_MAIN_REF}:{ORIGIN_MAIN_REF}"
# Force-updated (`+`): decision 0078's carry and every other read here treats
# a `kb/` ref as the sender's own, never as something this process defends a
# fast-forward over. `main` is the only ref the plan's "not_fast_forward"
# refusal protects.
_KB_REFSPEC = "+refs/remotes/origin/kb/*:refs/remotes/origin/kb/*"

# **THESE TWO ARE THE ONLY WAY TO TELL THE THREE REFUSALS APART** — git has no
# exit code or machine-readable flag for any of them, only English stderr text.
# Pinned against a real `git fetch` in `tests/test_reference_sync.py` with
# `LC_ALL=C` (set in `_fetch_env` below) so a locale this process happens to run
# under cannot change the wording. The first must match git's whole line for
# `main`, because a sender may name a `kb/` ref `non-fast-forward` and git prints
# ref names in other errors, such as a lock failure. A ref name cannot hold the
# space in the second. Anything matching neither — a file that is not a bundle at
# all, or a shallow-clone bundle's "did not send all necessary objects" — is
# `bad_bundle`, the contract's catch-all.
_NOT_FAST_FORWARD_LINE = re.compile(
    r"^ ! \[rejected\]\s+origin/main\s+->\s+origin/main\s+\(non-fast-forward\)$", re.M)
_MISSING_PREREQUISITE_MARKER = "prerequisite commit"


def _fetch_env() -> dict[str, str]:
    """`merge_admission._git_env()` plus `LC_ALL=C`: every other git call in
    this module only ever checks an exit code, but `fetch_bundle` has to
    read stderr's own wording to tell its three refusals apart, which a
    locale-dependent translation would silently break."""
    env = dict(merge_admission._git_env())
    env["LC_ALL"] = "C"
    return env


def _ensure_private_dir(path: Path) -> None:
    """`path` exists at mode 0700, whatever the process umask would
    otherwise leave — `mkdir`'s own `mode` argument is masked by umask for a
    newly created directory, so this chmods after creating it, the same
    two-step `store_files.create_private` uses for a file."""
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def _ensure_bare_repo(root: Path) -> None:
    """Create `root` as a bare git repository if nothing is there yet — the
    first send's job, so `kb sync`'s first bundle needs no separate ingest
    path (library/specs/reference-room-sync-over-the-listener §3)."""
    if (root / "HEAD").is_file():
        return
    _ensure_private_dir(root.parent)
    subprocess.run(["git", "init", "--quiet", "--bare", str(root)],
                   check=True, capture_output=True, env=_fetch_env(),
                   timeout=merge_admission.GIT_TIMEOUT_SECONDS)


@dataclass(frozen=True)
class BundleFetchResult:
    """`reason`/`error` are `None` on success. `repository_commit` is
    `refs/remotes/origin/main`'s sha AFTER the attempt either way — on a
    refusal that is the same value it was before, since a rejected
    fast-forward or a missing prerequisite never moves `main`."""
    repository_commit: str | None
    status: int = 200
    reason: str | None = None
    error: str | None = None


def fetch_bundle(bundle_path: Path) -> BundleFetchResult:
    """Fetch `bundle_path` (a file already fully written to disk) into
    `reference.KB_REPO`'s `refs/remotes/origin/main` and `.../kb/*` —
    library/specs/reference-room-sync-over-the-listener §2's `POST
    /reference/sync/repository`.

    Only `refs/remotes/origin/main` and `refs/remotes/origin/kb/*` are ever
    named to git, so a bundle carrying any other ref — `refs/replace/*`
    included — never reaches this repository: git fetches what a refspec
    names, not every ref a bundle happens to carry.

    **`main` is named only when the bundle carries it.** Naming a ref a bundle
    lacks fails the whole fetch, and `git bundle create ^<main> <main> <head>`
    leaves `main` out when it has not moved. That is the send `agentctl kb
    merge` makes to hand over a pull request's head.
    """
    root = reference.KB_REPO
    _ensure_bare_repo(root)
    try:
        heads = subprocess.run(
            ["git", "-C", str(root), "bundle", "list-heads", str(bundle_path)],
            capture_output=True, env=_fetch_env(),
            timeout=merge_admission.GIT_TIMEOUT_SECONDS)
        names = heads.stdout.decode("utf-8", "replace").split()
        refspecs = [_MAIN_REFSPEC, _KB_REFSPEC] if ORIGIN_MAIN_REF in names else [_KB_REFSPEC]
        done = subprocess.run(
            ["git", "-C", str(root), "fetch", "--no-tags",
             "--no-write-fetch-head", str(bundle_path), *refspecs],
            capture_output=True, env=_fetch_env(),
            timeout=GIT_FETCH_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        return BundleFetchResult(
            repository_commit=merge_admission._show_ref_sha(root, ORIGIN_MAIN_REF),
            status=400, reason="bad_bundle",
            error=f"git fetch could not be run: {exc}")
    current = merge_admission._show_ref_sha(root, ORIGIN_MAIN_REF)
    if done.returncode == 0:
        return BundleFetchResult(repository_commit=current)
    stderr = done.stderr.decode("utf-8", "replace")
    if _NOT_FAST_FORWARD_LINE.search(stderr):
        return BundleFetchResult(
            repository_commit=current, status=409, reason="not_fast_forward",
            error=f"{ORIGIN_MAIN_REF} would move backward; it stays where it was")
    if _MISSING_PREREQUISITE_MARKER in stderr:
        return BundleFetchResult(
            repository_commit=current, status=409, reason="missing_prerequisite",
            error="the bundle's base commit is not held; send a fuller one")
    # The caller gets fixed wording; git's own account of why stays in the log.
    print(f"library: git fetch of a sent bundle failed: {stderr.strip()}", file=sys.stderr)
    return BundleFetchResult(
        repository_commit=current, status=400, reason="bad_bundle",
        error="the body is not a usable git bundle")


def sync_status() -> tuple[str | None, str | None]:
    """`(index_commit, repository_commit)` for `GET /reference/sync` — each
    `None` until its first send. `index_commit` reads whatever the
    CURRENTLY SERVED index holds, through `reference.reading()`, so a
    build this module is in the middle of (writing a sidecar file nothing
    has swapped in yet) cannot change the answer early."""
    try:
        with reference.reading() as conn:
            index_commit = _served_index_commit(conn)
    except reference.ReferenceIndexUnavailable:
        index_commit = None
    repository_commit = merge_admission._show_ref_sha(
        reference.KB_REPO, ORIGIN_MAIN_REF)
    return index_commit, repository_commit


def _served_index_commit(conn: sqlite3.Connection) -> str | None:
    """The commit `sync_meta` names, or `None` when the served index predates
    this module (no such table) — asked of the connection rather than a
    schema version, matching `reference.has_frontmatter_extra`'s own reason:
    the index is swapped underneath this service, not migrated in place."""
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "sync_meta" not in tables:
        return None
    row = conn.execute("SELECT commit_sha FROM sync_meta LIMIT 1").fetchone()
    return row[0] if row else None


# --- POST /reference/sync/index --------------------------------------------

# **EXACTLY THE 18 KEYS THE CONTRACT NAMES, IN THE ORDER IT NAMES THEM** —
# the Bosun is building a client against this order and this set, so it is
# held here as one tuple rather than re-derived from the schema below, and
# `_SCHEMA_SQL`'s `docs` columns and `_INSERT_DOC_SQL`'s placeholders both
# read from it rather than repeating it.
INDEX_ROW_KEYS = (
    "id", "source", "source_ref", "kind", "project", "title", "status",
    "topics", "audience", "applies_to", "depends_on", "last_reviewed",
    "authors", "body", "body_hash", "notion_view", "updated_at",
    "frontmatter_extra",
)
_INDEX_ROW_KEY_SET = frozenset(INDEX_ROW_KEYS)

# `last_reviewed` may be null; every other field but `notion_view` is a
# string (library/specs/reference-room-sync-over-the-listener §2).
_NULLABLE_STRING_KEYS = frozenset({"last_reviewed"})
_INTEGER_KEYS = frozenset({"notion_view"})

_SCHEMA_SQL = """
CREATE TABLE docs (
    id TEXT PRIMARY KEY, source TEXT, source_ref TEXT, kind TEXT,
    project TEXT, title TEXT, status TEXT, topics TEXT, audience TEXT,
    applies_to TEXT, depends_on TEXT, last_reviewed TEXT, authors TEXT,
    body TEXT, body_hash TEXT, notion_view INTEGER, updated_at TEXT,
    frontmatter_extra TEXT);
CREATE VIRTUAL TABLE docs_fts USING fts5(
    id, title, body, topics, content='docs', content_rowid='rowid');
CREATE INDEX idx_docs_kind ON docs(kind);
CREATE INDEX idx_docs_project ON docs(project);
CREATE INDEX idx_docs_status ON docs(status);
CREATE TABLE sync_meta (commit_sha TEXT NOT NULL);
"""

_INSERT_DOC_SQL = (
    f"INSERT INTO docs ({', '.join(INDEX_ROW_KEYS)}) "
    f"VALUES ({', '.join('?' * len(INDEX_ROW_KEYS))})")


@dataclass(frozen=True)
class IndexBuildResult:
    """`error` is `None` on success. `line`/`key` are set on a refusal that
    traces to one ndjson line, naming it the way the contract requires;
    `line=1` with `key=None` is the header line itself."""
    index_commit: str | None = None
    docs: int = 0
    error: str | None = None
    line: int | None = None
    key: str | None = None


def _row_error(line_no: int, obj: object) -> tuple[str, str | None] | None:
    """Why `obj` (already-parsed JSON) is not a valid document line, as
    `(message, key)`, or `None` when it validates. `key` is `None` only for
    "not an object at all" — every other refusal traces to one key, which is
    what the contract asks the 400 to name."""
    if not isinstance(obj, dict):
        return f"line {line_no} is not a JSON object", None
    missing = [k for k in INDEX_ROW_KEYS if k not in obj]
    if missing:
        return f"line {line_no} is missing {missing[0]!r}", missing[0]
    extra = sorted(k for k in obj if k not in _INDEX_ROW_KEY_SET)
    if extra:
        return f"line {line_no} names an unknown key {extra[0]!r}", extra[0]
    for key in INDEX_ROW_KEYS:
        value = obj[key]
        if key in _INTEGER_KEYS:
            # `bool` is a subclass of `int` in Python; `notion_view` is an
            # integer field and `True`/`False` are not ones a sender meant.
            if isinstance(value, bool) or not isinstance(value, int):
                return f"line {line_no}: {key} must be an integer", key
        elif key in _NULLABLE_STRING_KEYS:
            if value is not None and not isinstance(value, str):
                return f"line {line_no}: {key} must be a string or null", key
        elif not isinstance(value, str):
            return f"line {line_no}: {key} must be a string", key
    return None


def _parse_header(line: str) -> tuple[str, None] | tuple[None, IndexBuildResult]:
    try:
        obj = json.loads(line)
    except (TypeError, ValueError):
        return None, IndexBuildResult(error="line 1 is not valid JSON", line=1)
    if not isinstance(obj, dict) or not isinstance(obj.get("commit"), str):
        return None, IndexBuildResult(
            error='line 1 must be {"commit": "<sha>"}', line=1)
    return obj["commit"], None


def build_index(ndjson_path: Path) -> IndexBuildResult:
    """Build a fresh index file from `ndjson_path` (already fully written to
    disk) and swap it in for `reference.INDEX_DB` —
    library/specs/reference-room-sync-over-the-listener §2's `POST
    /reference/sync/index`.

    **A sidecar file, never `reference.INDEX_DB` in place.** Every row is
    inserted into a new file beside it; only the final `os.replace` (atomic
    on the same filesystem, which the sidecar shares by construction) makes
    it the served index. A refusal partway through — a bad row, a bad
    first line — deletes the sidecar and returns before that replace, so
    the served index and every connection already reading it are
    untouched.

    **Rollback journalling, not WAL** (`PRAGMA journal_mode`'s default):
    this file is written once, by one connection, and closed before it is
    ever opened again, so WAL's `-wal`/`-shm` sidecars would only ever be
    cruft a crash between the write and the swap leaves behind.
    """
    new_path = reference.INDEX_DB.parent / f".{reference.INDEX_DB.name}.sync.tmp"
    new_path.unlink(missing_ok=True)
    try:
        _ensure_private_dir(reference.INDEX_DB.parent)
        store_files.create_private(new_path)
        conn = sqlite3.connect(str(new_path))
        try:
            conn.execute("PRAGMA journal_mode = DELETE")
            conn.executescript(_SCHEMA_SQL)
            result = _load_rows(conn, ndjson_path)
            if result.error is None:
                conn.commit()
        finally:
            conn.close()
    except Exception:
        new_path.unlink(missing_ok=True)
        raise
    if result.error is not None:
        new_path.unlink(missing_ok=True)
        return result
    os.replace(new_path, reference.INDEX_DB)
    return result


def _load_rows(conn: sqlite3.Connection, ndjson_path: Path) -> IndexBuildResult:
    """The blocking body of `build_index`'s read-and-insert pass, over an
    already-open, already-schema'd `conn`. Returns the error result as soon
    as one line fails, without reading further — `build_index` is what
    decides whether that error discards `conn`'s uncommitted transaction."""
    with open(ndjson_path, "r", encoding="utf-8") as f:
        try:
            header_line = f.readline()
        except UnicodeDecodeError:
            return IndexBuildResult(error="line 1 is not valid utf-8", line=1)
        commit, err = _parse_header(header_line)
        if err is not None:
            return err
        seen_ids: set[str] = set()
        docs = 0
        line_no = 1
        while True:
            try:
                raw_line = f.readline()
            except UnicodeDecodeError:
                return IndexBuildResult(
                    error=f"line {line_no + 1} is not valid utf-8", line=line_no + 1)
            if not raw_line:
                break
            line_no += 1
            raw_line = raw_line.rstrip("\n")
            if not raw_line:
                continue
            try:
                obj = json.loads(raw_line)
            except (TypeError, ValueError):
                return IndexBuildResult(
                    error=f"line {line_no} is not valid JSON", line=line_no)
            err = _row_error(line_no, obj)
            if err is not None:
                message, key = err
                return IndexBuildResult(error=message, line=line_no, key=key)
            if obj["id"] in seen_ids:
                return IndexBuildResult(
                    error=f"line {line_no} repeats id {obj['id']!r}",
                    line=line_no, key="id")
            seen_ids.add(obj["id"])
            conn.execute(_INSERT_DOC_SQL, [obj[k] for k in INDEX_ROW_KEYS])
            docs += 1
    conn.execute("INSERT INTO docs_fts (rowid, id, title, body, topics) "
                 "SELECT rowid, id, title, body, topics FROM docs")
    conn.execute("INSERT INTO sync_meta (commit_sha) VALUES (?)", (commit,))
    return IndexBuildResult(index_commit=commit, docs=docs)
