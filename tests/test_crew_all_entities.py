"""A crew credential carrying `all_entities: true` acts across every entity
rather than being narrowed to one (CQ·267, library-protocol §2.7's third
rule): its `Identity.entity` is `None`, its `crew` and `products` are its
own entry's, and resolving it reads no registry row at all.

Fixture entities are synthetic (`acme`, `beta`) and fixture crew slugs are
synthetic (`oldmill`, `harrow`, `spanning`, `rival`, `crew-acme`) — no real
crew or entity name.
"""
from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

import app as libapp
import identity
import lease
import project_registry
import protocol
import store
import tls_ca
from test_token_redeem import MACHINE, _OverMTLS, _bind, _der, _register, _uri

SPANNING = "spanning-crew-token"
OLDMILL = "oldmill-crew-token"
RIVAL = "rival-crew-token"
CREW_ACME = "crew-acme-crew-token"


def _h(token: str) -> dict:
    return {"Authorization": f"Bearer {token}",
            protocol.HEADER: str(protocol.CURRENT)}


@pytest.fixture
def env(tmp_path, monkeypatch, vector_index, ledger_tables):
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
        CREATE TABLE call_slips (
            id TEXT PRIMARY KEY, item_id TEXT, product TEXT, claim_owner_label TEXT,
            issued_at TEXT, expires_at TEXT, grant_json TEXT, crew TEXT,
            entity TEXT);
        CREATE TABLE issue_leases (
            id TEXT PRIMARY KEY, root_id TEXT, taken_for TEXT, holder TEXT, holder_crew TEXT,
            run_id TEXT, taken_at TEXT, heartbeat_at TEXT, released_at TEXT,
            release_reason TEXT, released_by TEXT, note TEXT);
        CREATE UNIQUE INDEX ix_live_root ON issue_leases (root_id)
            WHERE released_at IS NULL;
        CREATE TABLE corrections_queues (
            id TEXT PRIMARY KEY, product TEXT UNIQUE, created_at TEXT);
        CREATE TABLE project_registry (
            id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE,
            entry TEXT NOT NULL, updated_at TEXT NOT NULL,
            updated_by TEXT NOT NULL);
    """)
    conn.executemany(
        "INSERT INTO issue_items (id, product, title, type, state, created_at, "
        "once_key) VALUES (?,?,?,?,?,?,?)",
        [("item_oldmill", "oldmill", "An oldmill task", "task", "open",
          "2026-11-01 00:00:00.000000", "k-oldmill"),
         ("item_harrow", "harrow", "A harrow task", "task", "open",
          "2026-11-01 00:00:00.000000", "k-harrow"),
         ("lone1", "oldmill", "A held task", "task", "open",
          "2026-11-01 00:00:00.000000", "k-lone1")])
    conn.executemany(
        "INSERT INTO project_registry (slug, entry, updated_at, updated_by) "
        "VALUES (?,?,?,?)",
        [("oldmill", json.dumps({"repos": ["oldmill-app"], "entity": "acme"}),
          "2026-11-01 00:00:00.000000", "t"),
         ("harrow", json.dumps({"repos": ["harrow-app"], "entity": "beta"}),
          "2026-11-01 00:00:00.000000", "t"),
         # `rival`'s crew needs a row to resolve at all (§2.7 rule 1), but
         # it carries no `entity` — unassigned, so it narrows nothing,
         # exactly the point this fixture does not test.
         ("rival", json.dumps({"repos": []}),
          "2026-11-01 00:00:00.000000", "t")])
    conn.commit()
    conn.close()

    tokens = tmp_path / "api-tokens.json"
    tokens.write_text(json.dumps({
        # No row for `spanning` in `project_registry` at all — proving
        # `all_entities` resolution never consults the registry.
        SPANNING: {"name": "spanning-crew", "products": ["*"],
                   "crew": "spanning", "all_entities": True},
        OLDMILL: {"name": "oldmill-crew", "products": ["*"], "crew": "oldmill"},
        RIVAL: {"name": "rival-crew", "products": ["*"], "crew": "rival"},
    }))
    clients = tmp_path / "client-tokens.json"
    clients.write_text(json.dumps({}))
    install_record = tmp_path / "install.json"
    install_record.write_text(json.dumps({"entities": ["acme", "beta"]}))

    vector_index(db)
    ledger_tables(db)
    monkeypatch.setattr(store, "DB_PATH", db)
    monkeypatch.setattr(store, "WRITES_ENABLED", True)
    monkeypatch.setattr(identity, "TOKENS", tokens)
    monkeypatch.setattr(identity, "CLIENT_TOKENS", clients)
    monkeypatch.setattr(project_registry, "INSTALL_RECORD", install_record)
    monkeypatch.setattr(lease, "TUNABLES", tmp_path / "absent.json")

    yield TestClient(libapp.app)


# --- reading across every entity, unnarrowed ---------------------------------


def test_an_all_entities_credential_lists_both_entities_work_items(env):
    r = env.get("/items", headers=_h(SPANNING))
    assert r.status_code == 200, r.text
    ids = {i["id"] for i in r.json()["items"]}
    assert ids == {"item_oldmill", "item_harrow", "lone1"}


def test_an_all_entities_credential_reads_either_entitys_item(env):
    assert env.get("/items/item_oldmill", headers=_h(SPANNING)).status_code == 200
    assert env.get("/items/item_harrow", headers=_h(SPANNING)).status_code == 200


# --- /whoami -------------------------------------------------------------


def test_whoami_serves_null_entity_for_an_all_entities_credential(env):
    body = env.get("/whoami", headers=_h(SPANNING)).json()
    assert body["entity"] is None
    assert body["products"] == ["*"]


# --- a hold it takes records its crew, and crew_mismatch refuses a rival ----


def _co(client, item, owner="session-1", token=SPANNING, **extra):
    return client.post(f"/items/{item}/checkout",
                       json={"owner": owner, **extra}, headers=_h(token))


def _release(client, item, owner="session-1", token=SPANNING):
    return client.post(f"/items/{item}/release", json={"owner": owner},
                       headers=_h(token))


def test_a_hold_the_all_entities_credential_takes_records_its_crew(env):
    r = _co(env, "lone1")
    assert r.status_code == 200, r.text
    conn = sqlite3.connect(store.DB_PATH)
    row = conn.execute(
        "SELECT holder_crew FROM issue_leases WHERE root_id = 'lone1' "
        "AND released_at IS NULL").fetchone()
    conn.close()
    assert row[0] == "spanning"


def test_a_different_crews_credential_is_refused_crew_mismatch_on_that_hold(env):
    assert _co(env, "lone1").status_code == 200
    r = _release(env, "lone1", token=RIVAL)
    assert r.status_code == 409
    assert r.json()["reason"] == "crew_mismatch"


def test_the_all_entities_credential_may_release_its_own_hold(env):
    assert _co(env, "lone1").status_code == 200
    r = _release(env, "lone1")
    assert r.status_code == 200, r.text


# --- malformed `all_entities` forms refuse the one entry alone -------------


GOOD = "good-token"
BAD = "bad-token"


@pytest.mark.parametrize("bad_entry", [
    # Not exactly `true`.
    {"name": "x", "products": ["*"], "crew": "c", "all_entities": False},
    {"name": "x", "products": ["*"], "crew": "c", "all_entities": 1},
    {"name": "x", "products": ["*"], "crew": "c", "all_entities": "true"},
    # Names no `crew`.
    {"name": "x", "products": ["*"], "all_entities": True},
    # Also names `entity`.
    {"name": "x", "products": ["*"], "crew": "c", "all_entities": True,
     "entity": "acme"},
])
def test_a_malformed_all_entities_form_refuses_that_entry_alone(
        monkeypatch, tmp_path, bad_entry):
    # Crew `"c"` has a registry row (unassigned — no `entity`), so every
    # one of these malformed shapes would otherwise resolve as an ordinary,
    # unnarrowed crew credential: a test that passed without that row would
    # pass for the unrelated reason that `_resolve_entity_and_products`
    # refuses any crew with no row at all (§2.7 rule 1), not because the
    # malformed `all_entities` field was ever read.
    db = tmp_path / "control.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE project_registry (
            id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE,
            entry TEXT NOT NULL, updated_at TEXT NOT NULL,
            updated_by TEXT NOT NULL);
    """)
    conn.execute(
        "INSERT INTO project_registry (slug, entry, updated_at, updated_by) "
        "VALUES (?,?,?,?)",
        ("c", json.dumps({"repos": []}), "2026-11-01 00:00:00.000000", "t"))
    conn.commit()
    conn.close()
    monkeypatch.setattr(store, "DB_PATH", db)

    entries = {
        GOOD: {"name": "good", "products": ["*"]},
        BAD: bad_entry,
    }
    good_path = tmp_path / "api-tokens.json"
    good_path.write_text(json.dumps(entries))
    monkeypatch.setattr(identity, "TOKENS", good_path)
    monkeypatch.setattr(identity, "CLIENT_TOKENS", tmp_path / "clients.json")

    assert identity.resolve(f"Bearer {BAD}") is None
    good = identity.resolve(f"Bearer {GOOD}")
    assert good is not None
    assert good.actor == "good"


# --- a null-entity slip mints and redeems past an entitied credential ------
#
# `env`'s schema carries neither `library_cards` nor a `redeemed_at` column
# on `call_slips`, both of which `/tokens/redeem` needs, so this builds its
# own schema rather than layering onto `env` — the mutual-TLS transport
# cross-check tables and helpers (`machine_certificates`,
# `credential_bindings`, `_register`, `_bind`, `_der`, `_OverMTLS`) are
# reused from `test_token_redeem.py` rather than rebuilt here.


@pytest.fixture
def redeem_env(tmp_path, monkeypatch, vector_index, ledger_tables):
    """The `all_entities` credential (`SPANNING`) and an entitied crew
    credential (`CREW_ACME`, crew `crew-acme`, entity `acme`), on a client
    bound to the mutual-TLS listener, over a schema that covers both
    checkout and redemption."""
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
        CREATE TABLE issue_leases (
            id TEXT PRIMARY KEY, root_id TEXT, taken_for TEXT, holder TEXT, holder_crew TEXT,
            run_id TEXT, taken_at TEXT, heartbeat_at TEXT, released_at TEXT,
            release_reason TEXT, released_by TEXT, note TEXT);
        CREATE UNIQUE INDEX ix_live_root ON issue_leases (root_id)
            WHERE released_at IS NULL;
        CREATE TABLE call_slips (
            id TEXT PRIMARY KEY, item_id TEXT, product TEXT, claim_owner_label TEXT,
            issued_at TEXT, expires_at TEXT, redeemed_at TEXT, grant_json TEXT,
            crew TEXT, entity TEXT);
        CREATE TABLE library_cards (
            id TEXT PRIMARY KEY, actor TEXT, product TEXT, item_id TEXT,
            slip_id TEXT UNIQUE, protocol_version INTEGER, state TEXT,
            issued_at TEXT, revoked_at TEXT, secret_sha256 TEXT UNIQUE,
            bound_machine TEXT, crew TEXT, profile TEXT,
            revoked_cause TEXT, revoked_by TEXT, revocation_detail TEXT,
            entity TEXT);
        CREATE TABLE machine_certificates (
            id INTEGER PRIMARY KEY,
            machine TEXT NOT NULL,
            fingerprint_sha256 TEXT NOT NULL UNIQUE,
            not_after TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'revoked')),
            revoked_at TEXT,
            note TEXT,
            created_at TEXT NOT NULL,
            custody TEXT NOT NULL CHECK (custody IN ('hardware', 'file'))
        );
        CREATE TABLE credential_bindings (
            id INTEGER PRIMARY KEY,
            credential_sha256 TEXT NOT NULL UNIQUE,
            machine TEXT NOT NULL,
            note TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE project_registry (
            id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE,
            entry TEXT NOT NULL, updated_at TEXT NOT NULL,
            updated_by TEXT NOT NULL);
    """)
    conn.execute(
        "INSERT INTO issue_items (id, product, title, type, state, "
        "created_by_kind, parent_id, created_at, refs) VALUES "
        "('item1', 'oldmill', 'An oldmill task', 'task', 'open', 'agent', "
        "NULL, '2026-11-01 00:00:00.000000', '{}')")
    # `crew-acme` claims `oldmill` with entity `acme`, so `CREW_ACME`
    # resolves an entity of its own (§2.7 rule 1) and narrows to `oldmill`
    # — the same product `item1` sits in, so its redemption clears the
    # product-scope wall.
    conn.execute(
        "INSERT INTO project_registry (slug, entry, updated_at, updated_by) "
        "VALUES (?,?,?,?)",
        ("crew-acme", json.dumps({"repos": ["oldmill"], "entity": "acme"}),
         "2026-11-01 00:00:00.000000", "t"))
    conn.commit()
    conn.close()

    tokens = tmp_path / "api-tokens.json"
    tokens.write_text(json.dumps({
        SPANNING: {"name": "spanning-crew", "products": ["*"],
                   "crew": "spanning", "all_entities": True},
        CREW_ACME: {"name": "crew-acme-agent", "products": ["oldmill"],
                    "crew": "crew-acme"},
    }))
    clients = tmp_path / "client-tokens.json"
    clients.write_text(json.dumps({}))
    install_record = tmp_path / "install.json"
    install_record.write_text(json.dumps({"entities": ["acme"]}))

    vector_index(db)
    ledger_tables(db)
    monkeypatch.setattr(store, "DB_PATH", db)
    monkeypatch.setattr(store, "WRITES_ENABLED", True)
    monkeypatch.setattr(identity, "TOKENS", tokens)
    monkeypatch.setattr(identity, "CLIENT_TOKENS", clients)
    monkeypatch.setattr(project_registry, "INSTALL_RECORD", install_record)
    monkeypatch.setattr(lease, "TUNABLES", tmp_path / "absent.json")

    ca_cert, ca_key = tls_ca.make_ca(tmp_path)
    cert, _ = tls_ca.make_cert(tmp_path, MACHINE, ca_cert, ca_key,
                               uri_names=(_uri(MACHINE),))
    _register(db, MACHINE, _der(cert))
    _bind(db, SPANNING, MACHINE)
    _bind(db, CREW_ACME, MACHINE)
    return TestClient(_OverMTLS(libapp.app, _der(cert), _uri(MACHINE)))


def test_an_all_entities_checkouts_null_entity_slip_redeems_past_an_entitied_credential(
        redeem_env):
    """CQ·267: `all_entities` resolves `ident.entity = None` (§2.7 rule 3),
    so `SPANNING`'s checkout mints a slip with `entity` null and `crew`
    its own (`spanning`), and `library_cards.issue` copies that null onto
    the card. `_do_redeem`'s entity check is gated on the SLIP's own
    entity, so a null one redeems for `CREW_ACME` — a credential with an
    entity of its own (`acme`) — even though the body names no entity.
    """
    r = _co(redeem_env, "item1")
    assert r.status_code == 200, r.text
    slip_id = r.json()["slip_id"]

    conn = sqlite3.connect(store.DB_PATH)
    conn.row_factory = sqlite3.Row
    slip = conn.execute(
        "SELECT * FROM call_slips WHERE id = ?", (slip_id,)).fetchone()
    conn.close()
    assert slip["entity"] is None
    assert slip["crew"] == "spanning"

    r = redeem_env.post("/tokens/redeem", json={"slip_id": slip_id},
                        headers=_h(CREW_ACME))
    assert r.status_code == 200, r.text
    assert r.json()["entity"] is None

    conn = sqlite3.connect(store.DB_PATH)
    conn.row_factory = sqlite3.Row
    card = conn.execute("SELECT * FROM library_cards").fetchone()
    conn.close()
    assert card["entity"] is None
