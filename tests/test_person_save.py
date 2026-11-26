"""`POST /reference/person-saves` and `GET /reference/person-saves/signer`
(platform/contracts/library-protocol §2.2 "The Library verifies, commits
and pushes a person save"; platform/decisions/0104).

Every certificate, key and git repository here is real — built with
`openssl`, `cryptography` and `git` subprocesses the same way
`tests/tls_ca.py` and `tests/test_reference_sync.py` already build theirs
— and nothing in this file reaches GitHub or the network: the "remote" is
a local bare repository `person_save.push`/`fetch_main` target through
`person_save.KNOWLEDGE_REMOTE_URL`, monkeypatched to that local path, and
`person_save.urllib.request.urlopen` is stubbed so the installation-token
mint never makes an HTTP call either.
"""
from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import json
import os
import pwd
import ssl
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent))

import app as libapp
import identity
import person_save
import projects
import protocol
import reference
import reference_admission
import store
import tls_ca

AGENT = "agent-token-plain"
GRANTED = "bosun-kb-apply-token"
DOC_ID = "platform/decisions/0100-x"
DOC_PATH = "projects/platform/decisions/0100-x.md"
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


def _h(token):
    return {"Authorization": f"Bearer {token}", protocol.HEADER: str(protocol.CURRENT)}


# --- building real git state ------------------------------------------------


def _git(repo, *args, env=None, check=True):
    e = {**os.environ, **(env or {})}
    return subprocess.run(["git", "-C", str(repo), *args], check=check,
                          capture_output=True, text=True, env=e)


_COMMIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
              "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

DOC_V1 = (
    "---\n"
    "id: platform/decisions/0100-x\n"
    "kind: decision\n"
    "project: platform\n"
    "title: X\n"
    "status: current\n"
    "---\n"
    "body v1\n")


def _build_repos(tmp_path) -> Path:
    """A "remote" bare repository seeded with `DOC_PATH` at `DOC_V1`, and
    the Library's own bare clone of it with `refs/remotes/origin/main`
    tracking it — the shape `person_save.KB_BARE_REPO` is in
    (`shipwright/specs/library-account-reads-and-runs`). Returns the
    Library's own bare repo path.

    **Never `git push`, even to this throwaway remote** — built by
    `git fetch`ing the seed worktree's `main` INTO the bare remote
    instead, so nothing here needs a push at all before the route's own
    `person_save.push` makes the first one.
    """
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "-q", "-b", "main", str(remote))

    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    (seed / "projects" / "platform" / "decisions").mkdir(parents=True)
    (seed / "projects" / "platform" / "decisions" / "0100-x.md").write_text(DOC_V1)
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "seed", env=_COMMIT_ENV)
    _git(remote, "fetch", "-q", str(seed), "main:main")

    kb_repo = tmp_path / "kb_repo.git"
    _git(tmp_path, "clone", "--bare", "-q", str(remote), str(kb_repo))
    _git(kb_repo, "update-ref", "refs/remotes/origin/main", "refs/heads/main")
    return kb_repo


def _build_decoy_reference_kb_repo(tmp_path) -> Path:
    """An empty bare repository standing in for `reference.KB_REPO` — the
    shared checkout the knowledge index serves to every agent, which no
    person-save code path may read or write. Distinct from `kb_repo`
    (`person_save.KB_BARE_REPO`'s own fixture) so a test can tell the two
    apart by git state alone: `test_a_successful_save_never_touches_
    reference_kb_repo` asserts this one gains no object and moves no ref."""
    decoy = tmp_path / "reference_kb_repo.git"
    _git(tmp_path, "init", "--bare", "-q", "-b", "main", str(decoy))
    return decoy


def _head_content_sha(kb_repo: Path) -> str:
    head = person_save.show_ref_sha(kb_repo, person_save.ORIGIN_MAIN_REF)
    sha, _exists = person_save.current_content_sha(kb_repo, head, DOC_PATH)
    return sha


def _remote_main_sha(tmp_path) -> str:
    return _git(tmp_path / "remote.git", "rev-parse", "main").stdout.strip()


# --- the three commit credentials (round 4: a real throwaway key pair for
# every test that expects a save to succeed, so the success path signs and
# pushes for real rather than passing only because the files are absent) --


def _make_commit_signing_key(verifier_dir: Path) -> None:
    """A real ed25519 key pair at `COMMIT_SIGNING_KEY`/`_PUBKEY`'s fixture
    paths — the format `build_commit` signs with via `gpg.format=ssh`."""
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f",
         str(verifier_dir / "sign-key"), "-C", "convivy-library"], check=True)


def _make_github_app_credentials(verifier_dir: Path, *, app_id: int = 100001,
                                  installation_id: int = 200002) -> rsa.RSAPrivateKey:
    """A throwaway RSA key pair and config at `GITHUB_APP_KEY`/
    `GITHUB_APP_CONFIG`'s fixture paths — real enough that
    `check_commit_credentials`/`_app_credentials` pass on their own, and
    real enough that a test which does not stub `urlopen` away still gets
    a JWT signed with a key it holds the public half of. Returns the
    private key object, for a test that verifies a JWT against it."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption())
    app_key = verifier_dir / "github-app.pem"
    app_key.write_bytes(pem)
    app_key.chmod(0o600)
    (verifier_dir / "github-app.json").write_text(
        json.dumps({"app_id": app_id, "installation_id": installation_id}))
    return key


class _FakeInstallationTokenResponse:
    """A stand-in for `http.client.HTTPResponse` as `urllib.request.
    urlopen`'s context manager — just enough surface for `_mint_
    installation_token` to read: `.status` and `.read()`."""

    status = 201

    def __init__(self, token: str = "test-installation-token"):
        self._body = json.dumps({"token": token}).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def _default_fake_urlopen(request, timeout=None):
    """The `env` fixture's own stand-in for `urllib.request.urlopen` —
    every test gets a successful mint with a fixed, known-fake token
    unless it overrides this itself; nothing here reaches the network."""
    return _FakeInstallationTokenResponse()


# --- signing fixtures (Deck) -------------------------------------------------

SIGNING_OID_DOTTED = "2.25.332679538808142797592760871621889796493"


def _make_signer(tmp_path, *, email="person@example.com", machine="macbook1",
                 ext_key_usage=None, key_usage=None, uri=None, uris=None,
                 emails=None, dns_names=(), ip_names=(),
                 basic_constraints=None, key_algorithm="ec"):
    """A root-signed signing certificate (and its key) with the shape §2.2
    specifies, unless overridden — for a test that needs one rule broken
    at a time. `uris` (plural) overrides `uri` when given, for a test that
    needs more than one URI name."""
    ca_cert, ca_key = tls_ca.make_ca(tmp_path, cn="test-root")
    if uris is not None:
        uri_names = uris
    else:
        uri_names = (uri if uri is not None else f"convivy://signer/{machine}",)
    cert, key = tls_ca.make_cert(
        tmp_path, "signer", ca_cert, ca_key,
        uri_names=uri_names,
        email_names=(emails if emails is not None else (email,)) if emails != () else (),
        dns_names=dns_names, ip_names=ip_names,
        subject_cn=email,
        ext_key_usage=ext_key_usage or f"critical,{SIGNING_OID_DOTTED}",
        key_usage=key_usage or "critical,digitalSignature",
        basic_constraints=basic_constraints,
        key_algorithm=key_algorithm)
    return ca_cert, cert, key


def _assert_signing_certificate_refused(client, tmp_path, kb_repo, root_cert, cert, key):
    """Post a Deck save signed by `cert`/`key`, with `root_cert` configured
    as the Library's root, and assert it is refused as `certificate` —
    the shared shape of every signing-certificate-shape test below."""
    before = _remote_main_sha(tmp_path)
    (tmp_path / "verifier" / "root-ca.crt").write_text(root_cert.read_text())
    base_sha = _head_content_sha(kb_repo)
    content = (b"---\nid: platform/decisions/0100-x\nkind: decision\n"
              b"project: platform\ntitle: X\nstatus: current\n---\nv2\n")
    content_sha256 = hashlib.sha256(content).hexdigest()
    proof = _deck_proof(cert, key, document=DOC_PATH, base_sha=base_sha,
                        content_sha256=content_sha256)
    body = _body(base_sha=base_sha, content=content, proof=proof)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 403, r.json()
    assert r.json()["reason"] == "certificate"
    assert _remote_main_sha(tmp_path) == before


def _sign(key_path: Path, envelope: bytes) -> str:
    with subprocess.Popen(
            ["openssl", "dgst", "-sha256", "-sign", str(key_path)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE) as p:
        out, err = p.communicate(envelope)
        assert p.returncode == 0, err
    return base64.standard_b64encode(out).decode()


def _now_str(now=None) -> str:
    now = now or _dt.datetime.now(_dt.timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%SZ")


def _deck_proof(cert_path: Path, key_path: Path, *, document: str, base_sha: str,
               content_sha256: str, signed_at: str | None = None) -> str:
    signed_at = signed_at or _now_str()
    envelope = person_save.deck_envelope(document, base_sha, content_sha256, signed_at)
    sig = _sign(key_path, envelope)
    return json.dumps({"proof": "deck-signature", "signed_at": signed_at,
                       "signature": sig, "certificate": cert_path.read_text()})


def _orient_proof(key_path: Path, *, person: str, document: str, base_sha: str,
                  content_sha256: str, signed_at: str | None = None) -> str:
    signed_at = signed_at or _now_str()
    envelope = person_save.orient_envelope(
        person, document, base_sha, content_sha256, signed_at)
    sig = _sign(key_path, envelope)
    return json.dumps({"proof": "orient-statement", "person": person,
                       "signed_at": signed_at, "signature": sig})


def _orient_key_setup(tmp_path, person="person@example.com"):
    key = tmp_path / "orient.key"
    pub_der = tmp_path / "orient_pub.der"
    subprocess.run(["openssl", "ecparam", "-name", "prime256v1", "-genkey",
                    "-noout", "-out", str(key)], check=True, capture_output=True)
    subprocess.run(["openssl", "ec", "-in", str(key), "-pubout", "-outform", "DER",
                    "-out", str(pub_der)], check=True, capture_output=True)
    pub_b64 = base64.standard_b64encode(pub_der.read_bytes()).decode()
    verifier = tmp_path / "orient-verifier.json"
    verifier.write_text(json.dumps(
        {"orient_statement_key": pub_b64, "persons": [person]}))
    return key, verifier


# --- hand-built DER for a certificate carrying a duplicate X.509 extension
# (review round 2) — a generic enough TLV walk to find, duplicate and
# re-sign one extension, since neither `openssl x509 -extfile` nor
# `cryptography`'s own `CertificateBuilder.add_extension` (which raises
# `ValueError: This extension has already been set.`) can build one -----


def _der_tlv(data: bytes, offset: int) -> tuple[int, int, int, int, int]:
    """`(tag, header_len, content_start, content_end, tlv_end)` for the
    definite-length DER TLV starting at `offset` — long-form lengths
    included, which is every length a certificate this size ever needs."""
    tag = data[offset]
    length_byte = data[offset + 1]
    if length_byte < 0x80:
        length, header_len = length_byte, 2
    else:
        n = length_byte & 0x7F
        length = int.from_bytes(data[offset + 2:offset + 2 + n], "big")
        header_len = 2 + n
    content_start = offset + header_len
    content_end = content_start + length
    return tag, header_len, content_start, content_end, content_end


def _der_len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def _der_tlv_list(data: bytes, start: int, end: int) -> list[tuple[int, int]]:
    items = []
    off = start
    while off < end:
        _tag, _hl, _cs, _ce, nxt = _der_tlv(data, off)
        items.append((off, nxt))
        off = nxt
    return items


_SAN_OID_DER = bytes.fromhex("0603551d11")  # 2.5.29.17, subjectAltName


def _cert_with_duplicate_san(cert_path: Path, ca_key_path: Path) -> bytes:
    """`cert_path`'s own DER, with its `subjectAltName` extension's exact
    TLV duplicated inside the `Extensions` SEQUENCE, and the whole
    certificate re-signed with `ca_key_path` over the now-larger
    `tbsCertificate` — syntactically valid DER that still verifies against
    the same root `cert_path` always chained to, non-conformant only in
    carrying the one extension twice (RFC 5280's "no more than one
    instance"), which `cryptography` accepts at load and raises
    `x509.DuplicateExtension` for only the first time something reads
    `.extensions` — confirmed against this repository's pinned
    `cryptography==50.0.2` rather than assumed."""
    der = x509.load_pem_x509_certificate(cert_path.read_bytes()).public_bytes(
        serialization.Encoding.DER)
    _tag, _hl, cs, ce, _end = _der_tlv(der, 0)
    top = _der_tlv_list(der, cs, ce)
    tbs_start, _tbs_end = top[0]
    sig_alg_bytes = der[top[1][0]:top[1][1]]

    _tag, _hl, tbs_cs, tbs_ce, _ = _der_tlv(der, tbs_start)
    tbs_items = _der_tlv_list(der, tbs_cs, tbs_ce)
    ext_ctx_start, _ = tbs_items[-1]
    assert der[ext_ctx_start] == 0xA3, "extensions is not tbsCertificate's last field"

    _tag, _hl, ctx_cs, _ctx_ce, _ = _der_tlv(der, ext_ctx_start)
    _tag, _hl, seq_cs, seq_ce, _ = _der_tlv(der, ctx_cs)
    ext_items = _der_tlv_list(der, seq_cs, seq_ce)

    def extension_oid(start: int) -> bytes:
        _tag, _hl, ics, ice, _ = _der_tlv(der, start)
        inner = _der_tlv_list(der, ics, ice)
        oid_s, oid_e = inner[0]
        return der[oid_s:oid_e]

    san_start, san_end = next(
        (s, e) for s, e in ext_items if extension_oid(s) == _SAN_OID_DER)
    duplicate = der[san_start:san_end]

    new_seq_content = der[seq_cs:seq_ce] + duplicate
    new_seq = bytes([0x30]) + _der_len(len(new_seq_content)) + new_seq_content
    new_ctx = bytes([0xA3]) + _der_len(len(new_seq)) + new_seq
    new_tbs_content = der[tbs_cs:ext_ctx_start] + new_ctx
    new_tbs = bytes([0x30]) + _der_len(len(new_tbs_content)) + new_tbs_content

    ca_key = serialization.load_pem_private_key(
        ca_key_path.read_bytes(), password=None)
    signature = ca_key.sign(new_tbs, ec.ECDSA(hashes.SHA256()))
    sig_value_content = b"\x00" + signature
    sig_value = bytes([0x03]) + _der_len(len(sig_value_content)) + sig_value_content

    new_cert_content = new_tbs + sig_alg_bytes + sig_value
    return bytes([0x30]) + _der_len(len(new_cert_content)) + new_cert_content


# --- the app ------------------------------------------------------------


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = tmp_path / "control.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE reference_checkouts (
            id TEXT PRIMARY KEY, doc_id TEXT NOT NULL, holder TEXT NOT NULL,
            run_id TEXT, taken_at TEXT NOT NULL, heartbeat_at TEXT NOT NULL,
            released_at TEXT, release_reason TEXT, released_by TEXT);
        CREATE UNIQUE INDEX ix_reference_checkouts_live_doc
            ON reference_checkouts (doc_id) WHERE released_at IS NULL;
        CREATE TABLE signing_certificates (
            id INTEGER PRIMARY KEY, fingerprint_sha256 TEXT NOT NULL UNIQUE,
            person TEXT NOT NULL, machine TEXT NOT NULL, not_after TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'revoked')),
            issued_at TEXT NOT NULL, revoked_at TEXT, note TEXT);
    """)
    conn.commit()
    conn.close()

    index = tmp_path / "index.db"
    iconn = sqlite3.connect(index)
    iconn.executescript("""
        CREATE TABLE docs (
            id TEXT PRIMARY KEY, source_ref TEXT, kind TEXT, project TEXT,
            title TEXT, status TEXT, topics TEXT, audience TEXT,
            last_reviewed TEXT, updated_at TEXT, body TEXT, body_hash TEXT);
    """)
    iconn.execute(
        "INSERT INTO docs (id, source_ref, kind, project, title, status, "
        "topics, audience, body, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (DOC_ID, DOC_PATH, "decision", "platform", "X", "current",
         "[]", "[]", "body v1", "2026-01-01"))
    iconn.commit()
    iconn.close()

    kb_repo = _build_repos(tmp_path)
    reference_kb_repo = _build_decoy_reference_kb_repo(tmp_path)

    tokens = tmp_path / "api-tokens.json"
    tokens.write_text(json.dumps({
        AGENT: {"name": "plain", "products": ["*"]},
        GRANTED: {"name": "kb-apply", "products": ["*"],
                 "grants": ["reference.person_save"]},
    }))

    knowledge_root = tmp_path / "knowledge_root"
    (knowledge_root / "projects" / "platform").mkdir(parents=True)
    registry_path = tmp_path / "projects.json"
    registry_path.write_text(json.dumps({"platform": {"kb": "central"}}))

    verifier_dir = tmp_path / "verifier"
    verifier_dir.mkdir()
    _make_commit_signing_key(verifier_dir)
    _make_github_app_credentials(verifier_dir)

    monkeypatch.setattr(store, "DB_PATH", db)
    monkeypatch.setattr(store, "WRITES_ENABLED", True)
    monkeypatch.setattr(reference, "INDEX_DB", index)
    # `reference.KB_REPO` stands in for the shared checkout the knowledge
    # index serves to every agent — no person-save code path may reach it,
    # so it points at a decoy distinct from `person_save.KB_BARE_REPO`
    # below, never at `kb_repo`.
    monkeypatch.setattr(reference, "KB_REPO", reference_kb_repo)
    monkeypatch.setattr(identity, "TOKENS", tokens)
    monkeypatch.setattr(reference_admission, "KNOWLEDGE_ROOT", str(knowledge_root))
    monkeypatch.setattr(projects, "REGISTRY_PATH", registry_path)
    projects.reload()

    monkeypatch.setattr(person_save, "ROOT_CA", verifier_dir / "root-ca.crt")
    monkeypatch.setattr(person_save, "ORIENT_VERIFIER", verifier_dir / "orient.json")
    monkeypatch.setattr(person_save, "COMMIT_SIGNING_KEY", verifier_dir / "sign-key")
    monkeypatch.setattr(person_save, "COMMIT_SIGNING_PUBKEY", verifier_dir / "sign-key.pub")
    monkeypatch.setattr(person_save, "GITHUB_APP_KEY", verifier_dir / "github-app.pem")
    monkeypatch.setattr(person_save, "GITHUB_APP_CONFIG", verifier_dir / "github-app.json")
    monkeypatch.setattr(person_save, "KNOWLEDGE_REMOTE_URL", str(tmp_path / "remote.git"))
    monkeypatch.setattr(person_save.urllib.request, "urlopen", _default_fake_urlopen)
    monkeypatch.setattr(person_save, "KB_BARE_REPO", kb_repo)

    client = TestClient(libapp.app)
    yield client, tmp_path, kb_repo
    projects.reload()


def _body(*, path=DOC_PATH, base_sha, content: bytes, proof: str,
         message="a save", owner="person@example.com"):
    return {"path": path, "base_sha": base_sha,
           "content_b64": base64.standard_b64encode(content).decode(),
           "message": message, "proof": proof, "owner": owner}


def _deck_update_body(tmp_path, kb_repo, *, new_body="body v2",
                      extra_frontmatter="", **over):
    ca_cert, cert, key = _make_signer(tmp_path)
    (tmp_path / "verifier" / "root-ca.crt").write_text(ca_cert.read_text())
    conn = sqlite3.connect(store.DB_PATH)
    der = ssl.PEM_cert_to_DER_cert(cert.read_text())
    import machine_identity
    fp = machine_identity.sha256_der(der)
    conn.execute(
        "INSERT INTO signing_certificates (fingerprint_sha256, person, machine, "
        "not_after, issued_at) VALUES (?,?,?,?,?)",
        (fp, "person@example.com", "macbook1", "2099-01-01", "2026-01-01"))
    conn.commit()
    conn.close()

    base_sha = _head_content_sha(kb_repo)
    content = (f"---\nid: platform/decisions/0100-x\nkind: decision\n"
              f"project: platform\ntitle: X\nstatus: current\n"
              f"{extra_frontmatter}---\n"
              f"{new_body}\n").encode()
    content_sha256 = hashlib.sha256(content).hexdigest()
    proof = _deck_proof(cert, key, document=DOC_PATH, base_sha=base_sha,
                        content_sha256=content_sha256)
    body = _body(base_sha=base_sha, content=content, proof=proof, **over)
    return body


# --- capability -------------------------------------------------------------


def test_the_capability_is_required(env):
    client, tmp_path, kb_repo = env
    body = _deck_update_body(tmp_path, kb_repo)
    r = client.post("/reference/person-saves", headers=_h(AGENT), json=body)
    assert r.status_code == 403
    assert "reference.person_save" in r.json()["error"]
    assert _remote_main_sha(tmp_path) == person_save.show_ref_sha(
        kb_repo, person_save.ORIGIN_MAIN_REF)


# --- the body shape (check 2) -----------------------------------------------


def test_a_missing_key_is_400(env):
    client, tmp_path, kb_repo = env
    body = _deck_update_body(tmp_path, kb_repo)
    del body["owner"]
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 400


def test_an_extra_key_is_400(env):
    client, tmp_path, kb_repo = env
    body = _deck_update_body(tmp_path, kb_repo)
    body["extra"] = "x"
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 400


def test_base_sha_must_be_64_lowercase_hex(env):
    client, tmp_path, kb_repo = env
    body = _deck_update_body(tmp_path, kb_repo)
    body["base_sha"] = "ABCD"
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 400


def test_content_b64_must_be_valid_base64(env):
    client, tmp_path, kb_repo = env
    body = _deck_update_body(tmp_path, kb_repo)
    body["content_b64"] = "not-base64!!"
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 400


@pytest.mark.parametrize("field", ["path", "owner"])
def test_a_control_character_in_path_or_owner_is_400(env, field):
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    body = _deck_update_body(tmp_path, kb_repo)
    body[field] = body[field] + "\x01"
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 400
    assert _remote_main_sha(tmp_path) == before


@pytest.mark.parametrize("trailer", ["KB-Write: x", "KB-Person: x"])
def test_a_message_carrying_a_forbidden_trailer_is_400(env, trailer):
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    body = _deck_update_body(tmp_path, kb_repo, message=f"hello\n\n{trailer}")
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 400
    assert _remote_main_sha(tmp_path) == before


# --- the canonical path (check 3) -------------------------------------------


def test_a_path_with_a_dotdot_segment_is_non_canonical(env):
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    body = _deck_update_body(tmp_path, kb_repo)
    body["path"] = "projects/platform/../platform/decisions/0100-x.md"
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 404
    assert r.json()["error"] == "non-canonical"
    assert _remote_main_sha(tmp_path) == before


def test_an_absent_path_with_a_non_empty_base_is_not_found(env):
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    body = _deck_update_body(tmp_path, kb_repo)
    body["path"] = "projects/platform/decisions/9999-absent.md"
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 404
    assert r.json()["error"] == "not-found"
    assert _remote_main_sha(tmp_path) == before


def test_a_path_naming_a_directory_is_non_canonical(env):
    """security review round 3, blocking: `path` naming a directory tracked
    at the head of main (not a symlink — an ordinary tree entry) used to
    pass check 3 and reach `current_content_sha`'s `git cat-file blob`,
    which fails on a tree sha and raised an uncaught `RuntimeError` — a
    500 instead of the contract's 404 `non-canonical`. `proof` here is
    never parsed: check 3 refuses before check 4 reads it."""
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    body = _body(
        path="projects/platform/decisions", base_sha=EMPTY_SHA256,
        content=b"anything",
        proof=json.dumps({"proof": "deck-signature", "signed_at": _now_str(),
                         "signature": "AA==", "certificate": "unused"}))
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 404, r.json()
    assert r.json()["error"] == "non-canonical"
    assert _remote_main_sha(tmp_path) == before


# --- the proof (check 4) ----------------------------------------------------


def test_an_access_assertion_is_403_unsupported(env):
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    body = _deck_update_body(tmp_path, kb_repo)
    body["proof"] = "not.a.json.object"
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 403
    j = r.json()
    assert j["error"] == "proof-refused"
    assert j["reason"] == "unsupported"
    assert _remote_main_sha(tmp_path) == before


def test_a_malformed_proof_object_is_403_malformed(env):
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    body = _deck_update_body(tmp_path, kb_repo)
    body["proof"] = json.dumps({"proof": "deck-signature", "signed_at": "x"})
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 403
    assert r.json()["reason"] == "malformed"
    assert _remote_main_sha(tmp_path) == before


def test_a_signed_at_outside_the_window_is_403_window(env):
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    ca_cert, cert, key = _make_signer(tmp_path)
    (tmp_path / "verifier" / "root-ca.crt").write_text(ca_cert.read_text())
    base_sha = _head_content_sha(kb_repo)
    content = b"---\nid: platform/decisions/0100-x\nkind: decision\nproject: platform\ntitle: X\nstatus: current\n---\nv2\n"
    content_sha256 = hashlib.sha256(content).hexdigest()
    old = _now_str(_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=1))
    proof = _deck_proof(cert, key, document=DOC_PATH, base_sha=base_sha,
                        content_sha256=content_sha256, signed_at=old)
    body = _body(base_sha=base_sha, content=content, proof=proof)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 403
    assert r.json()["reason"] == "window"
    assert _remote_main_sha(tmp_path) == before


def test_a_certificate_that_does_not_chain_to_the_root_is_403_certificate(env):
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    # A real signer, but the configured root is a DIFFERENT CA than the one
    # that issued it.
    _, cert, key = _make_signer(tmp_path)
    other_ca, _ = tls_ca.make_ca(tmp_path, cn="other-root")
    (tmp_path / "verifier" / "root-ca.crt").write_text(other_ca.read_text())
    base_sha = _head_content_sha(kb_repo)
    content = b"---\nid: platform/decisions/0100-x\nkind: decision\nproject: platform\ntitle: X\nstatus: current\n---\nv2\n"
    content_sha256 = hashlib.sha256(content).hexdigest()
    proof = _deck_proof(cert, key, document=DOC_PATH, base_sha=base_sha,
                        content_sha256=content_sha256)
    body = _body(base_sha=base_sha, content=content, proof=proof)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 403
    assert r.json()["reason"] == "certificate"
    assert _remote_main_sha(tmp_path) == before


def test_a_non_signing_purpose_eku_is_403_certificate(env):
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    ca_cert, cert, key = _make_signer(tmp_path, ext_key_usage="critical,clientAuth")
    (tmp_path / "verifier" / "root-ca.crt").write_text(ca_cert.read_text())
    base_sha = _head_content_sha(kb_repo)
    content = b"---\nid: platform/decisions/0100-x\nkind: decision\nproject: platform\ntitle: X\nstatus: current\n---\nv2\n"
    content_sha256 = hashlib.sha256(content).hexdigest()
    proof = _deck_proof(cert, key, document=DOC_PATH, base_sha=base_sha,
                        content_sha256=content_sha256)
    body = _body(base_sha=base_sha, content=content, proof=proof)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 403
    assert r.json()["reason"] == "certificate"
    assert _remote_main_sha(tmp_path) == before


# --- the certificate verifies in process against the root's own public key,
# never through a `PATH`-resolved OpenSSL and its default trust store
# (security review round 1) -------------------------------------------------


def test_a_certificate_signed_by_a_different_ca_is_403_certificate(env):
    client, tmp_path, kb_repo = env
    configured_root_dir = tmp_path / "configured-root"
    configured_root_dir.mkdir()
    configured_ca, _ = tls_ca.make_ca(configured_root_dir, cn="configured-root")
    issuing_dir = tmp_path / "issuing-root"
    issuing_dir.mkdir()
    issuing_ca, issuing_key = tls_ca.make_ca(issuing_dir, cn="issuing-root")
    cert, key = tls_ca.make_cert(
        issuing_dir, "signer", issuing_ca, issuing_key,
        uri_names=("convivy://signer/macbook1",),
        email_names=("person@example.com",), subject_cn="person@example.com",
        ext_key_usage=f"critical,{SIGNING_OID_DOTTED}",
        key_usage="critical,digitalSignature")
    _assert_signing_certificate_refused(client, tmp_path, kb_repo, configured_ca, cert, key)


def test_a_certificate_whose_issuer_name_matches_the_root_but_is_signed_by_another_key_is_403_certificate(env):
    """An impostor CA sharing the configured root's exact subject name
    (`CN=test-root`) but signing with its own, different key —
    `_verify_signed_by_root` verifies the leaf's signature directly against
    the configured root's public key, so a matching issuer name alone is
    never enough."""
    client, tmp_path, kb_repo = env
    real_dir = tmp_path / "real-root"
    real_dir.mkdir()
    real_ca, _ = tls_ca.make_ca(real_dir, cn="test-root")
    imposter_dir = tmp_path / "imposter-root"
    imposter_dir.mkdir()
    imposter_ca, imposter_key = tls_ca.make_ca(imposter_dir, cn="test-root")
    cert, key = tls_ca.make_cert(
        imposter_dir, "signer", imposter_ca, imposter_key,
        uri_names=("convivy://signer/macbook1",),
        email_names=("person@example.com",), subject_cn="person@example.com",
        ext_key_usage=f"critical,{SIGNING_OID_DOTTED}",
        key_usage="critical,digitalSignature")
    _assert_signing_certificate_refused(client, tmp_path, kb_repo, real_ca, cert, key)


def test_a_root_certificate_with_a_non_ec_key_is_403_inputs(env):
    """review round 2: a configured root whose key `ec.ECDSA` cannot use at
    all is the Library's OWN verifier input failing, not the submitted
    certificate — §2.2's check-4 table reserves `inputs` for exactly this,
    and `certificate` names the submitted proof instead."""
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    rsa_root_dir = tmp_path / "rsa-root"
    rsa_root_dir.mkdir()
    rsa_root, _ = tls_ca.make_ca(rsa_root_dir, cn="test-root", key_algorithm="rsa")
    _, cert, key = _make_signer(tmp_path)
    (tmp_path / "verifier" / "root-ca.crt").write_text(rsa_root.read_text())
    base_sha = _head_content_sha(kb_repo)
    content = (b"---\nid: platform/decisions/0100-x\nkind: decision\n"
              b"project: platform\ntitle: X\nstatus: current\n---\nv2\n")
    content_sha256 = hashlib.sha256(content).hexdigest()
    proof = _deck_proof(cert, key, document=DOC_PATH, base_sha=base_sha,
                        content_sha256=content_sha256)
    body = _body(base_sha=base_sha, content=content, proof=proof)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 403, r.json()
    assert r.json()["reason"] == "inputs"
    assert _remote_main_sha(tmp_path) == before


# --- subjectAltName carries exactly two names and nothing else
# (review round 1, blocking) -------------------------------------------------


def test_a_san_with_a_dns_name_added_is_403_certificate(env):
    client, tmp_path, kb_repo = env
    ca_cert, cert, key = _make_signer(tmp_path, dns_names=("example.com",))
    _assert_signing_certificate_refused(client, tmp_path, kb_repo, ca_cert, cert, key)


def test_a_san_with_an_ip_address_added_is_403_certificate(env):
    client, tmp_path, kb_repo = env
    ca_cert, cert, key = _make_signer(tmp_path, ip_names=("127.0.0.1",))
    _assert_signing_certificate_refused(client, tmp_path, kb_repo, ca_cert, cert, key)


def test_a_san_with_a_second_rfc822_name_is_403_certificate(env):
    client, tmp_path, kb_repo = env
    ca_cert, cert, key = _make_signer(
        tmp_path, emails=("person@example.com", "second@example.com"))
    _assert_signing_certificate_refused(client, tmp_path, kb_repo, ca_cert, cert, key)


def test_a_san_with_a_second_uri_is_403_certificate(env):
    client, tmp_path, kb_repo = env
    ca_cert, cert, key = _make_signer(
        tmp_path, uris=("convivy://signer/macbook1", "convivy://signer/macbook2"))
    _assert_signing_certificate_refused(client, tmp_path, kb_repo, ca_cert, cert, key)


def test_a_uri_with_another_scheme_is_403_certificate(env):
    client, tmp_path, kb_repo = env
    ca_cert, cert, key = _make_signer(tmp_path, uri="https://signer/macbook1")
    _assert_signing_certificate_refused(client, tmp_path, kb_repo, ca_cert, cert, key)


# --- one negative test per signing-certificate rule
# (review round 1, non-blocking) ---------------------------------------------


def test_extended_key_usage_not_critical_is_403_certificate(env):
    client, tmp_path, kb_repo = env
    ca_cert, cert, key = _make_signer(tmp_path, ext_key_usage=SIGNING_OID_DOTTED)
    _assert_signing_certificate_refused(client, tmp_path, kb_repo, ca_cert, cert, key)


def test_extended_key_usage_with_an_extra_purpose_is_403_certificate(env):
    client, tmp_path, kb_repo = env
    ca_cert, cert, key = _make_signer(
        tmp_path, ext_key_usage=f"critical,{SIGNING_OID_DOTTED},clientAuth")
    _assert_signing_certificate_refused(client, tmp_path, kb_repo, ca_cert, cert, key)


def test_key_usage_not_critical_is_403_certificate(env):
    client, tmp_path, kb_repo = env
    ca_cert, cert, key = _make_signer(tmp_path, key_usage="digitalSignature")
    _assert_signing_certificate_refused(client, tmp_path, kb_repo, ca_cert, cert, key)


def test_key_usage_asserting_more_than_digital_signature_is_403_certificate(env):
    client, tmp_path, kb_repo = env
    ca_cert, cert, key = _make_signer(
        tmp_path, key_usage="critical,digitalSignature,keyEncipherment")
    _assert_signing_certificate_refused(client, tmp_path, kb_repo, ca_cert, cert, key)


def test_basic_constraints_ca_true_is_403_certificate(env):
    client, tmp_path, kb_repo = env
    ca_cert, cert, key = _make_signer(tmp_path, basic_constraints="critical,CA:TRUE")
    _assert_signing_certificate_refused(client, tmp_path, kb_repo, ca_cert, cert, key)


def test_a_non_p256_key_is_403_certificate(env):
    """Nothing but this rule stops an RSA-keyed certificate, otherwise
    shaped exactly like a valid signing certificate, from being admitted:
    `openssl dgst -verify` auto-detects the key algorithm and would have
    verified an RSA signature just as readily as an ECDSA one."""
    client, tmp_path, kb_repo = env
    ca_cert, cert, key = _make_signer(tmp_path, key_algorithm="rsa")
    _assert_signing_certificate_refused(client, tmp_path, kb_repo, ca_cert, cert, key)


# --- any exception reading the caller's certificate is 403 certificate,
# never a 500 (review round 2) -----------------------------------------------


def test_a_certificate_with_a_duplicate_extension_is_403_certificate(env):
    """`cryptography.x509.DuplicateExtension`, raised the first time
    `_signing_cert_rules` touches `cert.extensions`, must not reach the
    route as an unhandled exception — §2.2's own rule that every proof
    failure is 403 `proof-refused`, never a 500. The certificate below
    still verifies against the configured root and is reachable by
    anyone holding the `reference.person_save` credential with an
    arbitrary certificate PEM, so this is a real path and not a
    hypothetical."""
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    cert_dir = tmp_path / "dup-ext"
    cert_dir.mkdir()
    ca_cert, ca_key = tls_ca.make_ca(cert_dir, cn="test-root")
    cert, key = tls_ca.make_cert(
        cert_dir, "signer", ca_cert, ca_key,
        uri_names=("convivy://signer/macbook1",),
        email_names=("person@example.com",), subject_cn="person@example.com",
        ext_key_usage=f"critical,{SIGNING_OID_DOTTED}",
        key_usage="critical,digitalSignature")

    tampered_der = _cert_with_duplicate_san(cert, ca_key)
    tampered_cert = x509.load_der_x509_certificate(tampered_der)
    # The certificate this test built actually carries the duplicate the
    # finding names — not a hypothetical shape.
    with pytest.raises(x509.DuplicateExtension):
        list(tampered_cert.extensions)
    tampered_pem = cert_dir / "signer-dup.crt"
    tampered_pem.write_bytes(tampered_cert.public_bytes(serialization.Encoding.PEM))

    (tmp_path / "verifier" / "root-ca.crt").write_text(ca_cert.read_text())
    base_sha = _head_content_sha(kb_repo)
    content = (b"---\nid: platform/decisions/0100-x\nkind: decision\n"
              b"project: platform\ntitle: X\nstatus: current\n---\nv2\n")
    content_sha256 = hashlib.sha256(content).hexdigest()
    proof = _deck_proof(tampered_pem, key, document=DOC_PATH, base_sha=base_sha,
                        content_sha256=content_sha256)
    body = _body(base_sha=base_sha, content=content, proof=proof)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 403, r.json()
    assert r.json()["reason"] == "certificate"
    assert _remote_main_sha(tmp_path) == before


# --- the certificate's own validity period, against signed_at and against
# now, each in isolation (review round 1, non-blocking) ---------------------


def test_a_signed_at_before_the_certificates_not_before_is_403_certificate(env):
    client, tmp_path, kb_repo = env
    ca_cert, cert, key = _make_signer(tmp_path)
    (tmp_path / "verifier" / "root-ca.crt").write_text(ca_cert.read_text())
    not_before = x509.load_pem_x509_certificate(cert.read_text().encode()).not_valid_before_utc
    signed_at = not_before - _dt.timedelta(seconds=10)
    now = signed_at + _dt.timedelta(seconds=5)
    content_sha256 = hashlib.sha256(b"x").hexdigest()
    proof = json.loads(_deck_proof(
        cert, key, document=DOC_PATH, base_sha=EMPTY_SHA256,
        content_sha256=content_sha256, signed_at=_now_str(signed_at)))
    with pytest.raises(person_save.ProofRefused) as exc_info:
        person_save.verify_deck_signature(
            proof, document=DOC_PATH, base_sha=EMPTY_SHA256,
            content_sha256=content_sha256, now=now)
    assert exc_info.value.reason == "certificate"


def test_a_signed_at_after_the_certificates_not_after_is_403_certificate(env):
    client, tmp_path, kb_repo = env
    ca_cert, cert, key = _make_signer(tmp_path)
    (tmp_path / "verifier" / "root-ca.crt").write_text(ca_cert.read_text())
    not_after = x509.load_pem_x509_certificate(cert.read_text().encode()).not_valid_after_utc
    signed_at = not_after + _dt.timedelta(seconds=10)
    now = signed_at - _dt.timedelta(seconds=5)
    content_sha256 = hashlib.sha256(b"x").hexdigest()
    proof = json.loads(_deck_proof(
        cert, key, document=DOC_PATH, base_sha=EMPTY_SHA256,
        content_sha256=content_sha256, signed_at=_now_str(signed_at)))
    with pytest.raises(person_save.ProofRefused) as exc_info:
        person_save.verify_deck_signature(
            proof, document=DOC_PATH, base_sha=EMPTY_SHA256,
            content_sha256=content_sha256, now=now)
    assert exc_info.value.reason == "certificate"


def test_now_outside_the_certificates_validity_period_is_403_certificate(env):
    """`signed_at` sits exactly at `not_after` (inside the certificate's own
    validity period, so the `signed_at` check alone would pass) while `now`
    has moved just past it — the "the certificate is not valid now" check,
    in isolation from the `signed_at` check next to it."""
    client, tmp_path, kb_repo = env
    ca_cert, cert, key = _make_signer(tmp_path)
    (tmp_path / "verifier" / "root-ca.crt").write_text(ca_cert.read_text())
    not_after = x509.load_pem_x509_certificate(cert.read_text().encode()).not_valid_after_utc
    signed_at = not_after
    now = not_after + _dt.timedelta(seconds=10)
    content_sha256 = hashlib.sha256(b"x").hexdigest()
    proof = json.loads(_deck_proof(
        cert, key, document=DOC_PATH, base_sha=EMPTY_SHA256,
        content_sha256=content_sha256, signed_at=_now_str(signed_at)))
    with pytest.raises(person_save.ProofRefused) as exc_info:
        person_save.verify_deck_signature(
            proof, document=DOC_PATH, base_sha=EMPTY_SHA256,
            content_sha256=content_sha256, now=now)
    assert exc_info.value.reason == "certificate"


def test_an_unregistered_signing_certificate_is_403_not_active(env):
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    ca_cert, cert, key = _make_signer(tmp_path)
    (tmp_path / "verifier" / "root-ca.crt").write_text(ca_cert.read_text())
    # Deliberately never inserted into `signing_certificates`.
    base_sha = _head_content_sha(kb_repo)
    content = b"---\nid: platform/decisions/0100-x\nkind: decision\nproject: platform\ntitle: X\nstatus: current\n---\nv2\n"
    content_sha256 = hashlib.sha256(content).hexdigest()
    proof = _deck_proof(cert, key, document=DOC_PATH, base_sha=base_sha,
                        content_sha256=content_sha256)
    body = _body(base_sha=base_sha, content=content, proof=proof)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 403
    assert r.json()["reason"] == "not-active"
    assert _remote_main_sha(tmp_path) == before


def test_a_tampered_signature_is_403_signature(env):
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    body = _deck_update_body(tmp_path, kb_repo)
    proof = json.loads(body["proof"])
    proof["signature"] = base64.standard_b64encode(b"\x00" * 70).decode()
    body["proof"] = json.dumps(proof)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 403
    assert r.json()["reason"] == "signature"
    assert _remote_main_sha(tmp_path) == before


def test_missing_verifier_inputs_are_403_inputs(env):
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    body = _deck_update_body(tmp_path, kb_repo)
    (tmp_path / "verifier" / "root-ca.crt").unlink()
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 403
    assert r.json()["reason"] == "inputs"
    assert _remote_main_sha(tmp_path) == before


def test_a_malformed_orient_statement_key_is_403_inputs(env):
    """review round 2: the Library's own configured `orient_statement_key`
    failing to decode is `inputs` — the install's own verifier input —
    never `signature`, which §2.2's check-4 table reserves for the
    submitted proof's own signature."""
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    (tmp_path / "verifier" / "orient.json").write_text(json.dumps(
        {"orient_statement_key": "not-valid-base64!!",
         "persons": ["person@example.com"]}))
    dummy_key = tmp_path / "dummy.key"
    subprocess.run(["openssl", "ecparam", "-name", "prime256v1", "-genkey",
                    "-noout", "-out", str(dummy_key)], check=True,
                  capture_output=True)
    base_sha = _head_content_sha(kb_repo)
    content = (b"---\nid: platform/decisions/0100-x\nkind: decision\n"
              b"project: platform\ntitle: X\nstatus: current\n---\nv2\n")
    content_sha256 = hashlib.sha256(content).hexdigest()
    proof = _orient_proof(dummy_key, person="person@example.com", document=DOC_PATH,
                          base_sha=base_sha, content_sha256=content_sha256)
    body = _body(base_sha=base_sha, content=content, proof=proof)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 403, r.json()
    assert r.json()["reason"] == "inputs"
    assert _remote_main_sha(tmp_path) == before


def test_a_non_ec_orient_statement_key_is_403_inputs(env):
    """reviewer, round 3: a configured `orient_statement_key` that decodes
    fine but is the wrong key type (RSA here) is still the Library's OWN
    verifier input failing — `inputs`, not `signature` — the same shape
    `test_a_root_certificate_with_a_non_ec_key_is_403_inputs` already
    covers for the root. Before this fix, the mismatched key type reached
    `_verify_ecdsa`'s `.verify()` call, which raised a bare `TypeError`
    caught by `_verify_ecdsa`'s own generic handler and reported the
    default `reason="signature"` instead."""
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    rsa_key = tmp_path / "rsa.key"
    rsa_pub_der = tmp_path / "rsa_pub.der"
    subprocess.run(["openssl", "genrsa", "-out", str(rsa_key), "2048"],
                  check=True, capture_output=True)
    subprocess.run(["openssl", "rsa", "-in", str(rsa_key), "-pubout", "-outform",
                   "DER", "-out", str(rsa_pub_der)], check=True, capture_output=True)
    pub_b64 = base64.standard_b64encode(rsa_pub_der.read_bytes()).decode()
    (tmp_path / "verifier" / "orient.json").write_text(json.dumps(
        {"orient_statement_key": pub_b64, "persons": ["person@example.com"]}))
    dummy_key = tmp_path / "dummy.key"
    subprocess.run(["openssl", "ecparam", "-name", "prime256v1", "-genkey",
                    "-noout", "-out", str(dummy_key)], check=True,
                  capture_output=True)
    base_sha = _head_content_sha(kb_repo)
    content = (b"---\nid: platform/decisions/0100-x\nkind: decision\n"
              b"project: platform\ntitle: X\nstatus: current\n---\nv2\n")
    content_sha256 = hashlib.sha256(content).hexdigest()
    proof = _orient_proof(dummy_key, person="person@example.com", document=DOC_PATH,
                          base_sha=base_sha, content_sha256=content_sha256)
    body = _body(base_sha=base_sha, content=content, proof=proof)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 403, r.json()
    assert r.json()["reason"] == "inputs"
    assert _remote_main_sha(tmp_path) == before


def test_a_person_not_on_the_persons_list_is_403_person(env):
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    key, verifier = _orient_key_setup(tmp_path, person="allowed@example.com")
    (tmp_path / "verifier" / "orient.json").write_text(verifier.read_text())
    base_sha = _head_content_sha(kb_repo)
    content = b"---\nid: platform/decisions/0100-x\nkind: decision\nproject: platform\ntitle: X\nstatus: current\n---\nv2\n"
    content_sha256 = hashlib.sha256(content).hexdigest()
    proof = _orient_proof(key, person="someone-else@example.com", document=DOC_PATH,
                          base_sha=base_sha, content_sha256=content_sha256)
    body = _body(base_sha=base_sha, content=content, proof=proof,
                owner="someone-else@example.com")
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 403
    assert r.json()["reason"] == "person"
    assert _remote_main_sha(tmp_path) == before


# --- the checkout (check 5) --------------------------------------------------


def test_a_checkout_held_by_another_owner_is_409_held(env):
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    conn = sqlite3.connect(store.DB_PATH)
    conn.execute(
        "INSERT INTO reference_checkouts (id, doc_id, holder, taken_at, "
        "heartbeat_at) VALUES ('c1', ?, 'someone-else', "
        "datetime('now'), datetime('now'))", (DOC_ID,))
    conn.commit()
    conn.close()
    body = _deck_update_body(tmp_path, kb_repo)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 409
    assert r.json()["error"] == "held"
    assert r.json()["checkout"]["holder"] == "someone-else"
    assert _remote_main_sha(tmp_path) == before


def test_a_checkout_already_held_by_the_same_owner_is_not_a_conflict(env):
    client, tmp_path, kb_repo = env
    conn = sqlite3.connect(store.DB_PATH)
    conn.execute(
        "INSERT INTO reference_checkouts (id, doc_id, holder, taken_at, "
        "heartbeat_at) VALUES ('c1', ?, 'person@example.com', "
        "datetime('now'), datetime('now'))", (DOC_ID,))
    conn.commit()
    conn.close()
    body = _deck_update_body(tmp_path, kb_repo)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 200, r.json()
    # The pre-existing checkout is left alone — not released by this route.
    conn = sqlite3.connect(store.DB_PATH)
    row = conn.execute(
        "SELECT released_at FROM reference_checkouts WHERE id = 'c1'").fetchone()
    conn.close()
    assert row[0] is None


def test_an_owner_with_surrounding_whitespace_matches_its_own_checkout(env):
    """§4.1: "the checkout route normalises the holder it records the
    same way, so a label matches its holder whenever the two normalise
    alike." A leading space is not a control character, so only
    normalising `owner` the same way `_claim_owner` does (strip, then
    `store.clip` to `store.MAX_ACTOR`) — not just rejecting it — keeps it
    matching a checkout taken through the ordinary checkout route, whose
    holder is stored already stripped."""
    client, tmp_path, kb_repo = env
    conn = sqlite3.connect(store.DB_PATH)
    conn.execute(
        "INSERT INTO reference_checkouts (id, doc_id, holder, taken_at, "
        "heartbeat_at) VALUES ('c1', ?, 'person@example.com', "
        "datetime('now'), datetime('now'))", (DOC_ID,))
    conn.commit()
    conn.close()
    body = _deck_update_body(tmp_path, kb_repo, owner=" person@example.com")
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 200, r.json()
    # The pre-existing checkout is left alone — matched, not conflicted.
    conn = sqlite3.connect(store.DB_PATH)
    row = conn.execute(
        "SELECT released_at FROM reference_checkouts WHERE id = 'c1'").fetchone()
    conn.close()
    assert row[0] is None
    # The trailer carries the normalised owner, not the raw one with its
    # leading space.
    msg = _git(kb_repo, "log", "-1", "--format=%B", r.json()["commit_sha"]).stdout
    assert f"KB-Write: update {DOC_PATH} person person@example.com" in msg


def test_an_owner_longer_than_the_max_actor_length_is_clipped(env):
    """The same `store.clip(..., store.MAX_ACTOR)` `POST /reference/
    admission` and `_claim_owner` already apply."""
    client, tmp_path, kb_repo = env
    long_owner = "p" * (store.MAX_ACTOR + 50)
    body = _deck_update_body(tmp_path, kb_repo, owner=long_owner)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 200, r.json()
    msg = _git(kb_repo, "log", "-1", "--format=%B", r.json()["commit_sha"]).stdout
    assert f"person {long_owner[:store.MAX_ACTOR]}" in msg
    assert long_owner not in msg


def test_a_create_passes_without_a_checkout(env):
    """A brand new document, nothing checked out anywhere, succeeds — the
    create waiver in `reference_admission.evaluate`, reached because check
    5 finds no indexed document to check out at all."""
    client, tmp_path, kb_repo = env
    ca_cert, cert, key = _make_signer(tmp_path)
    (tmp_path / "verifier" / "root-ca.crt").write_text(ca_cert.read_text())
    import machine_identity
    conn = sqlite3.connect(store.DB_PATH)
    der = ssl.PEM_cert_to_DER_cert(cert.read_text())
    fp = machine_identity.sha256_der(der)
    conn.execute(
        "INSERT INTO signing_certificates (fingerprint_sha256, person, machine, "
        "not_after, issued_at) VALUES (?,?,?,?,?)",
        (fp, "person@example.com", "macbook1", "2099-01-01", "2026-01-01"))
    conn.commit()
    conn.close()

    path = "projects/platform/decisions/0200-new.md"
    content = (b"---\nid: platform/decisions/0200-new\nkind: decision\n"
              b"project: platform\ntitle: New\nstatus: current\n---\nbody\n")
    content_sha256 = hashlib.sha256(content).hexdigest()
    proof = _deck_proof(cert, key, document=path, base_sha=EMPTY_SHA256,
                        content_sha256=content_sha256)
    body = _body(path=path, base_sha=EMPTY_SHA256, content=content, proof=proof)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 200, r.json()
    assert r.json()["content_sha"] == content_sha256


# --- the base (check 6) ------------------------------------------------------


def test_a_stale_base_is_409(env):
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    body = _deck_update_body(tmp_path, kb_repo)
    body["base_sha"] = "a" * 64
    # Rebuild the proof against the WRONG base deliberately, so the proof
    # itself still verifies and the base check is what refuses.
    ca_cert, cert, key = _make_signer(tmp_path)
    (tmp_path / "verifier" / "root-ca.crt").write_text(ca_cert.read_text())
    import machine_identity
    conn = sqlite3.connect(store.DB_PATH)
    der = ssl.PEM_cert_to_DER_cert(cert.read_text())
    fp = machine_identity.sha256_der(der)
    conn.execute(
        "INSERT INTO signing_certificates (fingerprint_sha256, person, machine, "
        "not_after, issued_at) VALUES (?,?,?,?,?)",
        (fp, "person@example.com", "macbook1", "2099-01-01", "2026-01-01"))
    conn.commit()
    conn.close()
    content = base64.standard_b64decode(body["content_b64"])
    content_sha256 = hashlib.sha256(content).hexdigest()
    body["proof"] = _deck_proof(cert, key, document=DOC_PATH, base_sha="a" * 64,
                                content_sha256=content_sha256)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 409
    assert r.json()["error"] == "stale-base"
    assert r.json()["content_sha"] == _head_content_sha(kb_repo)
    assert _remote_main_sha(tmp_path) == before


# --- admission (check 7) -----------------------------------------------------


def test_invalid_frontmatter_is_422_policy(env):
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    ca_cert, cert, key = _make_signer(tmp_path)
    (tmp_path / "verifier" / "root-ca.crt").write_text(ca_cert.read_text())
    import machine_identity
    conn = sqlite3.connect(store.DB_PATH)
    der = ssl.PEM_cert_to_DER_cert(cert.read_text())
    fp = machine_identity.sha256_der(der)
    conn.execute(
        "INSERT INTO signing_certificates (fingerprint_sha256, person, machine, "
        "not_after, issued_at) VALUES (?,?,?,?,?)",
        (fp, "person@example.com", "macbook1", "2099-01-01", "2026-01-01"))
    conn.commit()
    conn.close()
    base_sha = _head_content_sha(kb_repo)
    # Missing required fields.
    content = b"---\nid: platform/decisions/0100-x\n---\nbody\n"
    content_sha256 = hashlib.sha256(content).hexdigest()
    proof = _deck_proof(cert, key, document=DOC_PATH, base_sha=base_sha,
                        content_sha256=content_sha256)
    body = _body(base_sha=base_sha, content=content, proof=proof)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 422
    assert r.json()["error"] == "policy"
    assert _remote_main_sha(tmp_path) == before


def test_frontmatter_that_does_not_parse_to_a_mapping_is_422(env):
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    ca_cert, cert, key = _make_signer(tmp_path)
    (tmp_path / "verifier" / "root-ca.crt").write_text(ca_cert.read_text())
    import machine_identity
    conn = sqlite3.connect(store.DB_PATH)
    der = ssl.PEM_cert_to_DER_cert(cert.read_text())
    fp = machine_identity.sha256_der(der)
    conn.execute(
        "INSERT INTO signing_certificates (fingerprint_sha256, person, machine, "
        "not_after, issued_at) VALUES (?,?,?,?,?)",
        (fp, "person@example.com", "macbook1", "2099-01-01", "2026-01-01"))
    conn.commit()
    conn.close()
    base_sha = _head_content_sha(kb_repo)
    content = b"---\n- just\n- a\n- list\n---\nbody\n"
    content_sha256 = hashlib.sha256(content).hexdigest()
    proof = _deck_proof(cert, key, document=DOC_PATH, base_sha=base_sha,
                        content_sha256=content_sha256)
    body = _body(base_sha=base_sha, content=content, proof=proof)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 422
    assert r.json()["error"] == "policy"
    assert _remote_main_sha(tmp_path) == before


# --- success: the commit, the push, and the signer route -------------------


def test_a_successful_deck_save_commits_pushes_and_verifies(env):
    client, tmp_path, kb_repo = env
    body = _deck_update_body(tmp_path, kb_repo)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 200, r.json()
    commit_sha = r.json()["commit_sha"]
    assert r.json()["content_sha"] == hashlib.sha256(
        base64.standard_b64decode(body["content_b64"])).hexdigest()

    # The push actually landed on the "remote".
    assert _remote_main_sha(tmp_path) == commit_sha

    # The trailers.
    msg = _git(kb_repo, "log", "-1", "--format=%B", commit_sha).stdout
    assert f"KB-Write: update {DOC_PATH} person person@example.com" in msg
    assert "KB-Person: person@example.com" in msg
    assert "KB-Person-Boundary: none" in msg

    # The commit verifies against the signer route's own line.
    signer = client.get("/reference/person-saves/signer", headers=_h(GRANTED))
    assert signer.status_code == 200
    line = signer.json()["allowed_signers"]
    assert line == person_save.allowed_signers_line()
    allowed = tmp_path / "allowed_signers"
    allowed.write_text(line + "\n")
    v = subprocess.run(
        ["git", "-c", f"gpg.ssh.allowedSignersFile={allowed}", "-C", str(kb_repo),
         "verify-commit", commit_sha], capture_output=True, text=True)
    assert v.returncode == 0, v.stderr


def test_an_unquoted_last_reviewed_date_is_admitted(env):
    """An install's first Deck-signed save was refused 422 "last_reviewed
    must be YYYY-MM-DD: datetime.date(2026, 10, 22)": the page's frontmatter
    carried `last_reviewed: 2026-10-22` unquoted, as most knowledge documents
    do, and `yaml.safe_load` turned it into a `date` that admission, which
    judges dates as strings, refused. The route's loader now leaves an
    untagged date as its string, so the save commits."""
    client, tmp_path, kb_repo = env
    body = _deck_update_body(tmp_path, kb_repo,
                             extra_frontmatter="last_reviewed: 2026-10-22\n")
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 200, r.json()
    assert _remote_main_sha(tmp_path) == r.json()["commit_sha"]


def test_parse_frontmatter_keeps_an_untagged_date_as_written():
    fm = person_save.parse_frontmatter(
        "---\nlast_reviewed: 2026-10-22\ncreated: 2026-10-22T10:00:00Z\n---\nx\n")
    assert fm == {"last_reviewed": "2026-10-22",
                  "created": "2026-10-22T10:00:00Z"}


def test_a_successful_orient_save(env):
    client, tmp_path, kb_repo = env
    key, verifier = _orient_key_setup(tmp_path)
    (tmp_path / "verifier" / "orient.json").write_text(verifier.read_text())
    base_sha = _head_content_sha(kb_repo)
    content = b"---\nid: platform/decisions/0100-x\nkind: decision\nproject: platform\ntitle: X\nstatus: current\n---\nvia orient\n"
    content_sha256 = hashlib.sha256(content).hexdigest()
    proof = _orient_proof(key, person="person@example.com", document=DOC_PATH,
                          base_sha=base_sha, content_sha256=content_sha256)
    body = _body(base_sha=base_sha, content=content, proof=proof)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 200, r.json()


# --- the route builds and pushes a person commit only in `person_save.
# KB_BARE_REPO`, its own bare repository, never in `reference.KB_REPO`,
# the shared checkout the knowledge index serves to every agent (library
# PR #361 revision; platform/contracts/library-protocol §2.2; platform/
# decisions/0104) ------------------------------------------------------------


def test_a_successful_save_never_touches_reference_kb_repo(env):
    """Before this fix, the route built and pushed against
    `reference.KB_REPO` directly — the shared checkout, not the Library's
    own bare repository. A successful save here writes its blob, tree and
    commit objects and advances `refs/remotes/origin/main` only in
    `kb_repo` (`person_save.KB_BARE_REPO`); `reference.KB_REPO`'s own
    decoy bare repository gains no object and moves no ref."""
    client, tmp_path, kb_repo = env
    reference_kb_repo = tmp_path / "reference_kb_repo.git"
    before_objects = _git(reference_kb_repo, "count-objects").stdout
    before_refs = _git(reference_kb_repo, "for-each-ref").stdout

    body = _deck_update_body(tmp_path, kb_repo)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 200, r.json()

    assert _git(reference_kb_repo, "count-objects").stdout == before_objects
    assert _git(reference_kb_repo, "for-each-ref").stdout == before_refs


def test_a_missing_kb_bare_repo_is_503_unavailable(env, monkeypatch):
    """`KB_BARE_REPO` the install has not placed (or has lost) refuses 503
    `unavailable` before the first git call this module would otherwise
    make against it — the route must never create or clone it itself, so
    nothing is pushed to the "remote" either."""
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    body = _deck_update_body(tmp_path, kb_repo)
    monkeypatch.setattr(person_save, "KB_BARE_REPO",
                        tmp_path / "no-such-kb-repo.git")
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 503, r.json()
    assert r.json()["error"] == "unavailable"
    assert _remote_main_sha(tmp_path) == before


def test_a_non_bare_kb_bare_repo_is_503_unavailable(env, monkeypatch):
    """A `KB_BARE_REPO` that exists but is an ordinary, non-bare checkout
    — not the `git clone --bare` the install places there — refuses the
    identical 503, never treated as usable."""
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    body = _deck_update_body(tmp_path, kb_repo)
    not_bare = tmp_path / "not-bare-kb-repo"
    _git(tmp_path, "init", "-q", "-b", "main", str(not_bare))
    monkeypatch.setattr(person_save, "KB_BARE_REPO", not_bare)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 503, r.json()
    assert r.json()["error"] == "unavailable"
    assert _remote_main_sha(tmp_path) == before


# --- the route fetches main before judging a save (an install's first
# Deck-signed save was refused 503 "the knowledge repository has no main
# yet" because the install's clone carried only refs/heads/main, and
# nothing had ever fetched refs/remotes/origin/main into it; even once
# present, a never-refreshed clone judges every save against a stale
# head) — platform/contracts/library-protocol §2.2 check 6: the base must
# equal the content_sha "at the head of main in the Library's own bare
# repository after a fetch" ---------------------------------------------


def test_a_clone_with_no_remote_tracking_ref_yet_is_fetched(env):
    """The install can leave `KB_BARE_REPO` with only `refs/heads/main`
    and no `refs/remotes/origin/main` at all — exactly what an install's
    first save hit, refused 503 "the knowledge repository has no main yet"
    before the route ever fetched. The route now fetches first, so a save
    against such a clone succeeds."""
    client, tmp_path, kb_repo = env
    _git(kb_repo, "update-ref", "-d", "refs/remotes/origin/main")
    assert person_save.show_ref_sha(kb_repo, person_save.ORIGIN_MAIN_REF) is None

    ca_cert, cert, key = _make_signer(tmp_path)
    (tmp_path / "verifier" / "root-ca.crt").write_text(ca_cert.read_text())
    import machine_identity
    conn = sqlite3.connect(store.DB_PATH)
    der = ssl.PEM_cert_to_DER_cert(cert.read_text())
    fp = machine_identity.sha256_der(der)
    conn.execute(
        "INSERT INTO signing_certificates (fingerprint_sha256, person, machine, "
        "not_after, issued_at) VALUES (?,?,?,?,?)",
        (fp, "person@example.com", "macbook1", "2099-01-01", "2026-01-01"))
    conn.commit()
    conn.close()

    local_head = person_save.show_ref_sha(kb_repo, "refs/heads/main")
    base_sha, _ = person_save.current_content_sha(kb_repo, local_head, DOC_PATH)
    content = (b"---\nid: platform/decisions/0100-x\nkind: decision\n"
              b"project: platform\ntitle: X\nstatus: current\n---\nvia fetch\n")
    content_sha256 = hashlib.sha256(content).hexdigest()
    proof = _deck_proof(cert, key, document=DOC_PATH, base_sha=base_sha,
                        content_sha256=content_sha256)
    body = _body(base_sha=base_sha, content=content, proof=proof)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 200, r.json()
    assert person_save.show_ref_sha(kb_repo, person_save.ORIGIN_MAIN_REF) is not None


def test_a_stale_remote_tracking_ref_is_refreshed_before_judging_the_base(env):
    """A save whose `base_sha` matches the remote's CURRENT main, posted
    while the Library's own clone's `refs/remotes/origin/main` is still
    behind it (a concurrent writer moved the remote directly, and nothing
    had refreshed this clone since) — judged against the fetched head,
    not the stale one, and succeeds rather than a false 409 `stale-base`."""
    client, tmp_path, kb_repo = env
    seed2 = tmp_path / "seed2"
    _git(tmp_path, "clone", "-q", str(tmp_path / "remote.git"), str(seed2))
    new_v2 = (b"---\nid: platform/decisions/0100-x\nkind: decision\n"
             b"project: platform\ntitle: X\nstatus: current\n---\n"
             b"body v2 from elsewhere\n")
    (seed2 / "projects" / "platform" / "decisions" / "0100-x.md").write_bytes(new_v2)
    _git(seed2, "add", "-A")
    _git(seed2, "commit", "-q", "-m", "concurrent", env=_COMMIT_ENV)
    _git(seed2, "push", "-q", "origin", "main")

    remote_head = _remote_main_sha(tmp_path)
    stale_local_head = person_save.show_ref_sha(kb_repo, person_save.ORIGIN_MAIN_REF)
    assert stale_local_head != remote_head

    ca_cert, cert, key = _make_signer(tmp_path)
    (tmp_path / "verifier" / "root-ca.crt").write_text(ca_cert.read_text())
    import machine_identity
    conn = sqlite3.connect(store.DB_PATH)
    der = ssl.PEM_cert_to_DER_cert(cert.read_text())
    fp = machine_identity.sha256_der(der)
    conn.execute(
        "INSERT INTO signing_certificates (fingerprint_sha256, person, machine, "
        "not_after, issued_at) VALUES (?,?,?,?,?)",
        (fp, "person@example.com", "macbook1", "2099-01-01", "2026-01-01"))
    conn.commit()
    conn.close()

    base_sha = hashlib.sha256(new_v2).hexdigest()
    content = (b"---\nid: platform/decisions/0100-x\nkind: decision\n"
              b"project: platform\ntitle: X\nstatus: current\n---\nbody v3\n")
    content_sha256 = hashlib.sha256(content).hexdigest()
    proof = _deck_proof(cert, key, document=DOC_PATH, base_sha=base_sha,
                        content_sha256=content_sha256)
    body = _body(base_sha=base_sha, content=content, proof=proof)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 200, r.json()
    assert _remote_main_sha(tmp_path) == r.json()["commit_sha"]


def test_a_fetch_failure_is_503_with_no_checkout_taken_and_nothing_pushed(
        env, monkeypatch):
    """`fetch_main` failing (stubbed here; a real failure would be a
    network error or a token the App could not mint) refuses 503
    `unavailable` before check 5's checkout is ever taken, and before
    anything is pushed — the fetch runs ahead of every other check."""
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    monkeypatch.setattr(person_save, "fetch_main", lambda root: False)
    body = _deck_update_body(tmp_path, kb_repo)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 503, r.json()
    assert r.json()["error"] == "unavailable"
    assert _remote_main_sha(tmp_path) == before
    conn = sqlite3.connect(store.DB_PATH)
    row = conn.execute(
        "SELECT released_at FROM reference_checkouts WHERE doc_id = ? "
        "ORDER BY taken_at DESC LIMIT 1", (DOC_ID,)).fetchone()
    conn.close()
    assert row is None


# --- the signer route --------------------------------------------------------


def test_signer_route_needs_reference_read(env):
    client, tmp_path, kb_repo = env
    r = client.get("/reference/person-saves/signer",
                   headers={protocol.HEADER: str(protocol.CURRENT)})
    assert r.status_code == 401


def test_signer_route_503s_with_no_key_configured(env):
    client, tmp_path, kb_repo = env
    (tmp_path / "verifier" / "sign-key.pub").unlink()
    r = client.get("/reference/person-saves/signer", headers=_h(AGENT))
    assert r.status_code == 503


# --- the push retry (up to three attempts, on a moved main) ----------------


def test_is_non_fast_forward_rejection_matches_a_real_rejection(tmp_path, monkeypatch):
    """Pins the regex against git's own wording for the EXACT invocation
    `person_save.push` makes (a bare commit sha refspec, `<sha>:refs/heads/
    main`) — which differs from the wording an ordinary branch push gets
    rejected with ("fetch first" rather than "non-fast-forward")."""
    verifier_dir = tmp_path / "verifier"
    verifier_dir.mkdir()
    _make_commit_signing_key(verifier_dir)
    monkeypatch.setattr(person_save, "COMMIT_SIGNING_KEY", verifier_dir / "sign-key")
    monkeypatch.setattr(person_save, "COMMIT_SIGNING_PUBKEY", verifier_dir / "sign-key.pub")
    monkeypatch.setattr(person_save, "_mint_installation_token",
                        lambda: "test-installation-token")

    remote = tmp_path / "remote.git"
    monkeypatch.setattr(person_save, "KNOWLEDGE_REMOTE_URL", str(remote))
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(remote)], check=True)
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    (seed / "f.txt").write_text("a")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "A", env=_COMMIT_ENV)
    _git(remote, "fetch", "-q", str(seed), "main:main")
    a_sha = _git(seed, "rev-parse", "HEAD").stdout.strip()

    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True)
    (other / "f.txt").write_text("b")
    _git(other, "add", "-A")
    _git(other, "commit", "-q", "-m", "B", env=_COMMIT_ENV)
    _git(other, "push", "origin", "main")

    kb_repo = tmp_path / "kb_repo.git"
    subprocess.run(["git", "clone", "--bare", "-q", str(remote), str(kb_repo)], check=True)
    _git(kb_repo, "update-ref", "refs/remotes/origin/main", a_sha)

    commit_sha = person_save.build_commit(
        kb_repo, parent=a_sha, path="f.txt", content=b"from-library\n",
        message="msg\n")
    ok, err = person_save.push(kb_repo, commit_sha)
    assert not ok
    assert person_save.is_non_fast_forward_rejection(err), err


def test_a_push_refused_for_a_moved_main_is_retried_and_lands(env, monkeypatch):
    """Another writer lands a commit on the remote between this route
    reading `head` and its first push attempt — the route fetches, redoes
    checks 6 and 7 against the new head, and succeeds on the second
    attempt, exactly as the contract's "up to three attempts" describes.
    """
    client, tmp_path, kb_repo = env
    body = _deck_update_body(tmp_path, kb_repo)

    original_build_commit = person_save.build_commit
    calls = {"n": 0}

    def racing_build_commit(root, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            # Simulate another writer landing a commit on the remote right
            # before this route's own first push, by advancing the
            # "remote" out from under it — done with `git fetch` into the
            # remote, never a push, so the protect-main guard this
            # worktree runs under is never in play.
            other = tmp_path / "other-writer"
            subprocess.run(["git", "clone", "-q", str(tmp_path / "remote.git"),
                           str(other)], check=True, capture_output=True)
            (other / "projects" / "platform" / "decisions" / "0999-race.md").write_text(
                "---\nid: platform/decisions/0999-race\nkind: decision\n"
                "project: platform\ntitle: Race\nstatus: current\n---\nrace\n")
            subprocess.run(["git", "-C", str(other), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(other), "-c", "user.email=t@t",
                           "-c", "user.name=t", "commit", "-q", "-m", "race"],
                          check=True)
            subprocess.run(["git", "-C", str(tmp_path / "remote.git"), "fetch", "-q",
                           str(other), "main:main"], check=True)
        return original_build_commit(root, **kwargs)

    monkeypatch.setattr(person_save, "build_commit", racing_build_commit)

    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 200, r.json()
    assert calls["n"] == 2
    assert _remote_main_sha(tmp_path) == r.json()["commit_sha"]
    # The raced-in commit is still there, as this one's parent.
    parents = _git(kb_repo, "log", "-1", "--format=%P", r.json()["commit_sha"]).stdout.split()
    assert len(parents) == 1


# --- the account boundary, read from the install record
# (convivy/knowledge#1240; platform/decisions/0104) --------------------------


def test_no_install_record_is_no_boundary(monkeypatch, tmp_path):
    """No file at `INSTALL_RECORD` at all is an ordinary single-account
    install — `False`, not a refusal."""
    monkeypatch.setattr(person_save, "INSTALL_RECORD", tmp_path / "absent.json")
    assert person_save.library_runs_in_its_own_account() is False


def test_an_install_record_with_no_library_account_key_is_no_boundary(monkeypatch, tmp_path):
    record = tmp_path / "install.json"
    record.write_text(json.dumps({"other_key": "x"}))
    monkeypatch.setattr(person_save, "INSTALL_RECORD", record)
    assert person_save.library_runs_in_its_own_account() is False


def test_a_library_account_matching_this_process_is_a_boundary(monkeypatch, tmp_path):
    me = pwd.getpwuid(os.getuid()).pw_name
    record = tmp_path / "install.json"
    record.write_text(json.dumps({"library_account": me}))
    monkeypatch.setattr(person_save, "INSTALL_RECORD", record)
    assert person_save.library_runs_in_its_own_account() is True


def test_an_unreadable_install_record_is_unavailable(monkeypatch, tmp_path):
    record = tmp_path / "install.json"
    record.write_text(json.dumps({"library_account": "x"}))
    record.chmod(0)
    monkeypatch.setattr(person_save, "INSTALL_RECORD", record)
    try:
        with pytest.raises(person_save.AccountBoundaryUnavailable):
            person_save.library_runs_in_its_own_account()
    finally:
        record.chmod(0o644)


def test_an_install_record_that_is_not_valid_json_is_unavailable(monkeypatch, tmp_path):
    record = tmp_path / "install.json"
    record.write_text("not json")
    monkeypatch.setattr(person_save, "INSTALL_RECORD", record)
    with pytest.raises(person_save.AccountBoundaryUnavailable):
        person_save.library_runs_in_its_own_account()


def test_an_install_record_that_is_not_a_json_object_is_unavailable(monkeypatch, tmp_path):
    record = tmp_path / "install.json"
    record.write_text(json.dumps(["library_account", "x"]))
    monkeypatch.setattr(person_save, "INSTALL_RECORD", record)
    with pytest.raises(person_save.AccountBoundaryUnavailable):
        person_save.library_runs_in_its_own_account()


def test_a_library_account_that_is_not_a_non_empty_string_is_unavailable(monkeypatch, tmp_path):
    record = tmp_path / "install.json"
    record.write_text(json.dumps({"library_account": ""}))
    monkeypatch.setattr(person_save, "INSTALL_RECORD", record)
    with pytest.raises(person_save.AccountBoundaryUnavailable):
        person_save.library_runs_in_its_own_account()


def test_a_library_account_naming_no_account_on_the_machine_is_unavailable(monkeypatch, tmp_path):
    record = tmp_path / "install.json"
    record.write_text(json.dumps({"library_account": "no-such-account-convivy-test"}))
    monkeypatch.setattr(person_save, "INSTALL_RECORD", record)
    with pytest.raises(person_save.AccountBoundaryUnavailable):
        person_save.library_runs_in_its_own_account()


def test_a_library_account_naming_a_different_account_is_unavailable(monkeypatch, tmp_path):
    other = "nobody"
    if pwd.getpwnam(other).pw_uid == os.getuid():
        pytest.skip("this process runs as 'nobody'")
    record = tmp_path / "install.json"
    record.write_text(json.dumps({"library_account": other}))
    monkeypatch.setattr(person_save, "INSTALL_RECORD", record)
    with pytest.raises(person_save.AccountBoundaryUnavailable):
        person_save.library_runs_in_its_own_account()


def test_an_account_boundary_refusal_leaves_no_commit_and_no_held_checkout(env, monkeypatch):
    """The install-record check runs after admission (check 7) and before
    the commit is built — a refusal releases check 5's own checkout
    exactly as any other refusal does, and builds, signs and pushes
    nothing."""
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)
    bad_record = tmp_path / "install.json"
    bad_record.write_text("not json")
    monkeypatch.setattr(person_save, "INSTALL_RECORD", bad_record)
    body = _deck_update_body(tmp_path, kb_repo)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 503, r.json()
    assert r.json()["error"] == "unavailable"
    assert str(bad_record) in r.json()["hint"]
    assert _remote_main_sha(tmp_path) == before
    conn = sqlite3.connect(store.DB_PATH)
    row = conn.execute(
        "SELECT released_at FROM reference_checkouts WHERE doc_id = ? "
        "ORDER BY taken_at DESC LIMIT 1", (DOC_ID,)).fetchone()
    conn.close()
    assert row is not None and row[0] is not None


# --- a missing, unreadable or malformed commit-signing key or GitHub App
# credential is 503, never a fall back to an unsigned commit or an
# unauthenticated push (security review round 3, blocking; library PR #361
# revision — PUSH_KEY replaced by GITHUB_APP_KEY/GITHUB_APP_CONFIG) --------


def _assert_credentials_refused(client, tmp_path, kb_repo) -> None:
    """Post an ordinary deck-signed save and assert it is refused 503
    `unavailable`, with the remote's `main` unmoved and check 5's checkout
    released rather than left held — the shape a missing or malformed
    commit-signing key asserts, since `check_app_credentials` passes and
    the route reaches checkout before `check_commit_credentials` catches
    the signing key afterwards."""
    before = _remote_main_sha(tmp_path)
    body = _deck_update_body(tmp_path, kb_repo)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 503, r.json()
    assert r.json()["error"] == "unavailable"
    assert _remote_main_sha(tmp_path) == before
    conn = sqlite3.connect(store.DB_PATH)
    row = conn.execute(
        "SELECT released_at FROM reference_checkouts WHERE doc_id = ? "
        "ORDER BY taken_at DESC LIMIT 1", (DOC_ID,)).fetchone()
    conn.close()
    assert row is not None and row[0] is not None


def _assert_app_credentials_refused(client, tmp_path, kb_repo) -> None:
    """Post an ordinary deck-signed save and assert it is refused 503
    `unavailable`, with the remote's `main` unmoved and NO checkout ever
    taken — the shape every missing or malformed GitHub App credential
    test below asserts, since `fetch_main` needs that credential to mint
    a token and the route now checks it, and fetches, before check 5's
    checkout runs at all."""
    before = _remote_main_sha(tmp_path)
    body = _deck_update_body(tmp_path, kb_repo)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 503, r.json()
    assert r.json()["error"] == "unavailable"
    assert _remote_main_sha(tmp_path) == before
    conn = sqlite3.connect(store.DB_PATH)
    row = conn.execute(
        "SELECT released_at FROM reference_checkouts WHERE doc_id = ? "
        "ORDER BY taken_at DESC LIMIT 1", (DOC_ID,)).fetchone()
    conn.close()
    assert row is None


@pytest.mark.parametrize("fixture_name", ["sign-key", "sign-key.pub"])
def test_a_missing_commit_signing_credential_is_503_with_no_commit_and_no_held_checkout(
        env, fixture_name):
    """Before this fix, an absent `COMMIT_SIGNING_KEY`/`COMMIT_SIGNING_PUBKEY`
    made `build_commit` silently return an UNSIGNED commit, rather than
    the 503 `unavailable` the contract requires for a missing credential.
    Each file is checked, and its absence refuses before any commit is
    built, after check 5's checkout has been taken and released."""
    client, tmp_path, kb_repo = env
    (tmp_path / "verifier" / fixture_name).unlink()
    _assert_credentials_refused(client, tmp_path, kb_repo)


@pytest.mark.parametrize("fixture_name", ["github-app.pem", "github-app.json"])
def test_a_missing_github_app_credential_is_503_before_any_checkout(
        env, fixture_name):
    """An absent `GITHUB_APP_KEY`/`GITHUB_APP_CONFIG` would otherwise reach
    `fetch_main` with nothing to mint a token from — a fail-open shape
    rather than the 503 `unavailable` the contract requires for a missing
    credential. `check_app_credentials` catches it before the route's
    first fetch, so no checkout is ever taken."""
    client, tmp_path, kb_repo = env
    (tmp_path / "verifier" / fixture_name).unlink()
    _assert_app_credentials_refused(client, tmp_path, kb_repo)


def test_a_github_app_key_that_is_not_pem_is_503(env):
    client, tmp_path, kb_repo = env
    (tmp_path / "verifier" / "github-app.pem").write_text("not a pem key\n")
    _assert_app_credentials_refused(client, tmp_path, kb_repo)


def test_a_github_app_key_that_is_ec_not_rsa_is_503(env):
    """A key that loads fine as PEM but is the wrong algorithm — still the
    Library's own configured input failing, matching `_app_credentials`'s
    own `isinstance(key, rsa.RSAPrivateKey)` check."""
    client, tmp_path, kb_repo = env
    ec_key = ec.generate_private_key(ec.SECP256R1())
    pem = ec_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption())
    (tmp_path / "verifier" / "github-app.pem").write_bytes(pem)
    _assert_app_credentials_refused(client, tmp_path, kb_repo)


@pytest.mark.parametrize("config", [
    "not json",
    json.dumps(["app_id", "installation_id"]),
    json.dumps({"app_id": 1}),
    json.dumps({"installation_id": 1}),
    json.dumps({"app_id": "1", "installation_id": 1}),
    json.dumps({"app_id": 1, "installation_id": "1"}),
    json.dumps({"app_id": 0, "installation_id": 1}),
    json.dumps({"app_id": 1, "installation_id": -5}),
    json.dumps({"app_id": True, "installation_id": 1}),
])
def test_a_malformed_github_app_config_is_503(env, config):
    client, tmp_path, kb_repo = env
    (tmp_path / "verifier" / "github-app.json").write_text(config)
    _assert_app_credentials_refused(client, tmp_path, kb_repo)


def test_a_mint_failure_is_503_with_nothing_pushed(env, monkeypatch):
    """The installation-token request itself failing (here, a transport
    error `urlopen` raises) is 503 `unavailable` with nothing pushed — the
    same shape as any other push failure that is not a non-fast-forward
    rejection, and distinct from a missing/malformed credential: the
    commit-credential files here are all real and valid."""
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)

    def failing_urlopen(request, timeout=None):
        raise person_save.urllib.error.URLError("no network in this test")

    monkeypatch.setattr(person_save.urllib.request, "urlopen", failing_urlopen)
    body = _deck_update_body(tmp_path, kb_repo)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 503, r.json()
    assert r.json()["error"] == "unavailable"
    assert _remote_main_sha(tmp_path) == before


def test_a_non_201_mint_response_is_503_with_nothing_pushed(env, monkeypatch):
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)

    class _Rejected(_FakeInstallationTokenResponse):
        status = 403

    monkeypatch.setattr(
        person_save.urllib.request, "urlopen",
        lambda request, timeout=None: _Rejected())
    body = _deck_update_body(tmp_path, kb_repo)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 503, r.json()
    assert r.json()["error"] == "unavailable"
    assert _remote_main_sha(tmp_path) == before


def test_a_mint_response_without_a_token_is_503_with_nothing_pushed(env, monkeypatch):
    client, tmp_path, kb_repo = env
    before = _remote_main_sha(tmp_path)

    class _NoToken:
        status = 201

        def read(self):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

    monkeypatch.setattr(
        person_save.urllib.request, "urlopen",
        lambda request, timeout=None: _NoToken())
    body = _deck_update_body(tmp_path, kb_repo)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 503, r.json()
    assert r.json()["error"] == "unavailable"
    assert _remote_main_sha(tmp_path) == before


# --- the installation-token mint itself: the request it sends, the JWT it
# signs, and the token's own path to git (library PR #361 revision) --------


def test_mint_request_asks_for_exactly_contents_write_on_knowledge(env, monkeypatch):
    client, tmp_path, kb_repo = env
    _make_github_app_credentials(
        tmp_path / "verifier", app_id=55, installation_id=77)
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["method"] = request.get_method()
        captured["url"] = request.full_url
        captured["headers"] = {k.lower(): v for k, v in request.header_items()}
        captured["body"] = json.loads(request.data)
        return _FakeInstallationTokenResponse()

    monkeypatch.setattr(person_save.urllib.request, "urlopen", fake_urlopen)
    body = _deck_update_body(tmp_path, kb_repo)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 200, r.json()
    assert captured["method"] == "POST"
    assert captured["url"] == (
        "https://api.github.com/app/installations/77/access_tokens")
    assert captured["body"] == {
        "repositories": ["knowledge"], "permissions": {"contents": "write"}}
    assert set(captured["headers"]) == {"authorization", "accept", "user-agent"}
    assert captured["headers"]["authorization"].startswith("Bearer ")


def _decode_jwt_part(part: str) -> bytes:
    padded = part + "=" * (-len(part) % 4)
    return base64.urlsafe_b64decode(padded)


def test_the_jwt_verifies_against_the_throwaway_key_with_the_right_iss_and_exp(
        env, monkeypatch):
    client, tmp_path, kb_repo = env
    key = _make_github_app_credentials(
        tmp_path / "verifier", app_id=4242, installation_id=99)
    public_key = key.public_key()
    captured = {}

    def fake_urlopen(request, timeout=None):
        headers = {k.lower(): v for k, v in request.header_items()}
        captured["jwt"] = headers["authorization"].split(" ", 1)[1]
        return _FakeInstallationTokenResponse()

    monkeypatch.setattr(person_save.urllib.request, "urlopen", fake_urlopen)
    body = _deck_update_body(tmp_path, kb_repo)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 200, r.json()

    header_b64, payload_b64, sig_b64 = captured["jwt"].split(".")
    header = json.loads(_decode_jwt_part(header_b64))
    payload = json.loads(_decode_jwt_part(payload_b64))
    signature = _decode_jwt_part(sig_b64)
    assert header == {"alg": "RS256", "typ": "JWT"}
    assert payload["iss"] == 4242
    assert 0 < payload["exp"] - payload["iat"] <= 600
    public_key.verify(
        signature, f"{header_b64}.{payload_b64}".encode("ascii"),
        padding.PKCS1v15(), hashes.SHA256())


def test_the_token_never_appears_in_the_push_subprocess_argv(env, monkeypatch):
    """The minted token reaches git only through the `GIT_ASKPASS`
    helper's own environment variable — never this process's argv. This
    pins that property directly, by recording every `subprocess.run` argv
    this module makes for the request and asserting the token string is
    in none of them."""
    client, tmp_path, kb_repo = env
    secret_token = "super-secret-installation-token-should-never-appear"
    monkeypatch.setattr(
        person_save.urllib.request, "urlopen",
        lambda request, timeout=None: _FakeInstallationTokenResponse(secret_token))

    captured_argvs: list[list[str]] = []
    original_run = subprocess.run

    def recording_run(args, **kwargs):
        captured_argvs.append(list(args))
        return original_run(args, **kwargs)

    monkeypatch.setattr(person_save.subprocess, "run", recording_run)

    body = _deck_update_body(tmp_path, kb_repo)
    r = client.post("/reference/person-saves", headers=_h(GRANTED), json=body)
    assert r.status_code == 200, r.json()
    assert captured_argvs
    for argv in captured_argvs:
        assert secret_token not in argv
        assert all(secret_token not in part for part in argv)


def test_the_askpass_script_prints_the_token(tmp_path):
    """`_write_askpass_script`'s own wrapper, invoked exactly as
    `GIT_ASKPASS` would, prints the token from `ASKPASS_TOKEN_ENV` and
    nothing else — the mechanism `_run_with_token` relies on to hand git
    a token without an argv, a URL, or this process's own environment."""
    script = person_save._write_askpass_script(tmp_path)
    result = subprocess.run(
        [str(script)], capture_output=True, text=True,
        env={**os.environ, person_save.ASKPASS_TOKEN_ENV: "the-token-value"})
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "the-token-value"


# --- the verifier's inputs never come from $HOME or the environment --------


def test_the_account_home_never_reads_home_or_the_environment(monkeypatch, tmp_path):
    import pwd
    real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    monkeypatch.setenv("HOME", str(tmp_path / "not-the-real-home"))
    monkeypatch.setenv("LIBRARY_PERSON_SAVE_DIR", str(tmp_path / "also-not-it"))
    assert person_save._account_home() == real_home
    assert person_save.ROOT_CA == real_home / ".library" / "person-save" / "root-ca.crt"
