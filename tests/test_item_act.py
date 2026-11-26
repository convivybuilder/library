"""Signed item-act proofs on `POST /items/{id}/approve`, `/decline` and
`/model` (platform/contracts/library-protocol §2.2's "Signed item acts",
the 2026-11-06 amendment to platform/decisions/0087).

Every certificate here is real, built with `openssl` through `tests/
tls_ca.py` exactly as `test_person_save.py` builds a Deck signing
certificate — this route verifies against the identical `person_save.py`
checks (`verify_signing_certificate`, `check_registry_active`), reused
rather than re-implemented.

The worked-example test near the bottom reproduces the contract section's
own envelope bytes, digests and signatures, pinned against the literal
test key the section gives — nothing else here depends on that key.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

import app as libapp
import identity
import item_act
import lease
import person_save
import protocol
import signing_registry
import store
import tls_ca

AGENT = "agent-token"
DECK = "deck-token"
DECK_NARROWED = "deck-narrowed-token"
HUMAN_EMAIL = "signer@example.com"
SIGNER_MACHINE = "macbook1"
SIGNING_OID_DOTTED = person_save.SIGNING_PURPOSE_OID.dotted_string


def _ts(**delta):
    return (dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
            - dt.timedelta(**delta)).isoformat(" ")


def _now_str(now=None) -> str:
    now = now or dt.datetime.now(dt.timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%SZ")


def _h(token):
    return {"Authorization": f"Bearer {token}",
            protocol.HEADER: str(protocol.CURRENT)}


# --- building a real signing certificate ------------------------------------


def _make_signer(tmp_path, *, name="signer", email=HUMAN_EMAIL,
                 machine=SIGNER_MACHINE, ext_key_usage=None, key_usage=None,
                 uri=None, uris=None, emails=None, key_algorithm="ec",
                 ca_cert=None, ca_key=None):
    """A root-signed signing certificate (and its key) with the shape §2.2
    specifies, unless overridden — one rule broken at a time, matching
    `test_person_save.py`'s own `_make_signer`. A caller may pass its own
    `ca_cert`/`ca_key` (to sign a leaf that will NOT be the configured
    root, for the chain-mismatch test); otherwise a fresh CA is built."""
    if ca_cert is None:
        # Each CA in its own subdirectory: `tls_ca.make_ca` writes fixed
        # filenames (`ca.crt`/`ca.key`) inside whatever directory it is
        # given, so two calls sharing `tmp_path` directly would overwrite
        # each other's CA on disk — exactly the failure a chain-mismatch
        # test exists to avoid building by accident.
        ca_dir = tmp_path / f"{name}-ca"
        ca_dir.mkdir()
        ca_cert, ca_key = tls_ca.make_ca(ca_dir, cn=f"{name}-root")
    if uris is not None:
        uri_names = uris
    else:
        uri_names = (uri if uri is not None else f"convivy://signer/{machine}",)
    cert, key = tls_ca.make_cert(
        tmp_path, name, ca_cert, ca_key,
        uri_names=uri_names,
        email_names=(emails if emails is not None else (email,)) if emails != () else (),
        subject_cn=email,
        ext_key_usage=ext_key_usage or f"critical,{SIGNING_OID_DOTTED}",
        key_usage=key_usage or "critical,digitalSignature",
        key_algorithm=key_algorithm)
    return ca_cert, cert, key


def _install_root(monkeypatch, tmp_path, ca_cert_path, *, label="root"):
    root_ca = tmp_path / f"{label}-installed.crt"
    root_ca.write_text(ca_cert_path.read_text())
    monkeypatch.setattr(person_save, "ROOT_CA", root_ca)


def _fingerprint(cert_path) -> str:
    der = x509.load_pem_x509_certificate(cert_path.read_bytes()).public_bytes(
        serialization.Encoding.DER)
    return hashlib.sha256(der).hexdigest()


def _register_active(cert_path, *, person=HUMAN_EMAIL, machine=SIGNER_MACHINE,
                     days=30) -> str:
    fingerprint = _fingerprint(cert_path)
    signing_registry.issue(
        fingerprint, person, machine,
        dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=days))
    return fingerprint


def _sign(key_path, data: bytes) -> bytes:
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    return key.sign(data, ec.ECDSA(hashes.SHA256()))


def _act_headers(cert_path, key_path, *, action, item_id, specification,
                 definition_of_done, maturity, model, body: bytes,
                 signed_at: str | None = None, envelope: bytes | None = None,
                 signature: bytes | None = None) -> dict:
    """The three `Library-Act-*` headers for a real signature over the
    Library's own envelope shape — or, with `envelope`/`signature` given,
    over whatever bytes a test wants to send instead (a tampered proof)."""
    signed_at = signed_at or _now_str()
    if envelope is None:
        body_sha256 = hashlib.sha256(body).hexdigest()
        envelope = item_act.build_envelope(
            action=action, item_id=item_id, specification=specification,
            definition_of_done=definition_of_done, maturity=maturity,
            model=model, body_sha256=body_sha256, signed_at=signed_at)
    if signature is None:
        signature = _sign(key_path, envelope)
    cert_der = x509.load_pem_x509_certificate(
        cert_path.read_bytes()).public_bytes(serialization.Encoding.DER)
    return {
        item_act.ENVELOPE_HEADER: base64.standard_b64encode(envelope).decode(),
        item_act.SIGNATURE_HEADER: base64.standard_b64encode(signature).decode(),
        item_act.CERTIFICATE_HEADER: base64.standard_b64encode(cert_der).decode(),
    }


# --- the app ------------------------------------------------------------


@pytest.fixture
def client(tmp_path, monkeypatch):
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
            from_state TEXT, to_state TEXT, at TEXT, note TEXT);
        CREATE TABLE issue_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT, actor TEXT,
            kind TEXT, body TEXT, run_id TEXT, at TEXT);
        CREATE TABLE issue_leases (
            id TEXT PRIMARY KEY, root_id TEXT, taken_for TEXT, holder TEXT, holder_crew TEXT,
            run_id TEXT, taken_at TEXT, heartbeat_at TEXT, released_at TEXT,
            release_reason TEXT, released_by TEXT, note TEXT);
        CREATE UNIQUE INDEX ix_live_root ON issue_leases (root_id)
            WHERE released_at IS NULL;
        CREATE TABLE lease_refusals (
            id TEXT PRIMARY KEY, at TEXT, requested_item_id TEXT, product TEXT,
            requester TEXT, actor TEXT, blocking_lease_id TEXT,
            blocking_root_id TEXT, blocking_holder TEXT, blocks_by TEXT, blocking_taken_for TEXT);
        CREATE TABLE courses (
            id TEXT PRIMARY KEY, product TEXT, title TEXT, entries TEXT,
            status TEXT, version INTEGER, created_by TEXT, created_at TEXT,
            updated_by TEXT, updated_at TEXT);
        CREATE UNIQUE INDEX ix_courses_live_product
            ON courses (product) WHERE status = 'live';
        CREATE TABLE course_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, course_id TEXT, actor TEXT,
            action TEXT, entries TEXT, note TEXT, at TEXT);
        CREATE TABLE issue_epic_relations (
            id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT, epic_id TEXT,
            created_by TEXT, created_at TEXT);
        CREATE TABLE corrections_queues (
            id TEXT PRIMARY KEY, product TEXT UNIQUE, created_at TEXT);
        CREATE TABLE signing_certificates (
            id INTEGER PRIMARY KEY, fingerprint_sha256 TEXT NOT NULL UNIQUE,
            person TEXT NOT NULL, machine TEXT NOT NULL, not_after TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'revoked')),
            issued_at TEXT NOT NULL, revoked_at TEXT, note TEXT);
        CREATE TABLE machine_certificates (
            id INTEGER PRIMARY KEY, fingerprint_sha256 TEXT NOT NULL UNIQUE);
        CREATE TABLE item_act_proofs (
            proof_digest TEXT PRIMARY KEY);
    """)
    # (id, product, type, state, maturity, specification, definition_of_done)
    rows = [
        ("epic_a", "fennick", "epic", "open", "proposed", "scope a", "done a"),
        ("epic_b", "fennick", "epic", "open", "proposed", "scope b", "done b"),
    ]
    conn.executemany(
        "INSERT INTO issue_items (id, product, type, state, maturity, "
        "specification, definition_of_done, title, severity, needs, "
        "created_by_kind, created_at, refs, topics) "
        "VALUES (?,?,?,?,?,?,?,'a title','medium','agent','agent',?,'{}','[]')",
        [(*r, _ts(days=2)) for r in rows])
    conn.execute(
        "INSERT INTO issue_items (id, product, type, state, maturity, "
        "specification, definition_of_done, title, severity, needs, "
        "created_by_kind, created_at, refs, topics, model_choice) "
        "VALUES ('work_a', 'fennick', NULL, 'open', NULL, NULL, NULL, "
        "'a work item', 'medium', 'agent', 'agent', ?, '{}', '[]', NULL)",
        (_ts(days=2),))
    conn.execute(
        "INSERT INTO courses (id, product, title, entries, status, version, "
        "created_by, created_at) VALUES ('course_fennick', 'fennick', 'The route', '[]', "
        "'live', 1, 'test', ?)", (_ts(days=3),))
    conn.commit()
    conn.close()

    agents, clients = tmp_path / "api-tokens.json", tmp_path / "client-tokens.json"
    agents.write_text(json.dumps({
        AGENT: {"name": "an-agent", "products": ["*"]},
    }))
    clients.write_text(json.dumps({
        # Today's Deck: unnarrowed, holding the reserved capabilities
        # outright.
        DECK: {"name": "deck", "products": ["*"]},
        # Deck once its entry is re-minted: the reserved capabilities
        # withdrawn, `item.signed_act` granted in their place.
        DECK_NARROWED: {"name": "deck", "products": ["*"],
                        "holds_reserved": [], "grants": ["item.signed_act"]},
    }))
    monkeypatch.setattr(store, "DB_PATH", db)
    monkeypatch.setattr(identity, "TOKENS", agents)
    monkeypatch.setattr(identity, "CLIENT_TOKENS", clients)
    monkeypatch.setattr(store, "WRITES_ENABLED", True)
    monkeypatch.setattr(lease, "TUNABLES", tmp_path / "absent.json")
    return TestClient(libapp.app, raise_server_exceptions=False)


def _db():
    conn = sqlite3.connect(store.DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _row(item_id):
    conn = _db()
    row = conn.execute("SELECT * FROM issue_items WHERE id = ?",
                       (item_id,)).fetchone()
    conn.close()
    return row


def _notes(item_id):
    conn = _db()
    rows = [r["body"] for r in conn.execute(
        "SELECT body FROM issue_comments WHERE item_id = ? ORDER BY id",
        (item_id,)).fetchall()]
    conn.close()
    return rows


def _set_row(item_id, **columns):
    conn = _db()
    conn.execute(
        f"UPDATE issue_items SET {', '.join(f'{k} = ?' for k in columns)} "
        f"WHERE id = ?", (*columns.values(), item_id))
    conn.commit()
    conn.close()


def _proof_count() -> int:
    conn = _db()
    (n,) = conn.execute("SELECT COUNT(*) FROM item_act_proofs").fetchone()
    conn.close()
    return n


# --- approve: narrowed bearer, valid proof ----------------------------------


def test_approve_with_item_signed_act_and_a_valid_proof(client, tmp_path, monkeypatch):
    ca_cert, cert, key = _make_signer(tmp_path)
    _install_root(monkeypatch, tmp_path, ca_cert)
    fingerprint = _register_active(cert)

    item = _row("epic_a")
    body = json.dumps({"acting_human": "someone-ignored@example.com"}).encode()
    headers = _act_headers(
        cert, key, action="approve", item_id="epic_a",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=body)

    r = client.post("/items/epic_a/approve", headers={**_h(DECK_NARROWED), **headers},
                    content=body)
    assert r.status_code == 200, r.text
    assert r.json()["item"]["maturity"] == "approved"
    approval = r.json()["approval"]
    assert approval["acting_human"] == HUMAN_EMAIL
    assert approval["approved_by"] == "deck"
    assert approval["signing_certificate_sha256"] == fingerprint
    note = _notes("epic_a")[0]
    assert HUMAN_EMAIL in note and f"signing_certificate_sha256: {fingerprint}" in note
    assert "someone-ignored@example.com" not in note


def test_decline_with_item_signed_act_and_a_valid_proof(client, tmp_path, monkeypatch):
    ca_cert, cert, key = _make_signer(tmp_path)
    _install_root(monkeypatch, tmp_path, ca_cert)
    fingerprint = _register_active(cert)

    item = _row("epic_a")
    body = json.dumps({"reason": "no longer needed"}).encode()
    headers = _act_headers(
        cert, key, action="decline", item_id="epic_a",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=body)

    r = client.post("/items/epic_a/decline", headers={**_h(DECK_NARROWED), **headers},
                    content=body)
    assert r.status_code == 200, r.text
    assert r.json()["item"]["maturity"] == "declined"
    decline = r.json()["decline"]
    assert decline["acting_human"] == HUMAN_EMAIL
    assert decline["signing_certificate_sha256"] == fingerprint


def test_set_model_with_item_signed_act_and_a_valid_proof(client, tmp_path, monkeypatch):
    ca_cert, cert, key = _make_signer(tmp_path)
    _install_root(monkeypatch, tmp_path, ca_cert)
    fingerprint = _register_active(cert)

    item = _row("work_a")
    body = json.dumps({"model": "opus"}).encode()
    headers = _act_headers(
        cert, key, action="model", item_id="work_a",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=body)

    r = client.post("/items/work_a/model", headers={**_h(DECK_NARROWED), **headers},
                    content=body)
    assert r.status_code == 200, r.text
    assert r.json()["item"]["model_choice"] == {
        "model": "opus", "reason": None, "set_by_client": "deck",
        "acting_human": HUMAN_EMAIL, "set_at": r.json()["item"]["model_choice"]["set_at"],
        "signing_certificate_sha256": fingerprint}
    note = _notes("work_a")[0]
    assert f"signing_certificate_sha256: {fingerprint}" in note


def test_the_fingerprint_appears_on_both_reads_after_a_signed_model_act(
        client, tmp_path, monkeypatch):
    """platform/contracts/library-protocol §6.2: every item record carries
    `model_choice` "on `GET /items` and `GET /items/{id}` alike", and on a
    signed act "the record also carries `signing_certificate_sha256`"."""
    ca_cert, cert, key = _make_signer(tmp_path)
    _install_root(monkeypatch, tmp_path, ca_cert)
    fingerprint = _register_active(cert)

    item = _row("work_a")
    body = json.dumps({"model": "opus"}).encode()
    headers = _act_headers(
        cert, key, action="model", item_id="work_a",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=body)
    r = client.post("/items/work_a/model", headers={**_h(DECK_NARROWED), **headers},
                    content=body)
    assert r.status_code == 200, r.text

    single = client.get("/items/work_a", headers=_h(DECK))
    assert (single.json()["model_choice"]["signing_certificate_sha256"]
            == fingerprint)

    listing = client.get("/items", headers=_h(DECK))
    listed = next(i for i in listing.json()["items"] if i["id"] == "work_a")
    assert listed["model_choice"]["signing_certificate_sha256"] == fingerprint


def test_the_fingerprint_is_absent_on_both_reads_after_an_unsigned_model_set(client):
    r = client.post("/items/work_a/model", headers=_h(DECK),
                    json={"acting_human": "operator@example.com",
                          "model": "opus"})
    assert r.status_code == 200, r.text

    single = client.get("/items/work_a", headers=_h(DECK))
    assert "signing_certificate_sha256" not in single.json()["model_choice"]

    listing = client.get("/items", headers=_h(DECK))
    listed = next(i for i in listing.json()["items"] if i["id"] == "work_a")
    assert "signing_certificate_sha256" not in listed["model_choice"]


# --- the narrowed bearer with no proof, on all three routes -----------------


@pytest.mark.parametrize("route,item_id,body", [
    ("/items/epic_a/approve", "epic_a", {}),
    ("/items/epic_a/decline", "epic_a", {}),
    ("/items/work_a/model", "work_a", {"model": "opus"}),
])
def test_narrowed_bearer_with_no_proof_is_refused_missing(
        client, route, item_id, body):
    """`item.signed_act` opens no door by itself: with no proof headers at
    all, a bearer holding only it (never the route's reserved capability)
    is 403 `proof-refused` `missing` (check 1, "whether a proof is
    present") — not today's path, and not the plain "lacks the reserved
    capability" refusal a bearer holding neither capability gets."""
    before = dict(_row(item_id))
    r = client.post(route, headers=_h(DECK_NARROWED), json=body)
    assert r.status_code == 403, r.text
    assert r.json() == {"error": "proof-refused", "reason": "missing"}
    assert dict(_row(item_id)) == before


@pytest.mark.parametrize("route", [
    "/items/epic_a/approve", "/items/epic_a/decline", "/items/work_a/model",
])
def test_narrowed_bearer_with_no_proof_is_missing_even_with_an_invalid_body(
        client, route):
    """`missing` is read from the headers alone, before the body is ever
    parsed — a body that is not even JSON does not turn it into a 400."""
    r = client.post(route, headers=_h(DECK_NARROWED), content=b"not json")
    assert r.status_code == 403, r.text
    assert r.json() == {"error": "proof-refused", "reason": "missing"}


@pytest.mark.parametrize("route", [
    "/items/no-such-item/approve", "/items/no-such-item/decline",
    "/items/no-such-item/model",
])
def test_narrowed_bearer_with_no_proof_is_missing_even_for_a_nonexistent_item(
        client, route):
    """`missing` is answered before the item is looked up, so an id that
    does not exist still answers `missing` rather than 404."""
    r = client.post(route, headers=_h(DECK_NARROWED), json={})
    assert r.status_code == 403, r.text
    assert r.json() == {"error": "proof-refused", "reason": "missing"}


@pytest.mark.parametrize("route,item_id,body,capability", [
    ("/items/epic_a/approve", "epic_a", {"acting_human": "x"}, "epic.approve"),
    ("/items/epic_a/decline", "epic_a", {"acting_human": "x"}, "epic.approve"),
    ("/items/work_a/model", "work_a",
     {"acting_human": "x", "model": "opus"}, "item.model"),
])
def test_no_header_bearer_holding_neither_capability_gets_the_unchanged_refusal(
        client, route, item_id, body, capability):
    """A bearer holding neither the reserved capability nor
    `item.signed_act` takes today's path exactly as before: the plain
    refusal naming the reserved capability, never `proof-refused`
    `missing` — that answer is reserved for a bearer `item.signed_act`
    opens no other door for."""
    before = dict(_row(item_id))
    r = client.post(route, headers=_h(AGENT), json=body)
    assert r.status_code == 403, r.text
    assert r.json() == {"error": f"this identity lacks {capability!r}"}
    assert dict(_row(item_id)) == before


@pytest.mark.parametrize("route,human_field", [
    ("/items/epic_a/approve", "acting_human"),
    ("/items/epic_a/decline", "acting_human"),
    ("/items/work_a/model", "acting_human"),
])
def test_reserved_capability_bearer_still_acts_with_no_proof(client, route, human_field):
    """Until the re-mint, today's unnarrowed Deck keeps working with no
    proof at all — the acts proofs do not require anything of a bearer
    that already held the reserved capability."""
    body = {human_field: "operator@example.com"}
    if route.endswith("/model"):
        body["model"] = "opus"
    r = client.post(route, headers=_h(DECK), json=body)
    assert r.status_code == 200, r.text


# --- refusals, each leaving the item unchanged ------------------------------


def test_no_headers_at_all_from_a_plain_agent_is_refused_naming_item_signed_act(client):
    before = dict(_row("epic_a"))
    r = client.post("/items/epic_a/approve", headers=_h(AGENT), json={"acting_human": "x"})
    assert r.status_code == 403, r.text
    assert dict(_row("epic_a")) == before


def test_a_valid_proof_with_no_bearer_capability_at_all_is_refused(client, tmp_path, monkeypatch):
    ca_cert, cert, key = _make_signer(tmp_path)
    _install_root(monkeypatch, tmp_path, ca_cert)
    _register_active(cert)

    item = _row("epic_a")
    body = b"{}"
    headers = _act_headers(
        cert, key, action="approve", item_id="epic_a",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=body)

    before = dict(_row("epic_a"))
    r = client.post("/items/epic_a/approve", headers={**_h(AGENT), **headers}, content=body)
    assert r.status_code == 403, r.text
    assert r.json()["error"] == "this identity lacks 'item.signed_act'"
    assert dict(_row("epic_a")) == before


def test_missing_header_is_refused_malformed(client, tmp_path, monkeypatch):
    ca_cert, cert, key = _make_signer(tmp_path)
    _install_root(monkeypatch, tmp_path, ca_cert)
    _register_active(cert)

    item = _row("epic_a")
    body = b"{}"
    headers = _act_headers(
        cert, key, action="approve", item_id="epic_a",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=body)
    del headers[item_act.CERTIFICATE_HEADER]

    before = dict(_row("epic_a"))
    r = client.post("/items/epic_a/approve", headers={**_h(DECK_NARROWED), **headers},
                    content=body)
    assert r.status_code == 403, r.text
    assert r.json() == {"error": "proof-refused", "reason": "malformed"}
    assert dict(_row("epic_a")) == before


def test_a_deck_save_signature_does_not_pass_as_an_act_signature(client, tmp_path, monkeypatch):
    """A `convivy-kb-save/1` envelope, signed by the same key, is a
    different number of lines with a different first line — refused
    `malformed` before this route ever asks whether the signature itself
    verifies."""
    ca_cert, cert, key = _make_signer(tmp_path)
    _install_root(monkeypatch, tmp_path, ca_cert)
    _register_active(cert)

    body = b"{}"
    save_envelope = person_save.deck_envelope(
        "projects/platform/decisions/0100-x.md", "a" * 40,
        hashlib.sha256(b"x").hexdigest(), _now_str())
    headers = _act_headers(
        cert, key, action="approve", item_id="epic_a",
        specification=None, definition_of_done=None, maturity=None, model=None,
        body=body, envelope=save_envelope, signature=_sign(key, save_envelope))

    before = dict(_row("epic_a"))
    r = client.post("/items/epic_a/approve", headers={**_h(DECK_NARROWED), **headers},
                    content=body)
    assert r.status_code == 403, r.text
    assert r.json()["reason"] == "malformed"
    assert dict(_row("epic_a")) == before


def test_signing_time_outside_the_window_is_refused(client, tmp_path, monkeypatch):
    ca_cert, cert, key = _make_signer(tmp_path)
    _install_root(monkeypatch, tmp_path, ca_cert)
    _register_active(cert)

    item = _row("epic_a")
    body = b"{}"
    stale_signed_at = _now_str(dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=10))
    headers = _act_headers(
        cert, key, action="approve", item_id="epic_a",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=body,
        signed_at=stale_signed_at)

    before = dict(_row("epic_a"))
    r = client.post("/items/epic_a/approve", headers={**_h(DECK_NARROWED), **headers},
                    content=body)
    assert r.status_code == 403, r.text
    assert r.json()["reason"] == "window"
    assert dict(_row("epic_a")) == before


def test_a_certificate_that_does_not_chain_to_the_configured_root_is_refused(
        client, tmp_path, monkeypatch):
    other_ca_cert, _other_cert, _other_key = _make_signer(tmp_path, name="other")
    leaf_ca_cert, cert, key = _make_signer(tmp_path, name="leaf")
    # The configured root is `other_ca_cert`, but `cert` was signed by
    # `leaf_ca_cert`'s own (different) key — no chain.
    _install_root(monkeypatch, tmp_path, other_ca_cert)
    _register_active(cert)

    item = _row("epic_a")
    body = b"{}"
    headers = _act_headers(
        cert, key, action="approve", item_id="epic_a",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=body)

    before = dict(_row("epic_a"))
    r = client.post("/items/epic_a/approve", headers={**_h(DECK_NARROWED), **headers},
                    content=body)
    assert r.status_code == 403, r.text
    assert r.json()["reason"] == "certificate"
    assert dict(_row("epic_a")) == before


def test_a_certificate_of_the_wrong_purpose_is_refused(client, tmp_path, monkeypatch):
    ca_cert, cert, key = _make_signer(tmp_path, ext_key_usage="clientAuth")
    _install_root(monkeypatch, tmp_path, ca_cert)
    _register_active(cert)

    item = _row("epic_a")
    body = b"{}"
    headers = _act_headers(
        cert, key, action="approve", item_id="epic_a",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=body)

    before = dict(_row("epic_a"))
    r = client.post("/items/epic_a/approve", headers={**_h(DECK_NARROWED), **headers},
                    content=body)
    assert r.status_code == 403, r.text
    assert r.json()["reason"] == "certificate"
    assert dict(_row("epic_a")) == before


def test_a_revoked_certificate_is_refused_not_active(client, tmp_path, monkeypatch):
    ca_cert, cert, key = _make_signer(tmp_path)
    _install_root(monkeypatch, tmp_path, ca_cert)
    fingerprint = _register_active(cert)
    signing_registry.revoke(fingerprint)

    item = _row("epic_a")
    body = b"{}"
    headers = _act_headers(
        cert, key, action="approve", item_id="epic_a",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=body)

    before = dict(_row("epic_a"))
    r = client.post("/items/epic_a/approve", headers={**_h(DECK_NARROWED), **headers},
                    content=body)
    assert r.status_code == 403, r.text
    assert r.json() == {"error": "proof-refused", "reason": "not-active",
                        "certificate_status": "revoked"}
    assert dict(_row("epic_a")) == before


def test_an_unregistered_certificate_is_refused_not_active_unknown(client, tmp_path, monkeypatch):
    ca_cert, cert, key = _make_signer(tmp_path)
    _install_root(monkeypatch, tmp_path, ca_cert)
    # Never registered in `signing_certificates` at all.

    item = _row("epic_a")
    body = b"{}"
    headers = _act_headers(
        cert, key, action="approve", item_id="epic_a",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=body)

    before = dict(_row("epic_a"))
    r = client.post("/items/epic_a/approve", headers={**_h(DECK_NARROWED), **headers},
                    content=body)
    assert r.status_code == 403, r.text
    assert r.json() == {"error": "proof-refused", "reason": "not-active",
                        "certificate_status": "unknown"}
    assert dict(_row("epic_a")) == before


def test_a_tampered_signature_is_refused(client, tmp_path, monkeypatch):
    ca_cert, cert, key = _make_signer(tmp_path)
    _install_root(monkeypatch, tmp_path, ca_cert)
    _register_active(cert)

    item = _row("epic_a")
    body = b"{}"
    headers = _act_headers(
        cert, key, action="approve", item_id="epic_a",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=body)
    sig = bytearray(base64.standard_b64decode(headers[item_act.SIGNATURE_HEADER]))
    sig[-1] ^= 0xFF
    headers[item_act.SIGNATURE_HEADER] = base64.standard_b64encode(bytes(sig)).decode()

    before = dict(_row("epic_a"))
    r = client.post("/items/epic_a/approve", headers={**_h(DECK_NARROWED), **headers},
                    content=body)
    assert r.status_code == 403, r.text
    assert r.json()["reason"] == "signature"
    assert dict(_row("epic_a")) == before


def test_a_proof_signed_for_a_different_action_is_refused_mismatch(client, tmp_path, monkeypatch):
    ca_cert, cert, key = _make_signer(tmp_path)
    _install_root(monkeypatch, tmp_path, ca_cert)
    _register_active(cert)

    item = _row("epic_a")
    body = b"{}"
    # Signed for `approve`, sent to `/decline`.
    headers = _act_headers(
        cert, key, action="approve", item_id="epic_a",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=body)

    before = dict(_row("epic_a"))
    r = client.post("/items/epic_a/decline", headers={**_h(DECK_NARROWED), **headers},
                    content=body)
    assert r.status_code == 403, r.text
    assert r.json()["reason"] == "mismatch"
    assert dict(_row("epic_a")) == before


def test_a_proof_signed_for_a_different_body_is_refused_mismatch(client, tmp_path, monkeypatch):
    ca_cert, cert, key = _make_signer(tmp_path)
    _install_root(monkeypatch, tmp_path, ca_cert)
    _register_active(cert)

    item = _row("epic_a")
    signed_body = json.dumps({"reason": "signed reason"}).encode()
    headers = _act_headers(
        cert, key, action="decline", item_id="epic_a",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=signed_body)
    sent_body = json.dumps({"reason": "a different reason"}).encode()

    before = dict(_row("epic_a"))
    r = client.post("/items/epic_a/decline", headers={**_h(DECK_NARROWED), **headers},
                    content=sent_body)
    assert r.status_code == 403, r.text
    assert r.json()["reason"] == "mismatch"
    assert dict(_row("epic_a")) == before


def test_a_proof_made_before_the_specification_changed_is_refused_stale(
        client, tmp_path, monkeypatch):
    ca_cert, cert, key = _make_signer(tmp_path)
    _install_root(monkeypatch, tmp_path, ca_cert)
    _register_active(cert)

    item = _row("epic_a")
    body = b"{}"
    headers = _act_headers(
        cert, key, action="approve", item_id="epic_a",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=body)
    # The item changes after the person looked, and before the request
    # arrives.
    _set_row("epic_a", specification="a different scope entirely")

    before = dict(_row("epic_a"))
    r = client.post("/items/epic_a/approve", headers={**_h(DECK_NARROWED), **headers},
                    content=body)
    assert r.status_code == 409, r.text
    assert r.json() == {"error": "stale", "changed": ["specification-sha256"]}
    assert dict(_row("epic_a")) == before


def test_a_proof_made_before_the_model_changed_is_refused_stale(client, tmp_path, monkeypatch):
    ca_cert, cert, key = _make_signer(tmp_path)
    _install_root(monkeypatch, tmp_path, ca_cert)
    _register_active(cert)

    item = _row("work_a")
    body = json.dumps({"model": "opus"}).encode()
    headers = _act_headers(
        cert, key, action="model", item_id="work_a",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=body)
    _set_row("work_a", model_choice="sonnet")

    before = dict(_row("work_a"))
    r = client.post("/items/work_a/model", headers={**_h(DECK_NARROWED), **headers},
                    content=body)
    assert r.status_code == 409, r.text
    assert r.json() == {"error": "stale", "changed": ["model"]}
    assert dict(_row("work_a")) == before


def test_empty_envelope_lines_for_absent_maturity_and_model():
    """No sentinel word stands for an absent field — the empty string
    after the `:`, because any word is a legal model name."""
    envelope = item_act.build_envelope(
        action="model", item_id="issue_01EXAMPLE00000000000000000",
        specification=None, definition_of_done=None, maturity=None,
        model=None, body_sha256=hashlib.sha256(b"{}").hexdigest(),
        signed_at="2026-11-13T00:00:00Z")
    lines = envelope.decode("utf-8").splitlines()
    assert "specification-sha256:" in lines
    assert "definition-of-done-sha256:" in lines
    assert "maturity:" in lines
    assert "model:" in lines
    assert "none" not in envelope.decode("utf-8")


# --- "A proof is used once" -------------------------------------------------


def test_a_replayed_approve_proof_is_refused_after_a_no_op_success(
        client, tmp_path, monkeypatch):
    """The digest is recorded on success even when the act changes
    nothing (an already-approved, already-placed epic re-approved), so a
    replay of the same proof is refused `replayed` even though the item
    never went stale under it."""
    ca_cert, cert, key = _make_signer(tmp_path)
    _install_root(monkeypatch, tmp_path, ca_cert)
    _register_active(cert)

    _set_row("epic_b", maturity="approved")
    conn = _db()
    conn.execute("UPDATE courses SET entries = ? WHERE id = 'course_fennick'",
                (json.dumps(["epic_b"]),))
    conn.commit()
    conn.close()

    item = _row("epic_b")
    body = b"{}"
    headers = _act_headers(
        cert, key, action="approve", item_id="epic_b",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=body)

    r1 = client.post("/items/epic_b/approve", headers={**_h(DECK_NARROWED), **headers},
                     content=body)
    assert r1.status_code == 200, r1.text
    assert _proof_count() == 1

    r2 = client.post("/items/epic_b/approve", headers={**_h(DECK_NARROWED), **headers},
                     content=body)
    assert r2.status_code == 403, r2.text
    assert r2.json() == {"error": "proof-refused", "reason": "replayed"}
    assert _proof_count() == 1


def test_a_replayed_decline_proof_is_refused_once_the_item_matches_again(
        client, tmp_path, monkeypatch):
    """Declining moves `maturity` to `declined`, so an immediate replay of
    the same proof is `stale` rather than `replayed` (checked by
    `test_stale_and_replayed_answers_409_stale` below). Once the item's
    `maturity` is back to what the proof's envelope recorded, the same
    proof matches the rebuilt envelope again — exactly the case "a proof
    is used once" exists for: refused `replayed`, not re-accepted."""
    ca_cert, cert, key = _make_signer(tmp_path)
    _install_root(monkeypatch, tmp_path, ca_cert)
    _register_active(cert)

    item = _row("epic_b")
    body = b"{}"
    headers = _act_headers(
        cert, key, action="decline", item_id="epic_b",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=body)

    r1 = client.post("/items/epic_b/decline", headers={**_h(DECK_NARROWED), **headers},
                     content=body)
    assert r1.status_code == 200, r1.text
    assert _row("epic_b")["maturity"] == "declined"

    # Back to exactly what the proof's envelope recorded.
    _set_row("epic_b", maturity="proposed")

    r2 = client.post("/items/epic_b/decline", headers={**_h(DECK_NARROWED), **headers},
                     content=body)
    assert r2.status_code == 403, r2.text
    assert r2.json() == {"error": "proof-refused", "reason": "replayed"}
    assert _row("epic_b")["maturity"] == "proposed"


def test_a_replayed_model_proof_is_refused_after_a_no_op_clear(
        client, tmp_path, monkeypatch):
    ca_cert, cert, key = _make_signer(tmp_path)
    _install_root(monkeypatch, tmp_path, ca_cert)
    _register_active(cert)

    item = _row("work_a")
    body = json.dumps({"model": None}).encode()
    headers = _act_headers(
        cert, key, action="model", item_id="work_a",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=body)

    r1 = client.post("/items/work_a/model", headers={**_h(DECK_NARROWED), **headers},
                     content=body)
    assert r1.status_code == 200, r1.text
    assert r1.json()["item"]["model_choice"] is None

    r2 = client.post("/items/work_a/model", headers={**_h(DECK_NARROWED), **headers},
                     content=body)
    assert r2.status_code == 403, r2.text
    assert r2.json() == {"error": "proof-refused", "reason": "replayed"}


def test_set_then_clear_then_replay_of_the_set_proof_is_refused(
        client, tmp_path, monkeypatch):
    """The state a 'set' proof's envelope recorded (model absent) can come
    back once a clear undoes the set — and replaying the ORIGINAL set
    proof at that point is still refused, because matching state again is
    not what authorizes an act (§2.2, "A proof is used once")."""
    ca_cert, cert, key = _make_signer(tmp_path)
    _install_root(monkeypatch, tmp_path, ca_cert)
    _register_active(cert)

    item = _row("work_a")
    set_body = json.dumps({"model": "opus"}).encode()
    set_headers = _act_headers(
        cert, key, action="model", item_id="work_a",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=set_body)

    r1 = client.post("/items/work_a/model", headers={**_h(DECK_NARROWED), **set_headers},
                     content=set_body)
    assert r1.status_code == 200, r1.text
    assert r1.json()["item"]["model_choice"]["model"] == "opus"

    after_set = _row("work_a")
    clear_body = json.dumps({"model": None}).encode()
    clear_headers = _act_headers(
        cert, key, action="model", item_id="work_a",
        specification=after_set["specification"],
        definition_of_done=after_set["definition_of_done"],
        maturity=after_set["maturity"], model=after_set["model_choice"],
        body=clear_body)
    r2 = client.post("/items/work_a/model", headers={**_h(DECK_NARROWED), **clear_headers},
                     content=clear_body)
    assert r2.status_code == 200, r2.text
    assert r2.json()["item"]["model_choice"] is None

    # The item is back to exactly what the SET proof's envelope recorded
    # (model absent); replaying it is refused all the same.
    r3 = client.post("/items/work_a/model", headers={**_h(DECK_NARROWED), **set_headers},
                     content=set_body)
    assert r3.status_code == 403, r3.text
    assert r3.json() == {"error": "proof-refused", "reason": "replayed"}
    assert _row("work_a")["model_choice"] is None


def test_two_uses_of_one_proof_at_most_one_succeeds(client, tmp_path, monkeypatch):
    """A real concurrency test is impractical against `TestClient`'s
    synchronous dispatch, so this exercises the constraint conflict
    directly: with the proof's digest already recorded — as a genuinely
    concurrent second request would leave it, since `item_act_proofs`'s
    primary key is exactly what the two would collide on — this request
    is refused `replayed` rather than acting."""
    ca_cert, cert, key = _make_signer(tmp_path)
    _install_root(monkeypatch, tmp_path, ca_cert)
    _register_active(cert)

    item = _row("work_a")
    body = json.dumps({"model": "opus"}).encode()
    headers = _act_headers(
        cert, key, action="model", item_id="work_a",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=body)
    envelope_bytes = base64.standard_b64decode(headers[item_act.ENVELOPE_HEADER])
    cert_der = base64.standard_b64decode(headers[item_act.CERTIFICATE_HEADER])
    digest = hashlib.sha256(cert_der + envelope_bytes).hexdigest()

    conn = _db()
    conn.execute("INSERT INTO item_act_proofs (proof_digest) VALUES (?)", (digest,))
    conn.commit()
    conn.close()

    r = client.post("/items/work_a/model", headers={**_h(DECK_NARROWED), **headers},
                    content=body)
    assert r.status_code == 403, r.text
    assert r.json() == {"error": "proof-refused", "reason": "replayed"}
    assert _row("work_a")["model_choice"] is None


def test_a_stale_refusal_leaves_the_proof_usable(client, tmp_path, monkeypatch):
    """`item_act_proofs` records a proof only alongside the act it
    authorizes — a refusal (here, 409 `stale`) commits nothing, so the
    same proof is still usable once the item matches it again."""
    ca_cert, cert, key = _make_signer(tmp_path)
    _install_root(monkeypatch, tmp_path, ca_cert)
    _register_active(cert)

    item = _row("epic_a")
    body = b"{}"
    headers = _act_headers(
        cert, key, action="approve", item_id="epic_a",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=body)

    _set_row("epic_a", specification="a different scope entirely")
    r1 = client.post("/items/epic_a/approve", headers={**_h(DECK_NARROWED), **headers},
                     content=body)
    assert r1.status_code == 409, r1.text
    assert r1.json()["error"] == "stale"
    assert _proof_count() == 0

    # Back to exactly what the proof signed over.
    _set_row("epic_a", specification=item["specification"])
    r2 = client.post("/items/epic_a/approve", headers={**_h(DECK_NARROWED), **headers},
                     content=body)
    assert r2.status_code == 200, r2.text
    assert _proof_count() == 1


def test_stale_and_replayed_answers_409_stale(client, tmp_path, monkeypatch):
    """Check 6 (stale) runs before check 7 (replayed): an item that is
    both answers 409 `stale`, never `proof-refused`/`replayed`."""
    ca_cert, cert, key = _make_signer(tmp_path)
    _install_root(monkeypatch, tmp_path, ca_cert)
    _register_active(cert)

    item = _row("epic_a")
    body = b"{}"
    headers = _act_headers(
        cert, key, action="approve", item_id="epic_a",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=body)

    r1 = client.post("/items/epic_a/approve", headers={**_h(DECK_NARROWED), **headers},
                     content=body)
    assert r1.status_code == 200, r1.text
    assert _proof_count() == 1

    # Replaying immediately: `maturity` moved proposed -> approved under
    # this very proof, so the replay is ALSO stale.
    r2 = client.post("/items/epic_a/approve", headers={**_h(DECK_NARROWED), **headers},
                     content=body)
    assert r2.status_code == 409, r2.text
    assert r2.json()["error"] == "stale"
    assert "maturity" in r2.json()["changed"]
    # Never recorded a second time: the stale refusal never reached the
    # replay check.
    assert _proof_count() == 1


# --- the model choice's own `signing_certificate_sha256` --------------------


def test_model_choice_carries_signing_certificate_sha256_on_a_signed_set(
        client, tmp_path, monkeypatch):
    ca_cert, cert, key = _make_signer(tmp_path)
    _install_root(monkeypatch, tmp_path, ca_cert)
    fingerprint = _register_active(cert)

    item = _row("work_a")
    body = json.dumps({"model": "opus"}).encode()
    headers = _act_headers(
        cert, key, action="model", item_id="work_a",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=body)

    r = client.post("/items/work_a/model", headers={**_h(DECK_NARROWED), **headers},
                    content=body)
    assert r.status_code == 200, r.text
    assert r.json()["item"]["model_choice"]["signing_certificate_sha256"] == fingerprint
    assert _row("work_a")["model_signing_certificate_sha256"] == fingerprint


def test_model_choice_omits_signing_certificate_sha256_on_an_unsigned_set(client):
    r = client.post("/items/work_a/model", headers=_h(DECK),
                    json={"model": "opus", "acting_human": "operator@example.com"})
    assert r.status_code == 200, r.text
    assert "signing_certificate_sha256" not in r.json()["item"]["model_choice"]
    assert _row("work_a")["model_signing_certificate_sha256"] is None


def test_an_unsigned_clear_removes_a_previously_signed_fingerprint(
        client, tmp_path, monkeypatch):
    """An unsigned act always clears the column, so a clear never leaves a
    stale fingerprint standing from an earlier signed set
    (platform/contracts/library-protocol §6.2)."""
    ca_cert, cert, key = _make_signer(tmp_path)
    _install_root(monkeypatch, tmp_path, ca_cert)
    _register_active(cert)

    item = _row("work_a")
    body = json.dumps({"model": "opus"}).encode()
    headers = _act_headers(
        cert, key, action="model", item_id="work_a",
        specification=item["specification"],
        definition_of_done=item["definition_of_done"],
        maturity=item["maturity"], model=item["model_choice"], body=body)
    r1 = client.post("/items/work_a/model", headers={**_h(DECK_NARROWED), **headers},
                     content=body)
    assert r1.status_code == 200, r1.text
    assert _row("work_a")["model_signing_certificate_sha256"] is not None

    r2 = client.post("/items/work_a/model", headers=_h(DECK),
                     json={"model": None, "acting_human": "operator@example.com"})
    assert r2.status_code == 200, r2.text
    assert r2.json()["item"]["model_choice"] is None
    assert _row("work_a")["model_signing_certificate_sha256"] is None


# --- the migration, run for real (issue_01M7BMWK4J6Y17PSM84D11YY6Z) ---------


_REPO = Path(__file__).resolve().parent.parent
_MIGRATION_PREVIOUS_HEAD = "684b8d8a4b46"
_MIGRATION_THIS_REVISION = "aacf86ec7f7d"


def _migration_alembic(*args, db):
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=str(_REPO), capture_output=True, text=True,
        env={"PATH": "/usr/bin:/bin", "HOME": str(_REPO), "LIBRARY_DB": str(db)})


def _migration_columns(db, table):
    conn = sqlite3.connect(db)
    try:
        return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
    finally:
        conn.close()


def _migration_tables(db):
    conn = sqlite3.connect(db)
    try:
        return {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        conn.close()


def test_migration_upgrade_is_additive(tmp_path):
    db = tmp_path / "library.db"
    assert _migration_alembic(
        "upgrade", _MIGRATION_PREVIOUS_HEAD, db=db).returncode == 0
    before = _migration_columns(db, "issue_items")
    assert "model_signing_certificate_sha256" not in before
    assert "item_act_proofs" not in _migration_tables(db)

    result = _migration_alembic("upgrade", _MIGRATION_THIS_REVISION, db=db)
    assert result.returncode == 0, result.stderr
    after = _migration_columns(db, "issue_items")
    assert after[:len(before)] == before
    assert "model_signing_certificate_sha256" in after
    assert _migration_columns(db, "item_act_proofs") == ["proof_digest"]


def test_migration_downgrade_drops_exactly_what_it_added(tmp_path):
    db = tmp_path / "library.db"
    assert _migration_alembic(
        "upgrade", _MIGRATION_THIS_REVISION, db=db).returncode == 0
    result = _migration_alembic(
        "downgrade", _MIGRATION_PREVIOUS_HEAD, db=db)
    assert result.returncode == 0, result.stderr
    assert "model_signing_certificate_sha256" not in _migration_columns(
        db, "issue_items")
    assert "item_act_proofs" not in _migration_tables(db)


# --- the worked example (platform/contracts/library-protocol §2.2) ---------


_PRIV_SCALAR = int.from_bytes(bytes([0x11] * 32), "big")
_PUB_B64 = ("MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEAhfmF/C2RDkoJ4+WmZ5pojpPLBUr"
           "321s32bluAKC1O0ZSn3ry5dxLS3aPKhaqHZaVvRfx1hZllLyiXxlMG5XlA==")
_EXAMPLE_ITEM = "issue_01KZ0000000000000000000000"
_EXAMPLE_SPEC = "Every invoice is reconciled by Friday."
_EXAMPLE_DOD = "- The reconcile job reads zero unmatched rows on Friday."
_EXAMPLE_SIGNED_AT = "2026-11-13T23:30:00Z"
_APPROVE_SIG_B64 = ("MEUCIDopJypszcBdI1XVY/VG/DJzta+8Pas8hFXaSiz95JygAiEAy6S/MhFz"
                   "+DbgfeyhmL5ntci0oMBhe4eaADk8mP85eZI=")
_MODEL_SIG_B64 = ("MEUCIHv+lQOvDF3cJaKIiHsziS25rAOzSWed7krLfegjpxBSAiEA/tubLaMU"
                 "Uazje1Y6yZLi89DhanlzAZBoi8ShTEGz5Io=")


def _example_public_key():
    priv = ec.derive_private_key(_PRIV_SCALAR, ec.SECP256R1())
    return priv.public_key()


def test_worked_example_public_key_matches_the_section():
    pub = _example_public_key()
    der = pub.public_bytes(serialization.Encoding.DER,
                           serialization.PublicFormat.SubjectPublicKeyInfo)
    assert base64.standard_b64encode(der).decode() == _PUB_B64


def test_worked_example_approve_envelope_and_signature():
    envelope = item_act.build_envelope(
        action="approve", item_id=_EXAMPLE_ITEM, specification=_EXAMPLE_SPEC,
        definition_of_done=_EXAMPLE_DOD, maturity="proposed", model=None,
        body_sha256=hashlib.sha256(b"{}").hexdigest(), signed_at=_EXAMPLE_SIGNED_AT)
    assert envelope == (
        "convivy-item-act/1\n"
        "action:approve\n"
        f"item:{_EXAMPLE_ITEM}\n"
        "specification-sha256:9abdb6aeea0504824cbd3f8ebf02811274bc729839d4231"
        "4483851c4e8f6b4c4\n"
        "definition-of-done-sha256:942d47922b41b0ac13b711df0de75a6ccaeb18d0eda"
        "d364abae61b063d0cc6a2\n"
        "maturity:proposed\n"
        "model:\n"
        "body-sha256:44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f6"
        "1caaff8a\n"
        f"signed-at:{_EXAMPLE_SIGNED_AT}\n"
    ).encode("utf-8")
    pub = _example_public_key()
    pub.verify(base64.standard_b64decode(_APPROVE_SIG_B64), envelope,
              ec.ECDSA(hashes.SHA256()))


def test_worked_example_model_envelope_and_signature():
    body = b'{"model":"opus","reason":"needs judgment"}'
    assert hashlib.sha256(body).hexdigest() == (
        "dd355026aee07c8520e1663e2635425bcd10f7be2ebc32ef6860ad5433012123")
    envelope = item_act.build_envelope(
        action="model", item_id=_EXAMPLE_ITEM, specification=_EXAMPLE_SPEC,
        definition_of_done=_EXAMPLE_DOD, maturity="approved", model=None,
        body_sha256=hashlib.sha256(body).hexdigest(), signed_at=_EXAMPLE_SIGNED_AT)
    assert envelope.decode("utf-8").splitlines()[1:3] == ["action:model",
                                                          f"item:{_EXAMPLE_ITEM}"]
    assert b"maturity:approved\n" in envelope
    assert b"model:\n" in envelope
    pub = _example_public_key()
    # ECDSA signatures are randomized: this checks that the SECTION's own
    # signature verifies, never that a freshly made one equals it.
    pub.verify(base64.standard_b64decode(_MODEL_SIG_B64), envelope,
              ec.ECDSA(hashes.SHA256()))
