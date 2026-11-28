"""Extra read directories per (agent, crew) combination
(issue_01M8CHFBYSAKS1VCXMG600EBF7, CQ·289, Library-Protocol 1.5).

agentctl's run setup can grant a dispatched worker extra read directories
(`run_sandbox.read_allowlist`'s `extra_read_dirs`), but had no source for
them beyond a declared sibling repository — EA's captioner was refused
reads of its own photos under a directory outside its working directories
for exactly that reason. This is that source: one row per (agent, crew,
path), written through the same `policy.write`/`approved_client`/
`attested_human` gate `PUT /policy` uses, and read back through
`GET /policy/resolve`'s `extra_read_dirs` from Library-Protocol 1.5.
"""
from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

import app as libapp
import identity
import protocol
import store

AGENT = "agent-token-fennick"
SYSTEM = "system-token"
CLIENT = "orient-token"


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "control.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE tool_policy (
            id INTEGER PRIMARY KEY, agent TEXT NOT NULL, crew TEXT NOT NULL,
            model TEXT NOT NULL, target TEXT NOT NULL, decision TEXT NOT NULL,
            created_by TEXT NOT NULL, created_at TEXT NOT NULL,
            updated_by TEXT NOT NULL, updated_at TEXT NOT NULL,
            UNIQUE (agent, crew, model, target));
        CREATE TABLE tool_policy_events (
            id INTEGER PRIMARY KEY, actor TEXT NOT NULL, agent TEXT NOT NULL,
            crew TEXT NOT NULL, model TEXT NOT NULL, target TEXT NOT NULL,
            decision TEXT NOT NULL, at TEXT NOT NULL);
        CREATE TABLE policy_read_dirs (
            id INTEGER PRIMARY KEY, agent TEXT NOT NULL, crew TEXT NOT NULL,
            path TEXT NOT NULL, created_by TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE (agent, crew, path));
    """)
    conn.commit()
    conn.close()
    monkeypatch.setattr(store, "DB_PATH", path)
    monkeypatch.setattr(store, "WRITES_ENABLED", True)
    return path


@pytest.fixture
def client(db, tmp_path, monkeypatch):
    tokens = tmp_path / "api-tokens.json"
    tokens.write_text(json.dumps({
        AGENT: {"name": "fennick-agent", "products": ["fennick"]},
        SYSTEM: {"name": "capture", "products": ["*"], "kind": "system"},
    }))
    client_tokens = tmp_path / "client-tokens.json"
    client_tokens.write_text(json.dumps({
        CLIENT: {"name": "orient", "products": ["*"]},
    }))
    monkeypatch.setattr(identity, "TOKENS", tokens)
    monkeypatch.setattr(identity, "CLIENT_TOKENS", client_tokens)
    return TestClient(libapp.app)


def _h(token, version="1.5"):
    return {"Authorization": f"Bearer {token}", protocol.HEADER: version}


def _events():
    conn = sqlite3.connect(store.DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT * FROM tool_policy_events ORDER BY id").fetchall()
    finally:
        conn.close()


# --- store: add, remove, resolve, version ------------------------------------


def test_add_read_dir_is_idempotent(db):
    row1 = store.add_read_dir("captioner", "ea", "/Users/example/Archive", "operator")
    row2 = store.add_read_dir("captioner", "ea", "/Users/example/Archive", "operator")
    assert row1 == row2
    conn = sqlite3.connect(store.DB_PATH)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM policy_read_dirs").fetchone()[0] == 1
    finally:
        conn.close()


def test_add_read_dir_with_no_change_writes_no_event(db):
    store.add_read_dir("captioner", "ea", "/Users/example/Archive", "operator")
    store.add_read_dir("captioner", "ea", "/Users/example/Archive", "operator")
    assert len(_events()) == 1
    assert _events()[0]["decision"] == store.READ_DIR_ADDED


def test_remove_read_dir_returns_the_removed_row(db):
    store.add_read_dir("captioner", "ea", "/Users/example/Archive", "operator")
    removed = store.remove_read_dir(
        "captioner", "ea", "/Users/example/Archive", "operator")
    assert removed["path"] == "/Users/example/Archive"
    conn = sqlite3.connect(store.DB_PATH)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM policy_read_dirs").fetchone()[0] == 0
    finally:
        conn.close()
    assert _events()[-1]["decision"] == store.READ_DIR_REMOVED


def test_remove_read_dir_not_on_file_returns_none(db):
    assert store.remove_read_dir(
        "captioner", "ea", "/Users/example/Archive", "operator") is None
    assert _events() == []


def test_resolve_read_dirs_is_sorted_and_empty_when_none(db):
    assert store.resolve_read_dirs("captioner", "ea") == []
    store.add_read_dir("captioner", "ea", "/Users/example/Pictures", "operator")
    store.add_read_dir("captioner", "ea", "/Users/example/Archive", "operator")
    assert store.resolve_read_dirs("captioner", "ea") == [
        "/Users/example/Archive", "/Users/example/Pictures"]


def test_resolve_read_dirs_is_scoped_to_its_own_agent_and_crew(db):
    store.add_read_dir("captioner", "ea", "/Users/example/Archive", "operator")
    assert store.resolve_read_dirs("scout", "ea") == []
    assert store.resolve_read_dirs("captioner", "quill") == []


def test_policy_version_moves_on_add_and_remove_not_on_a_noop_add(db):
    before = store.policy_version()
    store.add_read_dir("captioner", "ea", "/Users/example/Archive", "operator")
    after_add = store.policy_version()
    assert after_add > before
    store.add_read_dir("captioner", "ea", "/Users/example/Archive", "operator")
    assert store.policy_version() == after_add
    store.remove_read_dir("captioner", "ea", "/Users/example/Archive", "operator")
    assert store.policy_version() > after_add


# --- store: path validation ---------------------------------------------------


def test_read_dir_path_error_accepts_a_real_directory():
    assert store.read_dir_path_error("/Users/example/Archive") is None


def test_read_dir_path_error_refuses_a_non_string():
    assert "string" in store.read_dir_path_error(12345)


def test_read_dir_path_error_refuses_an_oversized_path():
    err = store.read_dir_path_error("/Users/example/" + "a" * store.MAX_READ_DIR_PATH)
    assert "longer than" in err


def test_read_dir_path_error_refuses_a_control_character():
    assert "control character" in store.read_dir_path_error(
        "/Users/example/Arch\x00ive")


def test_read_dir_path_error_refuses_a_relative_path():
    assert "absolute" in store.read_dir_path_error("relative/path")


@pytest.mark.parametrize("path", [
    "/Users/example/../Archive",
    "/Users/example/Archive/",
    "/Users//example/Archive",
])
def test_read_dir_path_error_refuses_a_non_normalized_path(path):
    assert "normalized" in store.read_dir_path_error(path)


def test_read_dir_path_error_refuses_the_root():
    assert store.read_dir_path_error("/") is not None


@pytest.mark.parametrize("path", ["/Users", "/Users/example", "/srv/example", "/root"])
def test_read_dir_path_error_refuses_a_home_root_or_too_few_components(path):
    assert "component" in store.read_dir_path_error(path)


# --- route: write --------------------------------------------------------------


def _put(client, token=CLIENT, version="1.5", **over):
    body = {"agent": "captioner", "crew": "ea",
            "path": "/Users/example/Archive", "acting_human": "operator"}
    body.update(over)
    return client.put("/policy/read-dirs", json=body, headers=_h(token, version))


def _delete(client, token=CLIENT, version="1.5", **over):
    body = {"agent": "captioner", "crew": "ea",
            "path": "/Users/example/Archive", "acting_human": "operator"}
    body.update(over)
    return client.request("DELETE", "/policy/read-dirs", json=body,
                          headers=_h(token, version))


@pytest.mark.parametrize("token", [AGENT, SYSTEM])
def test_put_is_refused_for_an_agent_or_system_credential(client, token):
    r = _put(client, token=token)
    assert r.status_code == 403
    assert "policy.write" in r.json()["error"]


def test_put_without_attestation_is_refused(client):
    r = client.put("/policy/read-dirs", json={
        "agent": "captioner", "crew": "ea",
        "path": "/Users/example/Archive"}, headers=_h(CLIENT))
    assert r.status_code == 403
    assert "acting_human" in r.json()["error"]


def test_put_below_minor_5_is_refused(client):
    r = _put(client, version="1.4")
    assert r.status_code == 400
    assert "Library-Protocol: 1.5" in r.json()["hint"]


def test_put_stores_the_row(client):
    r = _put(client)
    assert r.status_code == 200
    body = r.json()
    assert body["agent"] == "captioner"
    assert body["crew"] == "ea"
    assert body["path"] == "/Users/example/Archive"
    assert body["acting_human"] == "operator"
    assert body["attested_by"] == "orient"


@pytest.mark.parametrize("path", [
    "/", "/Users/example", "relative/path",
    "/Users/example/../Archive", "/Users/example/Archive/",
    "/Users/example/Arch\x00ive",
])
def test_put_refuses_every_bad_path(client, path):
    assert _put(client, path=path).status_code == 400


def test_put_accepts_a_real_directory(client):
    assert _put(client, path="/Users/example/Archive").status_code == 200


# --- route: removal ------------------------------------------------------------


@pytest.mark.parametrize("token", [AGENT, SYSTEM])
def test_delete_is_refused_for_an_agent_or_system_credential(client, token):
    _put(client)
    r = _delete(client, token=token)
    assert r.status_code == 403
    assert store.resolve_read_dirs("captioner", "ea") == ["/Users/example/Archive"]


def test_delete_below_minor_5_is_refused(client):
    _put(client)
    r = _delete(client, version="1.4")
    assert r.status_code == 400
    assert "Library-Protocol: 1.5" in r.json()["hint"]


def test_delete_removes_the_row(client):
    _put(client)
    r = _delete(client)
    assert r.status_code == 200
    assert r.json()["path"] == "/Users/example/Archive"
    assert store.resolve_read_dirs("captioner", "ea") == []


def test_delete_not_on_file_is_404(client):
    r = _delete(client)
    assert r.status_code == 404


# --- route: listing -------------------------------------------------------------


def test_get_enumerates_every_row_and_narrows_by_field(client):
    _put(client, agent="captioner", crew="ea", path="/Users/example/Archive")
    _put(client, agent="captioner", crew="ea", path="/Users/example/Pictures")
    _put(client, agent="scout", crew="quill", path="/Users/example/Notes")
    body = client.get("/policy/read-dirs", headers=_h(CLIENT)).json()
    assert body["total"] == 3
    narrowed = client.get("/policy/read-dirs", params={"crew": "ea"},
                          headers=_h(CLIENT)).json()
    assert narrowed["total"] == 2
    paged = client.get("/policy/read-dirs", params={"limit": 1, "offset": 1},
                       headers=_h(CLIENT)).json()
    assert paged["count"] == 1 and paged["truncated"] is True


def test_get_below_minor_5_is_refused(client):
    r = client.get("/policy/read-dirs", headers=_h(CLIENT, version="1.4"))
    assert r.status_code == 400
    assert "Library-Protocol: 1.5" in r.json()["hint"]


def test_get_refuses_an_unrecognised_parameter(client):
    r = client.get("/policy/read-dirs", params={"target": "x"}, headers=_h(CLIENT))
    assert r.status_code == 400


@pytest.mark.parametrize("token", [AGENT, SYSTEM])
def test_only_the_writing_client_may_list(client, token):
    assert client.get("/policy/read-dirs", headers=_h(token)).status_code == 403


# --- route: resolve, the minor gate ---------------------------------------------


def test_resolve_below_1_5_has_no_extra_read_dirs_key(client):
    _put(client)
    r = client.get("/policy/resolve",
                   params={"agent": "captioner", "crew": "ea", "model": "sonnet"},
                   headers=_h(AGENT, version="1.4"))
    assert r.status_code == 200
    assert "extra_read_dirs" not in r.json()


def test_resolve_at_1_5_has_the_list(client):
    _put(client)
    r = client.get("/policy/resolve",
                   params={"agent": "captioner", "crew": "ea", "model": "sonnet"},
                   headers=_h(AGENT, version="1.5"))
    assert r.status_code == 200
    assert r.json()["extra_read_dirs"] == ["/Users/example/Archive"]


def test_resolve_at_1_5_is_empty_when_none_are_granted(client):
    r = client.get("/policy/resolve",
                   params={"agent": "captioner", "crew": "ea", "model": "sonnet"},
                   headers=_h(AGENT, version="1.5"))
    assert r.json()["extra_read_dirs"] == []
