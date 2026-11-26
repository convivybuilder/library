"""POST /tokens/redeem: the call slip's counterpart (ADR-0062,
issue_01M12NE13P3FEY3HF7732QX03F).

Mechanics, and tests that bite:

- Single-use, enforced against a race rather than a read — a second
  redemption of an already-redeemed slip must fail while the first stands.
- The same race, constructed with real concurrent threads against a real
  on-disk database rather than asserted from the single-threaded path alone.
- The slip's TTL, enforced here even though the slip was never redeemed.
- The transport actor cross-check (ADR-0062): a redemption is accepted only
  over the mutual-TLS listener, from a registered, unrevoked machine, with a
  credential bound to that machine. Refused on the plain listener, on a
  credential bound elsewhere or nowhere, and on a revoked or unregistered
  certificate. The refusals that need a real handshake run a real listener.
- The capability gate: a credential missing `token.redeem` gets 403.

`client` drives the whole app, middleware included, through `_OverMTLS`, a
wrapper that stamps a real generated certificate into the scope the way
`mtls.MTLSH11Protocol` does; the cross-check runs unstubbed. `plain_client`
is the same app with nothing stamped, which is what a request on
127.0.0.1:8100 looks like.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import http.client
import json
import sqlite3
import ssl
import threading

import pytest
from fastapi.testclient import TestClient

import app as libapp
import call_slips
import credential_binding
import identity
import machine_identity
import mtls
import project_registry
import projects
import protocol
import store
import tls_ca
from mtls_server import RunningServer, tls_config

AGENT = "agent-token-fennick"
OTHER_SCOPE = "agent-token-marlow-only"
NOREF = "agent-token-fennick-noref"
MACHINE = "macbook"
OTHER_MACHINE = "keelboat"


def _ts(**delta):
    return (dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
            - dt.timedelta(**delta)).isoformat(" ")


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


def _der(cert_path):
    return ssl.PEM_cert_to_DER_cert(cert_path.read_text())


class _OverMTLS:
    """Stamps `peer_cert`/`peer_cert_der` into every HTTP scope, as
    `mtls.MTLSH11Protocol` does at `connection_made`. The certificate is a
    real one and the app's own `MachineIdentityGate` resolves it against the
    registry; only the TLS handshake is absent."""

    def __init__(self, app, der, uri):
        self.app = app
        self.info = {"peer_cert": {"subjectAltName": (("URI", uri),)},
                     "peer_cert_der": der}

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            scope = {**scope, "extensions": {
                **scope.get("extensions", {}), mtls.EXTENSION_KEY: self.info}}
        await self.app(scope, receive, send)


def _uri(machine):
    return f"{machine_identity.MACHINE_URI_PREFIX}{machine}"


@pytest.fixture
def base_client(tmp_path, monkeypatch, ledger_tables):
    """The app with its database, tokens and CA, and the plain listener's
    client. `base_client.pki` carries what the TLS-shaped clients need.

    **`ledger_tables` is needed because redemption now reads a ledger**
    (library/specs/library-card-credential-and-revocation-plan §5):
    `_do_redeem`'s hard-cap refusal queries `ledgers` on every call, the
    same reason `test_ledger_routes.py`'s own fixture needs it for
    checkout."""
    db = tmp_path / "control.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE issue_items (
            id TEXT PRIMARY KEY, product TEXT, title TEXT, type TEXT,
            state TEXT, needs TEXT, created_by_kind TEXT, parent_id TEXT,
            created_at TEXT, refs TEXT, short_description TEXT);
        CREATE TABLE call_slips (
            id TEXT PRIMARY KEY, item_id TEXT, product TEXT,
            claim_owner_label TEXT, issued_at TEXT, expires_at TEXT,
            redeemed_at TEXT, grant_json TEXT, crew TEXT, entity TEXT);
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
    """)
    conn.execute(
        "INSERT INTO issue_items (id, product, title, type, state, needs, "
        "created_by_kind, parent_id, created_at, refs) VALUES "
        "('task_a', 'fennick', 'Task A', 'task', 'claimed', 'agent', 'agent', "
        "NULL, ?, '{}')", (_ts(days=1),))
    conn.commit()
    conn.close()
    ledger_tables(db)

    tokens = tmp_path / "api-tokens.json"
    tokens.write_text(json.dumps({
        AGENT: {"name": "fennick-agent", "products": ["fennick"]},
        OTHER_SCOPE: {"name": "marlow-agent", "products": ["marlow"]},
        NOREF: {"name": "fennick-noref-agent", "products": ["fennick"],
                "withholds": ["reference.read"]},
    }))
    monkeypatch.setattr(store, "DB_PATH", db)
    monkeypatch.setattr(identity, "TOKENS", tokens)
    monkeypatch.setattr(store, "WRITES_ENABLED", True)
    ca_cert, ca_key = tls_ca.make_ca(tmp_path)
    c = TestClient(libapp.app)
    c.pki = (ca_cert, ca_key)
    c.tmp = tmp_path
    return c


def _machine_cert(c, machine):
    return tls_ca.make_cert(c.tmp, machine, *c.pki, uri_names=(_uri(machine),))


@pytest.fixture
def client(base_client):
    """A client on the mutual-TLS listener as MACHINE, with AGENT and
    OTHER_SCOPE both bound to it."""
    cert, _ = _machine_cert(base_client, MACHINE)
    _register(store.DB_PATH, MACHINE, _der(cert))
    _bind(store.DB_PATH, AGENT, MACHINE)
    _bind(store.DB_PATH, OTHER_SCOPE, MACHINE)
    _bind(store.DB_PATH, NOREF, MACHINE)
    return TestClient(_OverMTLS(libapp.app, _der(cert), _uri(MACHINE)))


def _h(token=AGENT):
    return {"Authorization": f"Bearer {token}", protocol.HEADER: str(protocol.CURRENT)}


def _db():
    conn = sqlite3.connect(store.DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _mint_slip(*, now=None, item_id="task_a", product="fennick", grant=None,
              entity=None):
    conn = _db()
    slip_id = call_slips.mint(conn, item_id=item_id, product=product,
                              claim_owner_label="checkout-owner", now=now,
                              grant=grant, entity=entity)
    conn.commit()
    conn.close()
    return slip_id


def _redeem(client, slip_id, token=AGENT):
    return client.post("/tokens/redeem", json={"slip_id": slip_id}, headers=_h(token))


def _cards():
    return _db().execute("SELECT * FROM library_cards").fetchall()


def _slip_row(slip_id):
    return _db().execute("SELECT * FROM call_slips WHERE id = ?", (slip_id,)).fetchone()


# --- happy path, underlying every mechanic test below ---------------------


def test_redeeming_a_slip_issues_a_card_and_consumes_it(client):
    slip_id = _mint_slip()
    r = _redeem(client, slip_id)
    assert r.status_code == 200
    body = r.json()
    assert body["card_id"].startswith("card_")
    assert body["actor"] == "fennick-agent"
    assert body["product"] == "fennick"
    assert body["protocol_version"] == protocol.CURRENT
    assert body["state"] == "active"
    assert _slip_row(slip_id)["redeemed_at"] is not None
    assert len(_cards()) == 1


# --- the credential: `card_secret` is returned once, the row holds only its
# hash (library/specs/library-card-credential-and-revocation-plan §1, test 7,
# issuance half) --------------------------------------------------------


def test_redemption_returns_a_card_secret_whose_hash_is_what_the_row_stores(
        client):
    """Catches a mutation that stores the raw secret, or stores a hash of
    something other than what was returned — either would leave the secret
    recoverable from a database read or backup, which is the whole reason
    `card_secret` exists as a value separate from `card_id`."""
    slip_id = _mint_slip()
    body = _redeem(client, slip_id).json()
    secret = body["card_secret"]
    assert secret.startswith("card.")
    row = _cards()[0]
    assert row["secret_sha256"] == credential_binding.sha256_token(secret)
    assert secret not in json.dumps(dict(row)), (
        "the raw secret must never be a stored column's value")


def test_two_redemptions_get_two_different_secrets(client):
    """Catches a mutation that derives the secret from something constant or
    already-known (the card id, the actor), rather than generating a fresh
    one per card."""
    first = _redeem(client, _mint_slip()).json()["card_secret"]
    second = _redeem(client, _mint_slip()).json()["card_secret"]
    assert first != second


# --- the grant, returned as issued (issue_01M3VN8WV1K891BT866K82ZBPX) -------

# The shape `app._call_slip_grant_body` builds, with a document named by id
# and hash the way a resolved profile names one.
GRANT = {
    "persona_md": "# coder\n\nWrites the change.",
    "docs": [{"id": "platform/agents/coder", "body_sha256": "ab" * 32}],
    "bundle": {"profile": "fennick/daytime", "available": True},
    "model": "model-resolution-not-implemented",
    "budget": {"cap_usd": 2.5},
    "limits": {},
}


def test_redemption_returns_the_grant_the_slip_was_issued_with(client):
    """Everything an Individuator needs to render the agent arrives on the
    redemption alone: the persona, the documents by id and hash, the model,
    the budget and the limits, exactly as minted, with the card's own fields
    unchanged beside them."""
    slip_id = _mint_slip(grant=GRANT)
    r = _redeem(client, slip_id)
    assert r.status_code == 200
    body = r.json()
    assert body["grant"] == {"slip_id": slip_id, **GRANT}
    assert {"card_id", "actor", "product", "item_id", "protocol_version",
            "state", "issued_at"} <= body.keys()


def test_a_slip_minted_without_a_grant_redeems_with_grant_null(client):
    """A slip minted in the TTL before the column existed has no grant, and
    redemption says so rather than inventing one."""
    r = _redeem(client, _mint_slip())
    assert r.status_code == 200
    assert r.json()["grant"] is None


# --- §2.7: a card's entity (CQ·265) -----------------------------------------
#
# Fixture entities are synthetic ("acme", "beta") and fixture crew slugs are
# synthetic ("crew-acme", "crew-beta") — no real crew or entity name.

ENTITY_A = "acme"
ENTITY_B = "beta"
CREW_A_AGENT = "agent-token-crew-acme"
CREW_B_AGENT = "agent-token-crew-beta"


@pytest.fixture
def entity_client(base_client, monkeypatch):
    """A client on the mutual-TLS listener as MACHINE, with `AGENT` (no
    crew, no entity), `CREW_A_AGENT` (crew `crew-acme`, entity `acme`) and
    `CREW_B_AGENT` (crew `crew-beta`, entity `beta`) all bound to it.

    Builds its own registry and token file rather than layering onto
    `client`'s, so a crew's entity resolves through the real
    `project_registry`/`install_entities` path (contract §2.7 rule 1) the
    same way a live credential's does.
    """
    conn = sqlite3.connect(store.DB_PATH)
    conn.execute(
        "CREATE TABLE project_registry (id INTEGER PRIMARY KEY, "
        "slug TEXT NOT NULL UNIQUE, entry TEXT NOT NULL, "
        "updated_at TEXT NOT NULL, updated_by TEXT NOT NULL)")
    conn.executemany(
        "INSERT INTO project_registry (slug, entry, updated_at, updated_by) "
        "VALUES (?,?,?,?)",
        # `crew-acme` claims `fennick`; `crew-beta` claims `marlow` — two
        # DIFFERENT products, since the registry refuses to let two
        # entities claim the same one (§6.8). `CREW_B_AGENT`'s test slip
        # (below) is minted directly against `marlow`, with its own
        # `entity` set to A anyway, to exercise the redeeming credential's
        # own entity check in isolation from the ordinary product-scope
        # wall — the real system would never let a `marlow`-scoped
        # checkout mint an `acme`-entitied slip, since `marlow` itself
        # belongs to `beta`.
        [("crew-acme", json.dumps({"repos": ["fennick"], "entity": ENTITY_A}),
          "2026-01-01 00:00:00", "t"),
         ("crew-beta", json.dumps({"repos": ["marlow"], "entity": ENTITY_B}),
          "2026-01-01 00:00:00", "t")])
    conn.commit()
    conn.close()
    # `projects` caches its table-mode snapshot for `FRESHNESS_SECONDS`, so
    # without a reload here this fixture can read the previous test's
    # registry, and without the one at teardown the next test reads this
    # one: `fennick` then resolves to `crew-acme`, a redemption looks for
    # the ledger under that scope, finds none and issues a card (CQ·270).
    projects.reload()

    install_record = base_client.tmp / "install.json"
    install_record.write_text(json.dumps({"entities": [ENTITY_A, ENTITY_B]}))
    monkeypatch.setattr(project_registry, "INSTALL_RECORD", install_record)

    tokens = json.loads((base_client.tmp / "api-tokens.json").read_text())
    tokens[CREW_A_AGENT] = {"name": "crew-acme-agent", "products": ["fennick"],
                            "crew": "crew-acme", "grants": ["token.read"]}
    tokens[CREW_B_AGENT] = {"name": "crew-beta-agent", "products": ["marlow"],
                            "crew": "crew-beta"}
    (base_client.tmp / "api-tokens.json").write_text(json.dumps(tokens))

    cert, _ = _machine_cert(base_client, MACHINE)
    _register(store.DB_PATH, MACHINE, _der(cert))
    _bind(store.DB_PATH, AGENT, MACHINE)
    _bind(store.DB_PATH, CREW_A_AGENT, MACHINE)
    _bind(store.DB_PATH, CREW_B_AGENT, MACHINE)
    yield TestClient(_OverMTLS(libapp.app, _der(cert), _uri(MACHINE)))
    projects.reload()


def test_a_card_minted_by_an_entity_a_credential_carries_that_entity(
        entity_client):
    slip_id = _mint_slip(entity=ENTITY_A)
    r = entity_client.post(
        "/tokens/redeem", json={"slip_id": slip_id, "entity": ENTITY_A},
        headers=_h(CREW_A_AGENT))
    assert r.status_code == 200, r.text
    assert r.json()["entity"] == ENTITY_A
    assert _cards()[0]["entity"] == ENTITY_A

    card_id = r.json()["card_id"]
    read = entity_client.get(f"/tokens/{card_id}", headers=_h(CREW_A_AGENT))
    assert read.status_code == 200, read.text
    assert read.json()["entity"] == ENTITY_A


def test_a_card_minted_by_a_crewless_credential_reads_null_entity(
        entity_client):
    """`AGENT` names no crew and resolves no entity (§2.7 rule 3); the card
    its checkout would mint carries `entity: null`, served as such by `GET
    /tokens/{card_id}` — `test_token_revoke.py` covers that route's own
    shape in isolation, this is the minting half, through the real route."""
    slip_id = _mint_slip(entity=None)
    r = _redeem(entity_client, slip_id, token=AGENT)
    assert r.status_code == 200, r.text
    assert r.json()["entity"] is None
    assert _cards()[0]["entity"] is None

    card_id = r.json()["card_id"]
    read = entity_client.get(f"/tokens/{card_id}", headers=_h(CREW_A_AGENT))
    assert read.status_code == 200, read.text
    assert read.json()["entity"] is None


def test_redeeming_an_entitied_slip_with_no_body_entity_is_refused(
        entity_client):
    slip_id = _mint_slip(entity=ENTITY_A)
    r = entity_client.post("/tokens/redeem", json={"slip_id": slip_id},
                           headers=_h(CREW_A_AGENT))
    assert r.status_code == 403, r.text
    assert r.json() == {"error": "the slip belongs to another entity",
                        "reason": "entity_mismatch"}
    assert ENTITY_A not in r.text
    _assert_refused_and_nothing_written(slip_id)


def test_redeeming_an_entitied_slip_with_the_wrong_body_entity_is_refused(
        entity_client):
    slip_id = _mint_slip(entity=ENTITY_A)
    r = entity_client.post(
        "/tokens/redeem", json={"slip_id": slip_id, "entity": ENTITY_B},
        headers=_h(CREW_A_AGENT))
    assert r.status_code == 403, r.text
    assert r.json() == {"error": "the slip belongs to another entity",
                        "reason": "entity_mismatch"}
    assert ENTITY_A not in r.text and ENTITY_B not in r.text
    _assert_refused_and_nothing_written(slip_id)


def test_redeeming_an_entitied_slip_from_an_entity_b_credential_is_refused(
        entity_client):
    """The body names the slip's own entity correctly, but the redeeming
    credential's own entity differs — refused the same way (contract §2.7:
    "a redeeming credential that itself has an entity other than the
    slip's is refused the same way"). Minted against `marlow`, the one
    product `CREW_B_AGENT` can see at all, with `entity` set to A anyway —
    see `entity_client`'s own docstring for why that is the slip this
    check needs."""
    slip_id = _mint_slip(item_id="task_a", product="marlow", entity=ENTITY_A)
    r = entity_client.post(
        "/tokens/redeem", json={"slip_id": slip_id, "entity": ENTITY_A},
        headers=_h(CREW_B_AGENT))
    assert r.status_code == 403, r.text
    assert r.json() == {"error": "the slip belongs to another entity",
                        "reason": "entity_mismatch"}
    _assert_refused_and_nothing_written(slip_id)


def test_a_crewless_credential_redeems_an_entitied_slip_when_the_body_names_it(
        entity_client):
    """`AGENT` has no entity of its own (§2.7 rule 3), so the guard's
    own-entity half never refuses it — the case contract §2.7 names for an
    Individuator serving several entities ("redemption's check on the
    redeeming credential's own entity never refuses it")."""
    slip_id = _mint_slip(entity=ENTITY_A)
    r = entity_client.post(
        "/tokens/redeem", json={"slip_id": slip_id, "entity": ENTITY_A},
        headers=_h(AGENT))
    assert r.status_code == 200, r.text
    assert r.json()["entity"] == ENTITY_A
    assert _cards()[0]["entity"] == ENTITY_A


@pytest.mark.parametrize("body", [{}, {"entity": ENTITY_B}],
                         ids=["no_entity", "wrong_entity"])
def test_a_crewless_credential_still_fails_the_body_entity_check(
        entity_client, body):
    """The exemption above is from the own-entity half only — the body
    check against the slip's entity still applies to a crewless
    credential exactly as it does to an entitied one."""
    slip_id = _mint_slip(entity=ENTITY_A)
    r = entity_client.post(
        "/tokens/redeem", json={"slip_id": slip_id, **body},
        headers=_h(AGENT))
    assert r.status_code == 403, r.text
    assert r.json() == {"error": "the slip belongs to another entity",
                        "reason": "entity_mismatch"}
    _assert_refused_and_nothing_written(slip_id)


def test_redeeming_an_entitied_slip_with_the_matching_entity_redeems(
        entity_client):
    slip_id = _mint_slip(entity=ENTITY_A)
    r = entity_client.post(
        "/tokens/redeem", json={"slip_id": slip_id, "entity": ENTITY_A},
        headers=_h(CREW_A_AGENT))
    assert r.status_code == 200, r.text
    assert r.json()["entity"] == ENTITY_A
    assert _slip_row(slip_id)["redeemed_at"] is not None


def test_a_slip_with_no_entity_redeems_whatever_the_body_says(entity_client):
    """A slip minted with no entity ignores `entity` entirely — redeems as
    today whether the body names one or not, and whatever it names."""
    slip_id = _mint_slip(entity=None)
    r = entity_client.post(
        "/tokens/redeem", json={"slip_id": slip_id, "entity": ENTITY_B},
        headers=_h(CREW_A_AGENT))
    assert r.status_code == 200, r.text
    assert r.json()["entity"] is None


def test_a_non_string_entity_in_the_body_is_refused_400(entity_client):
    slip_id = _mint_slip(entity=ENTITY_A)
    r = entity_client.post(
        "/tokens/redeem", json={"slip_id": slip_id, "entity": 7},
        headers=_h(CREW_A_AGENT))
    assert r.status_code == 400
    assert "entity" in r.json()["error"]
    _assert_refused_and_nothing_written(slip_id)


# --- mechanic 1: single-use, enforced against a race -----------------------


def test_a_second_redemption_of_the_same_slip_fails_and_the_first_stands(client):
    """Catches a mutation that drops `redeemed_at IS NULL` from `redeem`'s
    `UPDATE` (or replaces it with a read-then-write) — either would let a
    second call to an already-consumed slip succeed and mint a second card.
    """
    slip_id = _mint_slip()
    first = _redeem(client, slip_id)
    assert first.status_code == 200
    first_card_id = first.json()["card_id"]

    second = _redeem(client, slip_id)
    assert second.status_code == 409
    assert "already" in second.json()["error"]

    # The first redemption's card is untouched by the second's refusal.
    cards = _cards()
    assert len(cards) == 1
    assert cards[0]["id"] == first_card_id
    assert cards[0]["state"] == "active"


# --- mechanic 1, continued: the race itself ---------------------------------


def test_concurrent_redemptions_of_one_slip_produce_exactly_one_card(client):
    """Constructed with real threads against a real on-disk database (the
    `client` fixture's db is a file, not `:memory:`), matching
    `test_reference_checkout.py`'s own race test. Catches a mutation that
    turns `call_slips.redeem`'s conditional `UPDATE` into a read-then-write:
    single-threaded, that mutation is invisible — both `test_...fails`
    above and this test would still pass one call at a time — and only
    shows up under real concurrency, which is why this test exists
    alongside the sequential one rather than instead of it.
    """
    slip_id = _mint_slip()
    results = []

    def go():
        r = _redeem(client, slip_id)
        results.append(r.status_code)

    threads = [threading.Thread(target=go) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(results) == [200] + [409] * 7, (
        "every loser must get a clean 409, never a 500, and exactly one winner")
    assert len(_cards()) == 1, "exactly one card row must have been inserted"


# --- mechanic 2: the slip's TTL --------------------------------------------


def test_an_expired_unredeemed_slip_is_refused(client):
    """Catches a mutation that skips or inverts the `call_slips.is_redeemable`
    check before consuming a slip — without it, an expired-but-never-used
    slip would still redeem successfully, which is exactly the leaked-
    credential window the TTL exists to bound.
    """
    stale = (dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
             - dt.timedelta(seconds=call_slips.TTL_SECONDS + 60))
    slip_id = _mint_slip(now=stale)

    r = _redeem(client, slip_id)
    assert r.status_code == 409
    assert "expired" in r.json()["error"]
    assert _slip_row(slip_id)["redeemed_at"] is None, (
        "an expired slip must be refused, not silently marked redeemed")
    assert _cards() == []


# --- test 22: a slip minted before a hard-cap crossing is refused at
# redemption, after the crossing commits
# (library/specs/library-card-credential-and-revocation-plan §5) -----------


def test_a_slip_minted_before_a_hard_cap_crossing_is_refused_at_redemption(
        client):
    """`_do_redeem`'s own hard-cap refusal: the slip existed before the
    ledger crossed, but nothing redeemed it until after, so the redemption
    sees the capped ledger and refuses — the slip stays unconsumed and no
    card is issued."""
    slip_id = _mint_slip()
    ledger = store.upsert_ledger({
        "scope_kind": "project", "scope_id": "fennick", "granted_by": "operator",
        "warn_usd_micro": None, "soft_cap_usd_micro": None,
        "hard_cap_usd_micro": 10_000_000})
    # `_do_redeem` checks TODAY's total (`local_day()`), the same day the
    # refusal has to name — a past day's crossing would not be the one it
    # reads.
    day = libapp.local_day()
    store.record_spend({
        "ledger_id": ledger["id"], "day": day, "usd_micro": 10_000_000,
        "source": "agentctl", "product": "fennick", "reported_by": "t"})

    r = _redeem(client, slip_id)
    assert r.status_code == 409, r.text
    assert r.json()["ledger"]["cap"] == "hard_cap"
    assert _slip_row(slip_id)["redeemed_at"] is None
    assert _cards() == []


# --- a subscription-cap crossing does not reach redemption
# (platform/decisions/0109: the decision names only checkout, and revokes
# no card) -------------------------------------------------------------------


def test_a_slip_minted_before_a_subscription_cap_crossing_still_redeems(client):
    """The mirror of the hard-cap test above, with the opposite answer: a
    subscription crossing stops checkout (`test_ledger_routes.py`) but
    `_do_redeem` reuses `_refuse_on_capped_ledger` filtered to `hard_cap`
    alone, so a slip minted before the crossing still redeems and a card is
    still issued."""
    slip_id = _mint_slip()
    ledger = store.upsert_ledger({
        "scope_kind": "project", "scope_id": "fennick", "granted_by": "operator",
        "warn_usd_micro": None, "soft_cap_usd_micro": None,
        "hard_cap_usd_micro": None, "subscription_cap_usd_micro": 1_000_000})
    day = libapp.local_day()
    _, _, crossed, cards_revoked = store.record_spend({
        "ledger_id": ledger["id"], "day": day, "usd_micro": 10_000_000,
        "source": "agentctl", "product": "fennick", "reported_by": "t",
        "lane": "subscription"})
    assert crossed == "subscription_cap"
    assert cards_revoked is None

    r = _redeem(client, slip_id)
    assert r.status_code == 200, r.text
    assert _slip_row(slip_id)["redeemed_at"] is not None
    assert len(_cards()) == 1


def test_a_mismatched_entity_is_refused_as_such_even_against_a_hard_capped_ledger(
        entity_client):
    """The §2.7 entity check runs before the §5 hard-cap refusal, so a
    mismatched entity is reported as `entity_mismatch` whatever the ledger
    reads — not as the hard-cap refusal `_refuse_on_capped_ledger` would
    otherwise reach first."""
    slip_id = _mint_slip(entity=ENTITY_A)
    ledger = store.upsert_ledger({
        "scope_kind": "project", "scope_id": "fennick", "granted_by": "operator",
        "warn_usd_micro": None, "soft_cap_usd_micro": None,
        "hard_cap_usd_micro": 10_000_000})
    day = libapp.local_day()
    store.record_spend({
        "ledger_id": ledger["id"], "day": day, "usd_micro": 10_000_000,
        "source": "agentctl", "product": "fennick", "reported_by": "t"})

    r = entity_client.post(
        "/tokens/redeem", json={"slip_id": slip_id, "entity": ENTITY_B},
        headers=_h(CREW_A_AGENT))
    assert r.status_code == 403, r.text
    assert r.json() == {"error": "the slip belongs to another entity",
                        "reason": "entity_mismatch"}
    assert _slip_row(slip_id)["redeemed_at"] is None
    assert _cards() == []


# --- mechanic 3: the transport actor cross-check ---------------------------


def _assert_refused_and_nothing_written(slip_id):
    assert _slip_row(slip_id)["redeemed_at"] is None
    assert _cards() == []


def test_the_plain_listener_refuses_redemption(base_client):
    """No peer certificate is stamped, so no machine is authenticated.
    Catches a mutation that lets an absent `mtls.EXTENSION_KEY` fall through
    to the slip lookup."""
    slip_id = _mint_slip()
    r = _redeem(base_client, slip_id)
    assert r.status_code == 403
    assert "mutual-TLS" in r.json()["error"]
    _assert_refused_and_nothing_written(slip_id)


def test_a_credential_bound_to_another_machine_is_refused(base_client):
    """The attack the epic names: AGENT is bound to MACHINE and is presented
    from OTHER_MACHINE, whose certificate is valid and registered. The
    refusal names neither machine."""
    cert, _ = _machine_cert(base_client, OTHER_MACHINE)
    _register(store.DB_PATH, OTHER_MACHINE, _der(cert))
    _bind(store.DB_PATH, AGENT, MACHINE)
    slip_id = _mint_slip()
    c = TestClient(_OverMTLS(libapp.app, _der(cert), _uri(OTHER_MACHINE)))

    r = _redeem(c, slip_id)
    assert r.status_code == 401
    text = r.text
    assert MACHINE not in text and OTHER_MACHINE not in text
    assert "fennick-agent" not in text
    _assert_refused_and_nothing_written(slip_id)


def test_an_unbound_credential_is_refused(base_client):
    cert, _ = _machine_cert(base_client, MACHINE)
    _register(store.DB_PATH, MACHINE, _der(cert))
    slip_id = _mint_slip()
    c = TestClient(_OverMTLS(libapp.app, _der(cert), _uri(MACHINE)))

    assert _redeem(c, slip_id).status_code == 401
    _assert_refused_and_nothing_written(slip_id)


def test_a_revoked_certificate_is_refused(base_client):
    cert, _ = _machine_cert(base_client, MACHINE)
    _register(store.DB_PATH, MACHINE, _der(cert), status="revoked")
    _bind(store.DB_PATH, AGENT, MACHINE)
    slip_id = _mint_slip()
    c = TestClient(_OverMTLS(libapp.app, _der(cert), _uri(MACHINE)))

    assert _redeem(c, slip_id).status_code == 401
    _assert_refused_and_nothing_written(slip_id)


def test_an_unregistered_certificate_is_refused(base_client):
    cert, _ = _machine_cert(base_client, MACHINE)
    _bind(store.DB_PATH, AGENT, MACHINE)
    slip_id = _mint_slip()
    c = TestClient(_OverMTLS(libapp.app, _der(cert), _uri(MACHINE)))

    assert _redeem(c, slip_id).status_code == 401
    _assert_refused_and_nothing_written(slip_id)


def test_the_check_holds_without_the_middleware(base_client):
    """`redemption_binding_holds` reads the certificate itself rather than
    `scope["state"]["machine_identity"]`, so a scope no gate has touched still
    refuses a wrong machine and admits the right one."""
    cert, _ = _machine_cert(base_client, MACHINE)
    _register(store.DB_PATH, MACHINE, _der(cert))
    _bind(store.DB_PATH, AGENT, MACHINE)
    info = {"peer_cert": {"subjectAltName": (("URI", _uri(MACHINE)),)},
            "peer_cert_der": _der(cert)}
    headers = [(b"authorization", f"Bearer {AGENT}".encode())]

    def scope(**kw):
        return {"extensions": {mtls.EXTENSION_KEY: info}, "headers": headers,
                **kw}

    assert credential_binding.redemption_binding_holds(scope())
    assert not credential_binding.redemption_binding_holds(
        {"extensions": {}, "headers": headers})
    assert not credential_binding.redemption_binding_holds(
        scope(headers=[]))
    assert not credential_binding.redemption_binding_holds(
        scope(headers=[(b"authorization", b"Bearer someone-else")]))
    assert not credential_binding.redemption_binding_holds(
        {"extensions": {mtls.EXTENSION_KEY: {**info, "peer_cert_der": b""}},
         "headers": headers})


def test_the_route_runs_the_check_itself_with_no_middleware(base_client):
    """Calls `redeem_token` directly, so neither `MachineIdentityGate` nor
    `CredentialBindingGate` runs. Catches a mutation that drops the route's
    own call to `redemption_binding_holds`, which every test that goes
    through the middleware chain would survive because the gates refuse the
    same requests first."""
    import asyncio

    from starlette.requests import Request

    cert, _ = _machine_cert(base_client, OTHER_MACHINE)
    _register(store.DB_PATH, OTHER_MACHINE, _der(cert))
    _bind(store.DB_PATH, AGENT, MACHINE)  # bound elsewhere
    slip_id = _mint_slip()
    body = json.dumps({"slip_id": slip_id}).encode()

    def call(extensions):
        scope = {
            "type": "http", "method": "POST", "path": "/tokens/redeem",
            "query_string": b"", "extensions": extensions,
            "headers": [(b"authorization", f"Bearer {AGENT}".encode()),
                        (b"content-type", b"application/json")],
            "state": {"protocol_version": protocol.CURRENT},
        }

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        return asyncio.run(libapp.redeem_token(Request(scope, receive)))

    wrong_machine = call({mtls.EXTENSION_KEY: {
        "peer_cert": {"subjectAltName": (("URI", _uri(OTHER_MACHINE)),)},
        "peer_cert_der": _der(cert)}})
    assert wrong_machine.status_code == 401
    assert call({}).status_code == 403
    _assert_refused_and_nothing_written(slip_id)


def _post_redeem(port, ctx, slip_id, token=AGENT):
    conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=5,
                                       context=ctx)
    conn.request("POST", "/tokens/redeem",
                 body=json.dumps({"slip_id": slip_id}),
                 headers={"Authorization": f"Bearer {token}",
                          protocol.HEADER: str(protocol.CURRENT),
                          "Content-Type": "application/json"})
    resp = conn.getresponse()
    body = resp.read()
    conn.close()
    return resp.status, body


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


def test_over_a_real_handshake_the_bound_machine_redeems_and_another_is_refused(
        base_client):
    """The whole path with no stamped scope: a real listener, real client
    certificates, one slip. The wrong machine is refused first and leaves the
    slip untouched; the bound machine then redeems it."""
    good, good_key = _machine_cert(base_client, MACHINE)
    other, other_key = _machine_cert(base_client, OTHER_MACHINE)
    _register(store.DB_PATH, MACHINE, _der(good))
    _register(store.DB_PATH, OTHER_MACHINE, _der(other))
    _bind(store.DB_PATH, AGENT, MACHINE)
    slip_id = _mint_slip()
    server, port = _live_listener(base_client)
    try:
        status, body = _post_redeem(
            port, _client_ctx(base_client, other, other_key), slip_id)
        assert status == 401, body
        _assert_refused_and_nothing_written(slip_id)

        status, body = _post_redeem(
            port, _client_ctx(base_client, good, good_key), slip_id)
        assert status == 200, body
        assert json.loads(body)["actor"] == "fennick-agent"
    finally:
        server.stop()
    assert len(_cards()) == 1


def test_over_a_real_handshake_a_revoked_certificate_is_refused(base_client):
    cert, key = _machine_cert(base_client, MACHINE)
    _register(store.DB_PATH, MACHINE, _der(cert), status="revoked")
    _bind(store.DB_PATH, AGENT, MACHINE)
    slip_id = _mint_slip()
    server, port = _live_listener(base_client)
    try:
        status, _ = _post_redeem(
            port, _client_ctx(base_client, cert, key), slip_id)
    finally:
        server.stop()
    assert status == 401
    _assert_refused_and_nothing_written(slip_id)


# --- mechanic 4: the capability gate ----------------------------------------


def test_missing_token_redeem_capability_is_refused(client, monkeypatch):
    """Every fixture token otherwise resolves to a role that already holds
    `token.redeem` (identity.py grants it to both `agent` and `system`, and
    `customer_reader`/`approved_client` inherit it from there), so there is
    no token file entry that reaches this branch on its own. Strip the
    capability from `agent` for this test only — the same shape
    `test_customer_reader_role.py` uses to isolate one capability — to pin
    that `redeem_token`'s `identity.authorized(ident, "token.redeem")` check
    actually gates this route rather than being dead code.
    """
    monkeypatch.setitem(identity.ROLE_CAPS, "agent",
                         identity.ROLE_CAPS["agent"] - {"token.redeem"})
    slip_id = _mint_slip()

    r = _redeem(client, slip_id)
    assert r.status_code == 403
    assert "token.redeem" in r.json()["error"]
    assert _cards() == []


RESOLVED_GRANT = {**GRANT, "persona_md": "# coder\n\nYou write the change.",
                  "persona_resolved": True, "persona_unresolved_reason": None}


def test_a_redeemer_with_reference_read_gets_the_definition_as_minted(client):
    slip_id = _mint_slip(grant=RESOLVED_GRANT)
    body = _redeem(client, slip_id).json()
    assert body["grant"] == {"slip_id": slip_id, **RESOLVED_GRANT}


def test_a_redeemer_without_reference_read_gets_the_placeholder(client):
    """A slip is redeemed by whichever credential presents it, gated on
    `token.redeem`, so the body a checkout caller holding `reference.read`
    was minted must not reach a redeemer that withholds it
    (security-reviewer, convivy/library#283)."""
    slip_id = _mint_slip(grant=RESOLVED_GRANT)
    r = _redeem(client, slip_id, token=NOREF)
    assert r.status_code == 200, r.text
    grant = r.json()["grant"]
    assert grant["persona_md"] == libapp._persona_md(None)
    assert grant["persona_resolved"] is False
    assert grant["persona_unresolved_reason"] == "unresolved"
    assert "You write the change." not in r.text
    assert grant["docs"] == RESOLVED_GRANT["docs"]
