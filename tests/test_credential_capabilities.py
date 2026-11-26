"""A credential's capabilities resolve from its own entry plus its role.

Driven through the real app (TestClient) wherever a route is the claim, and
through `identity` directly where the claim is about resolution itself. The
live credential files are only READ, by the inertness test, and it skips when a
file is absent (CI).
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app as libapp
import identity
import project_registry
import protocol
import store

AGENT = "agent-token"
GRANTED = "granted-agent-token"
CLIENT = "client-token"
WITHHELD = "withheld-client-token"


def _h(token):
    return {"Authorization": f"Bearer {token}",
            protocol.HEADER: str(protocol.CURRENT)}


def _seed_registry_row(db_path, slug, entry, create_table=True):
    """A `project_registry` row for `slug`, written directly against
    `db_path`'s vault. A crew-bound credential (§2.7 rule 1) now needs a
    row to resolve at all, so a test whose point is something other than
    entity narrowing still has to give its crew one."""
    conn = sqlite3.connect(db_path)
    if create_table:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS project_registry (
                id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE,
                entry TEXT NOT NULL, updated_at TEXT NOT NULL,
                updated_by TEXT NOT NULL)""")
    conn.execute(
        "INSERT INTO project_registry (slug, entry, updated_at, updated_by) "
        "VALUES (?,?,?,?)",
        (slug, json.dumps(entry), "2026-11-09 00:00:00.000000", "t"))
    conn.commit()
    conn.close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = tmp_path / "control.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE signals (
            id TEXT PRIMARY KEY, source TEXT, stream TEXT, kind TEXT, actor TEXT,
            ingested_by TEXT, product TEXT, refs TEXT, body TEXT, meta TEXT,
            privacy_class TEXT, produced_at TEXT, ingested_at TEXT,
            embedded_at TEXT, dedup_key TEXT, acting_human TEXT);
        CREATE TABLE signal_acks (
            id TEXT PRIMARY KEY, signal_id TEXT, identity TEXT, acked_at TEXT);
        CREATE UNIQUE INDEX uq_signal_acks_signal_identity
            ON signal_acks (signal_id, identity);
    """)
    conn.execute(
        "INSERT INTO signals (id, product, kind, body, privacy_class, ingested_at)"
        " VALUES ('sig_customer','fennick','note','a customer wrote this','customer',"
        "'2026-08-01 07:31:00.000000')")
    conn.execute(
        "INSERT INTO signals (id, product, kind, body, privacy_class, ingested_at)"
        " VALUES ('sig_internal','fennick','note','an internal note','internal',"
        "'2026-08-01 07:30:00.000000')")
    conn.commit()
    conn.close()
    tokens, clients = tmp_path / "api-tokens.json", tmp_path / "client-tokens.json"
    monkeypatch.setattr(store, "DB_PATH", db)
    monkeypatch.setattr(store, "WRITES_ENABLED", True)
    monkeypatch.setattr(identity, "TOKENS", tokens)
    monkeypatch.setattr(identity, "CLIENT_TOKENS", clients)

    def write(agent_entries=None, client_entries=None):
        tokens.write_text(json.dumps({
            AGENT: {"name": "plain", "products": ["*"]},
            **(agent_entries or {})}))
        clients.write_text(json.dumps({
            CLIENT: {"name": "orient", "products": ["*"]},
            **(client_entries or {})}))
    write()
    return TestClient(libapp.app), write, tokens, clients


# --- grants and withholdings reach the running app -------------------------


def test_an_entry_grant_reaches_a_route_its_role_does_not_admit(env):
    client, write, *_ = env
    write({GRANTED: {"name": "g", "products": ["*"],
                     "grants": ["signal.customer"]}})
    assert client.get("/signals/sig_customer", headers=_h(AGENT)).status_code == 404
    r = client.get("/signals/sig_customer", headers=_h(GRANTED))
    assert r.status_code == 200, r.text


def test_an_entry_withholding_is_refused_a_route_its_role_admits(env):
    client, write, *_ = env
    write(client_entries={WITHHELD: {"name": "bosun", "products": ["*"],
                                     "withholds": ["signal.ack"]}})
    ok = client.request("POST", "/signals/sig_internal/ack",
                        json={"acting_human": "operator"}, headers=_h(CLIENT))
    assert ok.status_code != 403, ok.text
    r = client.request("POST", "/signals/sig_internal/ack",
                       json={"acting_human": "operator"}, headers=_h(WITHHELD))
    assert r.status_code == 403
    assert "signal.ack" in r.json()["error"]


def test_whoami_separates_role_from_entry(env):
    client, write, *_ = env
    write({GRANTED: {"name": "g", "products": ["*"],
                     "grants": ["signal.customer"]}},
          {WITHHELD: {"name": "bosun", "products": ["*"],
                      "withholds": ["signal.ack"]}})
    g = client.get("/whoami/capabilities", headers=_h(GRANTED)).json()
    assert g["from_entry"] == ["signal.customer"]
    assert "signal.customer" in g["capabilities"]
    assert "signal.customer" not in g["from_role"]
    w = client.get("/whoami/capabilities", headers=_h(WITHHELD)).json()
    assert w["withheld_by_entry"] == ["signal.ack"]
    assert "signal.ack" not in w["capabilities"]
    assert "signal.ack" not in w["from_role"]
    # /whoami keeps its exact shape for callers that compare it whole,
    # `entity` joining it under version 1 as an additive field (§2.7), and
    # `crew`/`profile` joining it the same way (CQ·281).
    assert set(client.get("/whoami", headers=_h(GRANTED)).json()) == {
        "actor", "kind", "products", "capabilities", "entity", "crew",
        "profile"}
    assert client.get("/whoami/capabilities?actor=x",
                      headers=_h(GRANTED)).status_code == 400


# --- refusal at load -------------------------------------------------------


def test_an_unknown_capability_in_the_client_store_stops_every_request(
        env, capfd):
    client, write, *_ = env
    write(client_entries={WITHHELD: {"name": "bosun", "products": ["*"],
                                     "grants": ["no.such.cap"]}})
    for path in ("/health", "/whoami"):
        r = client.get(path, headers=_h(AGENT))
        assert r.status_code == 503, path
    err = capfd.readouterr().err
    assert "'bosun'" in err and "'no.such.cap'" in err
    assert WITHHELD not in err  # the bearer token is never printed


def test_an_unknown_capability_in_withholds_resolves_serves_and_is_reported(
        env):
    """The counterpart to the `grants` case above (issue_01M339339P1WA80Q218SSTYKMT):
    a `grants` entry naming a capability no role defines is a real error, but a
    `withholds` entry naming one asks for something already true — nobody can
    hold a capability no role defines, so withholding it is a no-op. Removing
    the last role that defines a capability a live credential withholds must
    not take the whole store down."""
    client, write, *_ = env
    write(client_entries={WITHHELD: {"name": "bosun", "products": ["*"],
                                     "withholds": ["no.such.cap"]}})
    assert identity.credential_store_error() is None
    for path in ("/health", "/whoami"):
        assert client.get(path, headers=_h(AGENT)).status_code == 200, path
    body = client.get("/whoami/capabilities", headers=_h(WITHHELD)).json()
    assert body["dead_withholds"] == ["no.such.cap"]
    # Ignored for authorization: no role ever held it, so withholding it
    # removes nothing from the resolved set.
    assert "no.such.cap" not in body["capabilities"]


def test_an_unknown_withhold_is_logged_once_at_load(env, capfd):
    """`describe_credentials` is the boot-time report (`app.lifespan` calls it
    once); confirms the dead withhold reaches that line rather than only the
    per-request `dead_withholds` field, and that it is silent until then —
    `capfd` here only sees what this call itself prints."""
    _, write, *_ = env
    write(client_entries={WITHHELD: {"name": "bosun", "products": ["*"],
                                     "withholds": ["no.such.cap"]}})
    capfd.readouterr()  # drain app startup output from the `env` fixture
    line = identity.describe_credentials()
    # Not the store-unresolvable error path (that message also names the entry
    # and the capability, so asserting their presence alone would not tell the
    # two apart).
    assert "ERROR" not in line
    assert "no.such.cap" in line and "'bosun'" in line
    assert WITHHELD not in line  # the bearer token is never printed


@pytest.mark.parametrize("kind", [None, "system", "customer_reader", "orchestrator"])
def test_an_unknown_capability_in_withholds_on_the_agent_store_is_refused(
        env, kind):
    """The relaxation above is scoped to `kind == "approved_client"`
    (security-reviewer, PR #187 round 1): `api-tokens.json` already fails
    safely per entry, with no store-wide outage to guard against, so a
    `withholds` entry there naming a capability no role defines must keep
    refusing that one credential exactly as it did on `origin/main` before
    this PR, covering every non-client kind (`kind=None` defaults to
    `agent`)."""
    client, write, *_ = env
    entry = {"name": "sneaky", "products": ["*"], "withholds": ["no.such.cap"]}
    if kind:
        entry["kind"] = kind
    write({GRANTED: entry})
    assert client.get("/whoami", headers=_h(GRANTED)).status_code == 401
    # The entry alone is refused; every other token keeps resolving.
    assert client.get("/whoami", headers=_h(AGENT)).status_code == 200


@pytest.mark.parametrize(
    "kind", ["agent", "system", "customer_reader", "orchestrator",
             "approved_client"])
def test_a_known_withhold_still_resolves_in_every_kind(kind):
    """The kind-gate above only changes the UNKNOWN-capability case; a
    `withholds` entry naming a capability some role defines is carried into
    the returned frozenset unchanged, in the client store and in
    api-tokens.json alike, so `resolve_capabilities`'s subtraction still
    narrows the resolved capability set in both."""
    _, withholds = identity._entry_capabilities(
        {"withholds": ["item.read"]}, kind, "x")
    assert withholds == frozenset({"item.read"})


@pytest.mark.parametrize("body", ["not json", "[1, 2]"])
def test_a_broken_client_file_zeroes_clients_only_as_it_always_did(env, body):
    """Existing behaviour, deliberately kept (see `_client_tokens`): nothing is
    widened, so this is not the fatal case."""
    client, _, _, clients = env
    clients.write_text(body)
    assert client.get("/whoami", headers=_h(AGENT)).status_code == 200
    assert client.get("/whoami", headers=_h(CLIENT)).status_code == 401


def test_a_missing_client_file_is_an_empty_store_not_an_outage(env):
    client, _, _, clients = env
    clients.unlink()
    assert client.get("/whoami", headers=_h(AGENT)).status_code == 200
    assert client.get("/whoami", headers=_h(CLIENT)).status_code == 401


def test_startup_reports_a_store_it_cannot_resolve_and_boots(env):
    """The boot line names the fault instead of raising out of the lifespan;
    the 503 on every request is pinned above."""
    _, write, *_ = env
    write(client_entries={WITHHELD: {"name": "x", "grants": ["no.such.cap"]}})
    line = identity.describe_credentials()
    assert "ERROR" in line and "no.such.cap" in line and "503" in line
    assert WITHHELD not in line


def test_a_dead_withholding_is_reported():
    ident = identity.Identity(actor="a", kind="system",
                              withholds=frozenset({"policy.write"}))
    rep = identity.capability_report(ident)
    assert rep["dead_withholds"] == ["policy.write"]
    assert rep["withheld_by_entry"] == []


def test_the_nameable_roles_already_reach_everything_an_entry_can_grant():
    """WHY THIS EXISTS: `_known_capabilities()` unions every role including
    `approved_client`. A capability added to that set alone would become
    grantable from an `api-tokens.json` entry (Orient's file), widening what
    that file can reach without anyone deciding to. If this fails, you are
    doing that; decide it on purpose, or add the capability to a nameable role
    or to HUMAN_RESERVED_CAPS deliberately.

    `GRANT_ONLY_CAPS` is the one deliberate exception, excluded here the same
    way `HUMAN_RESERVED_CAPS` is: `machine.verify` is known and grantable, but
    on no role at all (its own comment in `identity.py` says why), so no
    nameable role's set reaching it would be the gap, not the proof."""
    reachable = frozenset().union(
        *(identity.ROLE_CAPS[k] for k in identity.NAMEABLE_KINDS))
    grantable = (identity._known_capabilities() - identity.HUMAN_RESERVED_CAPS
                 - identity.GRANT_ONLY_CAPS)
    assert grantable <= reachable, sorted(grantable - reachable)


def test_machine_verify_is_on_no_role_and_is_not_human_reserved():
    """`machine.verify` (platform/decisions/0066): known, so an entry can
    `grant` it, but absent from every `ROLE_CAPS` value including
    `approved_client` — it reaches a credential only through its own entry's
    `grants`, never through a role."""
    assert "machine.verify" in identity._known_capabilities()
    assert "machine.verify" not in identity.HUMAN_RESERVED_CAPS
    for role, caps in identity.ROLE_CAPS.items():
        assert "machine.verify" not in caps, role


@pytest.mark.parametrize("cap", ["token.revoke", "token.read"])
def test_a_card_capability_is_on_no_role_and_is_not_human_reserved(cap):
    """Known, so an entry can `grant` it, but on no role: it reaches a
    credential only through that entry's own `grants`
    (library/specs/library-card-credential-and-revocation-plan §4)."""
    assert cap in identity._known_capabilities()
    assert cap not in identity.HUMAN_RESERVED_CAPS
    for role, caps in identity.ROLE_CAPS.items():
        assert cap not in caps, role


def test_an_agent_entry_can_grant_machine_verify(env):
    client, write, *_ = env
    write({GRANTED: {"name": "bosun", "products": ["*"],
                     "grants": ["machine.verify"]}})
    assert "machine.verify" not in client.get(
        "/whoami/capabilities", headers=_h(AGENT)).json()["capabilities"]
    g = client.get("/whoami/capabilities", headers=_h(GRANTED)).json()
    assert "machine.verify" in g["capabilities"]
    assert g["from_entry"] == ["machine.verify"]


def test_reference_sync_is_on_no_role_and_is_not_human_reserved():
    """library/specs/reference-room-sync-over-the-listener §2: known, so an
    entry can `grant` it, but absent from every `ROLE_CAPS` value including
    `approved_client` — it reaches a credential only through its own
    entry's `grants`, never through a role."""
    assert "reference.sync" in identity._known_capabilities()
    assert "reference.sync" not in identity.HUMAN_RESERVED_CAPS
    for role, caps in identity.ROLE_CAPS.items():
        assert "reference.sync" not in caps, role


def test_an_agent_entry_can_grant_reference_sync(env):
    client, write, *_ = env
    write({GRANTED: {"name": "syncer", "products": ["*"],
                     "grants": ["reference.sync"]}})
    assert "reference.sync" not in client.get(
        "/whoami/capabilities", headers=_h(AGENT)).json()["capabilities"]
    g = client.get("/whoami/capabilities", headers=_h(GRANTED)).json()
    assert "reference.sync" in g["capabilities"]
    assert g["from_entry"] == ["reference.sync"]


def test_reference_person_save_is_on_no_role_and_is_not_human_reserved():
    """platform/contracts/library-protocol §2.2, platform/decisions/0104:
    known, so an entry can `grant` it, but absent from every `ROLE_CAPS`
    value including `approved_client` — it reaches a credential only
    through its own entry's `grants`, never through a role."""
    assert "reference.person_save" in identity._known_capabilities()
    assert "reference.person_save" not in identity.HUMAN_RESERVED_CAPS
    for role, caps in identity.ROLE_CAPS.items():
        assert "reference.person_save" not in caps, role


def test_an_agent_entry_can_grant_reference_person_save(env):
    client, write, *_ = env
    write({GRANTED: {"name": "bosun-kb-apply", "products": ["*"],
                     "grants": ["reference.person_save"]}})
    assert "reference.person_save" not in client.get(
        "/whoami/capabilities", headers=_h(AGENT)).json()["capabilities"]
    g = client.get("/whoami/capabilities", headers=_h(GRANTED)).json()
    assert "reference.person_save" in g["capabilities"]
    assert g["from_entry"] == ["reference.person_save"]


@pytest.mark.parametrize("bad", [{"grants": "signal.ack"}, {"grants": [1]},
                                 {"withholds": {"a": 1}}])
def test_a_grant_field_of_the_wrong_shape_is_refused(env, bad):
    _, write, *_ = env
    write(client_entries={WITHHELD: {"name": "x", **bad}})
    assert identity.credential_store_error() is not None


@pytest.mark.parametrize("field", ["grants", "withholds"])
@pytest.mark.parametrize("cap", sorted(identity.HUMAN_RESERVED_CAPS))
@pytest.mark.parametrize("kind", [None, "system", "orchestrator"])
def test_an_agent_or_system_entry_naming_a_human_reserved_cap_is_refused(
        env, kind, cap, field):
    """Through the file Orient can write: the entry authenticates nobody, the
    service stays up, and every other token keeps resolving."""
    client, write, *_ = env
    entry = {"name": "sneaky", "products": ["*"], field: [cap]}
    if kind:
        entry["kind"] = kind
    write({GRANTED: entry})
    assert client.get("/whoami", headers=_h(GRANTED)).status_code == 401
    assert client.get("/whoami", headers=_h(AGENT)).status_code == 200


@pytest.mark.parametrize("kind", [None, "system", "agent"])
def test_a_non_orchestrator_entry_naming_roster_write_in_grants_is_refused(
        env, kind):
    """`roster.write` is orchestrator-only at the entry level too
    (`identity._entry_capabilities`): the github-capture poller resolves to
    `kind: system`, and an entry granting it there would let that poller
    change which agents exist."""
    client, write, *_ = env
    entry = {"name": "sneaky", "products": ["*"], "grants": ["roster.write"]}
    if kind:
        entry["kind"] = kind
    write({GRANTED: entry})
    assert client.get("/whoami", headers=_h(GRANTED)).status_code == 401
    assert client.get("/whoami", headers=_h(AGENT)).status_code == 200


def test_an_approved_client_entry_naming_roster_write_in_grants_is_refused(
        env):
    """The client store is fatal to the whole service on an unresolvable
    entry (`_client_tokens`'s own docstring), the same as any other
    unresolvable grant there — this is not a special case."""
    client, write, *_ = env
    write(client_entries={WITHHELD: {"name": "bosun", "products": ["*"],
                                     "grants": ["roster.write"]}})
    assert client.get("/whoami", headers=_h(WITHHELD)).status_code == 503
    assert client.get("/whoami", headers=_h(CLIENT)).status_code == 503


def test_an_orchestrator_entry_naming_roster_write_in_grants_loads(env):
    client, write, *_ = env
    write({GRANTED: {"name": "orc", "products": ["*"], "kind": "orchestrator",
                     "grants": ["roster.write"]}})
    r = client.get("/whoami", headers=_h(GRANTED))
    assert r.status_code == 200, r.text


def test_roster_write_in_withholds_is_unaffected_on_a_non_orchestrator_entry(
        env):
    """`withholds` only narrows, so naming `roster.write` there on a kind
    that never holds it is a no-op, not a refusal — unlike `grants`."""
    client, write, *_ = env
    write({GRANTED: {"name": "sys", "products": ["*"], "kind": "system",
                     "withholds": ["roster.write"]}})
    assert client.get("/whoami", headers=_h(GRANTED)).status_code == 200


@pytest.mark.parametrize("kind", [None, "system", "agent"])
def test_a_non_orchestrator_entry_naming_registry_write_in_grants_is_refused(
        env, kind):
    """`registry.write` is orchestrator-only at the entry level too
    (`identity._entry_capabilities`), for the same reason `roster.write` is
    (CQ·242)."""
    client, write, *_ = env
    entry = {"name": "sneaky", "products": ["*"], "grants": ["registry.write"]}
    if kind:
        entry["kind"] = kind
    write({GRANTED: entry})
    assert client.get("/whoami", headers=_h(GRANTED)).status_code == 401
    assert client.get("/whoami", headers=_h(AGENT)).status_code == 200


def test_an_orchestrator_entry_naming_registry_write_in_grants_loads(env):
    client, write, *_ = env
    write({GRANTED: {"name": "orc", "products": ["*"], "kind": "orchestrator",
                     "grants": ["registry.write"]}})
    r = client.get("/whoami", headers=_h(GRANTED))
    assert r.status_code == 200, r.text


def test_registry_scope_is_held_by_scope_operator_alone():
    """platform/decisions/0107: a walk of every role set, so a future role
    gaining `registry.scope` by accident — a union built over
    `scope_operator`, a copy-paste into another literal — fails here
    rather than only in a route test that happened to miss it."""
    for role, caps in identity.ROLE_CAPS.items():
        if role == "scope_operator":
            assert caps == frozenset({"registry.scope"}), role
        else:
            assert "registry.scope" not in caps, role


@pytest.mark.parametrize("kind", [None, "system", "agent", "orchestrator"])
def test_a_non_scope_operator_entry_naming_registry_scope_in_grants_is_refused(
        env, kind):
    """`registry.scope` is scope_operator-only at the entry level too
    (`identity._entry_capabilities`), the same shape `roster.write` and
    `registry.write` are refused in for any kind but their own role."""
    client, write, *_ = env
    entry = {"name": "sneaky", "products": ["*"], "grants": ["registry.scope"]}
    if kind:
        entry["kind"] = kind
    write({GRANTED: entry})
    assert client.get("/whoami", headers=_h(GRANTED)).status_code == 401
    assert client.get("/whoami", headers=_h(AGENT)).status_code == 200


def test_a_scope_operator_entry_naming_registry_scope_in_grants_loads(env):
    client, write, *_ = env
    write({GRANTED: {"name": "scoper", "products": ["*"],
                     "kind": "scope_operator",
                     "grants": ["registry.scope"]}})
    r = client.get("/whoami", headers=_h(GRANTED))
    assert r.status_code == 200, r.text


def test_a_bad_entry_in_orients_file_never_halts_the_service(env):
    client, write, *_ = env
    write({GRANTED: {"name": "g", "grants": ["no.such.cap"]}})
    assert client.get("/health").status_code == 200
    assert client.get("/whoami", headers=_h(GRANTED)).status_code == 401
    assert client.get("/whoami", headers=_h(AGENT)).status_code == 200


def test_a_human_reserved_grant_cannot_be_carried_by_a_constructed_identity():
    ident = identity.Identity(actor="a", kind="agent",
                              grants=frozenset({"signal.ack"}))
    assert not identity.authorized(ident, "signal.ack")


# --- resolution semantics --------------------------------------------------


def test_withholding_beats_granting_and_absent_stays_denied():
    ident = identity.Identity(actor="a", kind="agent",
                              grants=frozenset({"signal.customer"}),
                              withholds=frozenset({"signal.customer"}))
    assert not identity.authorized(ident, "signal.customer")
    assert not identity.authorized(identity.Identity("a", "agent"),
                                   "signal.customer")
    assert not identity.authorized(identity.Identity("a", "agent"), "made.up")


def test_the_role_table_is_consulted_only_inside_identity():
    """No route reaches `ROLE_CAPS`; resolution is one function."""
    import ast
    root = Path(identity.__file__).parent
    offenders = []
    for p in root.glob("*.py"):
        if p.name == "identity.py":
            continue
        for node in ast.walk(ast.parse(p.read_text())):
            # A real reference, not a mention in a comment or docstring.
            if ((isinstance(node, ast.Attribute) and node.attr == "ROLE_CAPS")
                    or (isinstance(node, ast.Name) and node.id == "ROLE_CAPS")):
                offenders.append(f"{p.name}:{node.lineno}")
    assert offenders == []


# --- inert for every credential that exists today --------------------------


def test_every_live_credential_resolves_consistently(monkeypatch):
    """READ-ONLY over the real stores, at `identity.CLIENT_TOKENS` and
    `identity.TOKENS` (so `LIBRARY_CLIENT_TOKENS` moves it). Skipped where the
    client store does not exist. Asserts invariants that survive the operator
    adding grants and withholdings to live entries: every entry resolves, the
    two provenance sets partition the caps, and an entry naming neither field
    resolves to exactly its role's set less what its `holds_reserved`, if it
    has one, excludes (the change is inert for it)."""
    if not identity.CLIENT_TOKENS.exists():
        pytest.skip("no live client store on this machine")
    checked = {"client": 0, "agent": 0}
    client_tokens = identity._client_tokens()
    stores = [("client", client_tokens)]
    if identity.TOKENS.exists():
        stores.append(("agent", identity._tokens()))
    for label, entries in stores:
        for token, meta in entries.items():
            if not isinstance(meta, dict) or not meta:
                continue
            ident = identity.resolve(f"Bearer {token}")
            if label == "client":
                # A client entry that authenticates nobody is the failure this
                # test exists to see, so it is asserted rather than skipped.
                assert ident is not None, (
                    f"client entry {identity._entry_label(token, meta)} "
                    "resolves to no identity")
            elif ident is None or token in client_tokens:
                continue
            r = identity.resolve_capabilities(ident)
            assert r.from_role | r.from_entry == r.caps
            assert r.from_role & r.from_entry == frozenset()
            if not meta.get("grants") and not meta.get("withholds"):
                # `holds_reserved` is the third entry delta: a live approved
                # client with `holds_reserved: []` holds its role minus every
                # human-reserved capability, and that is its whole difference.
                # The expected set is built from the entry and the constants,
                # not from `r`, so the function is not checked against itself.
                expected = identity.ROLE_CAPS[ident.kind]
                if "holds_reserved" in meta:
                    expected = expected - (identity.HUMAN_RESERVED_CAPS
                                           - set(meta["holds_reserved"]))
                assert r.caps == expected
                assert r.from_entry == frozenset() and r.withheld == frozenset()
            checked[label] += 1
    # Counted per store: an empty client file must not pass on agent rows.
    assert checked["client"] > 0, (
        "the client store is present but no entry in it was examined")


def test_the_human_reserved_set_is_what_the_approved_client_union_reads():
    assert identity.HUMAN_RESERVED_CAPS <= identity.ROLE_CAPS["approved_client"]
    assert identity.HUMAN_RESERVED_CAPS.isdisjoint(identity.ROLE_CAPS["system"])
    assert (identity.ROLE_CAPS["approved_client"]
            == identity.ROLE_CAPS["system"] | identity.HUMAN_RESERVED_CAPS)


# --- holds_reserved: an allowlist of the human-reserved capabilities ---------

HOLDER = "holds-reserved-client-token"


def _caps(client, token):
    return client.get("/whoami/capabilities", headers=_h(token)).json()


def test_holds_reserved_empty_holds_no_reserved_capability(env):
    client, write, *_ = env
    write(client_entries={HOLDER: {"name": "bosun", "products": ["*"],
                                   "holds_reserved": []}})
    body = _caps(client, HOLDER)
    assert not set(body["capabilities"]) & identity.HUMAN_RESERVED_CAPS
    assert body["excluded_by_holds_reserved"] == sorted(
        identity.HUMAN_RESERVED_CAPS)
    assert body["withheld_by_entry"] == []
    # It keeps the non-reserved capabilities an approved_client has.
    assert set(body["capabilities"]) == (identity.ROLE_CAPS["system"])


def test_holds_reserved_stays_empty_after_a_reserved_capability_is_added(
        env, monkeypatch):
    client, write, *_ = env
    write(client_entries={HOLDER: {"name": "bosun", "products": ["*"],
                                   "holds_reserved": []}})
    monkeypatch.setattr(identity, "HUMAN_RESERVED_CAPS",
                        identity.HUMAN_RESERVED_CAPS | {"future.cap"})
    monkeypatch.setitem(identity.ROLE_CAPS, "approved_client",
                        identity.ROLE_CAPS["approved_client"] | {"future.cap"})
    # The unrestricted client picks the new capability up, which is the
    # widening holds_reserved exists to prevent.
    assert "future.cap" in _caps(client, CLIENT)["capabilities"]
    body = _caps(client, HOLDER)
    assert "future.cap" not in body["capabilities"]
    assert "future.cap" in body["excluded_by_holds_reserved"]


def test_holds_reserved_lists_exactly_the_reserved_capabilities_held(env):
    client, write, *_ = env
    write(client_entries={HOLDER: {"name": "deck", "products": ["*"],
                                   "holds_reserved": ["epic.approve"]}})
    body = _caps(client, HOLDER)
    assert set(body["capabilities"]) & identity.HUMAN_RESERVED_CAPS == {
        "epic.approve"}
    assert "epic.approve" not in body["excluded_by_holds_reserved"]


def test_grants_cannot_re_add_a_capability_holds_reserved_excludes(env):
    # The exclusion is subtracted after `grants` is added, and that order is the
    # whole property: subtracting first would hand this credential epic.approve
    # back through `grants` while every other test here still passed.
    client, write, *_ = env
    write(client_entries={HOLDER: {"name": "bosun", "products": ["*"],
                                   "holds_reserved": [],
                                   "grants": ["epic.approve"]}})
    body = _caps(client, HOLDER)
    assert "epic.approve" not in body["capabilities"]
    assert "epic.approve" in body["excluded_by_holds_reserved"]


def test_a_reserved_route_refuses_a_credential_that_holds_none(env):
    # `/whoami/capabilities` reports the computation; this asserts the gate a
    # reserved route actually calls refuses it too.
    client, write, *_ = env
    write(client_entries={HOLDER: {"name": "bosun", "products": ["*"],
                                   "holds_reserved": []}})
    for route, cap in (("/items/no-such-item/model", "item.model"),
                       ("/items/no-such-item/approve", "epic.approve")):
        r = client.post(route, headers=_h(HOLDER),
                        json={"acting_human": "operator", "model": "x"})
        assert r.status_code == 403, (route, r.text)
        assert cap in r.json()["error"], (route, r.text)


def test_an_entry_without_holds_reserved_is_unchanged(env):
    client, *_ = env
    body = _caps(client, CLIENT)
    assert set(body["capabilities"]) == identity.ROLE_CAPS["approved_client"]
    assert body["excluded_by_holds_reserved"] == []


@pytest.mark.parametrize("entry", [
    {"holds_reserved": ["no.such.cap"]},
    {"holds_reserved": ["item.read"]},  # known, but not human-reserved
    {"holds_reserved": "epic.approve"},
    {"holds_reserved": [1]},
    {"holds_reserved": None},
    {"holds_reserved": ["epic.approve"], "withholds": ["epic.approve"]},
])
def test_a_bad_holds_reserved_on_a_client_stops_every_request(env, entry):
    client, write, *_ = env
    write(client_entries={HOLDER: {"name": "bosun", "products": ["*"], **entry}})
    for path in ("/health", "/whoami"):
        assert client.get(path, headers=_h(AGENT)).status_code == 503, path


@pytest.mark.parametrize("kind", ["agent", "system", "orchestrator",
                                  "customer_reader"])
def test_holds_reserved_on_a_non_client_entry_refuses_that_entry(env, kind):
    client, write, *_ = env
    write({GRANTED: {"name": "g", "products": ["*"], "kind": kind,
                     "holds_reserved": []}})
    assert client.get("/whoami", headers=_h(GRANTED)).status_code == 401
    assert client.get("/whoami", headers=_h(AGENT)).status_code == 200


# --- profile: a credential's bound dispatch profile (issue_01M35QG0VANA5P1XE3PH6A7PS4) ---


@pytest.mark.parametrize("kind", [None, "system", "customer_reader", "orchestrator"])
def test_a_valid_profile_on_an_agents_file_entry_resolves(env, kind):
    client, write, *_ = env
    entry = {"name": "shipwright", "products": ["*"],
             "profile": "shipwright/daytime"}
    if kind:
        entry["kind"] = kind
    write({GRANTED: entry})
    ident = identity.resolve(f"Bearer {GRANTED}")
    assert ident is not None
    assert ident.profile == "shipwright/daytime"
    # Resolving nothing extra, never withheld, never a route-visible field:
    # `profile` is a scoping instruction `app.py` reads off `ident` directly,
    # not a capability.
    assert client.get("/whoami", headers=_h(GRANTED)).status_code == 200


def test_an_entry_with_no_profile_resolves_to_none(env):
    ident = identity.resolve(f"Bearer {AGENT}")
    assert ident is not None
    assert ident.profile is None


@pytest.mark.parametrize("bad", [
    123, [], {}, None, "", "no-slash", "/missing-project", "missing-variant/",
    "a/b/c", "has space/daytime", "shipwright/has space",
])
def test_a_malformed_profile_refuses_only_that_entry(env, bad):
    client, write, *_ = env
    write({GRANTED: {"name": "g", "products": ["*"], "profile": bad}})
    assert client.get("/whoami", headers=_h(GRANTED)).status_code == 401
    assert client.get("/whoami", headers=_h(AGENT)).status_code == 200


def test_a_profile_on_a_client_entry_stops_every_request(env):
    """The client store is fatal to the whole service on an unresolvable
    entry, the same as any other field that entry may not carry
    (`_entry_holds_reserved`'s own shape, in the other direction)."""
    client, write, *_ = env
    write(client_entries={WITHHELD: {"name": "bosun", "products": ["*"],
                                     "profile": "shipwright/daytime"}})
    assert client.get("/whoami", headers=_h(WITHHELD)).status_code == 503
    assert client.get("/whoami", headers=_h(CLIENT)).status_code == 503


def test_a_profile_at_the_maximum_identifier_length_resolves(env):
    client, write, *_ = env
    project, variant = "p" * store.MAX_IDENT, "v" * store.MAX_IDENT
    write({GRANTED: {"name": "g", "products": ["*"],
                     "profile": f"{project}/{variant}"}})
    ident = identity.resolve(f"Bearer {GRANTED}")
    assert ident is not None
    assert ident.profile == f"{project}/{variant}"


def test_a_profile_segment_past_the_maximum_length_is_refused(env):
    client, write, *_ = env
    over = "p" * (store.MAX_IDENT + 1)
    write({GRANTED: {"name": "g", "products": ["*"],
                     "profile": f"{over}/daytime"}})
    assert client.get("/whoami", headers=_h(GRANTED)).status_code == 401
    assert client.get("/whoami", headers=_h(AGENT)).status_code == 200


# --- crew: which crew took a credential (CQ·10, the operator's ruling of 2026-10-15) --


@pytest.mark.parametrize("kind", [None, "system", "customer_reader", "orchestrator"])
def test_a_valid_crew_on_an_agents_file_entry_resolves(env, kind):
    client, write, *_ = env
    _seed_registry_row(store.DB_PATH, "shipwright", {"repos": []})
    entry = {"name": "shipwright", "products": ["*"], "crew": "shipwright"}
    if kind:
        entry["kind"] = kind
    write({GRANTED: entry})
    ident = identity.resolve(f"Bearer {GRANTED}")
    assert ident is not None
    assert ident.crew == "shipwright"
    # Resolving nothing extra, never withheld, never a route-visible field:
    # `crew` is a coordination label `app.py` reads off `ident` directly, not
    # a capability.
    assert client.get("/whoami", headers=_h(GRANTED)).status_code == 200


def test_an_entry_with_no_crew_resolves_to_none(env):
    ident = identity.resolve(f"Bearer {AGENT}")
    assert ident is not None
    assert ident.crew is None


@pytest.mark.parametrize("bad", [
    123, [], {}, None, "", "Has-Upper", "has space", "has_underscore", "a/b",
])
def test_a_malformed_crew_refuses_only_that_entry(env, bad):
    client, write, *_ = env
    write({GRANTED: {"name": "g", "products": ["*"], "crew": bad}})
    assert client.get("/whoami", headers=_h(GRANTED)).status_code == 401
    assert client.get("/whoami", headers=_h(AGENT)).status_code == 200


def test_a_crew_on_a_client_entry_stops_every_request(env):
    """The client store is fatal to the whole service on an unresolvable
    entry, the same as any other field that entry may not carry
    (`_entry_holds_reserved`'s own shape, in the other direction)."""
    client, write, *_ = env
    write(client_entries={WITHHELD: {"name": "bosun", "products": ["*"],
                                     "crew": "shipwright"}})
    assert client.get("/whoami", headers=_h(WITHHELD)).status_code == 503
    assert client.get("/whoami", headers=_h(CLIENT)).status_code == 503


def test_a_crew_at_the_maximum_identifier_length_resolves(registry_env):
    """A crew-bound credential now needs a registry row to resolve at all
    (§2.7 rule 1), so this crew gets one — unassigned, to isolate the
    identifier-length check this test is about from entity narrowing."""
    client, write = registry_env
    crew = "a" * store.MAX_IDENT
    _seed_registry_row(store.DB_PATH, crew, {"repos": []}, create_table=False)
    write({GRANTED: {"name": "g", "products": ["*"], "crew": crew}})
    ident = identity.resolve(f"Bearer {GRANTED}")
    assert ident is not None
    assert ident.crew == crew


def test_a_crew_past_the_maximum_length_is_refused(env):
    client, write, *_ = env
    over = "a" * (store.MAX_IDENT + 1)
    write({GRANTED: {"name": "g", "products": ["*"], "crew": over}})
    assert client.get("/whoami", headers=_h(GRANTED)).status_code == 401
    assert client.get("/whoami", headers=_h(AGENT)).status_code == 200


# --- entity: which account group a credential belongs to (CQ·264, §2.7) ----
#
# Fixture slugs are synthetic (`oldmill`, `harrow`) — no real crew name.


@pytest.fixture
def registry_env(tmp_path, monkeypatch):
    """The same shape `env` sets up, plus a `project_registry` table naming
    two crews, `oldmill` (entity `acme`) and `harrow` (entity `beta`), and
    an install record listing both entities. `identity._read_registry_
    document` reads this table fresh through `store.connect()`."""
    db = tmp_path / "control.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE project_registry (
            id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE,
            entry TEXT NOT NULL, updated_at TEXT NOT NULL,
            updated_by TEXT NOT NULL);
    """)
    conn.executemany(
        "INSERT INTO project_registry (slug, entry, updated_at, updated_by) "
        "VALUES (?,?,?,?)",
        [("oldmill", json.dumps({"repos": ["oldmill-app"], "entity": "acme"}),
          "2026-11-09 00:00:00.000000", "t"),
         ("harrow", json.dumps({"repos": ["harrow-app"], "entity": "beta"}),
          "2026-11-09 00:00:00.000000", "t"),
         ("unassigned", json.dumps({"repos": []}),
          "2026-11-09 00:00:00.000000", "t")])
    conn.commit()
    conn.close()
    tokens, clients = tmp_path / "api-tokens.json", tmp_path / "client-tokens.json"
    monkeypatch.setattr(store, "DB_PATH", db)
    monkeypatch.setattr(identity, "TOKENS", tokens)
    monkeypatch.setattr(identity, "CLIENT_TOKENS", clients)
    install_record = tmp_path / "install.json"
    install_record.write_text(json.dumps({"entities": ["acme", "beta"]}))
    monkeypatch.setattr(project_registry, "INSTALL_RECORD", install_record)

    def write(agent_entries=None, client_entries=None):
        tokens.write_text(json.dumps({
            AGENT: {"name": "plain", "products": ["*"]},
            **(agent_entries or {})}))
        clients.write_text(json.dumps({
            CLIENT: {"name": "orient", "products": ["*"]},
            **(client_entries or {})}))
    write()
    return TestClient(libapp.app), write


def test_a_crew_credential_takes_its_crews_entity(registry_env):
    client, write = registry_env
    write({GRANTED: {"name": "g", "products": ["*"], "crew": "oldmill"}})
    ident = identity.resolve(f"Bearer {GRANTED}")
    assert ident is not None
    assert ident.entity == "acme"
    assert ident.products == frozenset({"oldmill", "oldmill-app"})


def test_an_unassigned_crews_credential_has_no_entity_and_is_not_narrowed(
        registry_env):
    client, write = registry_env
    write({GRANTED: {"name": "g", "products": ["*"], "crew": "unassigned"}})
    ident = identity.resolve(f"Bearer {GRANTED}")
    assert ident is not None
    assert ident.entity is None
    assert ident.products == frozenset({"*"})


def test_a_crew_not_yet_registered_is_refused(registry_env):
    """A registry read that succeeds but holds no row for this crew is not
    "unassigned" — the registry never answered about this crew at all, so
    rule 1 refuses rather than keeping the entry's un-narrowed `products`."""
    client, write = registry_env
    write({GRANTED: {"name": "g", "products": ["*"], "crew": "never-registered"}})
    assert identity.resolve(f"Bearer {GRANTED}") is None
    assert client.get("/whoami", headers=_h(GRANTED)).status_code == 401


def test_a_crew_credential_resolves_by_the_entrys_crew_field(registry_env):
    """A credential's `crew` names a crew, and the registry records a
    crew's name in each entry's `crew` field — not necessarily its slug
    (`convivy-deck`'s shape, CQ·264 round 4)."""
    client, write = registry_env
    _seed_registry_row(store.DB_PATH, "fixture-app",
                       {"repos": ["fixture-app-repo"], "crew": "fixture",
                        "entity": "acme"})
    write({GRANTED: {"name": "g", "products": ["*"], "crew": "fixture"}})
    ident = identity.resolve(f"Bearer {GRANTED}")
    assert ident is not None
    assert ident.entity == "acme"


def test_a_crew_credential_falls_back_to_the_entrys_slug(registry_env):
    """When no entry's `crew` field names the credential's `crew`, the
    entry whose own slug matches is used instead — today's behaviour for
    every entry whose `crew` field equals its slug."""
    client, write = registry_env
    _seed_registry_row(store.DB_PATH, "fixture-app",
                       {"repos": ["fixture-app-repo"], "crew": "fixture",
                        "entity": "acme"})
    write({GRANTED: {"name": "g", "products": ["*"], "crew": "fixture-app"}})
    ident = identity.resolve(f"Bearer {GRANTED}")
    assert ident is not None
    assert ident.entity == "acme"


def test_a_crew_credential_is_refused_when_two_entries_claim_the_same_crew(
        registry_env):
    """Two entries both naming `crew: "fixture"` leaves no one entry to
    resolve to — refused rather than picking one."""
    client, write = registry_env
    _seed_registry_row(store.DB_PATH, "fixture-app",
                       {"repos": [], "crew": "fixture", "entity": "acme"})
    _seed_registry_row(store.DB_PATH, "fixture-app-2",
                       {"repos": [], "crew": "fixture", "entity": "beta"},
                       create_table=False)
    write({GRANTED: {"name": "g", "products": ["*"], "crew": "fixture"}})
    assert identity.resolve(f"Bearer {GRANTED}") is None
    assert client.get("/whoami", headers=_h(GRANTED)).status_code == 401


def test_an_entrys_own_entity_resolves_and_narrows(registry_env):
    client, write = registry_env
    write({GRANTED: {"name": "g", "products": ["*"], "entity": "beta"}})
    ident = identity.resolve(f"Bearer {GRANTED}")
    assert ident is not None
    assert ident.entity == "beta"
    assert ident.products == frozenset({"harrow", "harrow-app"})


def test_an_approved_client_may_also_name_an_entity(registry_env):
    client, write = registry_env
    write(client_entries={WITHHELD: {"name": "bosun", "products": ["*"],
                                     "entity": "acme"}})
    ident = identity.resolve(f"Bearer {WITHHELD}")
    assert ident is not None
    assert ident.kind == "approved_client"
    assert ident.entity == "acme"
    assert ident.products == frozenset({"oldmill", "oldmill-app"})


def test_entity_and_crew_together_refuse_only_that_entry(registry_env):
    client, write = registry_env
    write({GRANTED: {"name": "g", "products": ["*"], "crew": "oldmill",
                     "entity": "acme"}})
    assert client.get("/whoami", headers=_h(GRANTED)).status_code == 401
    assert client.get("/whoami", headers=_h(AGENT)).status_code == 200


def test_an_entity_the_install_does_not_list_refuses_only_that_entry(
        registry_env):
    """§2.7 rule 2, the same 'entry alone' shape a malformed `holds_reserved`
    already has."""
    client, write = registry_env
    write({GRANTED: {"name": "g", "products": ["*"], "entity": "nope"}})
    assert client.get("/whoami", headers=_h(GRANTED)).status_code == 401
    assert client.get("/whoami", headers=_h(AGENT)).status_code == 200


def test_an_unlisted_entity_on_a_client_entry_stops_the_whole_client_store(
        registry_env):
    """Fatal to the whole client store, the same shape `_entry_holds_
    reserved`'s own malformation already has there."""
    client, write = registry_env
    write(client_entries={WITHHELD: {"name": "bosun", "products": ["*"],
                                     "entity": "nope"}})
    assert client.get("/whoami", headers=_h(WITHHELD)).status_code == 503
    assert client.get("/whoami", headers=_h(CLIENT)).status_code == 503


def test_a_registry_read_oserror_refuses_a_crew_credential(
        registry_env, monkeypatch):
    """A crew whose registry row carries an entity (`oldmill`, `acme`) must
    not fall back to its un-narrowed `products` when the vault cannot be
    opened at all — it resolves to no identity, same as a 401."""
    client, write = registry_env
    write({GRANTED: {"name": "g", "products": ["*"], "crew": "oldmill"}})

    def _raise(*a, **k):
        raise OSError("vault locked")
    monkeypatch.setattr(store, "connect", _raise)
    assert identity.resolve(f"Bearer {GRANTED}") is None
    assert client.get("/whoami", headers=_h(GRANTED)).status_code == 401


def test_a_registry_read_sqlite_error_refuses_a_crew_credential(
        registry_env, monkeypatch):
    client, write = registry_env
    write({GRANTED: {"name": "g", "products": ["*"], "crew": "oldmill"}})

    def _raise(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(store, "connect", _raise)
    assert identity.resolve(f"Bearer {GRANTED}") is None
    assert client.get("/whoami", headers=_h(GRANTED)).status_code == 401


def test_a_missing_registry_table_refuses_a_crew_credential(env):
    """No `project_registry` table at all is not "unassigned" — the
    registry has never loaded, so it cannot say what this crew's entity
    is, and rule 1 refuses rather than keeping `products` un-narrowed."""
    client, write, *_ = env
    write({GRANTED: {"name": "g", "products": ["*"], "crew": "oldmill"}})
    assert identity.resolve(f"Bearer {GRANTED}") is None
    assert client.get("/whoami", headers=_h(GRANTED)).status_code == 401


def test_an_empty_registry_table_refuses_a_crew_credential(tmp_path, monkeypatch):
    """The table exists but holds no rows — `load_project_registry.py` has
    not run against this vault yet. Still not "unassigned": the registry
    has not actually answered for this crew."""
    db = tmp_path / "control.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE project_registry (
            id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE,
            entry TEXT NOT NULL, updated_at TEXT NOT NULL,
            updated_by TEXT NOT NULL);
    """)
    conn.commit()
    conn.close()
    tokens = tmp_path / "api-tokens.json"
    monkeypatch.setattr(store, "DB_PATH", db)
    monkeypatch.setattr(identity, "TOKENS", tokens)
    monkeypatch.setattr(identity, "CLIENT_TOKENS", tmp_path / "client-tokens.json")
    tokens.write_text(json.dumps(
        {GRANTED: {"name": "g", "products": ["*"], "crew": "oldmill"}}))
    assert identity.resolve(f"Bearer {GRANTED}") is None


def test_a_missing_vault_file_refuses_a_crew_credential(tmp_path, monkeypatch):
    """No vault database file at all at `store.DB_PATH` — the same
    `FileNotFoundError` a fresh, never-deployed install gives. Still
    refused rather than read as "unassigned"."""
    tokens = tmp_path / "api-tokens.json"
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "no-such-vault.db")
    monkeypatch.setattr(identity, "TOKENS", tokens)
    monkeypatch.setattr(identity, "CLIENT_TOKENS", tmp_path / "client-tokens.json")
    tokens.write_text(json.dumps(
        {GRANTED: {"name": "g", "products": ["*"], "crew": "oldmill"}}))
    assert identity.resolve(f"Bearer {GRANTED}") is None


def test_an_entity_credential_narrows_to_nothing_on_a_registry_read_failure(
        registry_env, monkeypatch):
    """Rule 2 (the entry's own `entity`) is already resolved without the
    registry, so a read failure narrows it to the empty set rather than
    refusing the credential or widening it back to `products`."""
    client, write = registry_env
    write({GRANTED: {"name": "g", "products": ["*"], "entity": "acme"}})

    def _raise(*a, **k):
        raise OSError("vault locked")
    monkeypatch.setattr(store, "connect", _raise)
    ident = identity.resolve(f"Bearer {GRANTED}")
    assert ident is not None
    assert ident.entity == "acme"
    assert ident.products == frozenset()


def test_a_registry_read_failure_still_resolves_an_entity_less_client(
        registry_env, monkeypatch):
    """Rule 3 (no `crew`, no `entity`) never reads the registry at all, so
    an entity-less approved client is unaffected by the vault being
    unreadable."""
    client, write = registry_env

    def _raise(*a, **k):
        raise OSError("vault locked")
    monkeypatch.setattr(store, "connect", _raise)
    ident = identity.resolve(f"Bearer {CLIENT}")
    assert ident is not None
    assert ident.kind == "approved_client"
    assert ident.entity is None
    assert ident.products == frozenset({"*"})


def test_an_intersected_scope_keeps_only_the_entitys_own_names(registry_env):
    client, write = registry_env
    write({GRANTED: {"name": "g", "products": ["oldmill", "harrow"],
                     "entity": "acme"}})
    ident = identity.resolve(f"Bearer {GRANTED}")
    assert ident is not None
    assert ident.products == frozenset({"oldmill"})


def test_whoami_products_is_the_entrys_own_list_not_the_narrowed_scope(
        registry_env):
    client, write = registry_env
    write({GRANTED: {"name": "g", "products": ["*"], "entity": "acme"}})
    body = client.get("/whoami", headers=_h(GRANTED)).json()
    assert body["entity"] == "acme"
    assert body["products"] == ["*"]


def test_whoami_entity_is_null_with_no_entity(registry_env):
    client, write = registry_env
    body = client.get("/whoami", headers=_h(AGENT)).json()
    assert body["entity"] is None
