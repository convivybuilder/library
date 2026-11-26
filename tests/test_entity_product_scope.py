"""A credential's entity narrows its product scope across every vault
(CQ·264, library-protocol §2.7): work items, signals, run records, review
records, ledgers and ledger entries.

Fixture entities are synthetic (`acme`, `beta`) and fixture crew slugs are
synthetic (`oldmill`, `harrow`) — no real crew or entity name.
"""
from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

import app as libapp
import identity
import project_registry
import projects
import protocol
import reference
import runs
import store

OLDMILL = "oldmill-crew-token"
HARROW = "harrow-crew-token"
UNASSIGNED = "unassigned-crew-token"
PLAIN_CLIENT = "plain-client-token"


def _h(token: str) -> dict:
    return {"Authorization": f"Bearer {token}",
            protocol.HEADER: str(protocol.CURRENT)}


@pytest.fixture
def env(tmp_path, monkeypatch, vector_index):
    db = tmp_path / "control.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE issue_items (
            id TEXT PRIMARY KEY, product TEXT, title TEXT, body TEXT, refs TEXT,
            severity TEXT, state TEXT, claimed_by TEXT, claimed_by_crew TEXT, claimed_at TEXT,
            resolution TEXT, resolved_by TEXT, resolved_at TEXT, outcome_note TEXT,
            once_key TEXT UNIQUE, created_by TEXT, created_at TEXT, run_id TEXT,
            type TEXT, created_by_kind TEXT, needs TEXT, park_reason TEXT,
            unpark_condition TEXT, parked_at TEXT, embedded_at TEXT,
            parent_id TEXT, topics TEXT, maturity TEXT, specification TEXT,
            definition_of_done TEXT, prerequisites TEXT,
            model_choice TEXT, model_reason TEXT, model_set_by_client TEXT,
            model_acting_human TEXT, model_set_at TEXT,
            model_signing_certificate_sha256 TEXT,
            found_during TEXT, item_key TEXT, short_description TEXT);
        CREATE TABLE issue_item_key_counters (
            scope_kind TEXT, scope_id TEXT, next_value INTEGER,
            PRIMARY KEY (scope_kind, scope_id));
        CREATE TABLE issue_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT, actor TEXT,
            from_state TEXT, to_state TEXT, note TEXT, at TEXT);
        CREATE TABLE issue_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT, actor TEXT,
            kind TEXT, body TEXT, run_id TEXT, at TEXT);
        CREATE TABLE issue_leases (
            id TEXT PRIMARY KEY, root_id TEXT, taken_for TEXT, holder TEXT, holder_crew TEXT,
            run_id TEXT, taken_at TEXT, heartbeat_at TEXT, released_at TEXT,
            release_reason TEXT, released_by TEXT, note TEXT);
        CREATE UNIQUE INDEX ix_live_root ON issue_leases (root_id)
            WHERE released_at IS NULL;
        CREATE TABLE corrections_queues (
            id TEXT PRIMARY KEY, product TEXT UNIQUE, created_at TEXT);
        CREATE TABLE signals (
            id TEXT PRIMARY KEY, source TEXT, stream TEXT, kind TEXT, actor TEXT,
            ingested_by TEXT, product TEXT, refs TEXT, body TEXT, meta TEXT,
            privacy_class TEXT, produced_at TEXT, ingested_at TEXT,
            embedded_at TEXT, dedup_key TEXT, acting_human TEXT);
        CREATE TABLE signal_acks (
            id TEXT PRIMARY KEY, signal_id TEXT, identity TEXT, acked_at TEXT);
        CREATE UNIQUE INDEX uq_signal_acks_signal_identity
            ON signal_acks (signal_id, identity);
        CREATE TABLE review_records (
            id TEXT PRIMARY KEY, repo_identity TEXT, product TEXT, pr INTEGER,
            reviewed_ref TEXT, role TEXT, run_id TEXT, identity_key TEXT,
            verdict TEXT, findings TEXT, prose TEXT, paths TEXT, doc_ids TEXT,
            item_ids TEXT, auth TEXT, auth_reason TEXT, verdict_bound INTEGER,
            content_sha TEXT, version INTEGER, source_comment_id TEXT,
            signal_id TEXT, created_at TEXT, updated_at TEXT);
        CREATE TABLE project_registry (
            id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE,
            entry TEXT NOT NULL, updated_at TEXT NOT NULL,
            updated_by TEXT NOT NULL);
        CREATE TABLE crew_reference_scopes (
            slug TEXT PRIMARY KEY, scope TEXT NOT NULL,
            set_by TEXT NOT NULL, set_at TEXT NOT NULL);
        CREATE TABLE ledgers (
            id TEXT PRIMARY KEY, scope_kind TEXT NOT NULL,
            scope_id TEXT NOT NULL, warn_usd_micro INTEGER,
            soft_cap_usd_micro INTEGER, hard_cap_usd_micro INTEGER,
            per_run_cap_usd_micro INTEGER, subscription_cap_usd_micro INTEGER,
            state TEXT NOT NULL DEFAULT 'live', granted_by TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE UNIQUE INDEX uq_ledgers_one_live_per_scope
            ON ledgers (scope_kind, scope_id) WHERE state = 'live';
        CREATE TABLE ledger_days (
            ledger_id TEXT NOT NULL, day TEXT NOT NULL,
            spent_usd_micro INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL, PRIMARY KEY (ledger_id, day));
        CREATE TABLE ledger_entries (
            id TEXT PRIMARY KEY, ledger_id TEXT NOT NULL, day TEXT NOT NULL,
            usd_micro INTEGER NOT NULL, at TEXT NOT NULL,
            ingested_at TEXT NOT NULL, source TEXT NOT NULL,
            product TEXT NOT NULL, run_id TEXT, agent TEXT, model TEXT,
            item_id TEXT, epic_id TEXT, person TEXT, team TEXT,
            reported_by TEXT NOT NULL, dedup_key TEXT UNIQUE, lane TEXT,
            voided_at TEXT, voided_by TEXT, void_reason TEXT);
    """)
    conn.executemany(
        "INSERT INTO issue_items (id, product, title, type, state, created_at, "
        "once_key) VALUES (?,?,?,?,?,?,?)",
        [("item_oldmill", "oldmill", "An oldmill task", "task", "open",
          "2026-11-01 00:00:00.000000", "k-oldmill"),
         ("item_harrow", "harrow", "A harrow task", "task", "open",
          "2026-11-01 00:00:00.000000", "k-harrow")])
    conn.executemany(
        "INSERT INTO signals (id, product, kind, body, privacy_class, "
        "ingested_at) VALUES (?,?,?,?,?,?)",
        [("sig_oldmill", "oldmill", "note", "an oldmill note", "internal",
          "2026-11-01 00:00:00.000000"),
         ("sig_harrow", "harrow", "note", "a harrow note", "internal",
          "2026-11-01 00:00:00.000000")])
    conn.executemany(
        "INSERT INTO review_records (id, repo_identity, product, reviewed_ref, "
        "role, identity_key, verdict, findings, prose, paths, doc_ids, "
        "item_ids, auth, verdict_bound, content_sha, version, created_at, "
        "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [("rev_oldmill", "github.com/example/oldmill", "oldmill",
          "a" * 40, "reviewer", "content:a", "APPROVE", "[]", "",
          "[]", json.dumps(["doc-oldmill"]), "[]", "unverified", 0,
          "x" * 64, 1, "2026-11-01 00:00:00.000000",
          "2026-11-01 00:00:00.000000"),
         ("rev_harrow", "github.com/example/harrow", "harrow",
          "b" * 40, "reviewer", "content:b", "APPROVE", "[]", "",
          "[]", json.dumps(["doc-harrow"]), "[]", "unverified", 0,
          "y" * 64, 1, "2026-11-01 00:00:00.000000",
          "2026-11-01 00:00:00.000000")])
    # The crews this file's credentials name read the whole Reference Room,
    # so its reads test entity and product narrowing alone. A crew's own
    # read scope is tested in test_crew_read_scope_enforcement.py.
    conn.executemany(
        "INSERT INTO crew_reference_scopes (slug, scope, set_by, set_at) "
        "VALUES (?,?,?,?)",
        [(slug, json.dumps({"all": True}), "t", "2026-11-01 00:00:00.000000")
         for slug in ("oldmill", "harrow", "unassigned-crew")])
    conn.executemany(
        "INSERT INTO project_registry (slug, entry, updated_at, updated_by) "
        "VALUES (?,?,?,?)",
        [("oldmill", json.dumps({"repos": ["oldmill-app"], "entity": "acme"}),
          "2026-11-01 00:00:00.000000", "t"),
         ("harrow", json.dumps({"repos": ["harrow-app"], "entity": "beta"}),
          "2026-11-01 00:00:00.000000", "t"),
         # Registered, but assigned no entity — distinct from a crew the
         # registry holds no row for at all (§2.7 rule 1 refuses that one).
         ("unassigned-crew", json.dumps({"repos": []}),
          "2026-11-01 00:00:00.000000", "t")])
    conn.commit()
    conn.close()

    tokens = tmp_path / "api-tokens.json"
    tokens.write_text(json.dumps({
        OLDMILL: {"name": "oldmill-crew", "products": ["*"], "crew": "oldmill"},
        HARROW: {"name": "harrow-crew", "products": ["*"], "crew": "harrow"},
        UNASSIGNED: {"name": "unassigned-crew", "products": ["*"],
                    "crew": "unassigned-crew"},
    }))
    clients = tmp_path / "client-tokens.json"
    clients.write_text(json.dumps({
        PLAIN_CLIENT: {"name": "orient", "products": ["*"]}}))
    install_record = tmp_path / "install.json"
    install_record.write_text(json.dumps({"entities": ["acme", "beta"]}))
    registry = tmp_path / "projects.json"
    # Non-empty, so `projects.private_repos()` reads as "nothing is
    # private" rather than "the registry could not be read" — `_Snapshot.
    # private_repos` treats an empty dict the same as an unreadable file,
    # on purpose, for a reason that has nothing to do with this fixture.
    registry.write_text(json.dumps({
        "oldmill": {"repos": ["oldmill-app"]},
        "harrow": {"repos": ["harrow-app"]}}))

    # An empty Reference Room index — no document, just the table — so
    # `GET /reference/documents` has something to open rather than hitting
    # `LIBRARY_KB_INDEX`'s own unavailable-index 503.
    index = tmp_path / "index.db"
    iconn = sqlite3.connect(index)
    iconn.executescript("""
        CREATE TABLE docs (
            id TEXT PRIMARY KEY, source_ref TEXT, kind TEXT, project TEXT,
            title TEXT, status TEXT, topics TEXT, audience TEXT,
            last_reviewed TEXT, updated_at TEXT, body TEXT, body_hash TEXT);
    """)
    iconn.commit()
    iconn.close()

    vector_index(db)
    monkeypatch.setattr(store, "DB_PATH", db)
    monkeypatch.setattr(reference, "INDEX_DB", index)
    monkeypatch.setattr(store, "WRITES_ENABLED", True)
    monkeypatch.setattr(identity, "TOKENS", tokens)
    monkeypatch.setattr(identity, "CLIENT_TOKENS", clients)
    monkeypatch.setattr(project_registry, "INSTALL_RECORD", install_record)
    monkeypatch.setattr(projects, "REGISTRY_PATH", registry)
    projects.reload()

    # One ledger and one entry per product, through the real write helpers so
    # every column and constraint they maintain is exercised rather than
    # hand-copied.
    for product in ("oldmill", "harrow"):
        ledger = store.ensure_live_ledger("project", product)
        store.record_spend({
            "ledger_id": ledger["id"], "day": libapp.local_day(),
            "usd_micro": 1_000_000, "source": "app", "product": product,
            "reported_by": "t"})

    yield TestClient(libapp.app)
    projects.reload()


# --- work items (the Chart House) -------------------------------------------


def test_a_crew_credentials_entity_lists_only_its_own_items(env):
    r = env.get("/items", headers=_h(OLDMILL))
    assert r.status_code == 200, r.text
    ids = {i["id"] for i in r.json()["items"]}
    assert ids == {"item_oldmill"}


def test_a_crew_credential_reads_its_own_item(env):
    r = env.get("/items/item_oldmill", headers=_h(OLDMILL))
    assert r.status_code == 200, r.text


def test_a_crew_credential_gets_404_for_another_entitys_item(env):
    r = env.get("/items/item_harrow", headers=_h(OLDMILL))
    assert r.status_code == 404


def test_the_other_crews_entity_sees_the_mirror_image(env):
    r = env.get("/items", headers=_h(HARROW))
    assert r.status_code == 200, r.text
    ids = {i["id"] for i in r.json()["items"]}
    assert ids == {"item_harrow"}
    assert env.get("/items/item_oldmill", headers=_h(HARROW)).status_code == 404
    assert env.get("/items/item_harrow", headers=_h(HARROW)).status_code == 200


# --- signals (the Archives) --------------------------------------------------


def test_a_crew_credentials_entity_lists_only_its_own_signals(env):
    r = env.get("/signals", headers=_h(OLDMILL))
    assert r.status_code == 200, r.text
    ids = {s["id"] for s in r.json()["signals"]}
    assert ids == {"sig_oldmill"}


def test_a_crew_credential_gets_404_for_another_entitys_signal(env):
    assert env.get("/signals/sig_oldmill", headers=_h(OLDMILL)).status_code == 200
    assert env.get("/signals/sig_harrow", headers=_h(OLDMILL)).status_code == 404


# --- run records (the Archives, through the Bosun's register) --------------


def test_a_crew_credentials_entity_sees_only_its_own_run_records(env, monkeypatch):
    monkeypatch.setattr(runs, "snapshot", lambda **kw: {
        "available": True, "reason": None, "generated_at": "2026-11-01T00:00:00Z",
        "runs": [{"run_id": "run-oldmill", "repo": "oldmill"},
                {"run_id": "run-harrow", "repo": "harrow"}]})
    r = env.get("/runs", headers=_h(OLDMILL))
    assert r.status_code == 200, r.text
    repos = {run["repo"] for run in r.json()["runs"]}
    assert repos == {"oldmill"}


def test_the_other_entitys_credential_sees_none_of_the_first_entitys_runs(
        env, monkeypatch):
    monkeypatch.setattr(runs, "snapshot", lambda **kw: {
        "available": True, "reason": None, "generated_at": "2026-11-01T00:00:00Z",
        "runs": [{"run_id": "run-oldmill", "repo": "oldmill"},
                {"run_id": "run-harrow", "repo": "harrow"}]})
    r = env.get("/runs", headers=_h(HARROW))
    assert r.status_code == 200, r.text
    repos = {run["repo"] for run in r.json()["runs"]}
    assert repos == {"harrow"}


# --- review records -----------------------------------------------------------


def test_a_crew_credentials_entity_lists_only_its_own_review_records(env):
    r = env.get("/review-records", headers=_h(OLDMILL),
               params={"doc_id": "doc-oldmill"})
    assert r.status_code == 200, r.text
    ids = {rec["id"] for rec in r.json()["review_records"]}
    assert ids == {"rev_oldmill"}

    r = env.get("/review-records", headers=_h(OLDMILL),
               params={"doc_id": "doc-harrow"})
    assert r.status_code == 200, r.text
    assert r.json()["review_records"] == []


def test_a_crew_credential_gets_404_for_another_entitys_review_record(env):
    assert env.get("/review-records/rev_oldmill",
                   headers=_h(OLDMILL)).status_code == 200
    assert env.get("/review-records/rev_harrow",
                   headers=_h(OLDMILL)).status_code == 404


# --- ledgers and ledger entries ----------------------------------------------


def test_a_crew_credentials_entity_lists_only_its_own_ledger(env):
    r = env.get("/ledgers", headers=_h(OLDMILL))
    assert r.status_code == 200, r.text
    scope_ids = {ledger["scope_id"] for ledger in r.json()["ledgers"]}
    assert scope_ids == {"oldmill"}


def test_a_crew_credentials_entity_lists_only_its_own_ledger_entries(env):
    r = env.get("/ledger-entries", headers=_h(OLDMILL))
    assert r.status_code == 200, r.text
    products = {e["product"] for e in r.json()["entries"]}
    assert products == {"oldmill"}


def test_the_other_entitys_credential_sees_none_of_the_first_entitys_ledger(env):
    r = env.get("/ledgers", headers=_h(HARROW))
    assert r.status_code == 200, r.text
    scope_ids = {ledger["scope_id"] for ledger in r.json()["ledgers"]}
    assert scope_ids == {"harrow"}


# --- an unassigned crew and an entity-less client answer as before ----------


def test_an_unassigned_crews_credential_sees_every_product_as_before(env):
    r = env.get("/items", headers=_h(UNASSIGNED))
    assert r.status_code == 200, r.text
    ids = {i["id"] for i in r.json()["items"]}
    assert ids == {"item_oldmill", "item_harrow"}


def test_an_entity_less_approved_client_sees_every_product_as_before(env):
    r = env.get("/items", headers=_h(PLAIN_CLIENT))
    assert r.status_code == 200, r.text
    ids = {i["id"] for i in r.json()["items"]}
    assert ids == {"item_oldmill", "item_harrow"}


# --- /whoami ------------------------------------------------------------------


def test_whoami_reports_entity_for_a_narrowed_crew_credential(env):
    body = env.get("/whoami", headers=_h(OLDMILL)).json()
    assert body["entity"] == "acme"
    assert body["products"] == ["*"]


def test_whoami_reports_null_entity_for_an_unassigned_crew(env):
    body = env.get("/whoami", headers=_h(UNASSIGNED)).json()
    assert body["entity"] is None


def test_whoami_reports_null_entity_for_an_entity_less_client(env):
    body = env.get("/whoami", headers=_h(PLAIN_CLIENT)).json()
    assert body["entity"] is None


def test_whoami_reports_crew_for_a_crew_bound_credential_and_null_for_an_unbound_one(
        env):
    bound = env.get("/whoami", headers=_h(OLDMILL)).json()
    assert bound["crew"] == "oldmill"
    assert bound["profile"] is None
    unbound = env.get("/whoami", headers=_h(PLAIN_CLIENT)).json()
    assert unbound["crew"] is None
    assert unbound["profile"] is None


# --- the Reference Room applies no product scope, narrowed or not -----------


def test_a_narrowed_credential_reads_the_reference_room_unchanged(env):
    """§2.7: "The Reference Room applies no product scope" — a narrowed
    crew credential's `/reference/*` read is unaffected, because the read
    ceiling reads `ident.profile` and the crew's `reference_scope`, never
    `ident.products`. `oldmill`'s scope is `{"all": true}` here."""
    narrowed = identity.resolve(f"Bearer {OLDMILL}")
    plain = identity.resolve(f"Bearer {PLAIN_CLIENT}")
    assert narrowed is not None and plain is not None
    assert narrowed.entity == "acme"
    assert narrowed.products != plain.products
    assert narrowed.profile is None and plain.profile is None
    r1 = env.get("/reference/documents", headers=_h(OLDMILL))
    r2 = env.get("/reference/documents", headers=_h(PLAIN_CLIENT))
    assert r1.status_code == 200, r1.text
    assert r2.status_code == 200, r2.text
    assert r1.json() == r2.json()
