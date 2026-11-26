"""`identity._match_entry`: a tokens-file key of the form `sha256:<hex>`
matches a presented bearer token by its digest (`mint_credential.py
--hashed`, platform/decisions/0107), and a plain key still matches exactly
as it always has.
"""
from __future__ import annotations

import hashlib
import json

import identity

TOKEN = "a-real-secret-token-value"
DIGEST_KEY = f"sha256:{hashlib.sha256(TOKEN.encode()).hexdigest()}"


def _write(tmp_path, monkeypatch, entries):
    agents = tmp_path / "api-tokens.json"
    agents.write_text(json.dumps(entries))
    monkeypatch.setattr(identity, "TOKENS", agents)
    monkeypatch.setattr(identity, "CLIENT_TOKENS", tmp_path / "no-clients.json")


def test_a_plain_key_still_matches_exactly_as_before(tmp_path, monkeypatch):
    _write(tmp_path, monkeypatch,
          {TOKEN: {"name": "plain", "products": ["*"]}})
    ident = identity.resolve(f"Bearer {TOKEN}")
    assert ident is not None
    assert ident.actor == "plain"


def test_a_hashed_key_matches_its_own_token(tmp_path, monkeypatch):
    _write(tmp_path, monkeypatch,
          {DIGEST_KEY: {"name": "hashed", "products": ["*"]}})
    ident = identity.resolve(f"Bearer {TOKEN}")
    assert ident is not None
    assert ident.actor == "hashed"


def test_a_hashed_key_does_not_match_a_wrong_token(tmp_path, monkeypatch):
    _write(tmp_path, monkeypatch,
          {DIGEST_KEY: {"name": "hashed", "products": ["*"]}})
    assert identity.resolve("Bearer not-the-real-token") is None


def test_presenting_the_digest_key_itself_does_not_authenticate(
        tmp_path, monkeypatch):
    """The tokens file alone must never be a usable credential: knowing the
    `sha256:<hex>` key (readable by anyone who can read the file) must not
    let a caller authenticate by presenting that string as its own bearer
    token — only the real secret, whose digest equals it, may."""
    _write(tmp_path, monkeypatch,
          {DIGEST_KEY: {"name": "hashed", "products": ["*"]}})
    assert identity.resolve(f"Bearer {DIGEST_KEY}") is None


def test_a_hashed_and_a_plain_entry_coexist(tmp_path, monkeypatch):
    _write(tmp_path, monkeypatch, {
        DIGEST_KEY: {"name": "hashed", "products": ["*"]},
        "another-plain-token": {"name": "plain", "products": ["*"]},
    })
    assert identity.resolve(f"Bearer {TOKEN}").actor == "hashed"
    assert identity.resolve("Bearer another-plain-token").actor == "plain"


def test_hashed_key_regex_requires_exactly_64_lowercase_hex_digits():
    assert identity.HASHED_KEY_RE.match(DIGEST_KEY)
    assert not identity.HASHED_KEY_RE.match(DIGEST_KEY.upper())
    assert not identity.HASHED_KEY_RE.match(DIGEST_KEY + "0")
    assert not identity.HASHED_KEY_RE.match(DIGEST_KEY[:-1])


def test_match_entry_is_used_for_the_client_store_too(tmp_path, monkeypatch):
    """`resolve()` consults `_match_entry` for the approved-client file the
    same way it does for the agent/system one."""
    clients = tmp_path / "client-tokens.json"
    clients.write_text(json.dumps(
        {DIGEST_KEY: {"name": "approved", "products": ["*"]}}))
    monkeypatch.setattr(identity, "CLIENT_TOKENS", clients)
    monkeypatch.setattr(identity, "TOKENS", tmp_path / "no-agents.json")
    ident = identity.resolve(f"Bearer {TOKEN}")
    assert ident is not None
    assert ident.kind == "approved_client"
    assert ident.actor == "approved"
