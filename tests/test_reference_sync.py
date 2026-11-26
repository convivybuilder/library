"""`GET /reference/sync`, `POST /reference/sync/repository` and `POST
/reference/sync/index` — the Reference Room reaching a Library in its own
account (library/specs/reference-room-sync-over-the-listener).

Every bundle and every bare repository here is real: built with `git`
subprocesses the same way `agentctl kb sync` would build them, and read
back through the same functions the rest of the Library already trusts to
read `reference.KB_REPO` (`merge_admission._policy_text_at_origin_main`,
`reference.commit_history`, `merge_admission.changes_between`) — never
mocked, since the whole point of the three routes is that git's own
behaviour decides what landed.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app as libapp
import identity
import merge_admission
import protocol
import reference
import reference_sync
import store

AGENT = "agent-token-plain"
SYNCER = "agent-token-syncer"


def _h(token):
    return {"Authorization": f"Bearer {token}", protocol.HEADER: str(protocol.CURRENT)}


# --- building real git state -----------------------------------------------


def _git(repo, *args, env=None):
    e = {**os.environ, **(env or {})}
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, env=e)


def _rev_parse(repo, ref) -> str:
    return _git(repo, "rev-parse", ref).stdout.strip()


_COMMIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
              "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def _commit(repo, *, message, write=()) -> str:
    for rel, content in write:
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message, env=_COMMIT_ENV)
    return _rev_parse(repo, "HEAD")


POLICY_YAML = (
    "policy: platform/agent-policy\n"
    "schema_version: 1\n"
    "agents_may_merge_knowledge: true\n"
    "agents_may_merge_knowledge_instructions: true\n"
    "agents_may_merge_documents: true\n"
    "review_rounds_per_role: 7\n"
    "max_concurrent: 4\n"
    "max_workers_per_team: 4\n"
    "max_live_supervisors: 4\n")


def _build_source_repo(root) -> tuple[Path, str, str]:
    """A real working tree, shaped the way a Bosun clone is: `main` tracked
    at `refs/remotes/origin/main`, carrying the policy file so
    `merge_admission._policy_text_at_origin_main` has something real to
    read back after a sync. Returns `(repo, c1, c2)`.
    """
    repo = root / "src"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    c1 = _commit(repo, message="c1", write=[
        ("projects/library/decisions/0001-a.md", "a v1"),
        ("projects/platform/policy/agent-policy.yaml", POLICY_YAML),
    ])
    c2 = _commit(repo, message="c2", write=[
        ("projects/library/decisions/0001-a.md", "a v2"),
    ])
    _git(repo, "update-ref", "refs/remotes/origin/main", "main")
    return repo, c1, c2


def _bundle(repo, dest, *refs) -> Path:
    _git(repo, "bundle", "create", str(dest), *refs)
    return dest


# --- the app ----------------------------------------------------------------


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = tmp_path / "control.db"
    sqlite3.connect(db).close()
    index = tmp_path / "state" / "reference" / "index.db"
    kb_repo = tmp_path / "state" / "repos" / "knowledge"

    tokens = tmp_path / "api-tokens.json"
    tokens.write_text(json.dumps({
        AGENT: {"name": "plain", "products": ["*"]},
        SYNCER: {"name": "syncer", "products": ["*"], "grants": ["reference.sync"]},
    }))

    monkeypatch.setattr(store, "DB_PATH", db)
    monkeypatch.setattr(reference, "INDEX_DB", index)
    monkeypatch.setattr(reference, "KB_REPO", kb_repo)
    monkeypatch.setattr(identity, "TOKENS", tokens)
    client = TestClient(libapp.app)
    return client, index, kb_repo, tmp_path


# --- GET /reference/sync ----------------------------------------------------


def test_sync_status_is_null_before_any_send(env):
    client, *_ = env
    body = client.get("/reference/sync", headers=_h(SYNCER)).json()
    assert body == {"index_commit": None, "repository_commit": None}


def test_sync_status_requires_the_grant(env):
    client, *_ = env
    r = client.get("/reference/sync", headers=_h(AGENT))
    assert r.status_code == 403
    assert "reference.sync" in r.json()["error"]


# --- POST /reference/sync/repository ----------------------------------------


def test_a_full_send_lands_main_and_is_readable_by_every_existing_route(env):
    client, index, kb_repo, tmp_path = env
    repo, c1, c2 = _build_source_repo(tmp_path)
    bundle = _bundle(repo, tmp_path / "full.bundle", "refs/remotes/origin/main")

    r = client.post("/reference/sync/repository", headers=_h(SYNCER),
                    content=bundle.read_bytes())
    assert r.status_code == 200, r.text
    assert r.json() == {"repository_commit": c2}

    # Read back through the functions the rest of the Library already
    # trusts, never a hand-rolled check of our own.
    assert merge_admission._policy_text_at_origin_main(kb_repo) == POLICY_YAML
    history = reference.commit_history("library", limit=10, offset=0)
    assert [c["commit"] for c in history] == [c2, c1]
    changes = merge_admission.changes_between(kb_repo, c1, c2)
    assert [c.path_after for c in changes] == [
        "projects/library/decisions/0001-a.md"]

    status = client.get("/reference/sync", headers=_h(SYNCER)).json()
    assert status["repository_commit"] == c2


def test_an_incremental_send_holding_a_pull_request_head(env):
    """A second, smaller bundle naming `main` unchanged (boundary short of
    its own tip, so the ref still appears in the bundle at all — an
    all-excluded ref is dropped from the bundle header entirely, which
    `agentctl kb sync`/`kb merge` must also avoid) and a new `kb/` ref one
    commit ahead of it — the shape `kb merge` sends before `POST
    /merge/admission` so that route's `changes_between` never reads a head
    this repository has not fetched."""
    client, index, kb_repo, tmp_path = env
    repo, c1, c2 = _build_source_repo(tmp_path)
    full = _bundle(repo, tmp_path / "full.bundle", "refs/remotes/origin/main")
    assert client.post("/reference/sync/repository", headers=_h(SYNCER),
                       content=full.read_bytes()).status_code == 200

    c3 = _commit(repo, message="pr head", write=[
        ("projects/library/decisions/0002-b.md", "b v1")])
    _git(repo, "update-ref", "refs/remotes/origin/kb/feature", c3)
    incr = _bundle(repo, tmp_path / "incr.bundle",
                   "refs/remotes/origin/main", "refs/remotes/origin/kb/feature",
                   f"^{c1}")

    r = client.post("/reference/sync/repository", headers=_h(SYNCER),
                    content=incr.read_bytes())
    assert r.status_code == 200, r.text
    assert r.json()["repository_commit"] == c2, "main must not have moved"

    changes = merge_admission.changes_between(
        kb_repo, "refs/remotes/origin/main", "refs/remotes/origin/kb/feature")
    assert [c.path_after for c in changes] == [
        "projects/library/decisions/0002-b.md"]


def test_an_incremental_send_when_main_has_not_moved_lands_the_head(env):
    """`git bundle create ^<main> <main> <head>` leaves `main` out when it has
    not moved, which is what `kb merge` sends for a pull request's head."""
    client, _, kb_repo, tmp = env
    repo, _, _ = _build_source_repo(tmp)
    full = _bundle(repo, tmp / "full.bundle", "refs/remotes/origin/main")
    assert client.post("/reference/sync/repository", headers=_h(SYNCER),
                       content=full.read_bytes()).status_code == 200
    main = _rev_parse(repo, "refs/remotes/origin/main")
    _git(repo, "checkout", "-q", "-b", "pr", main)
    head = _commit(repo, message="pr", write=[("projects/platform/pr.md", "pr\n")])
    _git(repo, "update-ref", "refs/remotes/origin/kb/pr", head)
    inc = _bundle(repo, tmp / "inc.bundle", f"^{main}",
                  "refs/remotes/origin/main", "refs/remotes/origin/kb/pr")
    assert "refs/remotes/origin/main" not in _git(
        repo, "bundle", "list-heads", str(inc)).stdout

    r = client.post("/reference/sync/repository", headers=_h(SYNCER),
                    content=inc.read_bytes())

    assert r.status_code == 200, r.text
    assert r.json() == {"repository_commit": main}
    assert _rev_parse(kb_repo, "refs/remotes/origin/kb/pr") == head


def test_missing_prerequisite_is_409_and_names_the_current_commit(env):
    client, index, kb_repo, tmp_path = env
    repo, c1, c2 = _build_source_repo(tmp_path)
    # A thin bundle claiming a prerequisite (c1) this repository has never
    # fetched — nothing has been synced yet.
    thin = _bundle(repo, tmp_path / "thin.bundle",
                   "refs/remotes/origin/main", f"^{c1}")

    r = client.post("/reference/sync/repository", headers=_h(SYNCER),
                    content=thin.read_bytes())
    assert r.status_code == 409, r.text
    assert r.json()["reason"] == "missing_prerequisite"
    assert r.json()["repository_commit"] is None


def test_a_rewound_main_is_refused_and_main_does_not_move(env):
    client, index, kb_repo, tmp_path = env
    repo, c1, c2 = _build_source_repo(tmp_path)
    full = _bundle(repo, tmp_path / "full.bundle", "refs/remotes/origin/main")
    assert client.post("/reference/sync/repository", headers=_h(SYNCER),
                       content=full.read_bytes()).status_code == 200

    _git(repo, "update-ref", "refs/remotes/origin/main", c1)
    rewound = _bundle(repo, tmp_path / "rewound.bundle",
                      "refs/remotes/origin/main")

    r = client.post("/reference/sync/repository", headers=_h(SYNCER),
                    content=rewound.read_bytes())
    assert r.status_code == 409, r.text
    assert r.json()["reason"] == "not_fast_forward"
    assert r.json()["repository_commit"] == c2, (
        "a refused fast-forward must leave main exactly where it was")
    assert merge_admission._show_ref_sha(kb_repo, "refs/remotes/origin/main") == c2


def _crafted_commit(repo, *, message: bytes, when: bytes = b"1700000000 +0000") -> str:
    """A commit object written by hand on top of `main`, changing a document,
    as a holder of `reference.sync` could send it: `git commit` would refuse or
    rewrite these bytes. Moves `refs/remotes/origin/main` to it."""
    path = repo / "projects/library/decisions/0002-crafted.md"
    path.write_bytes(message + when)
    _git(repo, "add", "-A")
    tree = _git(repo, "write-tree").stdout.strip()
    parent = _rev_parse(repo, "refs/remotes/origin/main")
    who = b"t <t@t> " + when
    body = (b"tree " + tree.encode() + b"\nparent " + parent.encode()
            + b"\nauthor " + who + b"\ncommitter " + who + b"\n\n" + message)
    sha = subprocess.run(
        ["git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin",
         "--literally"], input=body, capture_output=True, check=True,
    ).stdout.decode().strip()
    _git(repo, "update-ref", "refs/remotes/origin/main", sha)
    return sha


@pytest.mark.parametrize("message,when,subject,committed_at", [
    (b"sub\x1eject\n", b"1700000000 +0000", "sub\x1eject", "2023-11-14T22:13:20Z"),
    (b"sub\x1fject\n", b"1700000000 +0000", "sub\x1fject", "2023-11-14T22:13:20Z"),
    (b"caf\xe9\n", b"1700000000 +0000", "caf\ufffd", "2023-11-14T22:13:20Z"),
    (b"be\x00fore\n", b"1700000000 +0000", "be", "2023-11-14T22:13:20Z"),
    (b"no time\n", b"abc +0000", "no time", None),
    (b"negative\n", b"-5 +0000", "negative", None),
    (b"year 10000\n", b"253402300800 +0000", "year 10000", None),
    (b"huge\n", b"99999999999999999999 +0000", "huge", None),
])
def test_a_crafted_commit_cannot_break_or_forge_the_history_route(
        env, message, when, subject, committed_at):
    """`GET /reference/history` reads what `fetch_bundle` admitted, for every
    caller. A sent commit shows as itself, and the commits around it stay
    readable. The row is read through the route, where a parse failure is a 500."""
    client, index, kb_repo, tmp_path = env
    repo, c1, c2 = _build_source_repo(tmp_path)
    sha = _crafted_commit(repo, message=message, when=when)
    bundle = _bundle(repo, tmp_path / "full.bundle", "refs/remotes/origin/main")
    assert client.post("/reference/sync/repository", headers=_h(SYNCER),
                       content=bundle.read_bytes()).status_code == 200
    assert client.post("/reference/sync/index", headers=_h(SYNCER),
                       content=_ndjson(sha, _doc_row("library/decisions/0001-a")),
                       ).status_code == 200

    r = client.get("/reference/history", params={"project": "library"},
                   headers=_h(AGENT))
    assert r.status_code == 200, r.text
    rows = r.json()["history"]
    assert [row["commit"] for row in rows] == [sha, c2, c1]
    assert rows[0]["subject"] == subject
    assert rows[0]["committed_at"] == committed_at
    assert rows[1]["subject"] == "c2"


def test_a_kb_ref_named_for_the_refusal_does_not_decide_it(env):
    """A sender may name a `kb/` ref `non-fast-forward`, and git prints ref names
    in its errors. Only git's rejection line for `main` is that refusal. The lock
    failure is forced by holding the ref's lock file, as an overlapping send would."""
    client, index, kb_repo, tmp_path = env
    repo, c1, c2 = _build_source_repo(tmp_path)
    ref = "refs/remotes/origin/kb/non-fast-forward"
    _git(repo, "update-ref", ref, c2)
    bundle = _bundle(repo, tmp_path / "kb.bundle", "refs/remotes/origin/main", ref)
    lock = kb_repo / (ref + ".lock")
    _git(tmp_path, "init", "-q", "--bare", str(kb_repo))
    lock.parent.mkdir(parents=True)
    lock.write_text("")

    r = client.post("/reference/sync/repository", headers=_h(SYNCER),
                    content=bundle.read_bytes())
    assert r.status_code == 400, r.text
    assert r.json()["reason"] == "bad_bundle"


def test_a_shallow_clone_bundle_is_refused_as_bad_bundle(env):
    """Measured against a real shallow clone, matching the plan's own
    finding: `git fetch` answers "did not send all necessary objects"
    rather than naming a missing prerequisite, because a shallow clone's
    history has no prerequisite commit to name at all."""
    client, index, kb_repo, tmp_path = env
    repo, c1, c2 = _build_source_repo(tmp_path)
    shallow = tmp_path / "shallow"
    _git(tmp_path, "clone", "-q", "--depth", "1", "--no-local",
        f"file://{repo}", str(shallow))
    _git(shallow, "update-ref", "refs/remotes/origin/main", c2)
    bundle = tmp_path / "shallow.bundle"
    _git(shallow, "bundle", "create", str(bundle), "refs/remotes/origin/main")

    r = client.post("/reference/sync/repository", headers=_h(SYNCER),
                    content=bundle.read_bytes())
    assert r.status_code == 400, r.text
    assert r.json()["reason"] == "bad_bundle"


def test_a_file_that_is_not_a_bundle_is_refused_as_bad_bundle(env):
    client, *_ = env
    r = client.post("/reference/sync/repository", headers=_h(SYNCER),
                    content=b"not a bundle at all")
    assert r.status_code == 400
    assert r.json()["reason"] == "bad_bundle"


def test_a_bundles_refs_outside_main_and_kb_are_not_fetched(env):
    """`refs/replace/*` is the concrete worry the contract names — a bundle
    cannot plant one, because fetching only ever names the two refspecs
    this route hard-codes, never every ref a bundle happens to carry."""
    client, index, kb_repo, tmp_path = env
    repo, c1, c2 = _build_source_repo(tmp_path)
    _git(repo, "update-ref", "refs/remotes/origin/kb/feature", c1)
    _git(repo, "update-ref", f"refs/replace/{c2}", c1)
    _git(repo, "update-ref", "refs/heads/scratch", c1)
    bundle = _bundle(repo, tmp_path / "multi.bundle",
                     "refs/remotes/origin/main", "refs/remotes/origin/kb/feature",
                     f"refs/replace/{c2}", "refs/heads/scratch")

    r = client.post("/reference/sync/repository", headers=_h(SYNCER),
                    content=bundle.read_bytes())
    assert r.status_code == 200, r.text

    refs = _git(kb_repo, "show-ref").stdout
    assert "refs/remotes/origin/main" in refs
    assert "refs/remotes/origin/kb/feature" in refs
    assert "refs/replace/" not in refs
    assert "refs/heads/scratch" not in refs


def test_repository_sync_refuses_without_the_grant_before_reading_the_body(
        env, monkeypatch):
    client, index, kb_repo, _ = env

    def boom(*a, **k):
        raise AssertionError("fetch_bundle must not run without the grant")

    monkeypatch.setattr(reference_sync, "fetch_bundle", boom)
    r = client.post("/reference/sync/repository", headers=_h(AGENT),
                    content=b"whatever bytes, never read")
    assert r.status_code == 403
    assert "reference.sync" in r.json()["error"]
    assert not kb_repo.exists()


# --- POST /reference/sync/index ---------------------------------------------


def _doc_row(doc_id, **overrides):
    row = {
        "id": doc_id, "source": "knowledge",
        "source_ref": f"projects/{doc_id}.md", "kind": "decision",
        "project": "library", "title": f"title of {doc_id}", "status": "current",
        "topics": "[]", "audience": '["team"]', "applies_to": "[]",
        "depends_on": "[]", "last_reviewed": None, "authors": "[]",
        "body": f"body of {doc_id}", "notion_view": 0,
        "updated_at": "2026-08-02T00:00:00Z", "frontmatter_extra": "{}",
    }
    row["body_hash"] = hashlib.sha256(row["body"].encode()).hexdigest()
    row.update(overrides)
    return row


def _ndjson(commit, *rows) -> bytes:
    lines = [json.dumps({"commit": commit})] + [json.dumps(r) for r in rows]
    return ("\n".join(lines) + "\n").encode()


def _docs(index_path) -> list[dict]:
    conn = sqlite3.connect(index_path)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM docs ORDER BY id")]
    conn.close()
    return rows


def test_a_full_index_send_builds_a_file_a_reader_opens_through_reference_connect(
        env):
    client, index, kb_repo, _ = env
    body = _ndjson("c1", _doc_row("library/decisions/0001-a"),
                   _doc_row("library/decisions/0002-b"))

    r = client.post("/reference/sync/index", headers=_h(SYNCER), content=body)
    assert r.status_code == 200, r.text
    assert r.json() == {"index_commit": "c1", "docs": 2}

    with reference.reading() as conn:
        ids = [row["id"] for row in conn.execute("SELECT id FROM docs ORDER BY id")]
    assert ids == ["library/decisions/0001-a", "library/decisions/0002-b"]

    status = client.get("/reference/sync", headers=_h(SYNCER)).json()
    assert status["index_commit"] == "c1"


def test_an_empty_index_send_is_accepted_not_refused(env):
    """Section 6: a row-count guard against an empty body was considered and
    not added — a client bug that sends an empty index serves empty until
    the next send, same as any other content mistake."""
    client, index, kb_repo, _ = env
    r = client.post("/reference/sync/index", headers=_h(SYNCER),
                    content=_ndjson("c1"))
    assert r.status_code == 200, r.text
    assert r.json() == {"index_commit": "c1", "docs": 0}


@pytest.mark.parametrize("mutate,expect_key", [
    (lambda r: r.pop("source"), "source"),
    (lambda r: r.update(unexpected="x"), "unexpected"),
    (lambda r: r.update(notion_view="not an int"), "notion_view"),
    (lambda r: r.update(body=123), "body"),
    (lambda r: r.update(last_reviewed=123), "last_reviewed"),
])
def test_a_bad_row_refuses_400_naming_the_line_and_key_old_index_still_serves(
        env, mutate, expect_key):
    client, index, kb_repo, _ = env
    first = _ndjson("c1", _doc_row("library/decisions/0001-a"))
    assert client.post("/reference/sync/index", headers=_h(SYNCER),
                       content=first).status_code == 200

    bad = _doc_row("library/decisions/0002-b")
    mutate(bad)
    second = _ndjson("c2", _doc_row("library/decisions/0001-a"), bad)

    r = client.post("/reference/sync/index", headers=_h(SYNCER), content=second)
    assert r.status_code == 400, r.text
    assert r.json()["line"] == 3
    assert r.json()["key"] == expect_key

    # The old index is exactly as it was: still one document, still "c1".
    with reference.reading() as conn:
        ids = [row["id"] for row in conn.execute("SELECT id FROM docs")]
    assert ids == ["library/decisions/0001-a"]
    assert client.get("/reference/sync", headers=_h(SYNCER)).json()[
        "index_commit"] == "c1"


def test_a_duplicate_id_refuses_400_naming_the_line(env):
    client, index, kb_repo, _ = env
    body = _ndjson("c1", _doc_row("library/decisions/0001-a"),
                   _doc_row("library/decisions/0001-a"))
    r = client.post("/reference/sync/index", headers=_h(SYNCER), content=body)
    assert r.status_code == 400
    assert r.json()["line"] == 3
    assert r.json()["key"] == "id"


@pytest.mark.parametrize("header", [b"not json\n", b'{"nope": "c1"}\n', b"[]\n"])
def test_a_bad_first_line_refuses_400(env, header):
    client, *_ = env
    r = client.post("/reference/sync/index", headers=_h(SYNCER), content=header)
    assert r.status_code == 400
    assert r.json()["line"] == 1


def test_a_readers_next_connect_sees_the_new_file_while_an_open_one_finishes(
        env):
    client, index, kb_repo, _ = env
    first = _ndjson("c1", _doc_row("library/decisions/0001-a"))
    assert client.post("/reference/sync/index", headers=_h(SYNCER),
                       content=first).status_code == 200

    # A connection opened on the FIRST file, held open across the second
    # sync — `os.replace` only ever retargets the directory entry, so an
    # already-open file descriptor keeps reading the bytes it opened.
    held = reference.connect()
    held_ids = [row["id"] for row in
               held.execute("SELECT id FROM docs ORDER BY id")]

    second = _ndjson("c2", _doc_row("library/decisions/0002-b"))
    assert client.post("/reference/sync/index", headers=_h(SYNCER),
                       content=second).status_code == 200

    # The held connection still reads what it always read.
    assert [row["id"] for row in held.execute("SELECT id FROM docs ORDER BY id")
           ] == held_ids == ["library/decisions/0001-a"]
    held.close()

    # A fresh connection sees the swap.
    with reference.reading() as conn:
        ids = [row["id"] for row in conn.execute("SELECT id FROM docs ORDER BY id")]
    assert ids == ["library/decisions/0002-b"]


def test_index_sync_refuses_without_the_grant_before_reading_the_body(
        env, monkeypatch):
    client, index, kb_repo, _ = env

    def boom(*a, **k):
        raise AssertionError("build_index must not run without the grant")

    monkeypatch.setattr(reference_sync, "build_index", boom)
    r = client.post("/reference/sync/index", headers=_h(AGENT),
                    content=b"whatever bytes, never read")
    assert r.status_code == 403
    assert "reference.sync" in r.json()["error"]
    assert not index.exists()


# --- the row keys against the indexer's own schema ---------------------------


def test_the_row_keys_are_the_indexers_docs_columns():
    """The cross-repository half is invisible to CI, as with
    `test_the_ranking_constants_have_not_drifted`: it fails where someone
    editing either side is working."""
    schema = Path.home() / "Convivy" / "agent-platform" / "lib" / "knowledge" / "schema.sql"
    if not schema.is_file():
        pytest.skip("no agent-platform checkout here")
    conn = sqlite3.connect(":memory:")
    conn.executescript(schema.read_text())
    columns = [row[1] for row in conn.execute("PRAGMA table_info(docs)")]
    assert columns == list(reference_sync.INDEX_ROW_KEYS)
