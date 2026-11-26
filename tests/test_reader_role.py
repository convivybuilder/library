"""A credential that may read three vaults and write nothing: `reader`
(library epic E46, issue_01M7EA621HHHRG8PJ10G798FXF).

Unlike `customer_reader` and `orchestrator`, `reader` is a literal
four-capability set, not a union over `agent` — the same shape
`review_record_writer` and `registrar` are, pinned the same way those two
roles' own tests pin their one-capability sets. A capability later added to
`agent` must not reach it, which is the whole point of testing the delta
rather than assuming it.
"""
from __future__ import annotations

import json

import identity


def test_the_role_holds_exactly_four_capabilities():
    assert identity.ROLE_CAPS["reader"] == frozenset(
        {"item.read", "course.read", "signal.read", "reference.read"})


def test_the_role_is_nameable_by_a_token_file():
    assert "reader" in identity.NAMEABLE_KINDS
    assert "approved_client" not in identity.NAMEABLE_KINDS


def test_a_reader_entry_resolves_and_holds_exactly_its_four_capabilities(
        tmp_path, monkeypatch):
    tokens = tmp_path / "t.json"
    tokens.write_text(json.dumps({
        "tok": {"name": "a-reader", "products": ["*"], "kind": "reader"}}))
    monkeypatch.setattr(identity, "TOKENS", tokens)
    monkeypatch.setattr(identity, "CLIENT_TOKENS", tmp_path / "absent.json")
    ident = identity.resolve("Bearer tok")
    assert ident is not None
    assert ident.kind == "reader"
    assert identity.resolve_capabilities(ident).caps == frozenset(
        {"item.read", "course.read", "signal.read", "reference.read"})


def test_a_reader_lacks_every_write_capability_an_agent_holds(tmp_path, monkeypatch):
    tokens = tmp_path / "t.json"
    tokens.write_text(json.dumps({
        "tok": {"name": "a-reader", "products": ["*"], "kind": "reader"}}))
    monkeypatch.setattr(identity, "TOKENS", tokens)
    monkeypatch.setattr(identity, "CLIENT_TOKENS", tmp_path / "absent.json")
    ident = identity.resolve("Bearer tok")
    writes = identity.ROLE_CAPS["agent"] - identity.ROLE_CAPS["reader"]
    assert writes  # sanity: agent really does hold more
    for cap in writes:
        assert not identity.authorized(ident, cap), cap


def test_a_capability_added_to_agent_does_not_reach_a_reader(monkeypatch):
    """`reader` is a literal set, never derived from `agent` — a capability
    the operator adds to `agent` tomorrow must not silently widen a reader
    minted today. Monkeypatching `ROLE_CAPS["agent"]` directly, rather than
    adding a real capability name, so this test does not depend on which
    names happen to be unclaimed."""
    widened = identity.ROLE_CAPS["agent"] | frozenset({"item.create"})
    monkeypatch.setitem(identity.ROLE_CAPS, "agent", widened)
    ident = identity.Identity(actor="x", kind="reader", products=frozenset({"*"}))
    assert not identity.authorized(ident, "item.create")
    assert identity.resolve_capabilities(ident).caps == frozenset(
        {"item.read", "course.read", "signal.read", "reference.read"})


def test_an_entry_naming_grants_on_a_reader_is_refused_to_resolve(
        tmp_path, monkeypatch):
    """A reader entry carries no `grants` at all. A hand-written one that
    names any — even a capability `reader` could plausibly use, like
    `signal.customer` — fails to resolve: the entry authenticates nobody,
    the same answer a malformed credential gets, and every other token in
    the file keeps resolving."""
    tokens = tmp_path / "t.json"
    tokens.write_text(json.dumps({
        "bad-tok": {"name": "a-reader", "products": ["*"], "kind": "reader",
                    "grants": ["signal.customer"]},
        "good-tok": {"name": "another-reader", "products": ["*"],
                    "kind": "reader"},
    }))
    monkeypatch.setattr(identity, "TOKENS", tokens)
    monkeypatch.setattr(identity, "CLIENT_TOKENS", tmp_path / "absent.json")
    assert identity.resolve("Bearer bad-tok") is None
    good = identity.resolve("Bearer good-tok")
    assert good is not None
    assert good.kind == "reader"


def test_an_entry_naming_an_empty_grants_list_on_a_reader_still_resolves(
        tmp_path, monkeypatch):
    """`grants: []` carries no capability, so it is not refused — only a
    `grants` list that names something is."""
    tokens = tmp_path / "t.json"
    tokens.write_text(json.dumps({
        "tok": {"name": "a-reader", "products": ["*"], "kind": "reader",
               "grants": []}}))
    monkeypatch.setattr(identity, "TOKENS", tokens)
    monkeypatch.setattr(identity, "CLIENT_TOKENS", tmp_path / "absent.json")
    ident = identity.resolve("Bearer tok")
    assert ident is not None
    assert ident.kind == "reader"


def test_a_reader_may_still_withhold_one_of_its_own_four(tmp_path, monkeypatch):
    """`grants` is refused outright on a `reader` entry; `withholds` is not
    — a reader may narrow itself further, the same way any other kind can."""
    tokens = tmp_path / "t.json"
    tokens.write_text(json.dumps({
        "tok": {"name": "a-narrow-reader", "products": ["*"], "kind": "reader",
               "withholds": ["signal.read"]}}))
    monkeypatch.setattr(identity, "TOKENS", tokens)
    monkeypatch.setattr(identity, "CLIENT_TOKENS", tmp_path / "absent.json")
    ident = identity.resolve("Bearer tok")
    assert ident is not None
    caps = identity.resolve_capabilities(ident).caps
    assert caps == frozenset({"item.read", "course.read", "reference.read"})
