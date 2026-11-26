"""`PUT`/`DELETE /registry/crews/{slug}/reference_scope` (platform/decisions/
0107, library's read-scope slice 1, CQ·282), and `GET /registry` serving
`reference_scope` at negotiated minor 1.2 and above.

**Fixture built on `test_registry_route.py`'s shape**: a hand-built
`control.db` carrying `project_registry` plus the two new tables this slice
adds, and a hand-built knowledge index (`test_reference_reads.py`'s shape)
carrying a few `docs.project` values for the 422 validation to check
against.

Fixture slugs are synthetic (`oldmill`, `quill`) — no real crew name.
"""
from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

import app as libapp
import identity
import project_registry
import protocol
import reference
import store

ACTOR = "test, 2026-11-18"
SCOPE_OPERATOR = "scope-operator-token"
ORCHESTRATOR = "orchestrator-token"
AGENT_UNGRANTED = "agent-token-ungranted"

REGISTRY = {
    "oldmill": {"repos": ["oldmill-app"], "private": False},
    "quill": {"repos": [], "private": True, "aliases": ["scribe"]},
}

KNOWN_KB_PROJECTS = ("platform", "engineering-practice", "knowledge", "oldmill")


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
    """)
    for i, project in enumerate(KNOWN_KB_PROJECTS):
        iconn.execute(
            "INSERT INTO docs (id, project, body) VALUES (?, ?, ?)",
            (f"{project}/decisions/000{i}-x", project, "body"))
    iconn.commit()
    iconn.close()

    tokens = tmp_path / "api-tokens.json"
    tokens.write_text(json.dumps({
        SCOPE_OPERATOR: {"name": "scoper", "products": ["*"],
                         "kind": "scope_operator"},
        ORCHESTRATOR: {"name": "co", "products": ["*"],
                       "kind": "orchestrator"},
        AGENT_UNGRANTED: {"name": "plain-agent", "products": ["*"]},
    }))

    monkeypatch.setattr(store, "DB_PATH", db)
    monkeypatch.setattr(identity, "TOKENS", tokens)
    monkeypatch.setattr(reference, "INDEX_DB", index)
    monkeypatch.setattr(store, "WRITES_ENABLED", True)
    monkeypatch.setattr(project_registry, "INSTALL_RECORD",
                        tmp_path / "no-install-record.json")
    return TestClient(libapp.app)


def _seed(document=None):
    project_registry.replace(document if document is not None else REGISTRY,
                             actor=ACTOR)


def _h(token=SCOPE_OPERATOR, version="1.2"):
    return {"Authorization": f"Bearer {token}", protocol.HEADER: version}


def _history(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM crew_reference_scope_history ORDER BY id")]
    finally:
        conn.close()


# --- capability and transport -----------------------------------------------


def test_refuses_without_any_transport_authentication(client):
    _seed()
    r = client.put("/registry/crews/oldmill/reference_scope",
                   headers={protocol.HEADER: "1.2"},
                   json={"projects": ["oldmill"]})
    assert r.status_code == 401


def test_an_orchestrator_credential_is_refused(client):
    """`registry.write`/`registry.read` play no part — only `registry.scope`
    gates this route."""
    _seed()
    r = client.put("/registry/crews/oldmill/reference_scope",
                   headers=_h(ORCHESTRATOR), json={"projects": ["oldmill"]})
    assert r.status_code == 403
    assert "registry.scope" in r.json()["error"]


def test_an_ungranted_agent_is_refused(client):
    _seed()
    r = client.delete("/registry/crews/oldmill/reference_scope",
                      headers=_h(AGENT_UNGRANTED))
    assert r.status_code == 403
    assert "registry.scope" in r.json()["error"]


# --- the version gate --------------------------------------------------------


@pytest.mark.parametrize("version", ["1", "1.0", "1.1"])
def test_put_below_minor_2_is_refused(client, version):
    _seed()
    r = client.put("/registry/crews/oldmill/reference_scope",
                   headers=_h(version=version), json={"projects": ["oldmill"]})
    assert r.status_code == 400
    assert "Library-Protocol: 1.2" in r.json()["hint"]


@pytest.mark.parametrize("version", ["1", "1.0", "1.1"])
def test_delete_below_minor_2_is_refused(client, version):
    _seed()
    r = client.delete("/registry/crews/oldmill/reference_scope",
                      headers=_h(version=version))
    assert r.status_code == 400
    assert "Library-Protocol: 1.2" in r.json()["hint"]


# --- the registry's own 503/404 ----------------------------------------------


def test_empty_registry_refuses_503(client):
    r = client.put("/registry/crews/oldmill/reference_scope",
                   headers=_h(), json={"projects": ["oldmill"]})
    assert r.status_code == 503
    assert "empty" in r.json()["error"]


def test_unknown_slug_refuses_404(client):
    _seed()
    r = client.put("/registry/crews/nonexistent/reference_scope",
                   headers=_h(), json={"projects": ["oldmill"]})
    assert r.status_code == 404
    assert "nonexistent" in r.json()["error"]
    assert "registry" in r.json()["error"]


def test_an_underscore_prefixed_key_is_not_a_crew(client):
    _seed({**REGISTRY, "_scopes": {"platform": {}}})
    r = client.put("/registry/crews/_scopes/reference_scope",
                   headers=_h(), json={"projects": ["oldmill"]})
    assert r.status_code == 404


def test_delete_of_an_unknown_slug_refuses_404(client):
    _seed()
    r = client.delete("/registry/crews/nonexistent/reference_scope",
                      headers=_h())
    assert r.status_code == 404


# --- body validation (400) ---------------------------------------------------


@pytest.mark.parametrize("body", [
    None, [], "nope", {}, {"projects": [], "all": True},
    {"projects": ["oldmill"], "extra": 1},
])
def test_malformed_body_refuses_400(client, body):
    _seed()
    r = client.put("/registry/crews/oldmill/reference_scope",
                   headers=_h(), json=body)
    assert r.status_code == 400


def test_empty_projects_list_refuses_400(client):
    _seed()
    r = client.put("/registry/crews/oldmill/reference_scope",
                   headers=_h(), json={"projects": []})
    assert r.status_code == 400


def test_a_non_string_project_entry_refuses_400(client):
    _seed()
    r = client.put("/registry/crews/oldmill/reference_scope",
                   headers=_h(), json={"projects": ["platform", 1]})
    assert r.status_code == 400


def test_a_duplicate_project_entry_refuses_400(client):
    _seed()
    r = client.put("/registry/crews/oldmill/reference_scope",
                   headers=_h(), json={"projects": ["platform", "platform"]})
    assert r.status_code == 400


@pytest.mark.parametrize("all_value", [False, "true", 1, "yes"])
def test_all_other_than_literal_true_refuses_400(client, all_value):
    _seed()
    r = client.put("/registry/crews/oldmill/reference_scope",
                   headers=_h(), json={"all": all_value})
    assert r.status_code == 400


# --- 422: unknown knowledge-base projects ------------------------------------


def test_unknown_kb_projects_refuse_422_naming_them(client):
    _seed()
    r = client.put("/registry/crews/oldmill/reference_scope", headers=_h(),
                   json={"projects": ["platform", "no-such-project", "zzz"]})
    assert r.status_code == 422
    assert r.json()["unknown"] == ["no-such-project", "zzz"]
    assert "unknown knowledge-base project" in r.json()["error"]


def test_a_kb_project_that_is_not_a_registry_slug_is_accepted(client):
    """The validation is against `docs.project`, never against registry
    slugs — `platform`, `engineering-practice` and `knowledge` are
    knowledge-base projects and none of them is a row in `REGISTRY`."""
    _seed()
    r = client.put("/registry/crews/oldmill/reference_scope", headers=_h(),
                   json={"projects": ["platform", "engineering-practice",
                                      "knowledge"]})
    assert r.status_code == 200, r.text
    assert r.json()["reference_scope"] == {
        "projects": ["engineering-practice", "knowledge", "platform"]}


def test_all_true_names_no_project_so_422_never_fires(client):
    _seed()
    r = client.put("/registry/crews/oldmill/reference_scope",
                   headers=_h(), json={"all": True})
    assert r.status_code == 200, r.text


# --- success shape, changed:false, and history --------------------------------


def test_put_sets_a_scope_and_writes_one_history_row(client, tmp_path):
    _seed()
    r = client.put("/registry/crews/oldmill/reference_scope", headers=_h(),
                   json={"projects": ["oldmill", "platform"]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["slug"] == "oldmill"
    assert body["reference_scope"] == {"projects": ["oldmill", "platform"]}
    assert body["previous"] is None
    assert body["changed"] is True
    assert body["set_by"] == "scoper"
    assert body["set_at"]

    history = _history(store.DB_PATH)
    assert len(history) == 1
    assert history[0]["slug"] == "oldmill"
    assert history[0]["before"] is None
    assert json.loads(history[0]["after"]) == {"projects": ["oldmill", "platform"]}
    assert history[0]["actor"] == "scoper"


def test_put_of_the_value_already_stored_is_a_no_op(client):
    _seed()
    first = client.put("/registry/crews/oldmill/reference_scope", headers=_h(),
                       json={"projects": ["platform"]})
    assert first.status_code == 200, first.text

    second = client.put("/registry/crews/oldmill/reference_scope", headers=_h(),
                        json={"projects": ["platform"]})
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["changed"] is False
    assert body["reference_scope"] == {"projects": ["platform"]}
    assert body["previous"] == {"projects": ["platform"]}
    assert body["set_by"] == first.json()["set_by"]
    assert body["set_at"] == first.json()["set_at"]

    assert len(_history(store.DB_PATH)) == 1, "a no-op PUT writes no history row"


def test_put_of_an_equivalent_unsorted_list_is_still_a_no_op(client):
    """The stored form is canonical (sorted, deduplicated), so a PUT naming
    the same projects in a different order is the same value."""
    _seed()
    client.put("/registry/crews/oldmill/reference_scope", headers=_h(),
              json={"projects": ["platform", "oldmill"]})
    r = client.put("/registry/crews/oldmill/reference_scope", headers=_h(),
                   json={"projects": ["oldmill", "platform"]})
    assert r.status_code == 200, r.text
    assert r.json()["changed"] is False


def test_put_changes_an_existing_scope_and_records_previous(client):
    _seed()
    client.put("/registry/crews/oldmill/reference_scope", headers=_h(),
              json={"projects": ["platform"]})
    r = client.put("/registry/crews/oldmill/reference_scope", headers=_h(),
                   json={"all": True})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["changed"] is True
    assert body["reference_scope"] == {"all": True}
    assert body["previous"] == {"projects": ["platform"]}
    assert len(_history(store.DB_PATH)) == 2


def test_delete_clears_a_stored_scope_and_writes_one_history_row(client):
    _seed()
    client.put("/registry/crews/oldmill/reference_scope", headers=_h(),
              json={"projects": ["platform"]})
    r = client.delete("/registry/crews/oldmill/reference_scope", headers=_h())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["reference_scope"] is None
    assert body["previous"] == {"projects": ["platform"]}
    assert body["changed"] is True
    # A clear reports who cleared it and when, the same pair it writes to
    # history, so `agentctl crew-scope --clear`'s printed answer names the actor.
    assert body["set_by"] == "scoper"
    assert body["set_at"]

    history = _history(store.DB_PATH)
    assert len(history) == 2
    assert history[1]["actor"] == body["set_by"]
    assert history[1]["at"] == body["set_at"]
    assert history[1]["after"] is None
    assert json.loads(history[1]["before"]) == {"projects": ["platform"]}


def test_delete_of_nothing_stored_is_a_no_op(client):
    _seed()
    r = client.delete("/registry/crews/oldmill/reference_scope", headers=_h())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["reference_scope"] is None
    assert body["previous"] is None
    assert body["changed"] is False
    assert body["set_by"] is None
    assert body["set_at"] is None
    assert _history(store.DB_PATH) == []


# --- GET /registry minor gating ----------------------------------------------


def test_get_registry_at_minor_2_joins_reference_scope(client, tmp_path):
    tokens_path = identity.TOKENS
    entries = json.loads(tokens_path.read_text())
    entries["reader-token"] = {"name": "reader-co", "products": ["*"],
                               "kind": "orchestrator",
                               "grants": ["registry.read"]}
    tokens_path.write_text(json.dumps(entries))

    _seed()
    client.put("/registry/crews/oldmill/reference_scope", headers=_h(),
              json={"projects": ["platform"]})

    r = client.get("/registry", headers=_h("reader-token", version="1.2"))
    assert r.status_code == 200, r.text
    assert r.json()["oldmill"]["reference_scope"] == {"projects": ["platform"]}
    assert r.json()["quill"]["reference_scope"] is None


def test_get_registry_below_minor_2_is_byte_for_byte_todays_shape(client, tmp_path):
    tokens_path = identity.TOKENS
    entries = json.loads(tokens_path.read_text())
    entries["reader-token"] = {"name": "reader-co", "products": ["*"],
                               "kind": "orchestrator",
                               "grants": ["registry.read"]}
    tokens_path.write_text(json.dumps(entries))

    _seed()
    client.put("/registry/crews/oldmill/reference_scope", headers=_h(),
              json={"projects": ["platform"]})

    r_old = client.get("/registry", headers=_h("reader-token", version="1.1"))
    assert r_old.status_code == 200, r_old.text
    assert "reference_scope" not in r_old.json()["oldmill"]
    assert "reference_scope" not in r_old.json()["quill"]
