"""A library card is a credential: `identity._resolve_card`, the
`library_card` role, `_identify`'s per-request machine resolution and item
scope, `CredentialBindingGate`'s pass-through, and the no-slip checkout
(library/specs/library-card-credential-and-revocation-plan §2-3).

Tests 1-6, the bearer half of 7, and 10-14 from the plan's §7 were this
file's original pull request's responsibility; PR 1 built the issuance
half of 7 (`tests/test_token_redeem.py`). PR 4 (the hard-cap wiring,
library/specs/library-card-credential-and-revocation-plan §5) added the
project half of test 4 and test 19 below, since both need the
revocation `store.record_spend` performs, which this file's cards and
real-migration fixtures were already built to exercise.

Cards are inserted directly into `library_cards` for every test that does
not itself need a real checkout-and-redeem to set up (`test_token_revoke.py`
already does this for the revocation routes); tests 13 and 14 go through
the real routes because what they prove — crew propagation, and that a
card-authenticated checkout mints no slip — is a property of those routes'
own logic, not of the row.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import re
import ssl
import subprocess
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app as libapp
import credential_binding
import crew_registry
import identity
import lease
import library_cards
import machine_identity
import mtls
import projects
import protocol
import reference
import store
import tls_ca
from mtls_server import RunningServer, tls_config

REPO = Path(__file__).resolve().parent.parent

AGENT = "agent-token"
CREW_AGENT = "crew-agent-token"
READER = "reader-token"
MACHINE = "macbook"
OTHER_MACHINE = "keelboat"


def _h(token):
    return {"Authorization": f"Bearer {token}", protocol.HEADER: str(protocol.CURRENT)}


def _der(cert_path):
    return ssl.PEM_cert_to_DER_cert(cert_path.read_text())


def _uri(machine):
    return f"{machine_identity.MACHINE_URI_PREFIX}{machine}"


class _OverMTLS:
    """Stamps `peer_cert`/`peer_cert_der` into every HTTP scope, as
    `mtls.MTLSH11Protocol` does — the same harness `test_token_redeem.py`
    uses, copied rather than imported so this file has no test-to-test
    dependency."""

    def __init__(self, app, der, uri):
        self.app = app
        self.info = {"peer_cert": {"subjectAltName": (("URI", uri),)},
                     "peer_cert_der": der}

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            scope = {**scope, "extensions": {
                **scope.get("extensions", {}), mtls.EXTENSION_KEY: self.info}}
        await self.app(scope, receive, send)


def _machine_cert(c, machine):
    return tls_ca.make_cert(c.tmp, machine, *c.pki, uri_names=(_uri(machine),))


def _register(db, machine, der, *, status="active"):
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO machine_certificates "
        "(machine, fingerprint_sha256, not_after, status, created_at, custody) "
        "VALUES (?, ?, '2099-01-01', ?, '2026-01-01', 'hardware')",
        (machine, hashlib.sha256(der).hexdigest(), status))
    conn.commit()
    conn.close()


def _bind(db, token, machine):
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO credential_bindings "
        "(credential_sha256, machine, note, created_at) "
        "VALUES (?, ?, NULL, '2026-01-01')",
        (credential_binding.sha256_token(token), machine))
    conn.commit()
    conn.close()


def _db():
    conn = sqlite3.connect(store.DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


_SEQ = 0


def _insert_card(*, item_id, product="fennick", machine=MACHINE,
                 state=library_cards.STATE_ACTIVE, profile=None, crew=None):
    """A fresh active card row, bound to `machine`, for `item_id`. Returns
    `(card_id, secret)` — the secret is never stored, only its hash, the
    same shape `library_cards.issue` itself produces."""
    global _SEQ
    _SEQ += 1
    card_id = f"card_test{_SEQ}"
    secret = f"card.test-secret-{_SEQ}"
    conn = sqlite3.connect(store.DB_PATH)
    conn.execute(
        "INSERT INTO library_cards (id, actor, product, item_id, slip_id, "
        "protocol_version, state, issued_at, secret_sha256, bound_machine, "
        "crew, profile) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (card_id, "an-actor", product, item_id, f"slip_test{_SEQ}",
         protocol.CURRENT, state, "2026-11-01 00:00:00",
         credential_binding.sha256_token(secret), machine, crew, profile))
    conn.commit()
    conn.close()
    return card_id, secret


def seed_item(item_id, **cols):
    """One `issue_items` row, matching `test_epic_progress.py`'s own
    helper — a database from the real migration, so the columns a
    checkout actually reads and writes cannot drift out of step with a
    hand-written fixture schema."""
    cols.setdefault("product", "fennick")
    cols.setdefault("title", item_id)
    cols.setdefault("body", "synthetic body")
    cols.setdefault("refs", "{}")
    cols.setdefault("severity", "medium")
    cols.setdefault("created_by", "test-fixture")
    cols.setdefault("type", None)
    cols.setdefault("state", "open")
    cols.setdefault("created_at", "2026-01-01 00:00:00")
    conn = sqlite3.connect(store.DB_PATH)
    names = ", ".join(["id", *cols])
    conn.execute(
        f"INSERT INTO issue_items ({names}) "
        f"VALUES ({','.join('?' * (len(cols) + 1))})",
        [item_id, *cols.values()])
    conn.commit()
    conn.close()


@pytest.fixture
def base_client(tmp_path, monkeypatch, vector_index):
    """A fully migrated database — real checkout/redeem/revoke columns,
    real `library_cards`/`machine_certificates`/`credential_bindings`
    tables — the same reason `test_epic_progress.py` and
    `test_review_record_writer_role.py` build theirs this way rather than
    by hand. The plain-listener `TestClient`; `client` below wraps it in
    mutual TLS."""
    db = tmp_path / "control.db"
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=REPO, capture_output=True, text=True,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "LIBRARY_DB": str(db)})
    assert result.returncode == 0, result.stderr
    vector_index(db)

    tokens = tmp_path / "api-tokens.json"
    tokens.write_text(json.dumps({
        AGENT: {"name": "fennick-agent", "products": ["fennick"]},
        CREW_AGENT: {"name": "fennick-crew-agent", "products": ["fennick"],
                     "crew": "fennick-crew"},
        # `token.read` is grant-only (identity.GRANT_ONLY_CAPS) — test 19
        # below needs it to read a hard-cap revocation's detail back, for
        # a card filed under the repository as well as the project
        # itself (`GET /tokens/{card_id}` scopes by the card's own literal
        # `product`, with no registry fold).
        READER: {"name": "fennick-reader", "products": ["fennick", "fennick-sub"],
                 "grants": ["token.read"]},
    }))
    registry = tmp_path / "projects.json"
    registry.write_text(json.dumps({
        # `fennick-sub` is a repository folded into `fennick`, the same
        # shape `test_ledger_routes.py`'s `knowledge`->`library` fold
        # uses — test 19 below needs one card whose product is the
        # project and another whose product is a repository folded into
        # it.
        "_meta": {}, "fennick": {"repos": ["fennick", "fennick-sub"]},
        "marlow": {"repos": ["marlow"]}}))

    monkeypatch.setattr(store, "DB_PATH", db)
    monkeypatch.setattr(identity, "TOKENS", tokens)
    monkeypatch.setattr(store, "WRITES_ENABLED", True)
    monkeypatch.setattr(projects, "REGISTRY_PATH", registry)
    monkeypatch.setattr(lease, "TUNABLES", tmp_path / "absent.json")
    projects.reload()

    seed_item("task_a", product="fennick")
    seed_item("task_b", product="marlow")
    seed_item("task_c", product="fennick")
    seed_item("task_d", product="fennick")
    # Filed under the REPOSITORY folded into `fennick`, never the project
    # itself — test 19 below needs a card whose own product is this
    # repository name, the shape `issue_items.product` is never normalized
    # to.
    seed_item("task_sub", product="fennick-sub")

    # A crew-bound credential now needs a registry row to resolve at all
    # (§2.7 rule 1) — unassigned (no `entity`), so `fennick-crew` narrows
    # exactly as before this change.
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO project_registry (slug, entry, updated_at, updated_by) "
        "VALUES (?,?,?,?)",
        ("fennick-crew", json.dumps({"repos": []}), "2026-01-01 00:00:00", "t"))
    conn.commit()
    conn.close()

    ca_cert, ca_key = tls_ca.make_ca(tmp_path)
    c = TestClient(libapp.app)
    c.pki = (ca_cert, ca_key)
    c.tmp = tmp_path
    yield c
    projects.reload()


@pytest.fixture
def client(base_client):
    """A client on the mutual-TLS listener as MACHINE, with every file
    credential this file uses bound to it — a card's binding lives on its
    own row, never on `credential_bindings` (§2), but the file credentials
    `test_a_file_credential_is_unaffected_by_the_card_path` compares
    against still need an ordinary binding to be accepted here at all."""
    cert, _ = _machine_cert(base_client, MACHINE)
    _register(store.DB_PATH, MACHINE, _der(cert))
    _bind(store.DB_PATH, AGENT, MACHINE)
    _bind(store.DB_PATH, CREW_AGENT, MACHINE)
    return TestClient(_OverMTLS(libapp.app, _der(cert), _uri(MACHINE)))


# --- test 1: a revoked card is refused inside its window, no clock moved ---


def test_a_revoked_card_is_refused_on_its_next_use(client):
    card_id, secret = _insert_card(item_id="task_a")
    first = client.get("/items/task_a", headers=_h(secret))
    assert first.status_code == 200, first.text

    conn = _db()
    conn.execute("UPDATE library_cards SET state = ? WHERE id = ?",
                 (library_cards.STATE_REVOKED, card_id))
    conn.commit()
    conn.close()

    second = client.get("/items/task_a", headers=_h(secret))
    assert second.status_code == 401


# --- test 2: the machine binding -------------------------------------------


def test_a_card_from_another_machine_is_refused_and_its_own_machine_succeeds(
        base_client):
    cert_a, _ = _machine_cert(base_client, MACHINE)
    cert_b, _ = _machine_cert(base_client, OTHER_MACHINE)
    _register(store.DB_PATH, MACHINE, _der(cert_a))
    _register(store.DB_PATH, OTHER_MACHINE, _der(cert_b))
    card_id, secret = _insert_card(item_id="task_a", machine=MACHINE)

    wrong = TestClient(_OverMTLS(libapp.app, _der(cert_b), _uri(OTHER_MACHINE)))
    right = TestClient(_OverMTLS(libapp.app, _der(cert_a), _uri(MACHINE)))

    r = wrong.get("/items/task_a", headers=_h(secret))
    assert r.status_code == 401
    r = right.get("/items/task_a", headers=_h(secret))
    assert r.status_code == 200


# --- test 3: the listener ----------------------------------------------------


def test_a_card_on_the_plain_listener_is_refused_and_mtls_succeeds(
        base_client, client):
    card_id, secret = _insert_card(item_id="task_a")
    plain = base_client.get("/items/task_a", headers=_h(secret))
    assert plain.status_code == 401

    bound = client.get("/items/task_a", headers=_h(secret))
    assert bound.status_code == 200


# --- test 4 (project half): a hard-cap crossing revokes one project's
# cards and leaves another project's card working
# (library/specs/library-card-credential-and-revocation-plan §5) ------------


def test_a_hard_cap_crossing_revokes_one_projects_cards_and_leaves_another_working(
        client):
    store.upsert_ledger({
        "scope_kind": "project", "scope_id": "fennick", "granted_by": "operator",
        "warn_usd_micro": None, "soft_cap_usd_micro": None,
        "hard_cap_usd_micro": 10_000_000})
    fennick_card, _ = _insert_card(item_id="task_a", product="fennick")
    marlow_card, _ = _insert_card(item_id="task_b", product="marlow")

    ledger = store.ensure_live_ledger("project", "fennick")
    store.record_spend({
        "ledger_id": ledger["id"], "day": "2026-11-05", "usd_micro": 10_000_000,
        "source": "agentctl", "product": "fennick", "reported_by": "t"})

    conn = _db()
    fennick_row = conn.execute(
        "SELECT * FROM library_cards WHERE id = ?", (fennick_card,)).fetchone()
    marlow_row = conn.execute(
        "SELECT * FROM library_cards WHERE id = ?", (marlow_card,)).fetchone()
    conn.close()
    assert fennick_row["state"] == library_cards.STATE_REVOKED
    assert fennick_row["revoked_cause"] == library_cards.CAUSE_HARD_CAP
    assert marlow_row["state"] == library_cards.STATE_ACTIVE


# --- test 5: the file-credential path is unaffected -------------------------


def test_a_file_credential_is_unaffected_by_the_card_path(base_client, client):
    plain = base_client.get("/items/task_a", headers=_h(AGENT))
    bound = client.get("/items/task_a", headers=_h(AGENT))
    assert plain.status_code == bound.status_code == 200
    assert plain.json() == bound.json()


def test_an_unbound_file_credential_still_gets_the_binding_gates_401(
        base_client):
    cert, _ = _machine_cert(base_client, MACHINE)
    _register(store.DB_PATH, MACHINE, _der(cert))
    # AGENT is deliberately never bound in this test.
    c = TestClient(_OverMTLS(libapp.app, _der(cert), _uri(MACHINE)))
    r = c.get("/items/task_a", headers=_h(AGENT))
    assert r.status_code == 401
    assert "not bound" in r.json()["error"]


# --- test 6: revoked mid-connection, over a real socket ----------------------


def _live_listener(c):
    ca_cert, ca_key = c.pki
    server_cert, server_key = tls_ca.make_cert(
        c.tmp, "server", ca_cert, ca_key, dns_names=("localhost",),
        ip_names=("127.0.0.1",), ext_key_usage="serverAuth")
    sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    sctx.load_cert_chain(str(server_cert), str(server_key))
    sctx.load_verify_locations(str(ca_cert))
    sctx.verify_mode = ssl.CERT_REQUIRED
    sctx.minimum_version = ssl.TLSVersion.TLSv1_3
    server = RunningServer(tls_config(libapp.app, sctx))
    return server, server.start()


def _client_ctx(c, cert, key):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(str(c.pki[0]))
    ctx.load_cert_chain(str(cert), str(key))
    return ctx


def test_a_revoked_card_is_refused_on_the_next_request_over_an_open_connection(
        base_client):
    cert, key = _machine_cert(base_client, MACHINE)
    _register(store.DB_PATH, MACHINE, _der(cert))
    card_id, secret = _insert_card(item_id="task_a")

    server, port = _live_listener(base_client)
    try:
        ctx = _client_ctx(base_client, cert, key)
        conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=5, context=ctx)
        headers = {"Authorization": f"Bearer {secret}",
                   protocol.HEADER: str(protocol.CURRENT)}

        conn.request("GET", "/items/task_a", headers=headers)
        first = conn.getresponse()
        assert first.status == 200, first.read()
        first.read()

        dbconn = sqlite3.connect(store.DB_PATH)
        dbconn.execute("UPDATE library_cards SET state = ? WHERE id = ?",
                       (library_cards.STATE_REVOKED, card_id))
        dbconn.commit()
        dbconn.close()

        conn.request("GET", "/items/task_a", headers=headers)
        second = conn.getresponse()
        assert second.status == 401
        second.read()
        conn.close()
    finally:
        server.stop()


# --- test 7, bearer half: the card_id is not the bearer value ---------------


def test_the_card_id_presented_as_a_bearer_value_is_refused(client):
    card_id, secret = _insert_card(item_id="task_a")
    r = client.get("/items/task_a", headers=_h(card_id))
    assert r.status_code == 401


# --- test 10: the role's capability set, exactly -----------------------------


def test_the_role_holds_exactly_the_five_capabilities():
    ident = identity.Identity(actor="x", kind="library_card",
                              products=frozenset({"fennick"}))
    assert identity.resolve_capabilities(ident).caps == frozenset(
        {"item.read", "item.claim", "item.resolve", "item.comment",
         "reference.read"})


# --- test 11: the item-scope sweep, over every real route -------------------


def _item_and_other_routes():
    """Every non-GET route this app defines, split into the ones under
    `/items/{item_id}` and everything else — walked from `app.routes`
    rather than hand-copied, so a route added next month is swept
    automatically (matching `test_review_record_writer_role.py`'s own
    `_all_routes`)."""
    item_routes, other_routes = [], []
    for r in libapp.app.routes:
        methods = getattr(r, "methods", None)
        if not methods or not hasattr(r, "endpoint"):
            continue
        if getattr(r.endpoint, "__module__", "") != libapp.__name__:
            continue
        for method in sorted(methods):
            if method in ("GET", "HEAD"):
                continue
            if r.path.startswith("/items/{item_id}"):
                item_routes.append((method, r.path))
            else:
                other_routes.append(
                    (method, re.sub(r"\{[^}]+\}", "nope", r.path)))
    return item_routes, other_routes


_ITEM_ROUTES, _OTHER_ROUTES = _item_and_other_routes()


@pytest.fixture
def sweep_card_secret(client):
    """A card scoped to `task_a`, product `fennick` — every item-route
    case below names a DIFFERENT item (`task_other`, which need not
    exist: the refusal fires in `_identify`, before any item lookup)."""
    _, secret = _insert_card(item_id="task_a")
    return secret


@pytest.mark.parametrize("method,path_template", _ITEM_ROUTES)
def test_a_card_naming_another_item_is_refused_403(
        client, sweep_card_secret, method, path_template):
    path = path_template.replace("{item_id}", "task_other")
    r = client.request(method, path, headers=_h(sweep_card_secret), json={})
    assert r.status_code == 403, f"{method} {path}: {r.status_code} {r.text}"


@pytest.mark.parametrize("method,path", _OTHER_ROUTES)
def test_every_other_non_get_route_refuses_a_card(
        client, sweep_card_secret, method, path):
    """**"Refused" means anything but 2xx**, matching
    `test_review_record_writer_role.py`'s own sweep: a card holds no
    capability any of these routes gate, so each is refused by its own
    ordinary capability check (403) or, for a handful that check a
    resource first, by a 404 on the literal `"nope"` id — either way, not
    success."""
    r = client.request(method, path, headers=_h(sweep_card_secret), json={})
    assert not (200 <= r.status_code < 300), f"{method} {path}: {r.status_code} {r.text}"


def test_get_on_an_item_of_another_product_answers_404(client, sweep_card_secret):
    r = client.get("/items/task_b", headers=_h(sweep_card_secret))
    assert r.status_code == 404


# --- test 13: crew propagation and crew_mismatch -----------------------------


def test_a_crew_checkout_yields_a_card_with_that_crew_and_another_crews_card_mismatches(
        client):
    """**The mismatch probe is itself a card, not a file credential.**
    `claimed_by_crew` and `_crew_mismatch` both predate this slice, so
    probing with an ordinary `OTHER_CREW_AGENT` token would pass on a
    Library that cannot accept a card at all — it would never reach the
    route to find out. Presenting a card is what makes this test actually
    exercise `_resolve_card`'s own crew propagation into `ident.crew`."""
    r = client.post("/items/task_c/checkout", headers=_h(CREW_AGENT), json={})
    assert r.status_code == 200, r.text
    slip_id = r.json()["slip_id"]
    assert slip_id is not None

    conn = _db()
    row = conn.execute(
        "SELECT claimed_by_crew FROM issue_items WHERE id = ?",
        ("task_c",)).fetchone()
    conn.close()
    assert row["claimed_by_crew"] == "fennick-crew"

    redeemed = client.post("/tokens/redeem", headers=_h(CREW_AGENT),
                           json={"slip_id": slip_id})
    assert redeemed.status_code == 200, redeemed.text
    assert redeemed.json()["crew"] == "fennick-crew"

    _, other_crew_secret = _insert_card(
        item_id="task_c", crew="other-crew")
    mismatch = client.post("/items/task_c/release", headers=_h(other_crew_secret),
                           json={})
    assert mismatch.status_code == 409
    assert mismatch.json()["reason"] == "crew_mismatch"


# --- test 14: a card checkout mints no slip ----------------------------------


def test_a_checkout_presented_on_a_card_takes_the_lease_and_mints_no_slip(
        client):
    card_id, secret = _insert_card(item_id="task_d")
    r = client.post("/items/task_d/checkout", headers=_h(secret), json={})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["slip_id"] is None
    assert body["claimed"] is True

    conn = _db()
    count = conn.execute(
        "SELECT COUNT(*) FROM call_slips WHERE item_id = ?", ("task_d",)
    ).fetchone()[0]
    conn.close()
    assert count == 0


def test_a_card_checkout_still_carries_the_projects_cap_and_the_items_model(
        client):
    """`_do_checkout` used to refresh `grant["budget"]["cap_usd"]` and
    `grant["model"]` inside the same `ident.kind != "library_card"` block
    that gates the mint, so skipping the mint for a card also skipped that
    refresh and `**grant` served the placeholders `_call_slip_grant_body`
    was called with — null cap, no model (reviewer, run-a83dd0a0). Only the
    mint is card-only; the cap and model still come from the project's
    ledger and the item's own `model_choice`."""
    store.upsert_ledger({
        "scope_kind": "project", "scope_id": "fennick", "granted_by": "operator",
        "warn_usd_micro": None, "soft_cap_usd_micro": None,
        "hard_cap_usd_micro": None, "per_run_cap_usd_micro": 2_500_000})
    conn = _db()
    conn.execute(
        "UPDATE issue_items SET model_choice = 'opus' WHERE id = 'task_d'")
    conn.commit()
    conn.close()

    card_id, secret = _insert_card(item_id="task_d")
    r = client.post("/items/task_d/checkout", headers=_h(secret), json={})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["slip_id"] is None
    assert body["budget"]["cap_usd"] == 2.5
    assert body["model"] == "opus"


# --- test 12: reference.read, profile-scoped or withheld --------------------
#
# Its own fixture, hand-built the way `test_bound_profile_scope_bypass.py`'s
# is: a `docs` row lives in a separate knowledge-index database
# (`reference.INDEX_DB`), not in the main control database, and a profile is
# written through `crew_registry.profile_put` rather than by hand, so this
# stays the one evaluator every other profile-scoped test already trusts.

PROFILE_ORCHESTRATOR = identity.Identity(actor="co-library-test", kind="orchestrator")


@pytest.fixture
def profile_client(tmp_path, monkeypatch):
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
    for doc_id, project in (("fennick/agents/inside", "fennick"),
                            ("company/agents/outside", "company")):
        body = f"body of {doc_id}"
        iconn.execute(
            "INSERT INTO docs (id, source_ref, kind, project, title, status, "
            "topics, audience, body, body_hash, last_reviewed, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (doc_id, f"{doc_id}.md", "agent", project, f"title of {doc_id}",
             "current", "[]", json.dumps(["coder"]), body,
             hashlib.sha256(body.encode()).hexdigest(), "2026-08-01",
             "2026-08-02"))
    iconn.commit()
    iconn.close()

    monkeypatch.setattr(store, "DB_PATH", db)
    monkeypatch.setattr(store, "WRITES_ENABLED", True)
    monkeypatch.setattr(reference, "INDEX_DB", index)
    crew_registry.profile_put(
        PROFILE_ORCHESTRATOR, "fennick", "daytime",
        [{"kind": "agent", "project": ["fennick"]}], [])

    ca_cert, ca_key = tls_ca.make_ca(tmp_path)
    cert, _ = tls_ca.make_cert(tmp_path, MACHINE, ca_cert, ca_key,
                               uri_names=(_uri(MACHINE),))
    _register(db, MACHINE, _der(cert))
    return TestClient(_OverMTLS(libapp.app, _der(cert), _uri(MACHINE)))


def test_a_card_reads_a_document_inside_its_profile_and_404s_outside_it(
        profile_client):
    _, secret = _insert_card(item_id="task_a", profile="fennick/daytime")

    inside = profile_client.get(
        "/reference/documents/fennick/agents/inside", headers=_h(secret))
    assert inside.status_code == 200, inside.text

    outside = profile_client.get(
        "/reference/documents/company/agents/outside", headers=_h(secret))
    assert outside.status_code == 404


def test_a_card_from_a_profile_less_slip_gets_403_on_reference_read(
        profile_client):
    _, secret = _insert_card(item_id="task_a", profile=None)

    r = profile_client.get(
        "/reference/documents/fennick/agents/inside", headers=_h(secret))
    assert r.status_code == 403
    assert "reference.read" in r.json()["error"]


# --- test 19: a hard-cap crossing revokes every active card on the
# project, including one whose product is a repository folded into it;
# the next call each makes is refused, and GET /tokens/{card_id} names
# the cap, the total and the day
# (library/specs/library-card-credential-and-revocation-plan §5) ------------


def test_a_hard_cap_crossing_revokes_every_card_on_the_project_including_a_repo_folded_one(
        base_client, client):
    store.upsert_ledger({
        "scope_kind": "project", "scope_id": "fennick", "granted_by": "operator",
        "warn_usd_micro": None, "soft_cap_usd_micro": None,
        "hard_cap_usd_micro": 10_000_000})
    direct_card, direct_secret = _insert_card(item_id="task_a", product="fennick")
    folded_card, folded_secret = _insert_card(
        item_id="task_sub", product="fennick-sub")

    # Both cards work before the crossing.
    assert client.get("/items/task_a", headers=_h(direct_secret)).status_code == 200
    assert client.get("/items/task_sub", headers=_h(folded_secret)).status_code == 200

    ledger = store.ensure_live_ledger("project", "fennick")
    store.record_spend({
        "ledger_id": ledger["id"], "day": "2026-11-05", "usd_micro": 10_000_000,
        "source": "agentctl", "product": "fennick", "reported_by": "t"})

    # The next call each card makes is refused.
    assert client.get("/items/task_a", headers=_h(direct_secret)).status_code == 401
    assert client.get("/items/task_sub", headers=_h(folded_secret)).status_code == 401

    for card_id in (direct_card, folded_card):
        r = base_client.get(f"/tokens/{card_id}", headers=_h(READER))
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["state"] == library_cards.STATE_REVOKED
        assert body["revoked_cause"] == library_cards.CAUSE_HARD_CAP
        detail = body["revocation_detail"]
        assert detail["cap_usd"] == 10.0
        assert detail["total_usd"] == 10.0
        assert detail["day"] == "2026-11-05"
