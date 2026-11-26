"""Enforcing each crew's `reference_scope` on every `/reference/*` read
(platform/decisions/0107, library's read-scope slice 2, CQ·283). Slice 1
(library#386) stored and served the scope; nothing read it. This is the
read side: `_crew_scope_clause` and the combined `_read_scope_clause` in
`app.py`.

**The DoD property**: a crew credential's reach through any Reference Room
read route is exactly the documents whose `project` is in its stored
`reference_scope`, across every kind — `{"all": true}` reaching everything,
an absent scope reaching nothing, and a bound dispatch profile (library#268)
and a crew's scope each narrowing the other, never widening past it.

**Fixture built on `test_reference_profile_binding.py`'s shape** for the
plain crew-credential cases, and `test_crew_reference_scope_route.py`'s
hand-built `project_registry`/`crew_reference_scopes` tables for the
PUT-takes-effect case. The carded-credential intersection case gets its own
small fixture, copying the mTLS harness `test_library_card_credential.py`
builds — "copied rather than imported so this file has no test-to-test
dependency" (that file's own words for the same harness).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import ssl

import pytest
from fastapi.testclient import TestClient

import app as libapp
import credential_binding
import crew_registry
import identity
import machine_identity
import mtls
import project_registry
import protocol
import reference
import store
import tls_ca

ORCHESTRATOR = identity.Identity(actor="co-library-test", kind="orchestrator")
ACTOR = "test, read-scope-enforcement"

CREW_FENNICK = "crew-token-fennick"
CREW_ALL = "crew-token-all"
CREW_UNSCOPED = "crew-token-unscoped"
CREWLESS = "crewless-token"
SCOPE_OPERATOR = "scope-operator-token"

PHRASE = "zylofoam gasket"

# id, kind, project, status, topics
DOCS = [
    ("fennick/agents/coder", "agent", "fennick", "current", ["widgets"]),
    ("fennick/agents/reviewer", "agent", "fennick", "current", ["widgets"]),
    ("company/agents/other", "agent", "company", "current", ["gizmos"]),
    ("company/agents/second", "agent", "company", "current", ["gizmos"]),
]
ALL_IDS = {d[0] for d in DOCS}
FENNICK_IDS = {d[0] for d in DOCS if d[2] == "fennick"}
COMPANY_IDS = {d[0] for d in DOCS if d[2] == "company"}


def _hash_bodies(iconn):
    for doc_id, body in iconn.execute("SELECT id, body FROM docs").fetchall():
        iconn.execute("UPDATE docs SET body_hash = ? WHERE id = ?",
                      (hashlib.sha256((body or "").encode()).hexdigest(), doc_id))


@pytest.fixture
def client(tmp_path, monkeypatch):
    db = tmp_path / "control.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE project_registry (
            id INTEGER PRIMARY KEY,
            slug TEXT NOT NULL UNIQUE,
            entry TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            updated_by TEXT NOT NULL
        );
        CREATE TABLE project_registry_edits (
            id INTEGER PRIMARY KEY,
            slug TEXT NOT NULL,
            actor TEXT NOT NULL,
            at TEXT NOT NULL,
            changes TEXT NOT NULL
        );
        CREATE TABLE crew_reference_scopes (
            slug TEXT PRIMARY KEY,
            scope TEXT NOT NULL,
            set_by TEXT NOT NULL,
            set_at TEXT NOT NULL
        );
        CREATE TABLE crew_reference_scope_history (
            id INTEGER PRIMARY KEY,
            slug TEXT NOT NULL,
            before TEXT,
            after TEXT,
            actor TEXT NOT NULL,
            at TEXT NOT NULL
        );
    """)
    conn.commit()
    conn.close()

    index = tmp_path / "index.db"
    iconn = sqlite3.connect(index)
    iconn.executescript("""
        CREATE TABLE docs (
            id TEXT PRIMARY KEY, source_ref TEXT, kind TEXT, project TEXT,
            title TEXT, status TEXT, topics TEXT, audience TEXT,
            applies_to TEXT, last_reviewed TEXT, updated_at TEXT, body TEXT,
            body_hash TEXT);
        CREATE VIRTUAL TABLE docs_fts USING fts5(
            id, title, body, topics, content='docs', content_rowid='rowid');
    """)
    for doc_id, kind, project, status, topics in DOCS:
        iconn.execute(
            "INSERT INTO docs (id, source_ref, kind, project, title, status, "
            "topics, audience, applies_to, body, last_reviewed, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (doc_id, f"{doc_id}.md", kind, project, f"title of {doc_id}",
             status, json.dumps(topics), json.dumps([]), json.dumps([]),
             f"body of {doc_id}, the {PHRASE}", "2026-08-01", "2026-08-02"))
    iconn.execute("INSERT INTO docs_fts(rowid, id, title, body, topics) "
                 "SELECT rowid, id, title, body, topics FROM docs")
    _hash_bodies(iconn)
    iconn.commit()
    iconn.close()

    tokens = tmp_path / "api-tokens.json"
    tokens.write_text(json.dumps({
        CREW_FENNICK: {"name": "fennick-crew-agent", "products": ["*"],
                       "crew": "fennick-crew"},
        CREW_ALL: {"name": "all-crew-agent", "products": ["*"],
                   "crew": "all-crew"},
        CREW_UNSCOPED: {"name": "unscoped-crew-agent", "products": ["*"],
                        "crew": "unscoped-crew"},
        CREWLESS: {"name": "crewless-agent", "products": ["*"]},
        SCOPE_OPERATOR: {"name": "scoper", "products": ["*"],
                         "kind": "scope_operator"},
    }))

    monkeypatch.setattr(store, "DB_PATH", db)
    monkeypatch.setattr(reference, "INDEX_DB", index)
    monkeypatch.setattr(identity, "TOKENS", tokens)
    monkeypatch.setattr(store, "WRITES_ENABLED", True)
    monkeypatch.setattr(project_registry, "INSTALL_RECORD",
                        tmp_path / "no-install-record.json")

    project_registry.replace({
        "fennick-crew": {"repos": []}, "all-crew": {"repos": []},
        "unscoped-crew": {"repos": []}}, actor=ACTOR)
    store.set_crew_reference_scope(
        actor=ACTOR, slug="fennick-crew", scope={"projects": ["fennick"]})
    store.set_crew_reference_scope(
        actor=ACTOR, slug="all-crew", scope={"all": True})
    # `unscoped-crew` deliberately gets no row at all.
    return TestClient(libapp.app)


def _h(token):
    return {"Authorization": f"Bearer {token}", protocol.HEADER: str(protocol.CURRENT)}


# --- a crew scoped to one project sees that project and none of another's --


def test_scoped_crew_search_by_query_sees_only_its_project(client):
    r = client.get("/reference/search", params={"q": PHRASE, "limit": 100},
                   headers=_h(CREW_FENNICK))
    assert r.status_code == 200
    assert {d["id"] for d in r.json()["documents"]} == FENNICK_IDS
    assert r.json()["total"] == len(FENNICK_IDS)


def test_scoped_crew_search_by_filter_narrows_within_scope_and_never_widens(
        client):
    own_project = client.get(
        "/reference/search",
        params={"q": PHRASE, "project": "fennick", "limit": 100},
        headers=_h(CREW_FENNICK))
    assert own_project.status_code == 200
    assert {d["id"] for d in own_project.json()["documents"]} == FENNICK_IDS

    other_project = client.get(
        "/reference/search",
        params={"q": PHRASE, "project": "company", "limit": 100},
        headers=_h(CREW_FENNICK))
    assert other_project.status_code == 200
    assert other_project.json()["documents"] == []
    assert other_project.json()["total"] == 0


def test_scoped_crew_list_sees_only_its_project(client):
    r = client.get("/reference/documents", params={"limit": 100},
                   headers=_h(CREW_FENNICK))
    assert r.status_code == 200
    assert {d["id"] for d in r.json()["documents"]} == FENNICK_IDS
    assert r.json()["total"] == len(FENNICK_IDS)


def test_scoped_crew_topics_sees_only_its_project(client):
    r = client.get("/reference/topics", headers=_h(CREW_FENNICK))
    assert r.status_code == 200
    topics = {t["topic"] for t in r.json()["topics"]}
    assert topics == {"widgets"}


def test_scoped_crew_document_read_by_id(client):
    inside = client.get("/reference/documents/fennick/agents/coder",
                        headers=_h(CREW_FENNICK))
    assert inside.status_code == 200
    assert inside.json()["id"] == "fennick/agents/coder"

    outside = client.get("/reference/documents/company/agents/other",
                         headers=_h(CREW_FENNICK))
    assert outside.status_code == 404


def test_an_out_of_scope_read_404s_identically_to_a_missing_id(client):
    missing = client.get("/reference/documents/does/not/exist",
                         headers=_h(CREW_FENNICK))
    out_of_scope = client.get("/reference/documents/company/agents/other",
                              headers=_h(CREW_FENNICK))
    assert missing.status_code == out_of_scope.status_code == 404
    assert missing.json() == out_of_scope.json()


# --- {"all": true} sees both projects ----------------------------------------


def test_all_scope_crew_sees_both_projects(client):
    search = client.get("/reference/search", params={"q": PHRASE, "limit": 100},
                        headers=_h(CREW_ALL))
    assert search.status_code == 200
    assert {d["id"] for d in search.json()["documents"]} == ALL_IDS

    listing = client.get("/reference/documents", params={"limit": 100},
                         headers=_h(CREW_ALL))
    assert listing.status_code == 200
    assert {d["id"] for d in listing.json()["documents"]} == ALL_IDS

    topics = client.get("/reference/topics", headers=_h(CREW_ALL))
    assert topics.status_code == 200
    assert {t["topic"] for t in topics.json()["topics"]} == {"widgets", "gizmos"}

    for doc_id in ALL_IDS:
        assert client.get(f"/reference/documents/{doc_id}",
                          headers=_h(CREW_ALL)).status_code == 200


# --- an unscoped crew sees nothing ------------------------------------------


def test_unscoped_crew_sees_nothing(client):
    search = client.get("/reference/search", params={"q": PHRASE, "limit": 100},
                        headers=_h(CREW_UNSCOPED))
    assert search.status_code == 200
    assert search.json()["documents"] == []
    assert search.json()["total"] == 0

    listing = client.get("/reference/documents", params={"limit": 100},
                         headers=_h(CREW_UNSCOPED))
    assert listing.status_code == 200
    assert listing.json()["documents"] == []
    assert listing.json()["total"] == 0

    topics = client.get("/reference/topics", headers=_h(CREW_UNSCOPED))
    assert topics.status_code == 200
    assert topics.json()["topics"] == []

    for doc_id in ALL_IDS:
        assert client.get(f"/reference/documents/{doc_id}",
                          headers=_h(CREW_UNSCOPED)).status_code == 404


# --- a crew-less credential keeps today's behaviour -------------------------


def test_a_crewless_credential_is_unaffected(client):
    search = client.get("/reference/search", params={"q": PHRASE, "limit": 100},
                        headers=_h(CREWLESS))
    assert search.status_code == 200
    assert {d["id"] for d in search.json()["documents"]} == ALL_IDS

    listing = client.get("/reference/documents", params={"limit": 100},
                         headers=_h(CREWLESS))
    assert listing.status_code == 200
    assert {d["id"] for d in listing.json()["documents"]} == ALL_IDS

    for doc_id in ALL_IDS:
        assert client.get(f"/reference/documents/{doc_id}",
                          headers=_h(CREWLESS)).status_code == 200


# --- GET /search's Reference Room arm applies the same ceiling as
# GET /reference/search — CQ·283's revision closes the gap where it still
# applied only `_bound_scope_clause` and let a scoped crew read past its
# `reference_scope` by calling /search instead of /reference/search --------


def _search_reference_ids(resp):
    body = resp.json()
    return {r["id"] for r in body["results"] if r["vault"] == "reference"}


def test_scoped_crew_search_route_vault_reference_sees_only_its_project(client):
    r = client.get("/search", params={"q": PHRASE, "vault": "reference",
                                       "limit": 100},
                   headers=_h(CREW_FENNICK))
    assert r.status_code == 200, r.text
    assert _search_reference_ids(r) == FENNICK_IDS


def test_scoped_crew_search_route_default_vaults_sees_only_its_project(client):
    r = client.get("/search", params={"q": PHRASE, "limit": 100},
                   headers=_h(CREW_FENNICK))
    assert r.status_code == 200, r.text
    assert _search_reference_ids(r) == FENNICK_IDS


def test_all_scope_crew_sees_both_projects_through_search_route(client):
    for params in ({"q": PHRASE, "vault": "reference", "limit": 100},
                   {"q": PHRASE, "limit": 100}):
        r = client.get("/search", params=params, headers=_h(CREW_ALL))
        assert r.status_code == 200, r.text
        assert _search_reference_ids(r) == ALL_IDS


def test_a_crewless_credential_is_unaffected_through_search_route(client):
    for params in ({"q": PHRASE, "vault": "reference", "limit": 100},
                   {"q": PHRASE, "limit": 100}):
        r = client.get("/search", params=params, headers=_h(CREWLESS))
        assert r.status_code == 200, r.text
        assert _search_reference_ids(r) == ALL_IDS


# --- a scope changed through PUT takes effect on the next read -------------


def test_a_scope_change_through_put_takes_effect_on_the_next_read(client):
    before = client.get("/reference/documents", params={"limit": 100},
                        headers=_h(CREW_FENNICK))
    assert {d["id"] for d in before.json()["documents"]} == FENNICK_IDS

    put = client.put(
        "/registry/crews/fennick-crew/reference_scope",
        headers={"Authorization": f"Bearer {SCOPE_OPERATOR}",
                 protocol.HEADER: "1.2"},
        json={"projects": ["company"]})
    assert put.status_code == 200, put.text
    assert put.json()["changed"] is True

    after = client.get("/reference/documents", params={"limit": 100},
                       headers=_h(CREW_FENNICK))
    assert after.status_code == 200
    assert {d["id"] for d in after.json()["documents"]} == COMPANY_IDS


# --- a carded credential gets both limits: its slip's profile AND its
# crew's scope ----------------------------------------------------------------
#
# Its own fixture, copying the mTLS harness `test_library_card_credential.py`
# builds for its own `profile_client` fixture — a card is accepted on the
# mutual-TLS listener only (contract §2.6), and that file's own comment says
# why this is copied rather than imported: "so this file has no test-to-test
# dependency."

MACHINE = "macbook"


def _der(cert_path):
    return ssl.PEM_cert_to_DER_cert(cert_path.read_text())


def _uri(machine):
    return f"{machine_identity.MACHINE_URI_PREFIX}{machine}"


class _OverMTLS:
    def __init__(self, app, der, uri):
        self.app = app
        self.info = {"peer_cert": {"subjectAltName": (("URI", uri),)},
                     "peer_cert_der": der}

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            scope = {**scope, "extensions": {
                **scope.get("extensions", {}), mtls.EXTENSION_KEY: self.info}}
        await self.app(scope, receive, send)


def _register(db, machine, der):
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO machine_certificates "
        "(machine, fingerprint_sha256, not_after, status, created_at, custody) "
        "VALUES (?, ?, '2099-01-01', ?, '2026-01-01', 'hardware')",
        (machine, hashlib.sha256(der).hexdigest(), "active"))
    conn.commit()
    conn.close()


def _insert_card(*, item_id, product="fennick", crew=None, profile=None):
    card_id = "card_test1"
    secret = "card.test-secret-1"
    conn = sqlite3.connect(store.DB_PATH)
    conn.execute(
        "INSERT INTO library_cards (id, actor, product, item_id, slip_id, "
        "protocol_version, state, issued_at, secret_sha256, bound_machine, "
        "crew, profile) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (card_id, "an-actor", product, item_id, "slip_test1", protocol.CURRENT,
         "active", "2026-11-01 00:00:00",
         credential_binding.sha256_token(secret), MACHINE, crew, profile))
    conn.commit()
    conn.close()
    return card_id, secret


CARD_ORCHESTRATOR = identity.Identity(actor="co-library-test", kind="orchestrator")


@pytest.fixture
def card_client(tmp_path, monkeypatch):
    db = tmp_path / "control.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE library_cards (
            id TEXT PRIMARY KEY, actor TEXT, product TEXT, item_id TEXT,
            slip_id TEXT UNIQUE, protocol_version INTEGER, state TEXT,
            issued_at TEXT, revoked_at TEXT, secret_sha256 TEXT UNIQUE,
            bound_machine TEXT, crew TEXT, profile TEXT,
            revoked_cause TEXT, revoked_by TEXT, revocation_detail TEXT);
        CREATE TABLE profiles (
            id INTEGER PRIMARY KEY, project TEXT NOT NULL, variant TEXT NOT NULL,
            include TEXT NOT NULL, claude_md_extras TEXT NOT NULL,
            created_at TEXT NOT NULL, created_by TEXT NOT NULL,
            updated_at TEXT NOT NULL, updated_by TEXT NOT NULL,
            UNIQUE (project, variant));
        CREATE TABLE machine_certificates (
            id INTEGER PRIMARY KEY, machine TEXT NOT NULL,
            fingerprint_sha256 TEXT NOT NULL UNIQUE, not_after TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'revoked')),
            revoked_at TEXT, note TEXT, created_at TEXT NOT NULL,
            custody TEXT NOT NULL CHECK (custody IN ('hardware', 'file')));
        CREATE TABLE crew_reference_scopes (
            slug TEXT PRIMARY KEY,
            scope TEXT NOT NULL,
            set_by TEXT NOT NULL,
            set_at TEXT NOT NULL
        );
        CREATE TABLE crew_reference_scope_history (
            id INTEGER PRIMARY KEY,
            slug TEXT NOT NULL,
            before TEXT,
            after TEXT,
            actor TEXT NOT NULL,
            at TEXT NOT NULL
        );
    """)
    conn.commit()
    conn.close()

    index = tmp_path / "index.db"
    iconn = sqlite3.connect(index)
    iconn.executescript("""
        CREATE TABLE docs (
            id TEXT PRIMARY KEY, source_ref TEXT, kind TEXT, project TEXT,
            title TEXT, status TEXT, topics TEXT, audience TEXT,
            last_reviewed TEXT, updated_at TEXT, body TEXT, body_hash TEXT,
            frontmatter_extra TEXT);
    """)
    for doc_id, kind, project in (
            ("fennick/agents/coder", "agent", "fennick"),
            ("company/agents/other", "agent", "company"),
            ("company/skills/other", "skill", "company")):
        body = f"body of {doc_id}"
        iconn.execute(
            "INSERT INTO docs (id, source_ref, kind, project, title, status, "
            "topics, audience, body, body_hash, last_reviewed, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (doc_id, f"{doc_id}.md", kind, project, f"title of {doc_id}",
             "current", "[]", json.dumps(["coder"]), body,
             hashlib.sha256(body.encode()).hexdigest(), "2026-08-01",
             "2026-08-02"))
    iconn.commit()
    iconn.close()

    monkeypatch.setattr(store, "DB_PATH", db)
    monkeypatch.setattr(store, "WRITES_ENABLED", True)
    monkeypatch.setattr(reference, "INDEX_DB", index)
    crew_registry.profile_put(
        CARD_ORCHESTRATOR, "wide", "daytime",
        [{"kind": "agent", "project": ["fennick", "company"]}], [])
    store.set_crew_reference_scope(
        actor=ACTOR, slug="narrow-crew", scope={"projects": ["company"]})

    ca_cert, ca_key = tls_ca.make_ca(tmp_path)
    cert, _ = tls_ca.make_cert(tmp_path, MACHINE, ca_cert, ca_key,
                               uri_names=(_uri(MACHINE),))
    _register(db, MACHINE, _der(cert))
    return TestClient(_OverMTLS(libapp.app, _der(cert), _uri(MACHINE)))


def test_carded_credential_sees_only_the_intersection_of_profile_and_crew_scope(
        card_client):
    _, secret = _insert_card(item_id="task_a", crew="narrow-crew",
                             profile="wide/daytime")
    headers = {"Authorization": f"Bearer {secret}",
              protocol.HEADER: str(protocol.CURRENT)}

    # In both the profile (kind=agent, project in [fennick, company]) and
    # the crew's scope (project=company) — the intersection admits it.
    in_both = card_client.get("/reference/documents/company/agents/other",
                              headers=headers)
    assert in_both.status_code == 200, in_both.text

    # In the profile but outside the crew's scope (project=fennick).
    profile_only = card_client.get("/reference/documents/fennick/agents/coder",
                                   headers=headers)
    assert profile_only.status_code == 404

    # In the crew's scope but outside the profile (kind=skill, not agent).
    scope_only = card_client.get("/reference/documents/company/skills/other",
                                 headers=headers)
    assert scope_only.status_code == 404


# --- GET /reference/history applies the crew's scope ------------------------
#
# Round 3's reviewer found no direct test of this route under a crew scope.
# The fake history lists one commit touching a document in each project, so
# the per-row check is exercised as well as the known-project check.


def _fake_history(monkeypatch):
    calls = []

    def fake_commit_history(project, *, limit, offset):
        calls.append(project)
        return [{"commit": "c0ffee", "committed_at": "2026-08-02T00:00:00Z",
                 "subject": "edit both",
                 "files": [("M", "fennick/agents/coder.md"),
                           ("M", "company/agents/other.md")]}]

    monkeypatch.setattr(reference, "commit_history", fake_commit_history)
    return calls


def _history_ids(resp):
    return {row["doc_id"] for row in resp.json()["history"]}


def test_history_of_an_out_of_scope_project_answers_like_an_unknown_one(
        client, monkeypatch):
    calls = _fake_history(monkeypatch)
    out = client.get("/reference/history", params={"project": "company"},
                     headers=_h(CREW_FENNICK))
    unknown = client.get("/reference/history",
                         params={"project": "no-such-project"},
                         headers=_h(CREW_FENNICK))
    assert out.status_code == unknown.status_code == 400
    assert out.json()["error"] == unknown.json()["error"]
    assert calls == []


def test_history_of_an_in_scope_project_lists_only_in_scope_documents(
        client, monkeypatch):
    _fake_history(monkeypatch)
    r = client.get("/reference/history", params={"project": "fennick"},
                   headers=_h(CREW_FENNICK))
    assert r.status_code == 200
    assert _history_ids(r) == {"fennick/agents/coder"}


def test_history_for_an_all_scope_crew_reads_every_project(client, monkeypatch):
    _fake_history(monkeypatch)
    r = client.get("/reference/history", params={"project": "company"},
                   headers=_h(CREW_ALL))
    assert r.status_code == 200
    assert _history_ids(r) == {"fennick/agents/coder", "company/agents/other"}


def test_history_for_an_unscoped_crew_knows_no_project(client, monkeypatch):
    calls = _fake_history(monkeypatch)
    r = client.get("/reference/history", params={"project": "fennick"},
                   headers=_h(CREW_UNSCOPED))
    assert r.status_code == 400
    assert calls == []
