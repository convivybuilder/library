"""Verifying, committing and pushing a person-signed knowledge save inside
the Library's own account.

platform/contracts/library-protocol §2.2 ("The Library verifies, commits
and pushes a person save"), carrying out platform/decisions/0104. `POST
/reference/person-saves` (`app.py`) is the one caller; this module holds
the verification, the git mechanics and the account-boundary question, so
the route itself stays a thin sequence of the checks the contract orders.

**The signature never passes through this module unverified.** Every
function that takes a `proof` string either returns the verified person's
email or raises `ProofRefused` naming one of the contract's fixed reasons
— `malformed`, `unsupported`, `window`, `certificate`, `not-active`,
`person`, `signature`, `inputs` — never proof text.

**Every signature and every certificate here is checked with the
`cryptography` package, in process.** A certificate's own signature is
verified directly against the Library root's public key
(`ec.EllipticCurvePublicKey.verify`), never through OpenSSL's `verify(1)`,
which also consults its process's default trust store unless told not to
and whose exact flags and behaviour vary by build — this module takes
neither risk. A save's signature is `ec.ECDSA(hashes.SHA256())` over the
envelope, matching this module's own docstring above. `machine_identity.py`
keeps its own dependency-free DER walk for the machine-certificate path,
which this module does not touch; only the signing-certificate path uses
`cryptography`. Every git operation is a subprocess call against
`KB_BARE_REPO`, the Library's own bare repository — never `reference.
KB_REPO`, the shared checkout the knowledge index serves to every agent,
and never a worktree, since a bare repository is all an account with no
checked-out tree needs for a plumbing-level commit.

**The verifier's inputs, the commit-signing key and the GitHub App
credentials all live under the running account's own home**, found with
`pwd.getpwuid(os.getuid()).pw_dir` and never through `$HOME` or any
environment variable or flag — decision 0104's own requirement, so that a
process running as some other account cannot steer this module at another
copy by setting a variable. A test points at fixtures by monkeypatching the
module-level path constants below, never by setting the environment.

**The route pushes and fetches as the `convivy-library` GitHub App, never
over SSH.** `knowledge`'s `main` is protected by a ruleset whose bypass
list holds only the organisation admin role and this App; a deploy key
cannot be named there individually, so this module mints a short-lived
installation token per push and per fetch (`_mint_installation_token`,
signing its own RS256 JWT with the `cryptography` package already pinned)
rather than authenticating with a key on disk. The token reaches git only
through a `GIT_ASKPASS` helper's own environment, set on that one git
subprocess alone — never this process's own environment, an argv, or a
URL — and is never logged, printed, returned or put in an exception
message.
"""
from __future__ import annotations

import base64
import binascii
import datetime as _dt
import hashlib
import json
import os
import pwd
import re
import shlex
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

import yaml
from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.x509.oid import ExtensionOID

import machine_identity
import signing_registry

GIT_TIMEOUT_SECONDS = 30
GIT_PUSH_TIMEOUT_SECONDS = 60

# The ref this module reads and advances in `KB_BARE_REPO` — the same ref
# name `reference_sync.py` fetches into and `merge_admission.py` reads
# from in `reference.KB_REPO`, the separate, shared checkout.
ORIGIN_MAIN_REF = "refs/remotes/origin/main"

EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


def _account_home() -> Path:
    """The running account's own home — `pwd.getpwuid(os.getuid()).pw_dir`,
    never `Path.home()` (which reads `$HOME`, an environment variable) and
    never a function of any flag. Decision 0104: "the verifier's inputs
    live in the Library's account, in files the install places there ...
    no environment variable or flag points the Library at any other
    copy." A function, not a constant computed once at import, so a test
    can call it again after changing the effective uid — matching
    `identity.resolve_tokens`'s own reason for being a function."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


# Every path below is read ONCE, at import, the same way `identity.TOKENS`
# and `mtls.TLS_CA` are — a test replaces the module attribute directly
# (`monkeypatch.setattr(person_save, "ROOT_CA", ...)`), never the
# environment, since nothing here ever consults one.
_VERIFIER_DIR = _account_home() / ".library" / "person-save"

# The root certificate a Deck signing certificate must chain to — this
# route's OWN copy, distinct from `mtls.TLS_CA`
# (`~/.library/tls/ca.crt`), which decision 0104 names as an operator-
# account file this route does not read.
ROOT_CA = _VERIFIER_DIR / "root-ca.crt"

# Orient's statement public key and the `persons` list this route may
# record a save for — this route's OWN copy, distinct from `kb apply`'s
# `~/.config/convivy/kb-verifier.json`, which decision 0104 names as an
# operator-account file this route does not read. Same two keys that file
# carries: `orient_statement_key` (standard base64 of the key's DER
# `SubjectPublicKeyInfo`) and `persons` (a list of emails, compared in
# lower case).
ORIENT_VERIFIER = _VERIFIER_DIR / "orient-statement-key.json"

# The SSH ed25519 key this process signs every person commit with, and its
# public half — named apart (private has no suffix, public carries `.pub`)
# so `user.signingkey=<COMMIT_SIGNING_PUBKEY>` lets `ssh-keygen -Y sign`
# find the matching private key beside it, the shape `ssh-keygen` itself
# expects. `GET /reference/person-saves/signer` serves the public half as
# one allowed-signers line.
COMMIT_SIGNING_KEY = _VERIFIER_DIR / "commit-signing-key"
COMMIT_SIGNING_PUBKEY = _VERIFIER_DIR / "commit-signing-key.pub"

# The `convivy-library` GitHub App's own RSA private key, PEM-encoded —
# install-placed, like every other verifier input above, never read from an
# environment variable or flag. This process signs a short-lived JWT with
# it (never the key itself) to mint an installation token; the key never
# reaches git or leaves this process.
GITHUB_APP_KEY = _VERIFIER_DIR / "github-app.pem"

# The App's own identity: a JSON object with integer `app_id` and
# `installation_id` — the two values the installation-token mint endpoint
# needs beyond the signed JWT.
GITHUB_APP_CONFIG = _VERIFIER_DIR / "github-app.json"

# `knowledge`'s ruleset admits only the organisation admin role and this
# App in its bypass list; a deploy key cannot be named there individually.
# `push`/`fetch_main` reach it as this literal URL, given explicitly as the
# remote argument rather than a configured `origin`, so a misconfigured
# origin in `KB_BARE_REPO` can never redirect the push. A test monkeypatches
# this constant to a local bare repository.
KNOWLEDGE_REMOTE_URL = "https://github.com/convivy/knowledge.git"

GITHUB_APP_TOKEN_TIMEOUT_SECONDS = 15

# GitHub's own installation-token JWT rules: `iat` may be up to a few
# minutes in the past (clock skew tolerance) and `exp` at most 10 minutes
# ahead of `iat`. 60 seconds back and 9 minutes ahead leave margin on both
# ends.
JWT_IAT_SKEW_SECONDS = 60
JWT_EXP_SECONDS = 9 * 60

# The environment variable the `GIT_ASKPASS` helper reads the minted token
# from — set only on the one git subprocess that needs it, never this
# process's own `os.environ`.
ASKPASS_TOKEN_ENV = "LIBRARY_PERSON_SAVE_ASKPASS_TOKEN"
ASKPASS_ARG = "--git-askpass"

# The Library's own bare clone of the knowledge repository, with `origin`
# set to `git@github.com:convivy/knowledge.git` — the install places it
# here, a `git clone --bare` under this same account-home directory as
# every other verifier input above, and this module only ever reads and
# writes refs inside it. Never `reference.KB_REPO`, the shared checkout
# the knowledge index serves to every agent and that `kb sync` pulls into:
# platform/contracts/library-protocol §2.2 and platform/decisions/0104 both
# require the Library to build and push a person commit in its own bare
# repository, never that shared tree. Resolved off the account's own home,
# never an environment variable or flag, matching every input above.
KB_BARE_REPO = _VERIFIER_DIR / "knowledge.git"

# id-kp-signing, 2.25.332679538808142797592760871621889796493 — the one
# `extendedKeyUsage` purpose a signing certificate may carry
# (platform/contracts/library-protocol §2.2). The UUID arc needs no
# registration; `tests/test_machine_identity_gate.py`'s own
# `SIGNING_OID_DER` (the same OID's DER content bytes), pinned against the
# identical literal the root-ca tool mints, is this constant's second
# witness.
SIGNING_PURPOSE_OID = x509.ObjectIdentifier(
    "2.25.332679538808142797592760871621889796493")

SIGNER_URI_PREFIX = "convivy://signer/"
# 1 to 64 lowercase letters, digits or hyphens, starting with a letter or
# digit — the machine-name rule the contract's signing-certificate section
# states, the same shape §2.1's `convivy://machine/` name follows.
MACHINE_NAME_RE = re.compile(r"\A[a-z0-9][a-z0-9-]{0,63}\Z")

# The replay window both proofs share: up to 300 seconds before the check
# and up to 60 seconds of forward clock skew.
WINDOW_BEFORE = _dt.timedelta(seconds=300)
WINDOW_AFTER = _dt.timedelta(seconds=60)

SIGNED_AT_RE = re.compile(r"\A\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")


class ProofRefused(Exception):
    """A signed proof could not be verified — a person-save proof's own
    reasons (`malformed`, `unsupported`, `window`, `certificate`,
    `not-active`, `person`, `signature`, `inputs`), or, raised the same
    way by `item_act.verify`, an item-act proof's (those eight minus
    `unsupported`/`person`, plus `mismatch`) — never proof text, matching
    the contract's own "a fixed reason, never proof text" rule. `detail`
    is for the service log only. `fields` carries the one extra response
    field a refusal needs (`certificate_status` on `not-active`); empty
    for every other reason, and for a person save, which never surfaces
    one today."""

    def __init__(self, reason: str, detail: str = "", *,
                fields: dict | None = None):
        self.reason = reason
        self.detail = detail
        self.fields = fields or {}
        super().__init__(f"{reason}: {detail}" if detail else reason)


# ---------------------------------------------------------------------------
# The account boundary — platform/decisions/0104's `KB-Person-Boundary`
# ---------------------------------------------------------------------------

# The install record shipwright/specs/library-account-reads-and-runs places
# at this fixed path — a module constant a test monkeypatches, never read
# through an environment variable or flag, matching every other verifier
# input this module resolves off the account's own home rather than $HOME.
INSTALL_RECORD = Path("/opt/builder/install.json")


class AccountBoundaryUnavailable(Exception):
    """`library_runs_in_its_own_account` could not settle the account
    boundary from `INSTALL_RECORD` — the file exists but is unreadable,
    does not parse to a JSON object, or names a `library_account` that
    does not describe this process's own account. `detail` names the
    install record and is both the service log line and the 503 `hint`;
    the route never builds, signs or pushes a commit on this path."""

    def __init__(self, detail: str):
        self.detail = detail
        super().__init__(detail)


def library_runs_in_its_own_account() -> bool:
    """Whether THIS install set up a Library service account distinct from
    the one every agent runs as — decision 0104's single-account/two-or-
    three-account distinction for the `KB-Person-Boundary` trailer, read
    from the install record shipwright/specs/library-account-reads-and-runs
    places at `INSTALL_RECORD`.

    **No file, or a file with no `library_account` key, is an ordinary
    single-account install**: returns `False`, the conservative "boundary
    not yet claimed" answer decision 0104 asks for. **A `library_account`
    naming the account this process actually runs as** (`pwd.getpwnam`
    resolves it, and its uid is `os.getuid()`) **is a real boundary**:
    returns `True`. Anything else — the file present but unreadable for
    some reason other than not existing, content that is not a JSON
    object, a `library_account` that is not a non-empty string, one naming
    no account on the machine, or one naming an account other than the
    one this process runs as — is an install record the Library cannot
    trust to answer either way, so it raises `AccountBoundaryUnavailable`
    rather than guess: guessing `True` on an install this function cannot
    actually verify is isolated would let an uncertain case claim an
    isolation the audit and Deck then both trust, and guessing `False`
    would equally misreport a real boundary as none.
    """
    try:
        raw = INSTALL_RECORD.read_text()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise AccountBoundaryUnavailable(
            f"{INSTALL_RECORD} is unreadable: {exc}") from None
    try:
        data = json.loads(raw)
    except ValueError:
        raise AccountBoundaryUnavailable(
            f"{INSTALL_RECORD} does not parse to a JSON object") from None
    if not isinstance(data, dict):
        raise AccountBoundaryUnavailable(
            f"{INSTALL_RECORD} does not parse to a JSON object")
    if "library_account" not in data:
        return False
    account = data.get("library_account")
    if not isinstance(account, str) or not account:
        raise AccountBoundaryUnavailable(
            f"{INSTALL_RECORD}'s library_account is not a non-empty string")
    try:
        entry = pwd.getpwnam(account)
    except KeyError:
        raise AccountBoundaryUnavailable(
            f"{INSTALL_RECORD} names {account!r}, which has no account on "
            f"this machine") from None
    if entry.pw_uid != os.getuid():
        raise AccountBoundaryUnavailable(
            f"{INSTALL_RECORD} names {account!r}, which this process is "
            f"not running as")
    return True


def _boundary_trailer(boundary: bool) -> str | None:
    """`KB-Person-Boundary: none` when `boundary` is `False` (a single-
    account install, or one that has not yet recorded the dedicated
    account `library_runs_in_its_own_account` would otherwise find), or
    `None` on a two-or-three-account install."""
    return None if boundary else "KB-Person-Boundary: none"


class CommitCredentialsUnavailable(Exception):
    """One of `COMMIT_SIGNING_KEY`, `COMMIT_SIGNING_PUBKEY`, `GITHUB_APP_KEY`
    or `GITHUB_APP_CONFIG` is absent, unreadable or malformed. `detail`
    names which Library input, never its contents — the route's 503 `hint`
    and the service log line. §2.2: "the Library signs every person
    commit" and "a missing credential is 503 unavailable", so
    `check_commit_credentials` is called before a commit is built, never
    left to `build_commit`/`push`/`fetch_main` degrading to an unsigned
    commit or an unauthenticated push."""

    def __init__(self, detail: str):
        self.detail = detail
        super().__init__(detail)


class TokenMintFailed(Exception):
    """An installation token could not be minted — a network failure, a
    non-201 response, or a response body carrying no `token`. Raised only
    by `_mint_installation_token`, and caught by `push`/`fetch_main`
    themselves; `detail` never carries the token, the JWT, or the response
    body, only what kind of failure it was."""

    def __init__(self, detail: str):
        self.detail = detail
        super().__init__(detail)


def _is_readable_file(path: Path) -> bool:
    try:
        with path.open("rb"):
            return True
    except OSError:
        return False


class KnowledgeRepoUnavailable(Exception):
    """`KB_BARE_REPO` is missing or is not a bare git repository. The
    install places it there as a `git clone --bare` of the knowledge
    repository; this module and the route never create or clone it
    themselves, so a missing or malformed one is 503 `unavailable`,
    never a checkout. `detail` names the Library's knowledge repository
    only, never a path's contents — the service log line and the 503
    `hint` alike."""

    def __init__(self, detail: str = "the Library's knowledge repository "
                 "is unavailable"):
        self.detail = detail
        super().__init__(detail)


def check_kb_bare_repo() -> None:
    """Raise `KnowledgeRepoUnavailable` unless `KB_BARE_REPO` exists and is
    a bare git repository — checked before this module's first git call
    against it (and so before any checkout is taken), since the route
    must never create or clone `KB_BARE_REPO` on a missing or malformed
    one."""
    if not KB_BARE_REPO.is_dir():
        raise KnowledgeRepoUnavailable()
    done = _git(KB_BARE_REPO, "rev-parse", "--is-bare-repository")
    if (done.returncode != 0
            or done.stdout.decode("ascii", "replace").strip() != "true"):
        raise KnowledgeRepoUnavailable()


def _app_credentials() -> tuple[int, int, rsa.RSAPrivateKey]:
    """`(app_id, installation_id, private_key)` from `GITHUB_APP_KEY` and
    `GITHUB_APP_CONFIG` — read fresh on every call, never cached, matching
    every other verifier input in this module. Raises
    `CommitCredentialsUnavailable` naming which of the two files is
    missing, unreadable or malformed, never either file's contents: a key
    that is absent, unreadable, not valid PEM, or valid PEM that is not an
    RSA private key; or a config that is absent, unreadable, not valid
    JSON, not a JSON object, or whose `app_id`/`installation_id` are not
    both positive integers."""
    if not _is_readable_file(GITHUB_APP_KEY):
        raise CommitCredentialsUnavailable(
            "the Library's GitHub App key is not available")
    try:
        key = serialization.load_pem_private_key(
            GITHUB_APP_KEY.read_bytes(), password=None)
    except (OSError, ValueError, TypeError):
        raise CommitCredentialsUnavailable(
            "the Library's GitHub App key does not load as a private "
            "key") from None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise CommitCredentialsUnavailable(
            "the Library's GitHub App key is not an RSA private key")

    if not _is_readable_file(GITHUB_APP_CONFIG):
        raise CommitCredentialsUnavailable(
            "the Library's GitHub App config is not available")
    try:
        data = json.loads(GITHUB_APP_CONFIG.read_text())
    except (OSError, ValueError):
        raise CommitCredentialsUnavailable(
            "the Library's GitHub App config is not valid JSON") from None
    if not isinstance(data, dict):
        raise CommitCredentialsUnavailable(
            "the Library's GitHub App config is not a JSON object")
    app_id, installation_id = data.get("app_id"), data.get("installation_id")
    if not (_is_positive_int(app_id) and _is_positive_int(installation_id)):
        raise CommitCredentialsUnavailable(
            "the Library's GitHub App config must carry a positive "
            "integer app_id and installation_id")
    return app_id, installation_id, key


def _is_positive_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def check_app_credentials() -> None:
    """Raise `CommitCredentialsUnavailable` unless `GITHUB_APP_KEY` and
    `GITHUB_APP_CONFIG` are both present and well-formed — the one half of
    `check_commit_credentials` that `fetch_main` and `push` need to mint
    an installation token. Called on its own before the route's first
    fetch, so a missing or malformed App credential is reported on its
    own terms rather than folded into a generic fetch failure;
    `check_commit_credentials` checks it again, alongside the commit-
    signing key, before a commit is built."""
    _app_credentials()


def check_commit_credentials() -> None:
    """Raise `CommitCredentialsUnavailable`, naming the first Library
    input that is missing, unreadable or malformed — `COMMIT_SIGNING_KEY`,
    `COMMIT_SIGNING_PUBKEY`, `GITHUB_APP_KEY` or `GITHUB_APP_CONFIG`, in
    that order — or return when every one of them checks out. Called
    once, before the commit is built, so that a bad credential refuses
    503 before anything is signed, committed or pushed, rather than
    `build_commit`/`push`/`fetch_main` falling back to an unsigned commit
    or an unauthenticated push."""
    for label, path in (
            ("commit-signing key", COMMIT_SIGNING_KEY),
            ("commit-signing public key", COMMIT_SIGNING_PUBKEY)):
        if not _is_readable_file(path):
            raise CommitCredentialsUnavailable(
                f"the Library's {label} is not available")
    check_app_credentials()


# ---------------------------------------------------------------------------
# The envelopes (platform/contracts/library-protocol §2.2)
# ---------------------------------------------------------------------------


def deck_envelope(document: str, base_sha: str, content_sha256: str,
                  signed_at: str) -> bytes:
    """The exact UTF-8 bytes a Deck signature covers — `convivy-kb-save/1`,
    one field per line, each ending in a single `\\n` including the last."""
    return (
        f"convivy-kb-save/1\n"
        f"document:{document}\n"
        f"base-sha:{base_sha}\n"
        f"content-sha256:{content_sha256}\n"
        f"signed-at:{signed_at}\n"
    ).encode("utf-8")


def orient_envelope(person: str, document: str, base_sha: str,
                    content_sha256: str, signed_at: str) -> bytes:
    """The exact UTF-8 bytes an Orient statement covers —
    `convivy-orient-statement/1`, one field per line, each ending in a
    single `\\n` including the last."""
    return (
        f"convivy-orient-statement/1\n"
        f"person:{person}\n"
        f"document:{document}\n"
        f"base-sha:{base_sha}\n"
        f"content-sha256:{content_sha256}\n"
        f"signed-at:{signed_at}\n"
    ).encode("utf-8")


_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_FORBIDDEN_TRAILER_RE = re.compile(r"^(KB-Write|KB-Person):", re.MULTILINE)


def has_control_character(value: str) -> bool:
    """Whether `value` carries a character in U+0000-U+001F or U+007F —
    check 2's rule for `path` and `owner`, each written into a trailer line
    and so unable to carry one."""
    return bool(_CONTROL_CHAR_RE.search(value))


def has_forbidden_trailer(message: str) -> bool:
    """Whether `message` already carries a `KB-Write:` or `KB-Person:`
    line — `kb apply` refuses the identical thing for the identical
    reason: those two lines are this route's own to write, once, after the
    caller's message and a blank line, never the caller's to pre-empt."""
    return bool(_FORBIDDEN_TRAILER_RE.search(message))


class FrontmatterUnreadable(Exception):
    """The decoded bytes carry no readable frontmatter block — no opening
    or closing `---` line, or a YAML error inside it. Distinct from a
    frontmatter that parses but is not a mapping, which `parse_frontmatter`
    returns rather than raises, so the two 422 cases in check 7 (a
    frontmatter that cannot be parsed, and one that parses to something
    other than a mapping) can both be told from "parsed to `None`", which
    a bare empty frontmatter block legitimately does under `yaml.safe_load`.
    """


class _PlainLoader(yaml.SafeLoader):
    """`yaml.SafeLoader` without its implicit timestamp resolver, so an
    unquoted `2026-10-22` stays the string the file holds rather than
    becoming a `datetime.date`.

    Admission (`reference_admission.validate_frontmatter`) judges dates as
    strings, because every other caller sends already-parsed JSON, where a
    date can only be a string. An install's first Deck-signed save was
    refused "last_reviewed must be YYYY-MM-DD: datetime.date(2026, 10, 22)"
    for a page whose frontmatter had an unquoted `last_reviewed`, the form
    most knowledge documents use. Keeping the scalar as written gives
    admission the same value a JSON caller would send."""


_PlainLoader.yaml_implicit_resolvers = {
    first: [(tag, regexp) for tag, regexp in resolvers
            if tag != "tag:yaml.org,2002:timestamp"]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def parse_frontmatter(text: str):
    """The YAML value of `text`'s frontmatter block, parsed with
    `_PlainLoader` — a `dict` on an ordinary document, but also
    possibly `None`, a list, or a scalar, which the caller (admission's
    check 7) judges rather than this function, so that a non-mapping
    frontmatter is a policy refusal and not swallowed here as unreadable.

    Raises `FrontmatterUnreadable` when the block itself cannot be found
    (no opening or closing `---` line) or does not parse as YAML at all.
    `_PlainLoader` is a `yaml.SafeLoader`, so it constructs no Python object
    a crafted document could ask for, matching `profile_sync.py`'s own use
    of `safe_load`; and it leaves an untagged date as its string.
    """
    lines = text.split("\n")
    if not lines or lines[0] != "---":
        raise FrontmatterUnreadable("the opening line is not exactly ---")
    end = next((i for i in range(1, len(lines)) if lines[i] == "---"), None)
    if end is None:
        raise FrontmatterUnreadable("the front matter never closes")
    block = "\n".join(lines[1:end])
    try:
        return yaml.load(block, Loader=_PlainLoader)  # noqa: S506 - a SafeLoader subclass
    except yaml.YAMLError as exc:
        raise FrontmatterUnreadable(f"the front matter is not valid YAML: {exc}") from exc


# ---------------------------------------------------------------------------
# The proof — shape, window, and dispatch to the two verifiers
# ---------------------------------------------------------------------------

_DECK_KEYS = frozenset({"proof", "signed_at", "signature", "certificate"})
_ORIENT_KEYS = frozenset({"proof", "person", "signed_at", "signature"})


def parse_proof(proof_text: str) -> dict:
    """The JSON object this route reads from `content_b64`'s sibling
    `proof` field, exactly as `kb apply` would read it from stdin — or
    raise `ProofRefused('malformed')`/`('unsupported')`.

    **The first non-whitespace byte tells an object from an Access
    assertion**, matching `kb apply`'s own rule: a compact JWT is base64url
    and cannot begin with `{`. An Access assertion is `unsupported` on this
    route (decision 0104 retires it as proof of a person only once
    Orient's statement is in use; until then it keeps `kb apply`'s own
    path, never this one).
    """
    stripped = proof_text.lstrip()
    if not stripped.startswith("{"):
        raise ProofRefused(
            "unsupported", "an Access assertion is not accepted on this route")
    try:
        obj = json.loads(proof_text)
    except (ValueError, TypeError):
        raise ProofRefused("malformed", "proof is not valid JSON") from None
    if not isinstance(obj, dict):
        raise ProofRefused("malformed", "proof is not a JSON object")
    kind = obj.get("proof")
    if not isinstance(kind, str) or not kind:
        raise ProofRefused("malformed", "'proof' must be a non-empty string")
    if kind not in ("deck-signature", "orient-statement"):
        raise ProofRefused(
            "unsupported", f"proof {kind!r} is not accepted on this route")
    keys = _DECK_KEYS if kind == "deck-signature" else _ORIENT_KEYS
    if set(obj) != keys:
        raise ProofRefused(
            "malformed",
            f"a {kind!r} proof must carry exactly {sorted(keys)}")
    for key in keys:
        if not isinstance(obj[key], str) or not obj[key]:
            raise ProofRefused("malformed", f"{key!r} must be a non-empty string")
    return obj


def parse_signed_at(raw: str) -> _dt.datetime:
    """A proof's `signed_at` as an aware UTC `datetime`, or raise
    `ProofRefused('window')`. Shared by a Deck proof, an Orient statement
    and an item-act proof (`item_act.py`) — every signed-time field in the
    protocol takes this one shape."""
    if not SIGNED_AT_RE.match(raw):
        raise ProofRefused(
            "window", f"signed_at is not YYYY-MM-DDTHH:MM:SSZ: {raw!r}")
    try:
        return _dt.datetime.strptime(
            raw, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc)
    except ValueError:
        raise ProofRefused("window", f"signed_at is not a real time: {raw!r}") from None


def check_window(signed_at: _dt.datetime, *, now: _dt.datetime | None) -> None:
    """Raise `ProofRefused('window')` unless `signed_at` is within
    `WINDOW_BEFORE`/`WINDOW_AFTER` of `now` — the one replay window every
    signed proof in the protocol shares."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    if signed_at < now - WINDOW_BEFORE or signed_at > now + WINDOW_AFTER:
        raise ProofRefused(
            "window",
            f"signed_at {signed_at.isoformat()} is outside the window around "
            f"{now.isoformat()}")


def verify_proof(proof_text: str, *, document: str, base_sha: str,
                 content_sha256: str, now: _dt.datetime | None = None) -> str:
    """The verified person's email, lower case — or raise `ProofRefused`.

    Dispatches on `proof["proof"]`; `parse_proof` has already refused
    anything else.
    """
    proof = parse_proof(proof_text)
    if proof["proof"] == "deck-signature":
        return verify_deck_signature(
            proof, document=document, base_sha=base_sha,
            content_sha256=content_sha256, now=now)
    return verify_orient_statement(
        proof, document=document, base_sha=base_sha,
        content_sha256=content_sha256, now=now)


# ---------------------------------------------------------------------------
# cryptography plumbing — every certificate and signature check below runs
# in process, against the Library root's actual public key, never against
# OpenSSL's `verify(1)` (which also consults its process's default trust
# store unless told not to) and never through a `PATH`-resolved binary.
# ---------------------------------------------------------------------------


def _load_certificate(cert_pem: str) -> x509.Certificate:
    try:
        return x509.load_pem_x509_certificate(cert_pem.encode("utf-8"))
    except ValueError:
        raise ProofRefused("certificate", "the certificate is not valid PEM") from None


def _verify_signed_by_root(cert: x509.Certificate, root_cert: x509.Certificate) -> None:
    """Raise `ProofRefused('certificate')` unless `cert`'s own signature
    verifies directly against `root_cert`'s public key — the Library's
    root, with no intermediate and so no chain building and no trust store
    (platform/contracts/library-protocol §2.2).

    **A root key that cannot do this is the Library's own problem, not the
    submitted certificate's.** §2.2's check-4 table reserves `inputs` for
    "the Library's own verifier inputs missing or unreadable"; a
    non-EC `ROOT_CA` key is exactly that, so it is refused as `inputs`
    before `cert` is ever blamed as `certificate`."""
    root_public_key = root_cert.public_key()
    if not isinstance(root_public_key, ec.EllipticCurvePublicKey):
        raise ProofRefused(
            "inputs",
            "the Library's root certificate's key is not an EC key")
    try:
        root_public_key.verify(
            cert.signature, cert.tbs_certificate_bytes,
            ec.ECDSA(cert.signature_hash_algorithm))
    except (InvalidSignature, TypeError, ValueError, UnsupportedAlgorithm):
        raise ProofRefused(
            "certificate",
            "the certificate does not verify against the Library's root") from None


def verify_ecdsa(public_key, signature_b64: str, envelope: bytes, *,
                 reason: str = "signature") -> None:
    """Raise `ProofRefused(reason)` unless `signature_b64` (standard
    base64 of a DER ECDSA signature) verifies over `envelope` under
    `public_key` — shared by every signed proof in the protocol, deck,
    orient and item-act (`item_act.py`) alike."""
    try:
        signature = base64.b64decode(signature_b64, validate=True)
    except (ValueError, binascii.Error):
        raise ProofRefused(reason, "signature is not valid base64") from None
    try:
        public_key.verify(signature, envelope, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        raise ProofRefused(reason, "the signature does not verify") from None
    except (TypeError, ValueError, UnsupportedAlgorithm):
        raise ProofRefused(reason, "the signature could not be checked") from None


# ---------------------------------------------------------------------------
# The Deck signature (platform/contracts/library-protocol §2.2)
# ---------------------------------------------------------------------------


def _signing_cert_rules(cert: x509.Certificate) -> None:
    """Raise `ProofRefused('certificate')` on the first rule "The signing
    certificate" violates, beyond the chain and the validity period, which
    the caller already checked.

    **Every exception reading `cert`'s own extensions is the submitted
    certificate's fault, never a 500.** A certificate carrying a duplicate
    X.509 extension (`cryptography.x509.DuplicateExtension`, raised the
    first time `cert.extensions` is touched below) is syntactically valid
    DER but non-conformant to RFC 5280's "no more than one instance" —
    reachable by anyone holding the `reference.person_save` credential
    with an arbitrary certificate PEM, and the contract's own rule is that
    every proof failure is 403 `proof-refused`, never an unhandled
    exception."""
    try:
        _read_signing_cert_rules(cert)
    except ProofRefused:
        raise
    except Exception as exc:
        raise ProofRefused(
            "certificate", f"the certificate could not be read: {exc}") from None


def _read_signing_cert_rules(cert: x509.Certificate) -> None:
    public_key = cert.public_key()
    if not (isinstance(public_key, ec.EllipticCurvePublicKey)
            and isinstance(public_key.curve, ec.SECP256R1)):
        raise ProofRefused("certificate", "the signing key must be P-256")

    eku_values: set[x509.ObjectIdentifier] = set()
    eku_critical = False
    try:
        eku_ext = cert.extensions.get_extension_for_oid(ExtensionOID.EXTENDED_KEY_USAGE)
        eku_values = set(eku_ext.value)
        eku_critical = eku_ext.critical
    except x509.ExtensionNotFound:
        pass
    if eku_values != {SIGNING_PURPOSE_OID}:
        raise ProofRefused(
            "certificate",
            "extendedKeyUsage must name exactly the signing purpose")
    if not eku_critical:
        raise ProofRefused("certificate", "extendedKeyUsage must be critical")

    key_usage = None
    ku_critical = False
    try:
        ku_ext = cert.extensions.get_extension_for_oid(ExtensionOID.KEY_USAGE)
        key_usage = ku_ext.value
        ku_critical = ku_ext.critical
    except x509.ExtensionNotFound:
        pass
    digital_signature_only = key_usage is not None and key_usage.digital_signature and not any((
        key_usage.content_commitment, key_usage.key_encipherment,
        key_usage.data_encipherment, key_usage.key_agreement,
        key_usage.key_cert_sign, key_usage.crl_sign))
    if not digital_signature_only:
        raise ProofRefused(
            "certificate", "keyUsage must assert digitalSignature only")
    if not ku_critical:
        raise ProofRefused("certificate", "keyUsage must be critical")

    try:
        bc_ext = cert.extensions.get_extension_for_oid(ExtensionOID.BASIC_CONSTRAINTS)
        ca_is_false = not bc_ext.value.ca
    except x509.ExtensionNotFound:
        ca_is_false = True
    if not ca_is_false:
        raise ProofRefused("certificate", "basicConstraints must assert cA: FALSE")

    try:
        san_ext = cert.extensions.get_extension_for_oid(
            ExtensionOID.SUBJECT_ALTERNATIVE_NAME)
        general_names = list(san_ext.value)
    except x509.ExtensionNotFound:
        general_names = []
    rfc822 = [n.value for n in general_names if isinstance(n, x509.RFC822Name)]
    uris = [n.value for n in general_names if isinstance(n, x509.UniformResourceIdentifier)]
    if len(general_names) != 2 or len(rfc822) != 1 or len(uris) != 1:
        raise ProofRefused(
            "certificate",
            "subjectAltName must carry exactly one rfc822Name and one URI")
    uri = uris[0]
    if not uri.startswith(SIGNER_URI_PREFIX):
        raise ProofRefused(
            "certificate", "the URI name must be a convivy://signer/ name")
    machine = uri[len(SIGNER_URI_PREFIX):]
    if not MACHINE_NAME_RE.match(machine):
        raise ProofRefused(
            "certificate", "the signer URI's machine name is malformed")


def verify_signing_certificate(cert: x509.Certificate, *,
                               signed_at: _dt.datetime,
                               now: _dt.datetime) -> None:
    """Every rule "The signing certificate" states but the signature itself
    and the signing-registry status — the chain to the Library's root, the
    validity period at `signed_at` and at `now`, and the structural rules
    `_signing_cert_rules` checks. Shared by a Deck proof's certificate
    (`verify_deck_signature`, which loads `cert` from the proof's own PEM)
    and an item-act proof's (`item_act.verify`, which loads it from the
    `Library-Act-Certificate` header's DER) — one copy of what a signing
    certificate must look like, however it arrived.

    Raises `ProofRefused('inputs')` for the Library's own root certificate
    being unreadable or malformed, `ProofRefused('certificate')` for
    everything about the submitted certificate itself. Returns nothing;
    the caller already holds `cert`.
    """
    try:
        root_pem = ROOT_CA.read_text()
    except OSError:
        raise ProofRefused(
            "inputs", "the Library's root certificate is unreadable") from None
    try:
        root_cert = x509.load_pem_x509_certificate(root_pem.encode("utf-8"))
    except ValueError:
        raise ProofRefused(
            "inputs", "the Library's root certificate is not valid PEM") from None

    _verify_signed_by_root(cert, root_cert)

    not_before = cert.not_valid_before_utc
    not_after = cert.not_valid_after_utc
    if not (not_before <= signed_at <= not_after):
        raise ProofRefused(
            "certificate", "signed_at is outside the certificate's validity period")
    if not (not_before <= now <= not_after):
        raise ProofRefused("certificate", "the certificate is not valid now")

    _signing_cert_rules(cert)


def check_registry_active(cert: x509.Certificate) -> str:
    """The certificate's fingerprint — 64 lowercase hex characters, the
    SHA-256 of its DER encoding — when the signing registry answers
    active. Shared by `verify_deck_signature` and `item_act.verify`.

    Raises `ProofRefused('not-active')` otherwise, carrying the registry's
    own status string (`unknown`, `revoked` or `expired`) in
    `fields["certificate_status"]`.
    """
    der = cert.public_bytes(serialization.Encoding.DER)
    fingerprint = machine_identity.sha256_der(der)
    status = signing_registry.status_for(fingerprint)
    if not status["active"]:
        raise ProofRefused(
            "not-active", f"signing certificate status is {status['status']}",
            fields={"certificate_status": status["status"]})
    return fingerprint


def verify_deck_signature(proof: dict, *, document: str, base_sha: str,
                          content_sha256: str,
                          now: _dt.datetime | None = None) -> str:
    """The signing certificate's `rfc822Name`, lower case — or raise
    `ProofRefused`. `proof` is already shape-checked by `parse_proof`."""
    signed_at_raw = proof["signed_at"]
    signed_at = parse_signed_at(signed_at_raw)
    now = now or _dt.datetime.now(_dt.timezone.utc)
    check_window(signed_at, now=now)

    cert = _load_certificate(proof["certificate"])
    verify_signing_certificate(cert, signed_at=signed_at, now=now)

    envelope = deck_envelope(document, base_sha, content_sha256, signed_at_raw)
    verify_ecdsa(cert.public_key(), proof["signature"], envelope)

    check_registry_active(cert)

    san_ext = cert.extensions.get_extension_for_oid(
        ExtensionOID.SUBJECT_ALTERNATIVE_NAME)
    email = next(n.value for n in san_ext.value if isinstance(n, x509.RFC822Name))
    return email.strip().lower()


# ---------------------------------------------------------------------------
# Orient's signed statement (platform/contracts/library-protocol §2.2)
# ---------------------------------------------------------------------------


def verify_orient_statement(proof: dict, *, document: str, base_sha: str,
                            content_sha256: str,
                            now: _dt.datetime | None = None) -> str:
    """The statement's `person`, lower case — or raise `ProofRefused`.
    `proof` is already shape-checked by `parse_proof`."""
    try:
        raw = ORIENT_VERIFIER.read_text()
    except OSError:
        raise ProofRefused(
            "inputs", "the Library's own verifier inputs are unreadable") from None
    try:
        data = json.loads(raw)
    except ValueError:
        raise ProofRefused(
            "inputs", "the Library's own verifier inputs are not valid JSON") from None
    if not isinstance(data, dict):
        raise ProofRefused("inputs", "the Library's own verifier inputs are malformed")
    key_b64 = data.get("orient_statement_key")
    persons = data.get("persons")
    if (not isinstance(key_b64, str) or not key_b64
            or not isinstance(persons, list)):
        raise ProofRefused("inputs", "the Library's own verifier inputs are malformed")
    persons_set = {p.strip().lower() for p in persons if isinstance(p, str)}

    signed_at_raw = proof["signed_at"]
    signed_at = parse_signed_at(signed_at_raw)
    now = now or _dt.datetime.now(_dt.timezone.utc)
    check_window(signed_at, now=now)

    person = proof["person"].strip().lower()
    if person not in persons_set:
        raise ProofRefused("person", f"{person!r} is not on the persons list")

    try:
        public_key = serialization.load_der_public_key(
            base64.b64decode(key_b64, validate=True))
    except (ValueError, binascii.Error, TypeError):
        # This is the Library's OWN configured key (`orient_statement_key`
        # above, already confirmed present and non-empty) failing to
        # decode — the submitted proof's signature is never involved here,
        # so §2.2's check-4 table calls this `inputs`, not `signature`.
        raise ProofRefused(
            "inputs",
            "the Library's own verifier inputs are malformed") from None
    if not isinstance(public_key, ec.EllipticCurvePublicKey):
        # Decodes fine but is the wrong key type (RSA, Ed25519, …) — still
        # the Library's own configured key failing, never the submitted
        # proof's signature, matching `_verify_signed_by_root`'s identical
        # check for a non-EC root.
        raise ProofRefused(
            "inputs",
            "the Library's own orient_statement_key is not an EC key")

    envelope = orient_envelope(person, document, base_sha, content_sha256, signed_at_raw)
    verify_ecdsa(public_key, proof["signature"], envelope)
    return person


# ---------------------------------------------------------------------------
# The canonical path, read directly off the bare repository's tree
# ---------------------------------------------------------------------------


def _git(root: Path, *args: str, input_bytes: bytes | None = None,
        extra_env: dict | None = None) -> subprocess.CompletedProcess:
    """`git -C root args`, every `GIT_*` variable dropped and config pinned
    to `/dev/null` — the same isolation `merge_admission._git_env` gives
    every plumbing read in this service, applied here to the plumbing
    WRITES this module makes against its own bare repository."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_SYSTEM"] = os.devnull
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["git", "--no-replace-objects", "-C", str(root), *args],
        input=input_bytes, capture_output=True, timeout=GIT_TIMEOUT_SECONDS,
        env=env)


_FULL_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def show_ref_sha(root: Path, ref: str) -> str | None:
    """The commit `ref` names, matching that exact ref only, or `None`."""
    done = _git(root, "show-ref", "--verify", "--hash", ref)
    if done.returncode != 0:
        return None
    sha = done.stdout.decode("ascii", "replace").strip()
    return sha if _FULL_SHA.fullmatch(sha) else None


def _ls_tree_entry(root: Path, commit: str, path: str) -> tuple[str, str, str] | None:
    """`(mode, type, blob-or-tree sha)` for `path` as git tracks it at
    `commit`, read directly (git resolves a nested pathspec against the
    tree without needing `-r`), or `None` when `path` is not tracked there
    at all."""
    done = _git(root, "ls-tree", commit, "--", path)
    if done.returncode != 0:
        return None
    out = done.stdout.decode("utf-8", "replace").strip("\n")
    if not out:
        return None
    meta, _, name = out.partition("\t")
    fields = meta.split(" ")
    if len(fields) != 3 or name != path:
        return None
    return fields[0], fields[1], fields[2]


def canonical_path_refusal(root: Path, commit: str, path: str) -> str | None:
    """Why `path` is not its own canonical path at `commit`, or `None` when
    it is — platform/contracts/library-protocol §2.2's check 3: "a path
    that resolves outside the knowledge tree, through a symlink or a `..`
    segment, or to anything but itself."

    **The syntactic half** (`..`, a leading `/`, a `.` segment, a trailing
    or doubled slash) is `posixpath.normpath` disagreeing with the string
    as sent. **The tree half** walks every ANCESTOR directory of `path` at
    `commit` and refuses if any of them is tracked as anything but a tree
    (a symlink or a plain file standing where a directory is expected), and
    refuses if `path` ITSELF is tracked as anything but a regular file
    (a symlink, a directory, or a gitlink) — there is no filesystem to
    resolve against in a bare repository, so this is what "resolves ...
    to anything but itself" means read off the tree directly rather than
    off `Path.resolve()`, which `agentctl kb apply` uses against its own
    worktree for the identical rule. A `path` naming a directory reaches
    no further check: `current_content_sha`'s `git cat-file blob` only
    accepts a blob, so a directory left unrefused here would otherwise
    reach it as an uncaught `RuntimeError`.
    """
    import posixpath
    norm = posixpath.normpath(path)
    if (norm != path or norm in (".", "") or norm == ".."
            or norm.startswith("../") or posixpath.isabs(norm)):
        return f"{path!r} is not its own canonical path"
    parts = path.split("/")
    ancestor = ""
    for part in parts[:-1]:
        ancestor = f"{ancestor}/{part}" if ancestor else part
        entry = _ls_tree_entry(root, commit, ancestor)
        if entry is not None and entry[0] != "040000":
            return f"{ancestor} is not a directory at {commit[:12]}"
    entry = _ls_tree_entry(root, commit, path)
    if entry is not None and entry[0] not in ("100644", "100755"):
        return f"{path} is not a regular file at {commit[:12]}"
    return None


def current_content_sha(root: Path, commit: str, path: str) -> tuple[str, bool]:
    """`(content_sha of path at commit, whether path exists there)` —
    `EMPTY_SHA256` and `False` when it does not."""
    entry = _ls_tree_entry(root, commit, path)
    if entry is None:
        return EMPTY_SHA256, False
    _mode, _type, blob_sha = entry
    done = _git(root, "cat-file", "blob", blob_sha)
    if done.returncode != 0:
        raise RuntimeError(f"git cat-file blob {blob_sha} failed at {root}")
    return hashlib.sha256(done.stdout).hexdigest(), True


# ---------------------------------------------------------------------------
# Building and signing the commit, and pushing it
# ---------------------------------------------------------------------------


def build_commit(root: Path, *, parent: str, path: str, content: bytes,
                 message: str) -> str:
    """One commit on `parent`, changing only `path` to `content`, always
    signed with `COMMIT_SIGNING_KEY`/`COMMIT_SIGNING_PUBKEY` — the contract
    requires the Library to sign every person commit, so the caller must
    have already confirmed both files are readable
    (`check_commit_credentials`) before calling this; there is no
    unsigned fallback here. Returns the new commit's sha. Raises
    `RuntimeError` naming the git step that failed — every one of these is
    this process's OWN plumbing against its OWN bare repository, so a
    failure here is this service's fault and not a caller's, and the route
    answers 503 for it.
    """
    done = _git(root, "hash-object", "-w", "--stdin", input_bytes=content)
    if done.returncode != 0:
        raise RuntimeError(
            f"git hash-object failed: {done.stderr.decode('utf-8', 'replace')}")
    blob_sha = done.stdout.decode("ascii", "replace").strip()

    with tempfile.TemporaryDirectory() as idx_dir:
        index_file = str(Path(idx_dir) / "index")
        env = {"GIT_INDEX_FILE": index_file}
        done = _git(root, "read-tree", parent, extra_env=env)
        if done.returncode != 0:
            raise RuntimeError(
                f"git read-tree failed: {done.stderr.decode('utf-8', 'replace')}")
        done = _git(root, "update-index", "--add", "--cacheinfo",
                    f"100644,{blob_sha},{path}", extra_env=env)
        if done.returncode != 0:
            raise RuntimeError(
                f"git update-index failed: {done.stderr.decode('utf-8', 'replace')}")
        done = _git(root, "write-tree", extra_env=env)
        if done.returncode != 0:
            raise RuntimeError(
                f"git write-tree failed: {done.stderr.decode('utf-8', 'replace')}")
        tree_sha = done.stdout.decode("ascii", "replace").strip()

    cfg = ["-c", "user.name=convivy-library",
          "-c", "user.email=library@users.noreply.github.com",
          "-c", "gpg.format=ssh",
          "-c", f"user.signingkey={COMMIT_SIGNING_PUBKEY}"]
    args = [*cfg, "commit-tree", tree_sha, "-p", parent, "-S"]
    done = _git(root, *args, input_bytes=message.encode("utf-8"))
    if done.returncode != 0:
        raise RuntimeError(
            f"git commit-tree failed: {done.stderr.decode('utf-8', 'replace')}")
    return done.stdout.decode("ascii", "replace").strip()


def commit_message(message: str, *, verb: str, path: str, owner: str,
                   email: str, boundary: bool) -> str:
    """`message`'s subject and body, followed by the trailers this route
    writes for a person save — `KB-Write: <verb> <path> person <owner>` and
    `KB-Person: <email>`, plus `KB-Person-Boundary: none` when `boundary`
    is `False` (`_boundary_trailer`). The caller reads `boundary` from
    `library_runs_in_its_own_account` itself, once, so this function never
    re-reads the install record."""
    trailers = [f"KB-Write: {verb} {path} person {owner}",
               f"KB-Person: {email}"]
    boundary_trailer = _boundary_trailer(boundary)
    if boundary_trailer is not None:
        trailers.append(boundary_trailer)
    body = message.rstrip("\n")
    return body + "\n\n" + "\n".join(trailers) + "\n"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _sign_app_jwt(app_id: int, private_key: rsa.RSAPrivateKey, now: int) -> str:
    """An RS256 JWT for the GitHub Apps authentication flow: `iat`
    `JWT_IAT_SKEW_SECONDS` in the past, `exp` `JWT_EXP_SECONDS` ahead, and
    `iss` the app id. The three-part compact serialization — never
    logged, printed, returned, or put in an exception message by any
    caller of this function."""
    header_b64 = _b64url(json.dumps(
        {"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url(json.dumps(
        {"iat": now - JWT_IAT_SKEW_SECONDS, "exp": now + JWT_EXP_SECONDS,
         "iss": app_id}, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}"
    signature = private_key.sign(
        signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input}.{_b64url(signature)}"


def _mint_installation_token() -> str:
    """A short-lived installation token scoped to `contents: write` on
    `knowledge` alone — minted fresh for every push and every fetch,
    never cached. Raises `CommitCredentialsUnavailable` (`_app_credentials`
    itself) or `TokenMintFailed` (a network failure, a non-201 response,
    or a response carrying no `token`) on any failure to mint; neither
    exception's message carries the token, the JWT, or the response
    body."""
    app_id, installation_id, private_key = _app_credentials()
    now = int(_dt.datetime.now(_dt.timezone.utc).timestamp())
    jwt_token = _sign_app_jwt(app_id, private_key, now)
    url = (f"https://api.github.com/app/installations/"
          f"{installation_id}/access_tokens")
    body = json.dumps({"repositories": ["knowledge"],
                       "permissions": {"contents": "write"}}).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Authorization": f"Bearer {jwt_token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "convivy-library"})
    try:
        with urllib.request.urlopen(
                request, timeout=GITHUB_APP_TOKEN_TIMEOUT_SECONDS) as resp:
            status = resp.status
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raise TokenMintFailed(
            f"the installation-token endpoint returned {exc.code}") from None
    except (urllib.error.URLError, OSError, TimeoutError):
        raise TokenMintFailed(
            "the installation-token request failed") from None
    if status != 201:
        raise TokenMintFailed(
            f"the installation-token endpoint returned {status}")
    try:
        data = json.loads(raw)
    except ValueError:
        raise TokenMintFailed(
            "the installation-token response is not valid JSON") from None
    token = data.get("token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token:
        raise TokenMintFailed(
            "the installation-token response carries no token")
    return token


def _write_askpass_script(directory: Path) -> Path:
    """A one-line shell script that execs this same interpreter against
    this module with `ASKPASS_ARG` — `GIT_ASKPASS` accepts only a bare
    program path, never extra arguments, so this wrapper is what lets
    `GIT_ASKPASS` invoke `person_save.py` itself rather than a second file
    nothing else here tests. Prints the token found in `ASKPASS_TOKEN_ENV`
    and nothing else."""
    script = directory / "askpass.sh"
    script.write_text(
        "#!/bin/sh\n"
        f"exec {shlex.quote(sys.executable)} "
        f"{shlex.quote(str(Path(__file__).resolve()))} {ASKPASS_ARG}\n")
    script.chmod(0o700)
    return script


def _run_with_token(root: Path, token: str, *args: str,
                    timeout: int) -> subprocess.CompletedProcess:
    """`git -C root args`, authenticated as `x-access-token`/`token`
    through a `GIT_ASKPASS` helper. The token reaches git only through
    `ASKPASS_TOKEN_ENV`, set on this one subprocess's own environment and
    never this process's `os.environ`, an argv, or a URL. Every `GIT_*`
    variable (including any `GIT_SSH_COMMAND` or SSH option) is dropped
    first, so no SSH configuration survives; `credential.helper=` disables
    any stored helper, and `GIT_TERMINAL_PROMPT=0` stops git from ever
    falling back to a terminal prompt."""
    with tempfile.TemporaryDirectory() as askpass_dir:
        askpass = _write_askpass_script(Path(askpass_dir))
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["GIT_CONFIG_SYSTEM"] = os.devnull
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GIT_ASKPASS"] = str(askpass)
        env[ASKPASS_TOKEN_ENV] = token
        return subprocess.run(
            ["git", "-c", "credential.helper=",
             "-c", "credential.username=x-access-token",
             "-C", str(root), *args],
            capture_output=True, timeout=timeout, env=env)


def push(root: Path, commit_sha: str) -> tuple[bool, str]:
    """Push `commit_sha` to `KNOWLEDGE_REMOTE_URL`'s `main`, authenticated
    with a freshly minted installation token — the caller must have
    already confirmed `check_commit_credentials` passes; there is no
    fallback to an unauthenticated push. `(True, "")` on success,
    `(False, stderr)` otherwise — the caller decides what a failure means
    (a moved `main` versus something else). A failure to mint is reported
    the same way, as a `stderr` string naming no token, JWT or response
    body, so it is never mistaken for a non-fast-forward rejection."""
    try:
        token = _mint_installation_token()
    except (CommitCredentialsUnavailable, TokenMintFailed) as exc:
        return False, f"the installation token could not be minted: {exc}"
    try:
        done = _run_with_token(
            root, token, "push", KNOWLEDGE_REMOTE_URL,
            f"{commit_sha}:refs/heads/main", timeout=GIT_PUSH_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    if done.returncode == 0:
        return True, ""
    return False, done.stderr.decode("utf-8", "replace")


# git has no exit code or machine-readable flag for a rejection caused by
# `main` having moved, only this line in English on stderr — matching
# `reference_sync._NOT_FAST_FORWARD_LINE`'s own reasoning, applied to a
# push of `main` rather than a fetch of it.
#
# **TWO WORDINGS, NOT ONE, FOR THE IDENTICAL CONDITION.** Pushing a bare
# commit sha to `refs/heads/main` (this module's own `push`, which has no
# local branch to carry `branch.*.merge` tracking data) gets `(non-fast-
# forward)` when this process's cached `refs/remotes/origin/main` is
# already stale at the moment it asks to push, and `(fetch first)` when
# that cached ref still matches what WAS true a moment ago and a
# concurrent writer only just moved `main` out from under it — confirmed
# against real local git 2.54, both ways, rather than assumed from either
# alone. Both name the same ref, `main`, as GitHub's own server-side
# refusal would.
_PUSH_REJECTED_RE = re.compile(
    r"^ ! \[rejected\]\s+\S+\s+->\s+main\s+\((?:non-fast-forward|fetch first)\)$",
    re.M)


def is_non_fast_forward_rejection(stderr: str) -> bool:
    """Whether a failed `push`'s stderr is GitHub refusing because `main`
    moved — the one failure this route retries, per the contract: any
    other push failure (network, a missing credential) goes straight to
    `unavailable` without a retry."""
    return bool(_PUSH_REJECTED_RE.search(stderr))


def fetch_main(root: Path) -> bool:
    """Fetch `KNOWLEDGE_REMOTE_URL`'s `main` into `refs/remotes/origin/
    main`, refreshing the head this module reads everywhere else,
    authenticated with a freshly minted installation token (see `push`).
    `True` on success; a failure to mint, like any other fetch failure,
    is `False`."""
    try:
        token = _mint_installation_token()
    except (CommitCredentialsUnavailable, TokenMintFailed):
        return False
    try:
        done = _run_with_token(
            root, token, "fetch", KNOWLEDGE_REMOTE_URL,
            "+refs/heads/main:refs/remotes/origin/main", timeout=GIT_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def allowed_signers_line() -> str | None:
    """`convivy-library namespaces="git" ssh-ed25519 <base64 key>` —
    `GET /reference/person-saves/signer`'s body — or `None` when
    `COMMIT_SIGNING_PUBKEY` is unreadable."""
    try:
        pub = COMMIT_SIGNING_PUBKEY.read_text().strip()
    except OSError:
        return None
    if not pub:
        return None
    # The public-key file's own line is `ssh-ed25519 <base64> [comment]`;
    # the allowed-signers format wants the principal and options first and
    # tolerates — but does not need — the trailing comment, so it is
    # dropped rather than carried into a line it was never written for.
    fields = pub.split()
    if len(fields) < 2:
        return None
    key_type, key_b64 = fields[0], fields[1]
    return f'convivy-library namespaces="git" {key_type} {key_b64}'


# ---------------------------------------------------------------------------
# The GIT_ASKPASS entry point — `_write_askpass_script`'s wrapper execs this
# same interpreter against this module with `ASKPASS_ARG`, so git's
# password prompt gets the token `_run_with_token` set in `ASKPASS_TOKEN_ENV`
# on that one subprocess, without a second file to ship or test.
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == ASKPASS_ARG:
        print(os.environ[ASKPASS_TOKEN_ENV])
        sys.exit(0)
    sys.exit(f"usage: {sys.argv[0]} {ASKPASS_ARG}")
