"""Signed item-act proofs on `POST /items/{id}/approve`, `/decline` and
`/model`.

platform/contracts/library-protocol §2.2 ("Signed item acts: approve,
decline and set a model from Deck"), carrying out the 2026-11-06 amendment
to platform/decisions/0087. `app.py`'s three handlers are the one caller;
this module builds the Library's own `convivy-item-act/1` envelope from
the route, the item's row and the request's raw bytes, and verifies the
three `Library-Act-*` headers against it.

**Every certificate, chain, purpose, validity and registry check is
`person_save.py`'s own, reused rather than copied** —
`person_save.verify_signing_certificate` and
`person_save.check_registry_active` are the identical checks a Deck save
proof already passes through, so the two proof kinds can never drift on
what a signing certificate must look like. `ProofRefused` is
`person_save`'s own exception too: a refusal here carries exactly the
shape a person-save refusal does (`reason`, and `fields` for the one
reason — `not-active` — that needs an extra response field).

**The signature is verified over the bytes AS SENT, never a
reconstruction.** `_parse_envelope` only tells a well-shaped envelope from
a malformed one; the Library's own envelope, built by `build_envelope`
from the item's current row and the request's exact body bytes, is used
only to decide `mismatch` (the sent envelope's `action`, `item` or
`body-sha256` differs — signed for another act) and `stale` (only the
digests, `maturity` or `model` differ — the item changed under the
signature). Never to re-verify the signature a second time against a
different byte string.
"""
from __future__ import annotations

import base64
import binascii
import datetime as _dt
import hashlib

from cryptography import x509
from cryptography.x509.oid import ExtensionOID

import person_save

ProofRefused = person_save.ProofRefused

ENVELOPE_HEADER = "Library-Act-Envelope"
SIGNATURE_HEADER = "Library-Act-Signature"
CERTIFICATE_HEADER = "Library-Act-Certificate"
ACT_HEADERS = (ENVELOPE_HEADER, SIGNATURE_HEADER, CERTIFICATE_HEADER)

ENVELOPE_PREFIX = "convivy-item-act/1"

# The eight field names, in the fixed order the contract's envelope table
# gives — `_parse_envelope` and `build_envelope` both walk this list, so
# the two can never disagree on the order or the names.
ENVELOPE_FIELDS = ("action", "item", "specification-sha256",
                   "definition-of-done-sha256", "maturity", "model",
                   "body-sha256", "signed-at")

# The four lines a stale item changes under a signature that still
# verifies — digests, maturity and model, never action/item/body-sha256
# (those are `mismatch`, a forged-for-another-act proof) and never
# signed-at (the window already checked that).
_STALE_FIELDS = ("specification-sha256", "definition-of-done-sha256",
                 "maturity", "model")


class ActStale(Exception):
    """The signature verifies over the sent envelope, but the item changed
    after the person looked: `changed` names which envelope lines differ
    from the Library's own (409 `stale`)."""

    def __init__(self, changed: list[str]):
        self.changed = changed
        super().__init__(f"stale: {', '.join(changed)}")


def any_act_header_present(headers) -> bool:
    """Whether the request carries any of the three `Library-Act-*`
    headers — the signal a route reads to choose the signed-act path over
    today's unchanged one. A route that sees `False` here must behave
    exactly as it did before this module existed."""
    return any(headers.get(name) for name in ACT_HEADERS)


def _field_digest(value: str | None) -> str:
    """A prose field's envelope value: the full sha256 hex digest, or the
    empty string when the field is null or empty — the contract's own
    rule (no sentinel word, since any word is a legal model name), matching
    `app._full_sha256`'s "null and empty both record as missing" without
    importing `app` (which imports this module)."""
    if not value:
        return ""
    return hashlib.sha256(value.encode()).hexdigest()


def _parse_envelope(raw: bytes) -> dict[str, str]:
    """`raw` as the nine `\\n`-terminated lines the contract's envelope
    shape requires, as `{field: value}` — or raise `ProofRefused
    ('malformed')`."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ProofRefused("malformed", "the envelope is not valid UTF-8") from None
    lines = text.split("\n")
    if not lines or lines[-1] != "":
        raise ProofRefused(
            "malformed", "the envelope does not end in a single newline")
    lines = lines[:-1]
    if len(lines) != 1 + len(ENVELOPE_FIELDS) or lines[0] != ENVELOPE_PREFIX:
        raise ProofRefused(
            "malformed",
            "the envelope is not nine \\n-terminated lines in the fixed order")
    values: dict[str, str] = {}
    for name, line in zip(ENVELOPE_FIELDS, lines[1:]):
        prefix = f"{name}:"
        if not line.startswith(prefix):
            raise ProofRefused(
                "malformed", f"the envelope's {name!r} line is missing or "
                             f"out of order")
        values[name] = line[len(prefix):]
    return values


def build_envelope(*, action: str, item_id: str, specification: str | None,
                   definition_of_done: str | None, maturity: str | None,
                   model: str | None, body_sha256: str,
                   signed_at: str) -> bytes:
    """The Library's own envelope bytes — the only ones that authorize.
    Built from the route (`action`, `item_id`), the item's own row
    (`specification`, `definition_of_done`, `maturity`, `model`), the
    exact bytes of the request body the route read (`body_sha256`), and
    the sent envelope's own `signed-at` line.

    Raises `ProofRefused('malformed')` when the item's current `maturity`
    or `model` carries `\\n` or `\\r` — a value the contract's envelope
    shape cannot carry at all, and so cannot be signed.
    """
    for current in (maturity, model):
        if current and person_save.has_control_character(current):
            raise ProofRefused(
                "malformed",
                "the item's current maturity or model cannot be signed")
    lines = [ENVELOPE_PREFIX,
            f"action:{action}",
            f"item:{item_id}",
            f"specification-sha256:{_field_digest(specification)}",
            f"definition-of-done-sha256:{_field_digest(definition_of_done)}",
            f"maturity:{maturity or ''}",
            f"model:{model or ''}",
            f"body-sha256:{body_sha256}",
            f"signed-at:{signed_at}"]
    return ("\n".join(lines) + "\n").encode("utf-8")


def verify(*, action: str, item_id: str, specification: str | None,
          definition_of_done: str | None, maturity: str | None,
          model: str | None, body: bytes, headers,
          now: _dt.datetime | None = None) -> tuple[str, str, str]:
    """`(person_email, signing_certificate_sha256, proof_digest)` for a
    verified proof. `proof_digest` is the hex SHA-256 of the certificate's
    DER followed by the sent envelope bytes — the single-use key the
    caller records in the same transaction as the act it authorizes
    ("A proof is used once", §2.2), keyed on the certificate and the
    envelope rather than the signature, which has a second valid DER
    encoding of the same value.

    `headers` is anything with a `.get(name)` — a `Request.headers`
    mapping, in production. `specification`, `definition_of_done`,
    `maturity` and `model` are the item's row, read by the caller inside
    its own write lock, the same read the route's existing refusals use.
    `body` is the exact bytes of the request body the route read, before
    any JSON parsing.

    Raises `ProofRefused` (the route answers 403 `proof-refused`,
    `exc.reason` plus `exc.fields`) for a malformed, out-of-window,
    untrusted or inactive certificate, a bad signature, or a proof made
    for another action, item or body. Raises `ActStale` (409 `stale`)
    when the signature verifies over the sent envelope but the item
    changed under it.
    """
    now = now or _dt.datetime.now(_dt.timezone.utc)

    envelope_b64 = headers.get(ENVELOPE_HEADER)
    signature_b64 = headers.get(SIGNATURE_HEADER)
    certificate_b64 = headers.get(CERTIFICATE_HEADER)
    if not (envelope_b64 and signature_b64 and certificate_b64):
        raise ProofRefused(
            "malformed",
            "one or two of the three Library-Act-* headers are missing")

    try:
        envelope_bytes = base64.b64decode(envelope_b64, validate=True)
        certificate_der = base64.b64decode(certificate_b64, validate=True)
        # Validated here too, and discarded — `verify_ecdsa` below decodes
        # `signature_b64` itself, but only after this function has settled
        # that every header's base64 shape is sound, so a bad signature
        # header never surfaces as `verify_ecdsa`'s own `'signature'`
        # reason in place of this function's `'malformed'`.
        base64.b64decode(signature_b64, validate=True)
    except (ValueError, binascii.Error):
        raise ProofRefused(
            "malformed", "a Library-Act-* header is not valid base64") from None

    sent = _parse_envelope(envelope_bytes)
    signed_at_raw = sent["signed-at"]

    # Built now, right after the sent envelope's own shape is confirmed and
    # before the window or the certificate are even looked at: this is
    # still the 'malformed' category (an unsignable current maturity or
    # model), and it depends on nothing the rest of this function checks.
    body_sha256 = hashlib.sha256(body).hexdigest()
    ours = _parse_envelope(build_envelope(
        action=action, item_id=item_id, specification=specification,
        definition_of_done=definition_of_done, maturity=maturity,
        model=model, body_sha256=body_sha256, signed_at=signed_at_raw))

    signed_at = person_save.parse_signed_at(signed_at_raw)
    person_save.check_window(signed_at, now=now)

    try:
        cert = x509.load_der_x509_certificate(certificate_der)
    except ValueError:
        raise ProofRefused(
            "certificate", "the certificate is not valid DER") from None

    person_save.verify_signing_certificate(cert, signed_at=signed_at, now=now)
    person_save.verify_ecdsa(cert.public_key(), signature_b64, envelope_bytes)
    fingerprint = person_save.check_registry_active(cert)

    if (sent["action"] != ours["action"] or sent["item"] != ours["item"]
            or sent["body-sha256"] != ours["body-sha256"]):
        raise ProofRefused(
            "mismatch",
            "the signature was made for another action, item or body")

    changed = [name for name in _STALE_FIELDS if sent[name] != ours[name]]
    if changed:
        raise ActStale(changed)

    san_ext = cert.extensions.get_extension_for_oid(
        ExtensionOID.SUBJECT_ALTERNATIVE_NAME)
    email = next(n.value for n in san_ext.value
                if isinstance(n, x509.RFC822Name))
    proof_digest = hashlib.sha256(certificate_der + envelope_bytes).hexdigest()
    return email.strip().lower(), fingerprint, proof_digest
