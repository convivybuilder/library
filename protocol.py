"""Protocol version negotiation — the first-build item, built first.

ADR-0021 makes version negotiation a first-build item rather than an enterprise
follow-on, because **a protocol that gains versioning later has already shipped
one unversioned generation it must support forever**. So this module exists
before any endpoint does, and every request passes through it.

The contract is `platform/contracts/library-protocol` §1. Two rules matter here:

**The version travels in a header, and the path carries none.** Two version
channels drift, and then a reader has to know which one wins. A header is also
the channel negotiation can move — at Phase 5 the redeemed token pins a version
for its lifetime and this header must agree with it — and a path cannot be
negotiated, only rewritten.

**Within a version the Library only ADDS.** A new endpoint, a new optional
request field, a new field on a response. Removing a response field, changing a
field's type, tightening what a request must contain, or turning a refusal into a
permission are all version 2. Clients are required to ignore response fields they
do not recognise, which is what makes the additive half free.
"""
from __future__ import annotations

HEADER = "Library-Protocol"

# Every version this build can serve, newest last. A second entry appears here
# only alongside code that can actually serve it — an advertised version nobody
# implemented is worse than an absent one, because a client will select it.
SUPPORTED = (1,)
CURRENT = SUPPORTED[-1]

# The highest minor each major version in `SUPPORTED` serves, keyed by that
# major version. A minor adds request parameters that change which rows an
# existing route returns; it never changes the answer to a request that does
# not use them (contract §1). `MINOR[1] = 5` means this build serves `1.5` —
# a bare `1` is always `1.0`, since a client that never asks for a minor
# feature must see exactly what it always has.
MINOR = {1: 5}


def negotiate(raw: str | None) -> tuple[int | None, int | None, dict | None]:
    """The requested (major, minor), or `(None, None, refusal)` naming what
    this build serves.

    REQUIRED RATHER THAN DEFAULTED, and that is the whole point of building this
    first. Defaulting a missing header to `CURRENT` would let a client ship with
    no version at all, work fine, and then break on the day version 2 arrives —
    which is precisely the unversioned generation ADR-0021 exists to prevent. The
    cost is one header on every request; the alternative is a coordinated upgrade
    across every machine.

    `raw` is `MAJOR` or `MAJOR.MINOR`. A bare major negotiates minor 0, so
    `Library-Protocol: 1` and `1.0` are the same request.
    """
    if raw is None or not raw.strip():
        return None, None, {
            "error": f"every request must carry the {HEADER} header",
            "supported": list(SUPPORTED),
            "hint": f"send {HEADER}: {CURRENT}. It is required rather than "
                    f"defaulted, so that a client cannot ship unversioned and "
                    f"discover it on the day a second version exists.",
        }
    raw = raw.strip()
    major_part, sep, minor_part = raw.partition(".")
    try:
        major = int(major_part)
        minor = int(minor_part) if sep else 0
    except ValueError:
        return None, None, {
            "error": f"{HEADER} must be an integer or MAJOR.MINOR, got {raw!r}",
            "supported": list(SUPPORTED),
        }
    served_minor = MINOR.get(major, 0)
    if major not in SUPPORTED or minor < 0 or minor > served_minor:
        # NAMES WHAT IT CAN SERVE, which is the behaviour every other hard
        # refusal in the platform has. A bare "unsupported" leaves the client
        # guessing between downgrade and upgrade.
        return None, None, {
            "error": f"this Library cannot serve protocol version {raw}",
            "supported": list(SUPPORTED),
            "minor": {str(m): n for m, n in MINOR.items()},
            "hint": ("downgrade to a major in `supported`, at a minor no "
                     "higher than the one `minor` names for it, or upgrade "
                     "the Library — the two halves are deployed separately "
                     "and are expected to drift (ADR-0021)"),
        }
    return major, minor, None
