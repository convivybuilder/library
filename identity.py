"""Who is asking, and what they may do — checked HERE, in the service.

Contract §2. **A client-side check is not one.** `agentctl` and Orient are
separate deployables on separate machines, and a control the caller enforces is a
control the next caller omits. So every capability decision lives in this process,
and the client's job is to present a credential and read a refusal.

**Deny-by-default falls out of the shape**: an unknown role maps to an empty
capability set, so a token whose role nobody has thought about can do nothing
rather than everything.

This still reads a plaintext token file — by default the Library's own
(`~/.library/api-tokens.json`), and on macstudio today the same file Orient does,
since `LIBRARY_API_TOKENS` points there — so the shadow can be verified with
the callers that already exist rather than a parallel set nobody uses. **§7's
`POST /tokens/redeem` does not replace it; the two paths run side by side.** A
bearer value with the `card.` prefix (`credential_binding.CARD_PREFIX`) never
reaches this file or the approved-client one — it goes straight to
`_resolve_card`, which reads `library_cards` by the secret's hash, the
identity the Library itself minted at redemption
(library/specs/library-card-credential-and-revocation-plan §2). Everything
else still resolves the way this module always has — except a `sha256:<hex>`
key, which `mint_credential.py --hashed` writes in place of a plain token so
the plaintext never sits in either file (`_match_entry`, platform/decisions/
0107); a plain key is still matched exactly as before.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import json
import os
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path

import credential_binding
import library_cards
import store


def resolve_tokens() -> Path:
    """Where `TOKENS` resolves: `LIBRARY_API_TOKENS` if set, else the
    Library's own file, beside `CLIENT_TOKENS`. A function rather than an
    inline expression so a test can call it again after changing `HOME` or
    the variable, without reloading the module."""
    return Path(os.environ.get(
        "LIBRARY_API_TOKENS",
        str(Path.home() / ".library" / "api-tokens.json")))


TOKENS = resolve_tokens()

# THE APPROVED-CLIENT CREDENTIAL, IN ITS OWN FILE, READ BY THE LIBRARY ONLY
# (ADR-0038). `api-tokens.json` above is the Library's own agent/system
# credential store — on macstudio today, via `LIBRARY_API_TOKENS`, the same live
# file Orient does — and adding a new `kind` value there would be a change to
# a running auth path this PR has no business touching. Same JSON shape as
# that file — RAW TOKEN → {name, products} — and every entry here resolves to
# `kind = "approved_client"`.
#
# **THE KEY IS THE BEARER TOKEN ITSELF, NOT A HASH OF IT — WITH ONE NAMED
# EXCEPTION.** `resolve()` below looks the incoming token up with
# `_match_entry(_client_tokens(), token)`, and `_tokens()` is keyed the same
# way, so both of these files are plaintext secret stores and must be
# protected as such — 0600, in a 0700 directory — for every entry whose key
# is not the `sha256:<hex>` shape `mint_credential.py --hashed` writes
# (`_match_entry`, `HASHED_KEY_RE`). This comment said "token hash" until
# 2026-09-18, which is the dangerous direction to be wrong in: a reader who
# believes the file holds only digests has no reason to guard it, and
# `credential_bindings` storing a real SHA-256 makes the claim plausible.
# Every existing test fixture and `bootstrap_library.py` key it by the raw
# token, and still do — `--hashed` is a minting-time choice, not a new
# default.
CLIENT_TOKENS = Path(os.environ.get(
    "LIBRARY_CLIENT_TOKENS", str(Path.home() / ".library" / "client-tokens.json")))

# Capability sets per role. Deny-by-default: a capability nobody thought to
# grant a role is absent rather than assumed, so a gap in this table refuses
# rather than admits.
ROLE_CAPS: dict[str, frozenset[str]] = {
    "agent": frozenset({"item.read", "course.read", "signal.read",
                        "reference.read", "reference.checkout",
                        "reference.admit",
                        "item.create", "item.claim", "item.resolve",
                        "item.comment", "course.write", "signal.create",
                        "policy.read", "ledger.read", "ledger.spend",
                        "merge.admit", "merge.report", "token.redeem",
                        "roster.read", "review_record.read",
                        "bundle.issue", "bundle.redeem", "signing.verify"}),
    "system": frozenset({"item.read", "course.read", "signal.read",
                         "signal.customer", "reference.read",
                         "reference.checkout", "reference.admit",
                         "item.create", "item.claim", "item.resolve",
                         "item.comment", "course.write", "signal.create",
                         "signal.create_customer",
                         "signal.create_review",
                         "review_record.create", "review_record.read",
                         "policy.read", "ledger.read", "ledger.spend",
                         "merge.admit", "merge.report", "token.redeem",
                         "roster.read", "bundle.issue", "bundle.redeem",
                         "signing.verify"}),
}

# **A LITERAL FOUR-CAPABILITY SET, NEVER DERIVED FROM `agent`** (library epic
# E46, issue_01M7EA621HHHRG8PJ10G798FXF, the operator's ruling in Deck,
# 2026-11-14: "build to them exactly; do not widen or narrow the capability
# set"). `agent` grants far more than these four, and writing `reader` as an
# expression over `agent`'s set — a subset, a filtered copy — would let a
# later capability added to `agent` decide whether a reader gains it too,
# silently, the moment somebody edits a dict nowhere near this one.
# `customer_reader` and `orchestrator` below are unions over `agent` because
# each is supposed to track every capability `agent` carries plus one more; a
# reader is the opposite case, a role whose whole reach is these four
# capabilities and nothing `agent` does or ever will hold alongside them.
#
# **EVERY WRITE CAPABILITY IS ABSENT, STRUCTURALLY**: no `item.create`,
# `item.claim`, `item.resolve`, `item.comment`, `course.write`,
# `signal.create`, `reference.checkout` or `reference.admit`.
# `resolve_capabilities` reads this literal set and nothing an entry's
# `grants` might add can widen it, because `_entry_capabilities` refuses a
# `grants` field on a `reader` entry outright (see its own comment below) —
# there is no second path onto a capability this line does not name.
ROLE_CAPS["reader"] = frozenset(
    {"item.read", "course.read", "signal.read", "reference.read"})

# **`signing.verify` GATES `GET /signing-certificates/{fingerprint}`**
# (platform/contracts/library-protocol §2.2), the read `kb apply` makes to
# check a signed knowledge save's certificate before writing. **Its own
# capability, not a reuse of `reference.admit`** — the route answers a
# question about a signing certificate, a resource `reference.admit` (which
# gates a knowledge write's admission) has nothing to do with, and the
# deny-by-default table refuses a capability that was never named for a
# route rather than one that happens to share a caller with another.
#
# **On BOTH literal role sets, `agent` and `system`**, matching `token.
# redeem`'s reason above: the two are parallel literals rather than one
# derived from the other, so a capability meant for both has to be written
# into both or the role that missed out simply refuses with nothing in the
# table looking wrong. `kb apply` runs as whichever of the two its own
# credential resolves to.
#
# **It is not human-reserved.** §2.2 states the grant directly ("granted to
# the agent and system roles ... not human-reserved and not product-
# scoped"): checking whether a signing certificate is active is a question,
# not an act only a verified human's client may take, so it is absent from
# `HUMAN_RESERVED_CAPS` and reaches `approved_client` structurally, through
# the `system` union below, rather than as a listed exception to it.

# **`machine.verify` GATES `GET /machine-certificates/{fingerprint_sha256}`**
# (platform/decisions/0066), the read the Bosun makes against the Library's
# `machine_certificates` registry when a session registers, in place of the
# Bosun keeping its own list — one enrollment and one revocation then govern
# both servers.
#
# **ON NO ROLE SET AT ALL, UNLIKE `signing.verify` ABOVE — not `agent`,
# not `system`, not `approved_client`.** `signing.verify` serves `kb apply`,
# which authenticates as whichever of `agent` or `system` its credential
# resolves to, so that capability belongs to both roles outright. This one
# has exactly one caller, the Bosun's own registration check, and nothing
# argues for handing every `agent` and `system` credential on the machine —
# the github-capture poller and every dispatched coder included — a read of
# the registry that decides which machines may authenticate a session.
#
# **GRANTED ONLY THROUGH AN ENTRY'S OWN `grants`** (`mint_credential.py
# --grants machine.verify` is the supported path, on either file, because
# `_entry_capabilities` reads `grants` on every kind), so it is in
# `GRANT_ONLY_CAPS` below rather than a role literal: naming it in
# `ROLE_CAPS` would hand it to
# every credential of that role, and the whole point is that only the one
# credential minted for the Bosun holds it. It is not human-reserved either
# — `--file agents` cannot name a human-reserved capability in `grants` at
# all (`_entry_capabilities`), and this one is a question about a machine's
# certificate, not an act reserved to a verified human's client.
#
# **`ledger.spend.subscription` GATES `lane: "subscription"` AND
# `lane: "openai-subscription"` ON `POST /ledger-entries`**
# (issue_01M35QG5NA13JE8FQVM9XET4HD, platform/decisions/0057,
# issue_01M58502RQC0XDAC1D704XQW5B). `ledger.spend` alone, held by every
# `agent` and `system` credential, says a caller may report spend; it says
# nothing about which LANE it may claim, and `store.NON_ENFORCEABLE_LEDGER_
# LANES` names the lanes `ledger_days` and every threshold and checkout
# check skip. Without a second gate, any `ledger.spend` holder could tag
# real, metered-gateway spend with one of those lanes and keep it out of
# enforcement while it still reads as reported. The one capability covers
# both lanes rather than one per subscription, because the question it
# answers — may this credential claim spend the Library cannot enforce — is
# the same question for either.
#
# **ON NO ROLE SET AT ALL, for `machine.verify`'s reason above**: handing this
# to every `agent` and `system` credential is the exact gap the capability
# exists to close, so `ROLE_CAPS` never names it, on any role including
# `approved_client`.
#
# **GRANTED ONLY THROUGH AN ENTRY'S OWN `grants`** (`mint_credential.py
# --grants ledger.spend.subscription`), the same path
# `machine.verify` takes: a deliberate, auditable grant to the one credential
# that can back the claim — the Bosun's subscription reporter — rather than a
# role everything of that kind inherits. It is not human-reserved: `--file
# agents` cannot name a human-reserved capability in `grants` at all
# (`_entry_capabilities`), and the Bosun's reporter credential is not a
# verified human's client.
#
# **`signal.post_draft` GATES READ ACCESS TO A `kind = 'post_draft'` ROW**
# (CQ·228, Orient's E26, issue_01M584RKNA5KKFXE00GSHKEEYD). A draft Writing
# Desk post is an ordinary Archive record once E26 lands, walled the way
# `app._post_draft_wall` describes: every list, count, search and facet
# route excludes it, and a single-row read answers 404, unless the caller
# holds this capability. Writing one still needs only `signal.create` — the
# wall is read-only.
#
# **ON NO ROLE SET AT ALL, for `machine.verify`'s reason above**: the spec
# this capability implements says a draft "is readable only by people who
# hold Writing Desk write access", which is a question Orient alone answers
# per viewer — handing this to every `agent` or `system` credential would
# make every one of them able to read every draft, which is not what any
# role needs today.
#
# **GRANTED ONLY THROUGH AN ENTRY'S OWN `grants`**, the same path
# `machine.verify` and `ledger.spend.subscription` take: Orient's
# `approved_client` token names it in `grants` so Orient can read drafts
# back and gate them per viewer itself. Not human-reserved: a draft's
# readability is Orient's own question to answer, not an act reserved to a
# verified human's client.
#
# **`reference.sync` GATES ALL THREE OF `GET /reference/sync`, `POST
# /reference/sync/repository` AND `POST /reference/sync/index`**
# (library/specs/reference-room-sync-over-the-listener §2). The three routes
# let a Library running in its own account receive the Reference Room's
# index as rows and the knowledge repository as a git bundle, and together
# they can overwrite `LIBRARY_KB_INDEX` and fetch into `LIBRARY_KB_REPO` — a
# capability every `agent` or `system` credential holding it could use to
# make the served index and repository say whatever it sends, which is why
# it is not on either role.
#
# **ON NO ROLE SET AT ALL, for `machine.verify`'s reason above**: the spec
# names one caller, the account running `agentctl kb sync`, and nothing
# argues for handing every `agent` and `system` credential on the machine —
# a dispatched coder included — a write that replaces the Reference Room's
# served content.
#
# **GRANTED ONLY THROUGH AN ENTRY'S OWN `grants`**, the same path
# `machine.verify` takes: Shipwright's install step mints it for the one
# credential that runs `kb sync`. Not human-reserved: syncing the Reference
# Room is that credential's own question to answer, not an act reserved to a
# verified human's client. On a single-account install nothing holds this
# grant, so all three routes answer 403 and neither `LIBRARY_KB_INDEX` nor
# `LIBRARY_KB_REPO` can be overwritten over the listener at all.
#
# `registry.read` is the fourth member; its own comment block, below, says
# why. `token.revoke` and `token.read` are the fifth and sixth; theirs
# follows `registry.read`'s. `reference.sync`, the seventh, is explained
# above. `item.merge_reconcile` is the eighth; its own comment block follows
# `token.revoke`'s. `reference.person_save`, the ninth, is explained next.
#
# **`reference.person_save` GATES `POST /reference/person-saves`**
# (platform/contracts/library-protocol §2.2, platform/decisions/0104). The
# route verifies a Deck signature or an Orient statement against inputs this
# process alone holds, then commits and pushes inside the Library's own
# account — the knowledge write credential decision 0104 moves out of every
# agent's reach. Holding this capability lets a caller SUBMIT a save; only a
# proof that verifies makes it land, so the capability is not itself a write
# grant the way `signing.write`/`machine.write` are.
#
# **ON NO ROLE SET AT ALL, for `machine.verify`'s reason above**: the
# contract names one caller, the Bosun's `agentctl kb apply`, and nothing
# argues for handing every `agent` or `system` credential on the machine —
# a dispatched coder included — a route that commits and pushes to the
# knowledge repository's main under a credential agents never hold.
#
# **GRANTED ONLY THROUGH AN ENTRY'S OWN `grants`** (`mint_credential.py
# --file agents --name <name> --grants reference.person_save --withholds
# <every capability the agent role grants>`), the same path `machine.verify`
# and `reference.sync` take: one token-file credential, minted for `kb
# apply` alone, holding `reference.person_save` and nothing else.
#
# **MINTED WITH NO `--crew`.** A crew credential resolves only while the
# project registry holds that crew's row (its entity is read from there on
# every request), and an install with no such crew refuses the token with
# 401. Shipwright's rehearsal r52 of Orient's account move hit exactly that
# with `--crew bosun` on an install that has no Bosun crew. The route reads
# the caller's identity only for this capability: the lease it takes is
# held by the request's `owner`, and the commit's `KB-Write` and
# `KB-Person` trailers carry that owner and the person the proof verified,
# so a crew on this credential would attribute nothing. **Not a
# library card** (§2.6) — the five fixed capabilities `ROLE_CAPS
# ["library_card"]` lists are the whole of that kind's reach, and this
# route's caller authenticates as whichever of `agent`/`system` its own
# credential resolves to, narrowed by `withholds` down to this one
# capability.
#
# **NOT HUMAN-RESERVED.** Submitting a save for verification is the Bosun's
# own service credential's question to answer, not an act ADR-0038 reserves
# to a verified human's client — the human-ness of the save is what the
# proof itself attests, not the credential that forwards it.
#
# `reference.person_save`, the ninth, is explained above; `item.signed_act`,
# the tenth, follows.
#
# **`item.signed_act` GATES A SIGNED PROOF ON `POST /items/{item_id}/approve`,
# `/decline` AND `/model`** (platform/contracts/library-protocol §2.2's
# "Signed item acts", the 2026-11-06 amendment to platform/decisions/0087).
# Holding it, alongside `course.write` on `/approve` and `/decline`, lets a
# caller ATTEMPT one of the three acts by a signed proof instead of the
# route's ordinary reserved capability; only a proof that verifies — a
# Touch ID press by a registered signing certificate — makes the act land,
# so this capability is not itself `epic.approve`/`item.model` by another
# name, the same "submitting is not landing" shape `reference.person_save`
# has.
#
# **NEVER GATED ON `ident.kind == "human"`, AND NEVER WILL BE**
# (platform/decisions/0087's own trap section): `resolve()` produces no such
# kind, for Deck's credential or any other, so the gate is this capability,
# full stop — the proof's certificate is what stands for the human.
#
# **ON NO ROLE SET AT ALL, for `machine.verify`'s reason above**: handing
# every `agent`/`system`/`approved_client` credential a second way into
# `/approve`/`/decline`/`/model` would widen exactly what the 2026-11-06
# amendment narrows Deck's bearer away from. **NOT HUMAN-RESERVED either**,
# for the same reason `reference.person_save` is not: the human-ness of the
# act is what the certificate's proof attests, not a fact about the
# credential that carries it, so an entry of kind `agent` or `system` may
# name it in `grants` (`_entry_capabilities`'s human-reserved refusal never
# applies to a capability outside `HUMAN_RESERVED_CAPS`).
#
# **GRANTED ONLY THROUGH AN ENTRY'S OWN `grants`**, the path every
# capability above takes: Deck's own client-token entry is re-minted with
# `--grants item.signed_act --holds-reserved=` once this route serves these
# proofs and Deck sends them (the epic's own rollout order) — narrowing Deck
# off `epic.approve` and `item.model` at the same moment it gains this one.
# Until that re-mint, Deck's unnarrowed entry reaches `/approve`, `/decline`
# and `/model` exactly as it does today, through the reserved capability
# each already requires; a request that also carries a proof is checked as
# a signed act all the same; see the contract section itself for that
# rollout detail.

# **`theme.write` GATES `PUT /themes/palette` AND `PUT /projects/{slug}/
# theme`** (CQ·272, platform/contracts/library-protocol §6.10). Deck computes
# a crew's theme and the colours each theme name stands for; these two
# routes are the one write surface that lets it hand both to the Library,
# which stores what it is given and checks only the shapes §6.10 states.
#
# **ON NO ROLE SET AT ALL, for `machine.verify`'s reason above**: handing
# this to every `agent` or `system` credential would let any dispatched
# coder overwrite the palette or a project's theme, which is not a reach
# anything but Deck's own credential needs.
#
# **GRANTED ONLY THROUGH AN ENTRY'S OWN `grants`** (`mint_credential.py
# --grants theme.write`), the path `machine.verify` takes: the Deck app's
# entry in the client-token file is re-minted with this grant once §6.10 is
# served (the section's own rollout note), and nothing else holds it today.
#
# **NOT HUMAN-RESERVED.** Deck's own computation of a theme and a palette is
# that service's question to answer, not an act ADR-0038 reserves to a
# verified human's client.
GRANT_ONLY_CAPS = frozenset({"machine.verify", "ledger.spend.subscription",
                             "signal.post_draft", "registry.read",
                             "token.revoke", "token.read",
                             "reference.sync", "item.merge_reconcile",
                             "reference.person_save", "item.signed_act",
                             "theme.write"})

# **`roster.read` GATES `GET /roster`, `GET /profiles` AND `GET /profiles/
# {project}/{variant}`** (issue_01M19QPV0J72EK1NDB0H8KT5EM), the read
# surface over the two tables `roster.write` already gates for writes below.
#
# **A NEW CAPABILITY RATHER THAN REUSING `reference.read`**, because the
# rows these routes serve live in the control database `crew_registry.py`
# writes to, not the knowledge index `reference.py` reads — `policy.read` is
# the existing neighbour this follows: a control-database read served to
# every agent and system credential, its own literal entry rather than a
# reuse of a capability that happens to be granted to the same callers today
# for an unrelated reason.
#
# **On BOTH literal role sets, `agent` and `system`, matching `policy.read`
# beside it** — the two are parallel literals rather than one derived from
# the other (`token.redeem`'s comment above states why a shared grant has to
# be written into both), and there is no reason a crew's roster or its
# profiles should be visible to one and not the other: every current holder
# of `policy.read` is exactly who needs to resolve a profile before a
# dispatch. **Granting it does not widen `roster.write`** — that capability
# sits nowhere but `orchestrator`, unaffected by this addition, so an
# ordinary `agent` or `system` credential can read a profile's resolved
# document set without gaining any ability to change which agents exist or
# which documents a profile selects.

# **`registry.read` GATES `GET /registry`** (CQ·241, platform/decisions/
# 0098's 2026-10-25 amendment), the whole project registry as the Chart
# House holds it — private crews included, because agent-platform needs
# them to hide those crews from an ordinary caller.
#
# **A NEW CAPABILITY RATHER THAN REUSING `roster.read`**, for `roster.
# read`'s own reasoning above: the rows this route serves live in a
# different table (`project_registry`, not `roster_agents`/`profiles`),
# and a capability names the resource it gates rather than borrowing one
# that happens to be held by the same callers today.
#
# **ON NO ROLE SET AT ALL: GRANTED ONLY THROUGH AN ENTRY'S OWN `grants`**,
# the path `machine.verify` and `ledger.spend.subscription` take
# (`mint_credential.py --grants registry.read`). The route
# withholds nothing, so every private crew's slug, repos and kb settings
# reach whoever holds this. On `agent` or `system` it would reach every role
# built as a union over them: `customer_reader`, `orchestrator` and
# `approved_client` (security-reviewer, PR #332, round 1), and every
# product-scoped token besides, since the route does not scope by product.
# Only the credentials agent-platform's registry reader runs under need it,
# so those entries name it.
#
# **NOT HUMAN-RESERVED.** The reader that needs it is an agent process,
# not an act ADR-0038 reserves to a verified human's client.

# **`token.revoke` GATES `POST /tokens/revoke`, AND `token.read` GATES `GET
# /tokens/{card_id}`** (library/specs/library-card-credential-and-revocation-
# plan §4). Two capabilities rather than one because ending a card and
# reading its state are different acts the plan's open points keep apart —
# the Bosun's E15·4 needs the first to end a run's card and the second to
# learn why one it didn't end stopped working, and a future caller of
# either alone must not get the other for free.
#
# **ON NO ROLE SET AT ALL — not `agent`, not `system`, not
# `approved_client`, and never on `library_card` itself**: §3's table is
# this credential's whole capability set, and it does not include either.
# A card cannot revoke itself or another card, and handing either
# capability to every `agent` or `system` credential would let any
# dispatched coder end another run's card.
#
# **GRANTED ONLY THROUGH AN ENTRY'S OWN `grants`** (`mint_credential.py
# --grants token.revoke,token.read`, `--file agents`), the path
# `machine.verify` and `ledger.spend.subscription` take above: §4 says both
# are minted onto the Bosun's service credential when E15·4 needs them, and
# onto Orient's the same way if a human control is ever built — a
# deliberate, auditable grant to the few credentials that may end or read
# back a run's card, not a role every credential of that kind inherits.
#
# **NOT HUMAN-RESERVED.** Ending or reading a card is a question the
# Bosun's own service credential answers, not an act ADR-0038 reserves to a
# verified human's client.

# **`item.merge_reconcile` GATES `POST /items/{item_id}/merge-reconcile`**
# (platform/contracts/library-protocol §6.9), the route that closes a
# `pr-open` item once its own linked PR has merged, confirmed on GitHub by
# the caller. It ends the live lease taken for that item — whoever holds
# it, whatever crew it is recorded under — which is the reserved act
# ADR-0026 otherwise puts behind a human: every other route refuses to
# break another holder's live lease, and `/release` and `/checkout` both
# refuse `force` from a non-human caller.
#
# **ON NO ROLE SET AT ALL, for `machine.verify`'s reason above.** Handing
# this to every `agent` or `system` credential would let any dispatched
# coder end any other session's hold by naming the right item, which is
# exactly the breach ADR-0026 reserves to a human. Not human-reserved
# either: the credential that holds it is not an `approved_client` acting
# for a verified human, it is the one service credential minted for this
# one job, and §6.9 trusts it because the caller — not the Library —
# confirmed the merge on GitHub first.
#
# **GRANTED ONLY THROUGH AN ENTRY'S OWN `grants`** (`mint_credential.py
# --grants item.merge_reconcile --file agents --crew bosun --withholds
# <every agent-role capability except item.read>`), the path
# `machine.verify` and `token.revoke` take above: a deliberate, auditable
# grant to the Keel's merge-reconcile job alone, holding `item.read` and
# `item.merge_reconcile` and nothing else. `item.read` needs no `--grants`
# of its own — it is already in `ROLE_CAPS["agent"]`, and `--withholds`
# leaves it the one `agent`-role capability standing. The issue-pr-reconcile
# job's credential and `agent-platform-token` do not hold either.

# **`bundle.issue` AND `bundle.redeem` GATE `POST /bundles` AND `POST
# /bundles/redeem`** (issue_01M2VCWQXTF5EGHD1X1J3P4RTJ), the individuation
# bundle's two halves (`bundles.py`, `platform/decisions/0085`). Two capabilities
# rather than one because the two acts belong to different parties: the Bosun
# asks the Library what a dispatch needs, and the individuator redeems the
# answer. Nothing distinguishes those parties by credential today, so both are
# granted to the same roles, and a later split of the two callers narrows one
# capability without touching what the other holder already relies on.
#
# **On BOTH literal role sets, `agent` AND `system`, for `token.redeem`'s
# reason above**: the two are parallel literals rather than one derived from
# the other, and the Bosun and the individuator authenticate with whichever of
# the two their credential resolves to. Written into one only, the other
# refuses with nothing in the table looking wrong. `customer_reader` and
# `orchestrator` derive from `agent` and `approved_client` from `system`, so all
# five kinds hold both.
#
# **NEITHER CAPABILITY WIDENS WHAT A CALLER MAY READ.** A bundle is Reference
# Room documents, which every `reference.read` holder already reads and which
# are deliberately not product-scoped (`reference.py`'s module docstring). What
# a bundle route adds is the selection, never access. The item path still scopes
# by the item's product, and answers an out-of-scope item exactly as an absent
# one. Nothing here is human-reserved, so neither capability appears in the
# `approved_client` union below.

# **`signal.create_review` GATES THE SIGNAL KINDS THAT RECORD A REVIEW OUTCOME**
# (issue_01M0R0BFE0CFHJM6XR5NG13PF4). A `review_verdict` or `review_comment`
# capture is the row a conditions-based merge admission would read — who approved
# a PR, at which head. If its writer can mint it, a coder wanting its own work
# merged writes its own approval, and the gate reads a field its subject controls.
#
# **`agent` is the identity the gate exists to exclude**, and the grant sits on
# `system` because the GitHub capture poller — the only current writer of these
# kinds, in `github_capture.py` — resolves to `kind: system` in api-tokens.json.
#
# **It follows the `signal.create_customer` shape rather than the approved-client
# literal one.** `approved_client` derives from `system` and `customer_reader`
# from `agent`, so a grant on the `system` literal reaches the former and stays
# off the latter structurally, and a later grant to `agent` is a deliberate edit
# rather than a copy-paste accident. The human-reserved capabilities are literals
# in the approved-client union for the opposite reason: they must NOT ride along
# with everything `system` holds, where this one must.

# **`review_record.create` GATES `POST /review-records` FOR THE SAME REASON
# AND ON THE SAME LITERAL, `system`** (issue_01M2HS3Q36RE5F82QXRN4Z0D0K). A
# review record is the row the merge gates the epic "All reviews are memory"
# builds will read, so the identity that can mint one must exclude `agent`
# for exactly the self-approval reason above — an `agent`-role coder wanting
# its own work merged must not be able to write its own `run-verified`
# record. The write route decides `auth` itself regardless of what the
# caller claims, which narrows the risk a self-write could do, but granting
# the capability to `agent` at all would still let a coder mint an
# `unverified` record naming any verdict it likes, which is a review that
# was never reviewed reaching the same read surface as one that was.

# **`review_record.read` IS GRANTED ON BOTH LITERAL ROLE SETS, `agent` AND
# `system`, MATCHING `signal.read`'S OWN PLACEMENT**
# (issue_01M2HS42EA7V4DEXQX1R1PWS9Y). The three readers the epic names span
# both: the Bosun's gates are an `agent`-kind caller (the comment on
# `merge.admit`/`merge.report` above states this directly), a session
# starting work is likewise `agent`-kind, and Deck and Orient authenticate
# as `system`-derived `approved_client`. Unlike `review_record.create`,
# there is no self-approval risk to keep off `agent` here — reading a
# record back, including an `unverified` one with its `auth_reason`, tells
# a caller nothing it could not already infer from having posted the review
# itself, and every route this capability gates still scopes by product
# before returning a row.

# **`token.redeem` IS GRANTED ON BOTH LITERAL ROLE SETS, `agent` AND
# `system`**, matching `merge.admit`/`merge.report`'s comment above for the
# same reason: `agent` and `system` are parallel literals rather than one
# derived from the other, so a capability meant for both has to be written
# into both or the role that missed out simply refuses with nothing in the
# table looking wrong. The Individuator redeems on the agent's behalf and
# authenticates with whichever of the two roles its own credential resolves
# to today (`identity.py`'s module docstring — Phase 5 still reads the same
# token file Orient does), so `POST /tokens/redeem` cannot be reached with
# only one of the two granted.

# **`merge.admit` AND `merge.report` ARE GRANTED ON BOTH LITERAL ROLE SETS,
# `agent` AND `system`** (`issue_01M0EQTMZMAB93V9FFP4AD52JK`). They reach
# `customer_reader` and `approved_client` from there, through the unions below
# that derive from those two.
#
# **`agent` and `system` are PARALLEL literals, not one derived from the other,
# and a capability meant for both has to be written into both.** Adding it to
# only one is a silent half-grant: the role that missed out simply refuses, with
# nothing in the table looking wrong. An earlier draft of this comment claimed
# `system` inherited from `agent` — it does not, and the grant above is in two
# places because it has to be.
#
# The Bosun is an `agent`-kind caller and neither route is human-reserved —
# asking whether a merge may happen is a question, the same way
# `/reference/admission` is "not human-reserved" — and the table is
# deny-by-default, so the capability has to be named explicitly rather than
# assumed from `reference.admit`, which gates a different resource.
#
# `merge.report`'s grant is sized for what `POST /merge/outcome` does TODAY —
# accept, validate, record a signal, answer — not for what it will do once
# reconciliation is real. Releasing a lease and moving a work item out of
# `pr-open` are privileged operations; when that lands, this grant may need
# narrowing to keep from handing every `agent` credential a lease-release it
# does not have today.

# **EVERYTHING `agent` HOLDS, PLUS PERMISSION TO READ CUSTOMER CONTENT — AND
# DELIBERATELY NOT PERMISSION TO CREATE IT.** Those two are the one write the
# role table exists to keep apart, and until now they were welded together:
# `agent` had neither, `system` had both, and capabilities are granted as whole
# roles, so a credential that needed to READ captured customer mail could only
# get it by also gaining the ability to MINT customer-class rows.
#
# **The gap was live rather than theoretical.** The Gmail capture job writes
# every captured message `privacy_class = customer`, so all captured mail is
# invisible to every `agent`-role credential, including the one the ops MCP
# tools present. A search does not refuse — the rows are simply absent, which is
# the correct disclosure behaviour on the read side and also why the absence
# reads as "not captured" rather than "not permitted", and cost a steward
# session most of an afternoon before anyone reached for the token file.
#
# The one-line alternative was `"kind": "system"` on that token. It would have
# worked and it would have handed `signal.create_customer` to every agent
# session using those tools (the operator, 2026-08-22, choosing the narrow version).
#
# **A union over `agent` rather than a third literal set**, for the reason the
# `approved_client` union below records: a copy is a thing that drifts. The
# absence of `signal.create_customer` here is therefore structural rather than
# remembered — it is absent because `agent` does not have it, so a later grant
# to `agent` would have to be a deliberate act rather than an accident of
# copy-paste. `tests/test_customer_reader_role.py` pins that absence anyway, because
# structural is not the same as asserted.
ROLE_CAPS["customer_reader"] = ROLE_CAPS["agent"] | frozenset({"signal.customer"})

# **EVERYTHING `agent` HOLDS, PLUS THE ABILITY TO CHANGE CREW COMPOSITION —
# A NEW KIND RATHER THAN A WIDER `system`** (the operator, 2026-09-04, on
# issue_01M19QP8S0QPKM0MN7XHYWNGKY: "the roster for a crew should be
# malleable and not need a pull request. the definition of each agent —
# whether in a crew or not — should be canon (in the KB)."). `roster.write`
# gates writing a `roster_agents` or `profiles` row through `crew_registry`
# — which agents exist, and which per-project profile selects which of
# them — and it must not land on `system`: the github-capture poller
# resolves to `kind: system` today, and granting it here would hand that
# poller the ability to change which agents exist. A kind nothing currently
# holds gives the capability somewhere to live without granting it to
# anyone yet; minting an actual credential of this kind for a co session is
# Bosun-side work, not this repo's.
#
# **The distinction this preserves: a crew's roster is malleable, but an
# agent's DEFINITION stays canon and pull-request-governed.** `crew_registry`
# never accepts a `model`, `tools`, `allowed_tools`, `disallowed_tools` or
# `gateway` field — those live in the Reference Room definition ARCH-134
# already protects — so this capability can never be used to plant a model
# pin outside review.
#
# A union over `agent` rather than a copy, matching `customer_reader` above:
# a copy is a thing that drifts, and every ordinary capability an
# `orchestrator` credential needs — reading courses, claiming items,
# spending against a ledger — is exactly what `agent` already grants.
#
# **`registry.write` JOINS `roster.write` HERE, FOR THE SAME REASON AND ON
# THE SAME ROLE** (CQ·242, platform/decisions/0098's 2026-10-25 amendment:
# agent-platform's `crew_registration.register` sends a new crew to the
# Library instead of writing `config/projects.json` itself). The steward and
# the cos register crews, and both already authenticate as `orchestrator`
# for `roster.write`. `registrar` below holds it too, alone, for the one
# credential agent-platform's own registration presents (CQ·246). Not
# human-reserved — registering a crew is
# an act a co's own session takes, not one ADR-0038 reserves to a verified
# human's client. It must not land on `system` or `agent`, for `roster.
# write`'s own reason: the github-capture poller resolves to `kind: system`
# today, and granting it there would hand that poller the ability to add a
# row to the project registry.
ROLE_CAPS["orchestrator"] = ROLE_CAPS["agent"] | frozenset(
    {"roster.write", "registry.write"})

# **A LITERAL ONE-CAPABILITY SET, NOT A UNION** — `registrar` holds
# `registry.write` and nothing else (CQ·246). It is the credential
# agent-platform's `agentctl crew register` and `agentctl crew create` present
# to `POST /registry/crews`, kept apart from agent-platform-token and from the
# registry reader so a leak of either cannot register a crew, and so the
# registry's `updated_by` names the registrar. An `orchestrator` narrowed with
# `withholds` would fail open instead: a capability later added to `agent`
# would reach it silently.
#
# **Not `registry.read`.** The route answers without it, and its refusals
# were built for a caller that cannot read the registry: a collision names
# only the caller's own value (`project_registry.register_crew`).
#
# **Not on `system` or `agent`**, for the reason the comment above gives. The
# `grants` refusal in `_entry_capabilities` is unchanged: an entry naming
# `registry.write` there is still refused for every kind but `orchestrator`,
# because a `registrar` holds it by role, not by grant.
ROLE_CAPS["registrar"] = frozenset({"registry.write"})

# **A LITERAL ONE-CAPABILITY SET, NOT A UNION** — `scope_operator` holds
# `registry.scope` and nothing else (platform/decisions/0107, library's
# read-scope slice 1, CQ·282). It is the credential the operator's
# `sudo agentctl crew-scope` mints into, through this file's `--hashed`
# minting path, so that the plaintext token exists only in the root-owned
# file that command reads — no agent process holds it, and no agent session
# can run `sudo` to mint one.
#
# **Not on `system` or `agent`, and no other role may carry it.** Widening
# `registry.scope` to an ordinary `agent` or `system` credential would let
# any dispatched coder narrow or widen any crew's own read scope, which is
# exactly the operator-only act decision 0107 reserves. `_entry_capabilities`
# refuses a `grants` entry naming it for any kind but `scope_operator`, the
# same shape `roster.write`/`registry.write` are refused for any kind but
# `orchestrator`.
#
# **Not human-reserved.** Setting a crew's read scope is the operator's own
# root-run command's question to answer, not an act ADR-0038 reserves to a
# verified human's client acting through the Library's ordinary credential
# boundary — the root-only minting path is what reserves it instead.
ROLE_CAPS["scope_operator"] = frozenset({"registry.scope"})

# **A LITERAL ONE-CAPABILITY SET, NOT A UNION** — `review_record_writer` holds
# `review_record.create` and nothing else (CQ·237, issue_01M5QE987V342E9NX422BTWW8J).
# This is the credential the Bosun gives a private dispatch's verdict-only
# server: a run under ADR-0043's wall has neither the general verdict MCP
# server nor a `system`-kind token, since `system` also reaches `signal.read`
# and every other capability that role carries, and a private crew's run must
# not read back anything through the credential that posts its own stamp.
#
# **Not `review_record.read`, deliberately.** The three readers the epic
# names — the Bosun's own gates, a session starting work, Deck and Orient —
# are already `agent`- or `system`-kind callers; this role exists only to let
# a private dispatch WRITE its own verdict-only row, never to read one back.
#
# **Scoped to one product the ordinary way, through the token entry's own
# `products` list** (`identity.in_scope`), not a new mechanism — the write
# route already resolves `repo_identity` to a product and refuses an
# out-of-scope caller with a 404, the same check every other credential goes
# through.
ROLE_CAPS["review_record_writer"] = frozenset({"review_record.create"})

# **A LITERAL ONE-CAPABILITY-SHAPE SET, NOT A UNION, AND NEVER NAMEABLE BY A
# TOKEN FILE** — `library_card` holds exactly the five capabilities
# library/specs/library-card-credential-and-revocation-plan §3 lists, and
# `_resolve_card` is the only place that ever constructs an `Identity` of this
# kind. There is no entry in either token file to grant or withhold against:
# `_resolve_card` builds the `Identity` directly from the `library_cards` row,
# so `grants`/`withholds` on this role are reachable only if some future
# caller started passing them to that constructor, which nothing does today.
#
# **`item.read` here still reaches only the card's one product**, through
# `Identity.products` exactly as every other role's does — this role is not
# how a card's `item.read` is narrowed to one WORK ITEM (that is `item_id`,
# checked once in `app._identify`, §3's "enforced once" paragraph). The operator ruled
# on 2026-11-06 that a card's `item.read` reaches one project for now ("let's
# try one project for now, we can expand it later if needed") — widening it is
# a version 2 change once a client exists (plan §10).
#
# **`item.claim`, `item.resolve` and `item.comment` are likewise product-wide
# by role**, and it is `app._identify`'s own `item_id` check — not this table
# — that narrows every non-GET route under `/items/{item_id}` to the one item
# a card's slip was checked out for. A role table has no way to express
# "this capability, but only against one row"; that is exactly why the check
# lives beside the route dispatch rather than here.
#
# **`reference.read` is listed here and can still be absent from
# `resolve_capabilities(ident).caps`** — `_resolve_card` withholds it when the
# slip carried no profile, because an unscoped `reference.read` would read the
# whole Reference Room (`ident.profile is None` means "no ceiling" to every
# other caller of `_bound_scope_clause`), which is not what a card with
# nothing to scope to should get. The capability's presence in `ROLE_CAPS`
# is what lets a card with a profile reach it at all; `withholds` is what
# keeps a card without one from reaching it by the "no ceiling" default.
#
# **Confirmed against real traffic rather than assumed** (plan §10): of 9,320
# runs the Bosun dispatched since 2026-10-07, 124 called `issue_checkout` or
# `issue_claim` — the population that would hold a card. Two called a signal
# tool and none called a Course tool; the Bosun accepts a 403 on those with no
# fallback to another credential, so this table grants neither.
#
# **Deliberately absent: `ledger.spend`, `ledger.read`, `token.redeem`,
# `bundle.*`, `token.revoke`, `token.read`, `item.create`, `signal.*`,
# `course.*`, `reference.checkout`, `reference.admit` and `merge.*`.** A
# revoked card must not lose a spend report, so `ledger.spend` stays on the
# Bosun's own reporting credential rather than the card that might be revoked
# mid-run; `ledger.read` is absent because the Bosun's token epic says an
# agent never learns its project's standing from a credential; a card cannot
# make or end a credential (`token.*`, `bundle.*`); and `item.create` is
# absent per library/decisions/0003 (only a co credential, the operator's login and
# Deck create a work item). No clause names any of the rest.
ROLE_CAPS["library_card"] = frozenset(
    {"item.read", "item.claim", "item.resolve", "item.comment",
     "reference.read"})

# **WHICH `kind` VALUES A TOKEN FILE MAY NAME, AND `approved_client` IS NOT ONE
# OF THEM.** `api-tokens.json` is the Library's own agent/system credential
# store; a kind there that minted an approved client would let that file grant
# the human-reserved capabilities ADR-0038 puts behind a separate file the
# Library alone reads. Enumerated rather than derived from `ROLE_CAPS`,
# precisely so that adding a role does not silently make it nameable by a
# token — that decision stays a second, deliberate edit.
#
# `orchestrator` IS nameable, unlike `approved_client`: it is minted the same
# way `system` and `customer_reader` are — an entry in that token file —
# rather than through the separate approved-client file ADR-0038 reserves for
# a verified human's client. Nothing names it there yet; adding the entry is
# Bosun-side. `review_record_writer` is nameable the same way, for the Bosun
# to mint when it dispatches a private crew's review. `registrar` is nameable
# the same way, for the one credential agent-platform's crew registration
# presents (CQ·246). `reader` is nameable the same way too (library epic
# E46): `mint_credential.py --kind reader` writes an entry naming it, and
# `_entry_capabilities` below refuses that entry a `grants` field, so naming
# the kind is the only lever this file gives a reader entry at all.
# `scope_operator` is nameable the same way, for the one root-owned
# credential the operator's `sudo agentctl crew-scope` mints and reads
# (platform/decisions/0107); `mint_credential.py` refuses `--kind
# scope_operator` without `--hashed`, so naming the kind alone is not
# enough to write a usable entry.
NAMEABLE_KINDS = frozenset({"system", "customer_reader", "orchestrator",
                            "review_record_writer", "registrar", "reader",
                            "scope_operator"})
assert "approved_client" not in NAMEABLE_KINDS
# `library_card` is minted by `_resolve_card` alone, off a `library_cards`
# row — never by a token file entry's `kind` field — for the same reason
# `approved_client` is excluded above (plan §3).
assert "library_card" not in NAMEABLE_KINDS

# EVERYTHING `system` HOLDS, PLUS THE HUMAN-RESERVED CAPABILITIES (ADR-0038).
# A union rather than a third literal set, so the two cannot drift apart the way
# five independent `== "customer"` comparisons once did (PR #4) — an approved
# client is never refused a capability `system` already has, because the union
# reads `system`'s set rather than a copy of it. `signal.ack` and `policy.write`
# appear nowhere else: neither `agent` nor `system` may hold either, at any
# protocol version, because the control is the credential boundary and not a
# check on what the caller claims to be doing.
#
# **THE HUMAN-RESERVED SET IS A NAMED CONSTANT, AND THE UNION READS IT.** A
# credential's own entry can now grant capabilities beyond its role's set (see
# `resolve_capabilities`), and the load-time refusal that keeps these
# unreachable from every role but `approved_client` has to name them. A second
# copy of the list, held by the check and not by the union, is the drift the
# comment above already refuses for `system`.
HUMAN_RESERVED_CAPS = frozenset(
    {"signal.ack", "policy.write", "ledger.grant", "ledger.void",
     "machine.write", "signing.write", "reference.promote", "person.read",
     "person.write", "epic.approve", "item.model", "merge.enforcement"})
ROLE_CAPS["approved_client"] = ROLE_CAPS["system"] | HUMAN_RESERVED_CAPS

# `epic.approve` GATES `POST /items/{item_id}/approve`, `/decline` and
# `/repropose` (issue_01M32CA70BNV0WEW150V3KYBJ9; `/decline` and `/repropose`
# added by library/decisions/0005). Between them these are the only routes
# that write `maturity` to `approved`, `declined`, or back to `proposed` from
# either. **NAMED FOR THE ACT THE SPECIFICATION NAMES** ("approving an
# epic"), and all three routes refuse anything that is not an epic, so
# `item.approve` would promise a reach the routes do not have.
#
# **DEFINED ON A ROLE AND THEN WITHHELD, because it cannot be entry-only.**
# `_entry_capabilities` refuses an entry naming a capability no role defines, so
# the capability has to exist in the union above. It sits in
# `HUMAN_RESERVED_CAPS` for the same reason the other eight do: `agent`,
# `system`, `orchestrator` and `customer_reader` never hold it, at any protocol
# version, and an entry naming it on one of those kinds is refused at load.
# An `approved_client` credential holds it by default, so a client that must not
# approve (the Bosun) is narrowed by a `withholds` entry in the client-token
# file. That step is the operator's and is not made here.
#
# **THE CAPABILITY IS THE AUTHORIZATION AND THE HUMAN IS THE RECORD.** The route
# also requires an `acting_human` (`attested_human`), which records who the
# client acted for and checks nothing about them, so the gate is this
# capability and never a human `kind` — `resolve()` produces no such kind.

# `item.model` GATES `POST /items/{item_id}/model`
# (issue_01M38WTBNAS3NBGEYR8349RR52), the only route that sets or clears the
# operator's model choice on a work item. **HUMAN-RESERVED FOR THE REASON THE
# GATE EXISTS**: the Bosun's autonomous path honours a model on an item only
# because the Library attests that an operator set it, so a field any agent
# could write would remove the roster's model pin across the whole overnight
# fleet. Like `epic.approve`, it is held by default by an `approved_client` and
# narrowed off one that must not set it by a `withholds` entry, and the
# capability is the authorization while `acting_human` (`attested_human`) is
# only the record.

# `merge.enforcement` GATES `PUT /merge/admission/enforcement`, the only
# route that writes `merge_admission_settings`, AND `GET` OF THE SAME PATH
# (issue_01M5FM2W1JV82A3XH3P0R5TX8J, CQ·219). **HUMAN-RESERVED FOR THE
# REASON THE GATE EXISTS**: it decides whether `POST /merge/admission`'s
# verdict actually gates a merge or only reports what the evaluator found,
# so a field any agent could write would let an agent turn off the one
# check standing between it and merging its own work. Like `item.model`, it
# is held by default by an `approved_client` and narrowed off one that must
# not set it by a `withholds` entry, and the capability is the
# authorization while `acting_human` (`attested_human`) is only the
# record. `merge.admit`, which gates asking the route a question, is never
# reserved — only turning its answer off or on, and reading who did, is.
# The `GET` is gated on the SAME capability rather than left open the way
# `/whoami` is: `/health` already shows everything but `acting_human` to
# any caller, credential or none, so the one thing the `GET` adds over
# `/health` is exactly the fact this capability exists to reserve.

# `person.read` GATES `GET /people/{person_id}/projects`
# (issue_01M2RSE08WRRB1RJY1ZCSMD6EG). Named explicitly here rather than
# granted on `agent`/`system`, because the epic that specifies this route
# names exactly three callers — Orient, Deck and the Bosun — and all three
# authenticate as `approved_client`. Nothing today needs an ordinary
# `agent` or `system` credential to resolve which projects a person may
# see, and a capability nobody asked for is scope this table does not need
# to carry; a later caller that turns out to need it is a deliberate grant
# rather than an inherited one.

# `person.write` GATES `POST /people/{person_id}/projects`
# (issue_01M2RSF4MMRT7PBHJJPQ2BKEC7), its own literal entry beside
# `person.read` and for the reason `signal.ack` and `policy.write` are: neither
# `agent` nor `system` may hold it, at any protocol version, because what it
# changes is what a person may see, and a role table that lets a shared grant
# ride along would hand that to every credential the grant reaches.
#
# **THE CAPABILITY IS HALF THE CONTROL, AND THE OTHER HALF IS A ROW.** Holding
# `person.write` proves the credential came from the approved-client file this
# process alone reads, which `NAMEABLE_KINDS` keeps `api-tokens.json` from
# minting. It does not say WHICH person is asking, so the route also requires
# `ident.actor` to be in `administrators`. Both, not either: the capability
# alone would let any approved client (Orient, Deck, the Bosun) change anyone's
# projects, and the row alone would let a token in that agent file, whose
# `name` this repo does not control, claim an administrator's id.
#
# **THE ATTESTED CHANNEL, FOR WHOEVER WRITES THE NEXT CLIENT.** No new kind of
# credential exists for this. `bootstrap_library.py` mints an approved-client
# entry whose `name` is a person id, and `resolve()` copies that `name` into
# `Identity.actor`. So `ident.kind == "approved_client"` and `ident.actor ==
# "person_..."` are both established by the Library from its own credential
# file, and nothing in the request supplies either. This is the shape ADR-0038
# prescribes: the token that carries a verified human's identity is the
# credential of the client that verified them, not a `human` token.
#
# **WHAT IT ESTABLISHES.** Which credential authenticated, and which person that
# credential names. **WHAT IT DOES NOT.** That a human was present, that they
# consented to this call, or that the client presenting the credential is acting
# for them at this moment: whoever holds the bearer token holds the
# administrator's authority, exactly as with any bearer credential. A client
# that mints or forwards such a token on a person's behalf is vouching for that
# person, and the Library cannot see whether it should. Issue one only to a
# process you would trust with the administrator's authority.
#
# **A credential whose `name` is a person id therefore carries that person's
# authority, so protect `client-tokens.json` as the secret store it is**
# (0600 in a 0700 directory, see `CLIENT_TOKENS` above). Anyone who can write
# that file can mint an entry named for an administrator; that is the same
# boundary `bootstrap_library.py` states for the file, accepted for the same
# reason.
#
# **`acting_human` IS NEVER READ ON THIS PATH.** `attested_human()` checks the
# credential kind, a non-empty string and `MAX_ACTOR`. It never checks that the
# person exists, is an administrator, or that the client may act for them. That
# is the right threat model for recording who a client says it acted for, and
# the wrong one for deciding what someone may do, so the write route decides
# from `ident.actor` alone and takes no `acting_human` from the request.

# `reference.promote` GATES `POST /reference/promotions`
# (issue_01M19QQZ76GSZYNH11JBDMA2EM), its own literal entry beside
# `machine.write` and for the same reason. Every other way an agent definition
# reaches the Reference Room is a pull request, and three mechanisms assume it:
# the KB write verbs refuse every `agents/` and `profiles/` path under any
# provenance, the merge is blocked in every session, and a dispatched session
# cannot push to `main`. Promotion is the one path that is NOT a pull request,
# so the capability admitting it must be unreachable from `agent` and `system`
# at any protocol version — otherwise building this route removes that
# protection while every document still describing it reads as though it holds.
#
# **THE ITEM SPECIFIED `if ident.kind != "human"` AND THAT WOULD HAVE BUILT A
# DEAD ROUTE.** `resolve()` produces `approved_client`, a `NAMEABLE_KINDS`
# value, or `agent`, and never `human` — ADR-0038 settled that no human calls
# the Library directly, so no phase mints a token bound to one. A route gated
# on a kind the service cannot produce refuses every caller forever while
# reading as a live control, which is the dead-capability shape a reviewer
# caught in PR #1 and the reason the comment above this union exists. The
# control ADR-0048 actually wants is the credential boundary, and
# `approved_client` is where it lives: the client has verified the human by
# whatever means it has, and the human travels as `acting_human` for the
# record rather than for the authorization.

# `machine.write` GATES `POST /machines/{machine}/certificates` AND
# `POST /machines/{machine}/revoke` (platform/decisions/0066), its own
# literal entry beside `policy.write` and for the same reason: registering
# or revoking a machine certificate is the human-attended act the whole
# design turns on ("the only thing that authorizes any issuance is the operator
# comparing a fingerprint and pressing a finger to a sensor"), so neither
# `agent` nor `system` may hold it, at any protocol version. The route also
# refuses unconditionally on `ident.kind != "approved_client"`, matching
# `write_policy`'s belt-and-suspenders shape, and records the acting human
# from `attested_human` rather than from `ident.actor`.

# `signing.write` GATES `POST /signing-certificates` AND
# `POST /signing-certificates/{fingerprint}/revoke` (platform/contracts/
# library-protocol §2.2), its own literal entry beside `machine.write`
# rather than a reuse of it. `machine.write` decides which fingerprint the
# mTLS listener trusts as a machine; `signing.write` decides whose knowledge
# saves a signature counts as authored by. A credential trusted for one act
# is not thereby trusted for the other, so an approved client can be
# narrowed by `holds_reserved` or `withholds` to hold either capability
# without the other. Neither `agent` nor `system` may hold it, at any
# protocol version, for the reason every capability in this set does not.

# `policy.write` GATES THE MCP-CONNECTOR/EXFILTRATION POLICY (ADR-0048), AND IT
# IS ADDED HERE RATHER THAN TO THE GENERAL ADMIN ROLE ON PURPOSE. `system`
# already carries more than `agent` — `signal.customer` and its friends — and a
# later grant of `system`'s capability set to some new role would silently
# widen who may grant tool access if `policy.write` rode along inside it. It is
# its own literal entry in this union instead, matching `signal.ack` beside it:
# neither `agent` nor `system` may hold it, at any protocol version, because the
# risk it guards against — an agent widening its own connector access — is
# exactly the risk ADR-0038's approved-client boundary already exists to keep
# off every capability an agent can reach.
#
# **This alone is not the whole control.** `identity.authorized` checks the
# capability; the write route ALSO refuses unconditionally on `ident.kind !=
# "approved_client"`, matching Orient's `push_api.py`/`blog_api.py` pattern —
# belt-and-suspenders, the same shape `_ack_request` already uses for
# `signal.ack`. A capability set correctly configured today is not a
# guarantee it stays that way; the route-level refusal holds even if this
# table is ever misconfigured.

# THE WRITE CAPABILITIES ARRIVED WITH THE FIRST WRITE ROUTE, WHICH IS THE THING
# THE PREVIOUS VERSION OF THIS COMMENT SAID IT WANTED TO AVOID. It claimed they
# were "declared and unused rather than absent", on the reasoning that a role
# table growing a capability at the moment the first write route lands is a table
# nobody reviewed — but the table held no write capability at all, so the comment
# described an intention rather than the code. Stating it plainly instead: these
# are new, they landed with the write surface, and they were reviewed then.
#
# They mirror Orient's grants exactly rather than being re-derived, because §4
# carries the semantics across as a data migration rather than a redesign. In
# Orient's matrix both `agent` and `system` hold `create`, `consume`, `comment`
# and `signal_write`, and only `system` holds `signal_customer` — which is why
# creating a customer-class signal is the one write the two roles differ on.
#
# TWO OF ORIENT'S TWENTY VAULT WRITES WERE DELIBERATELY NOT HERE, AND NOW THEY
# ARE. Acknowledging a signal and withdrawing that acknowledgment both required
# `kind == "human"` in Orient, and this service used to resolve every token to
# `agent` or `system` — there was no `human` to be, and porting them would have
# produced a route no caller could ever reach, the dead-capability shape a
# reviewer caught in PR #1. ADR-0038 is what changed: there is no future state in
# which a human calls the Library directly, so the token that carries a verified
# human's identity is not a human token — it is the credential of the client that
# verified them. `approved_client` is that credential, and `signal.ack` is the
# capability the ported routes gate on.

# THE HUMAN-RESERVED CAPABILITIES ARE ISSUED TO APPROVED CLIENTS ONLY, AND AN
# AGENT NEVER CARRIES ONE. No phase mints a token bound to a human, because no
# phase lets a human call the Library at all — the credential that reaches a
# human-reserved capability is `approved_client` (Orient or Deck, having already
# verified the human by whatever means it has), and the human travels as
# `acting_human` on the request body, attested by `attested_human()` below and
# recorded as the actor rather than the client. `agent` and `system` hold none
# of them, at any protocol version: ADR-0001's requirement is a capability, not
# a rule somebody remembers.
#
# The decision plane's own human-reserved capability, `decision.decide`, is
# gone along with the plane itself (issue_01M0ASMCB4F68PF3NJG7BV7K6C). The
# reasoning above carries forward to `signal.ack` and `policy.write`, the two
# that remain.


def _log(msg: str) -> None:
    print(f"library.identity: {msg}", file=sys.stderr)


@dataclass(frozen=True)
class Identity:
    """`actor` is the audit id. `kind` drives which human-reserved capabilities
    are reachable at all. `products` is the scope — `"*"` means every product,
    and an EMPTY set means none, which is a real state rather than a bug: a
    token registered with no scope can authenticate and read nothing.

    `grants` and `withholds` are the credential's OWN entry's capability
    deltas against its role, already validated by `resolve()`. Both are empty
    for every credential whose entry names neither, which is every credential
    that existed before they did."""
    actor: str
    kind: str
    products: frozenset[str] = field(default_factory=frozenset)
    # None for an `Identity` built directly (every test fixture, and
    # `load_crew_registry`'s own orchestrator identities); `/whoami` then
    # falls back to `products` itself. `resolve()` always sets this to the
    # entry's own `products` BEFORE narrowing, whether or not an entity was
    # found — §2.7's `GET /whoami` paragraph: "`products` stays the entry's
    # own list, so a client can tell its configured scope from the entity
    # that narrows it." `products` above carries the NARROWED set (a no-op
    # narrowing, so identical to this field, when no entity was found) — the
    # one `in_scope`/`_scope_clause` and every other scope helper read — so
    # this is the one field that exists solely for that one route to show
    # the pre-narrowing value beside it.
    entry_products: frozenset[str] | None = None
    grants: frozenset[str] = field(default_factory=frozenset)
    withholds: frozenset[str] = field(default_factory=frozenset)
    # None: the entry has no `holds_reserved`, and the credential holds every
    # human-reserved capability its role does. A set (even empty): it holds
    # exactly those of them and no other, whatever HUMAN_RESERVED_CAPS gains.
    holds_reserved: frozenset[str] | None = None
    # None: this credential reads the whole Reference Room, as every one
    # does today. A `"<project>/<variant>"` string: every `/reference/*`
    # read (and the Reference Room half of `GET /search`) is scoped
    # server-side to what that profile's `include` rules select
    # (issue_01M35QG0VANA5P1XE3PH6A7PS4, `crew_profiles.bound_scope`).
    # Settable only on an agents-file entry — never on a client — and
    # validated at load time the same way every other entry field is.
    profile: str | None = None
    # None: this credential names no crew, which is every credential minted
    # before this field existed and every one minted with no `--crew`. A
    # crew slug: which crew took it, so a held work item or epic lease this
    # credential takes on can later refuse a release, resolve, reopen,
    # checkout or claim from a different crew's credential naming the same
    # `owner` string (CQ·10, the operator's ruling of 2026-10-15). Settable only on an
    # agents-file entry — never on a client, which is Orient, Deck or the
    # Bosun's own machine credential rather than one crew's.
    crew: str | None = None
    # None when this credential has no entity (§2.7 rule 3): every
    # credential today, every approved client naming none, every crew
    # the registry has not assigned, and every crew entry carrying
    # `all_entities: true` — that last one acts across every entity
    # instead, so `resolve()` never passes it to
    # `_resolve_entity_and_products` at all. A crew credential otherwise
    # (`crew` is not None, `all_entities` is not) takes its crew's entity,
    # read from the registry per request; a credential naming no crew
    # takes its own entry's validated `entity` (rules 1 and 2) —
    # `_resolve_entity_and_products` is where both are resolved.
    # `library_card` never sets this; `_resolve_card` always passes
    # `entity=None` — see its own docstring for why §2.7 leaves it
    # there rather than reading the card row's own `entity` column.
    entity: str | None = None
    # None for every credential but `library_card`, which is the one kind
    # `_resolve_card` ever sets this on, from the card's own row. The work
    # item the card's slip was checked out for; `app._identify` refuses a
    # non-GET request whose path names a different one, once, so no write
    # route under `/items/{item_id}` has to carry that check itself (plan §3).
    item_id: str | None = None
    # None for every credential but `library_card`. The `Library-Protocol`
    # version pinned at redemption (contract §1); nothing compares it today
    # (plan's "Considered and not added" — `protocol.SUPPORTED` is `(1,)`, so
    # no request can reach a mismatch), but the column and this field exist so
    # the first version 2 has something to compare against.
    protocol_version: int | None = None

    @property
    def caps(self) -> frozenset[str]:
        return resolve_capabilities(self).caps


class CredentialStoreError(RuntimeError):
    """The Library's own client store could not be resolved. Fatal to serving:
    see `_client_tokens`."""


class _BadEntry(ValueError):
    """One credential entry whose capability fields cannot be resolved. What
    happens next depends on WHICH file it came from (client store: fatal;
    the agent/system file: that entry authenticates nobody)."""


@dataclass(frozen=True)
class ResolvedCaps:
    """A credential's capability set and where each member came from.
    `caps == from_role | from_entry`; `withheld` is what the role would have
    given and the entry took back, so it is in neither."""
    role: str
    caps: frozenset[str]
    from_role: frozenset[str]
    from_entry: frozenset[str]
    withheld: frozenset[str]
    # The human-reserved capabilities the role would have given and the entry's
    # `holds_reserved` did not list. Also in neither `caps` nor `withheld`.
    excluded_by_holds_reserved: frozenset[str]
    # A withholding naming something the role never had takes nothing today
    # and would the day a role change gives it.
    dead_withholds: frozenset[str]


def resolve_capabilities(ident: Identity) -> ResolvedCaps:
    """THE ONE PLACE A CREDENTIAL'S CAPABILITIES ARE COMPUTED. A route asks
    `authorized()`, which asks this; no route reads `ROLE_CAPS`.

    Role set, plus the entry's grants, minus the entry's withholdings. **A
    capability named in both grants and withholds is withheld**: deny wins when
    an entry contradicts itself. A capability in neither the role nor the entry
    is absent, as before, so an entry cannot make an unknown capability
    configurable (`_entry_capabilities` refuses unknown names at load).

    **The human-reserved subtraction is a second check, not the first.** Loading
    already refuses a non-`approved_client` entry that names one. Nothing
    outside `resolve()` constructs an `Identity` with grants today
    (`load_crew_registry` builds its orchestrator identities with none); this
    layer exists so a future caller that does cannot carry one past this line.
    """
    role_caps = ROLE_CAPS.get(ident.kind, frozenset())
    grants = ident.grants
    if ident.kind != "approved_client":
        grants = grants - HUMAN_RESERVED_CAPS
    excluded = frozenset()
    if ident.holds_reserved is not None:
        # Computed against the constant as it is NOW, so a capability added to
        # HUMAN_RESERVED_CAPS later is excluded without anyone editing the entry.
        excluded = HUMAN_RESERVED_CAPS - ident.holds_reserved
    caps = (role_caps | grants) - ident.withholds - excluded
    return ResolvedCaps(role=ident.kind, caps=caps,
                        from_role=caps & role_caps,
                        from_entry=caps - role_caps,
                        withheld=role_caps & ident.withholds,
                        excluded_by_holds_reserved=(
                            (role_caps | grants) & excluded) - ident.withholds,
                        dead_withholds=ident.withholds - role_caps)


def _known_capabilities() -> frozenset[str]:
    """Every capability some role defines, plus `GRANT_ONLY_CAPS` — a
    capability on no role at all, reachable only through an entry's own
    `grants`. Read at call time so it follows `ROLE_CAPS`, which tests
    replace."""
    return frozenset().union(*ROLE_CAPS.values()) | GRANT_ONLY_CAPS


def _entry_label(token: str, meta: dict) -> str:
    """How a refusal names an entry WITHOUT printing its bearer token: the
    `name` field plus a short hash of the token, enough to find the entry."""
    digest = hashlib.sha256(str(token).encode()).hexdigest()[:8]
    return f"{_safe_actor(meta.get('name', 'unknown'))!r} (token sha256:{digest})"


def _entry_capabilities(meta: dict, kind: str, label: str
                        ) -> tuple[frozenset[str], frozenset[str]]:
    """`(grants, withholds)` from an entry's `grants` and `withholds` lists, or
    `_BadEntry` naming the entry and the offending capability.

    Refused: a field that is not a list of strings; a `grants` entry naming a
    capability no role defines; a `withholds` entry naming a capability no role
    defines, for any `kind` but `approved_client` (see below); and — for any
    `kind` but `approved_client` — a human-reserved capability in EITHER list.
    The spec names `agent` and `system`; this covers `customer_reader` and
    `orchestrator` too, since every role but `approved_client` must keep those
    unreachable and nothing argues for a fourth exception.

    **A `withholds` entry naming a capability no role defines is kept, not
    refused — only for `kind == "approved_client"`, the client store.**
    Nobody can hold a capability no role defines, so withholding it changes
    nothing there — the subtraction in `resolve_capabilities` is a no-op for a
    name that was never in `role_caps` to begin with. Refusing the whole store
    over that is the trap `ROLE_CAPS` retiring a capability springs: a
    `withholds` entry written while every role still defined the name becomes
    unresolvable the moment the last role stops, and an unresolvable client
    store is fatal to serving — `_client_tokens()` raises, and
    `app.refuse_on_unresolvable_credentials` then answers 503 to every
    request, `/health` included. It is still reported, via `dead_withholds`
    in the credential report, which already covers a `withholds` entry naming
    a capability its OWN role lacks — the same field, one more way to reach
    it. `_entry_holds_reserved` below never needs to reconcile this against
    `HUMAN_RESERVED_CAPS`: a name no role defines is never a member of that
    set either.

    **Every other `kind` keeps refusing an unknown `withholds` name exactly as
    it did before this relaxation existed** (security-reviewer, PR #187):
    `api-tokens.json` already fails safely per entry — the bad entry
    authenticates nobody and every other token keeps resolving (`resolve`,
    below) — so there is no store-wide outage to trade that safety away for,
    and loosening it here would silently widen one credential from refused to
    its entire role the moment a withhold it carried went stale. `kind` is
    never attacker-chosen here: `resolve()` only ever calls this with
    `"approved_client"` for an entry already loaded from the client file, and
    `NAMEABLE_KINDS` excludes `"approved_client"` from what an api-tokens.json
    entry's own `kind` field can claim, so a non-client entry cannot name its
    way into the relaxation.

    `roster.write` in `grants` is refused for any `kind` but `orchestrator`,
    the same way: it is a role-only capability (see `ROLE_CAPS["orchestrator"]`
    above), but an entry can still grant a role's capability by name, and the
    github-capture poller resolves to `kind: system` in api-tokens.json today
    — an entry that named `roster.write` there would hand that poller the
    ability to change which agents exist, the exact reach the comment on
    `ROLE_CAPS["orchestrator"]` keeps off `system`. `withholds` is unaffected:
    narrowing a kind that never holds it is a no-op there.

    `registry.write` is refused in `grants` for any `kind` but `orchestrator`
    for the identical reason (`ROLE_CAPS["orchestrator"]`'s own comment,
    CQ·242): the github-capture poller must not gain the ability to add a
    row to the project registry by an entry naming the capability directly.

    `registry.scope` is refused in `grants` for any `kind` but
    `scope_operator`, the same shape once more (`ROLE_CAPS["scope_operator"]`'s
    own comment, platform/decisions/0107): naming it directly must not hand
    an ordinary `agent` or `system` credential the operator-reserved act of
    changing a crew's read scope.

    **A `reader` ENTRY MAY NOT CARRY `grants` AT ALL** (library epic E46).
    `ROLE_CAPS["reader"]` is a fixed, literal four-capability set; the point
    of refusing `grants` outright, rather than only refusing the names a
    reader must not reach the way `roster.write`/`registry.write` are
    refused above, is that no later capability — however harmless it looks
    on its own — can be added to a reader by editing a token file alone.
    Checked before the field's shape, so a `grants` value that is not even a
    list is refused for this reason on a `reader` entry rather than the
    generic shape error below. `withholds` is unaffected: a reader entry may
    still withhold one of its own four, the same as any other kind.
    """
    if kind == "reader" and meta.get("grants"):
        raise _BadEntry(f"entry {label}: kind 'reader' may not carry "
                        f"'grants'; its four capabilities are the whole of "
                        f"its reach")
    known = _known_capabilities()
    out = []
    for field_name in ("grants", "withholds"):
        raw = meta.get(field_name, [])
        if not isinstance(raw, list) or not all(isinstance(c, str) for c in raw):
            raise _BadEntry(f"entry {label}: {field_name!r} must be a list of "
                            f"capability names")
        for cap in raw:
            if cap not in known:
                if field_name == "withholds" and kind == "approved_client":
                    continue
                raise _BadEntry(f"entry {label}: {field_name!r} names unknown "
                                f"capability {cap!r}; no role defines it")
            if kind != "approved_client" and cap in HUMAN_RESERVED_CAPS:
                raise _BadEntry(f"entry {label}: kind {kind!r} may not name "
                                f"human-reserved capability {cap!r}")
            if (field_name == "grants" and cap in ("roster.write", "registry.write")
                    and kind != "orchestrator"):
                raise _BadEntry(f"entry {label}: kind {kind!r} may not name "
                                f"role-only capability {cap!r}; only an orchestrator "
                                f"may name it in grants")
            if (field_name == "grants" and cap == "registry.scope"
                    and kind != "scope_operator"):
                raise _BadEntry(f"entry {label}: kind {kind!r} may not name "
                                f"role-only capability {cap!r}; only a "
                                f"scope_operator may name it in grants")
        out.append(frozenset(raw))
    return out[0], out[1]


def _entry_holds_reserved(meta: dict, kind: str, label: str,
                          withholds: frozenset[str]) -> frozenset[str] | None:
    """The entry's `holds_reserved` as a set, None when the field is absent, or
    `_BadEntry`. Refused: any kind but `approved_client`, a value that is not a
    list of strings, a name outside HUMAN_RESERVED_CAPS, and a name also in
    `withholds` (the entry would contradict itself, and a refusal is safer than
    choosing which line wins). Every refusal makes the client store unresolvable,
    because dropping the field would widen the credential to every reserved cap.
    """
    if "holds_reserved" not in meta:
        return None
    if kind != "approved_client":
        raise _BadEntry(f"entry {label}: kind {kind!r} may not carry "
                        f"'holds_reserved'; only an approved_client does")
    raw = meta["holds_reserved"]
    if not isinstance(raw, list) or not all(isinstance(c, str) for c in raw):
        raise _BadEntry(f"entry {label}: 'holds_reserved' must be a list of "
                        f"capability names")
    for cap in raw:
        if cap not in HUMAN_RESERVED_CAPS:
            raise _BadEntry(f"entry {label}: 'holds_reserved' names {cap!r}, "
                            f"which is not a human-reserved capability")
        if cap in withholds:
            raise _BadEntry(f"entry {label}: {cap!r} is in both "
                            f"'holds_reserved' and 'withholds'")
    return frozenset(raw)


# **`<project>/<variant>` — THE SAME SHAPE `crew_profiles.profile_row` KEYS
# ON**, each part a non-empty identifier of at most `store.MAX_IDENT`
# characters, matching `crew_registry._validate_ident_str`'s own bound on
# `project` and `variant`. Checked here at load time rather than left for
# `crew_profiles.bound_scope` to discover at read time, so a malformed
# `profile` refuses the one entry that carries it (on the agents file) or the
# whole client store (see `_entry_profile` below) the same way every other
# malformed field does, rather than silently scoping every read to nothing
# the first time a route asks.
PROFILE_RE = re.compile(
    r"\A[A-Za-z0-9][A-Za-z0-9._-]{0," + str(store.MAX_IDENT - 1) + r"}"
    r"/[A-Za-z0-9][A-Za-z0-9._-]{0," + str(store.MAX_IDENT - 1) + r"}\Z")


def _entry_profile(meta: dict, kind: str, label: str) -> str | None:
    """The entry's `profile` dispatch-profile binding, `None` when the field
    is absent, or `_BadEntry`.

    **NOT SETTABLE ON A CLIENT ENTRY.** `profile` scopes an agents-file
    credential's `/reference/*` reads to one crew's dispatch profile; the
    approved-client file carries a verified human's client (ADR-0038), which
    has no single dispatch profile to bind to and must keep reading the
    whole Reference Room, as it does today. Refusing it here is the same
    shape `_entry_holds_reserved` refuses the opposite direction with: a
    field meaningful on one side of the credential split is refused on the
    other, rather than silently ignored.

    Refused on any kind: a value that is not a string, or one that does not
    match `PROFILE_RE` — `crew_profiles.bound_scope` splits this string on
    its one `/` with no further validation, so a malformed value refused
    here is a malformed value that never reaches that split.
    """
    if "profile" not in meta:
        return None
    if kind == "approved_client":
        raise _BadEntry(f"entry {label}: kind {kind!r} may not carry "
                        f"'profile'; only an agents-file entry does")
    raw = meta["profile"]
    if not isinstance(raw, str) or not PROFILE_RE.match(raw):
        raise _BadEntry(
            f"entry {label}: 'profile' must be '<project>/<variant>', each "
            f"part a non-empty identifier of at most {store.MAX_IDENT} "
            f"characters; got {raw!r}")
    return raw


# **A CREW SLUG: lowercase letters, digits and hyphens only, bounded by
# `store.MAX_IDENT`** (CQ·10, the operator's ruling of 2026-10-15). It names which crew
# took a credential and nothing else — `resolve_capabilities` never reads it,
# and no role or entry grants or withholds a capability by it.
CREW_RE = re.compile(r"\A[a-z0-9-]{1," + str(store.MAX_IDENT) + r"}\Z")


def _entry_crew(meta: dict, kind: str, label: str) -> str | None:
    """The entry's `crew` — which crew took this credential — `None` when the
    field is absent, or `_BadEntry`.

    **NOT SETTABLE ON A CLIENT ENTRY**, the same shape `_entry_profile`
    refuses the opposite direction with. The approved-client file carries
    Orient, Deck or the Bosun's own machine credential (ADR-0038), never one
    crew's, so a client entry naming a crew is refused here — `_client_tokens()`
    calls this over every client entry too, which makes the refusal fatal to
    the whole store the same way an unresolvable `profile` already is.

    Refused on any kind: a value that is not a string, or one that is not a
    crew slug matching `CREW_RE`.
    """
    if "crew" not in meta:
        return None
    if kind == "approved_client":
        raise _BadEntry(f"entry {label}: kind {kind!r} may not carry "
                        f"'crew'; only an agents-file entry does")
    raw = meta["crew"]
    if not isinstance(raw, str) or not CREW_RE.match(raw):
        raise _BadEntry(
            f"entry {label}: 'crew' must be a slug of lowercase letters, "
            f"digits and hyphens, at most {store.MAX_IDENT} characters; "
            f"got {raw!r}")
    return raw


def _entry_entity(meta: dict, label: str) -> str | None:
    """The entry's own `entity`, `None` when absent, or `_BadEntry` (§2.7
    rule 2). Settable on either file — an agents-file entry naming no
    `crew`, or an approved-client entry — under the same rules; `main()`
    carries no restriction by kind the way `_entry_profile`/`_entry_crew`
    do for a client entry.

    Refused: `'entity'` named alongside `'crew'` — rule 1 says a crew
    credential's entity comes from its crew, so an entry naming both would
    let the two disagree; a value that is not a non-empty string; and a
    value the install's own list, read fresh on every call, does not name.
    The install's list being unreadable right now is treated the same way
    as an unlisted value — there is then no list to check it against.

    **The same "entry alone" failure a malformed `holds_reserved` already
    has**: fatal to the whole store when this entry is an approved
    client's (`_client_tokens()`'s own validation loop), refusing only this
    one entry on the agents file (`resolve()`'s per-entry `except
    _BadEntry`) — whichever of the two calls this.
    """
    if "entity" not in meta:
        return None
    if "crew" in meta:
        raise _BadEntry(
            f"entry {label}: 'entity' and 'crew' may not both be named; a "
            f"crew credential's entity comes from its crew")
    raw = meta["entity"]
    if not isinstance(raw, str) or not raw.strip():
        raise _BadEntry(f"entry {label}: 'entity' must be a non-empty string")
    import project_registry  # local: project_registry imports identity
    try:
        entities = project_registry.install_entities()
    except project_registry.InstallEntitiesUnavailable as exc:
        raise _BadEntry(
            f"entry {label}: the install's entity list cannot be read, so "
            f"'entity' {raw!r} cannot be validated — {exc}") from None
    if raw not in entities:
        raise _BadEntry(
            f"entry {label}: 'entity' {raw!r} is not one of the install's "
            f"entities")
    return raw


def _entry_all_entities(meta: dict, label: str) -> bool:
    """Whether this entry carries `all_entities: true` — a crew credential
    that acts across every entity rather than being narrowed to one
    (§2.7) — `False` when the field is absent, or `_BadEntry`.

    **An agents-file field, the same way `crew` is** — never checked
    against `kind` here, because the one condition below that requires
    `crew` already refuses it on a client entry, which can never name
    `crew` at all (`_entry_crew`'s own kind check).

    Refused: a value that is not exactly `True` (`False`, `1` and
    `"true"` all refuse — the shape `_entry_crew`/`_entry_entity` already
    refuse a close-but-wrong value with); an entry naming no `crew` — a
    credential acting across every entity still names which crew took it,
    the same as any other crew credential; and an entry that also names
    `entity` — a credential cannot claim both one entity and every
    entity.
    """
    if "all_entities" not in meta:
        return False
    if meta["all_entities"] is not True:
        raise _BadEntry(
            f"entry {label}: 'all_entities' must be exactly `true`; got "
            f"{meta['all_entities']!r}")
    if "crew" not in meta:
        raise _BadEntry(
            f"entry {label}: 'all_entities' may not be named without "
            f"'crew'")
    if "entity" in meta:
        raise _BadEntry(
            f"entry {label}: 'all_entities' and 'entity' may not both be "
            f"named")
    return True


class _RegistryReadFailed(Exception):
    """`_read_registry_document` could not read back a document that
    positively describes the registry's crews: no vault database at
    `store.DB_PATH`, a locked or otherwise unreadable database, no
    `project_registry` table, or the table holds no rows. Every one of
    those tells the caller nothing about whether a given crew is
    assigned — it is not the registry answering "unassigned", it is the
    registry not having answered at all — so `_resolve_entity_and_products`
    fails the crew path (§2.7 rule 1) closed on every one of them rather
    than reading any as "no entity"."""


def _read_registry_document() -> dict:
    """The whole project registry, read fresh on this call alone — no cache
    outlives the request, the same uncached shape `_resolve_card` reads
    `library_cards` with.

    Raises `_RegistryReadFailed` on anything short of a document that
    actually names the install's crews: no vault database file
    (`store.connect`'s own `FileNotFoundError`), a locked or otherwise
    unreadable database, no `project_registry` table, or the table holding
    no rows. None of those is read as "this crew has no entity" — only a
    document that was actually read, and holds no row for a given crew's
    slug, or holds that row with `entity` null, says that (the caller's
    job, in `_resolve_entity_and_products`)."""
    import project_registry  # local: project_registry imports identity
    try:
        conn = store.connect()
    except (FileNotFoundError, store.MisconfiguredDatabase, OSError,
            sqlite3.Error) as exc:
        raise _RegistryReadFailed(str(exc)) from exc
    try:
        document = project_registry.registry_document(conn)
    except sqlite3.Error as exc:
        raise _RegistryReadFailed(str(exc)) from exc
    finally:
        conn.close()
    if document is None:
        raise _RegistryReadFailed("the project registry has no rows")
    return document


def _resolve_entity_and_products(
        crew: str | None, entity_entry: str | None, products: frozenset[str]
) -> tuple[str | None, frozenset[str]]:
    """§2.7's entity resolution and narrowing, in one place since both read
    the same registry document. A credential whose entry carries `crew`
    takes that crew's entity (rule 1, read from the registry fresh here); one
    with no `crew` takes its own already-validated `entity_entry` (rule 2);
    otherwise `None` (rule 3) — and `_entry_entity` already refuses an entry
    naming both, so `crew` and `entity_entry` are never both non-None here.

    With no entity, `products` is returned unchanged. With one, it narrows
    to the entity's own names (`project_registry.narrow_products`).

    **Rule 1 refuses rather than guesses whenever the registry cannot
    positively say what this crew's entity is.** That is every
    `_RegistryReadFailed` (no vault, no table, no rows, an unreadable
    database), on a document that was read, no entry matching this crew
    (`project_registry.find_crew_entry`, by `crew` field or, failing
    that, by slug) — the registry answered, but not about this crew,
    which is a fact `_resolve_entity_and_products` cannot tell apart from
    "has not answered" from the outside — and two entries matching it
    (`project_registry.AmbiguousCrew`), where picking one would silently
    resolve to the wrong crew's entity. All three raise `_BadEntry`,
    refusing the one credential, the same answer `_entry_entity` already
    gives a crew-less entry whose install list cannot be read. Only an
    entry that was found, carrying `entity` null, is unassigned rather
    than refused — the registry answered this crew by name, and the
    answer is "no entity". Rule 2 needs no equivalent change on a read
    failure: it already narrows to the empty set, since `narrow_products`
    with no document owns no names, and narrowing to nothing is never a
    wider scope than the entry's own list."""
    if crew is None and entity_entry is None:
        return None, products
    import project_registry  # local: project_registry imports identity
    if crew is not None:
        try:
            document = _read_registry_document()
        except _RegistryReadFailed as exc:
            raise _BadEntry(
                f"crew {crew!r}: the project registry could not be read, "
                f"so its entity cannot be resolved — {exc}") from None
        try:
            entry = project_registry.find_crew_entry(document, crew)
        except project_registry.AmbiguousCrew as exc:
            raise _BadEntry(
                f"crew {crew!r}: {exc}, so its entity cannot be "
                f"resolved") from None
        if entry is None:
            raise _BadEntry(
                f"crew {crew!r}: the project registry holds no row for "
                f"this crew, so its entity cannot be resolved")
        entity = entry.get("entity")
        entity = entity if isinstance(entity, str) else None
        if entity is None:
            return None, products
        return entity, project_registry.narrow_products(
            products, entity, document)
    try:
        document = _read_registry_document()
    except _RegistryReadFailed:
        document = None
    return entity_entry, project_registry.narrow_products(
        products, entity_entry, document)


def describe_credentials() -> str:
    """What this process can authenticate, for a startup log.

    **A MISCONFIGURED DEPLOY IS OTHERWISE INVISIBLE UNTIL THE FIRST 401**
    (security-reviewer, PR #1). During the shadow the Library reads Orient's token
    file, so the two must share a Unix user or the file must be readable by both.
    Run them as different UIDs and this process fails closed with no startup error
    — correct behaviour, undiagnosable symptom. Saying the path and the count at
    boot turns that into one line in the log.

    **Both counts are reported, and the client count separately from the agent/
    system one.** A deploy with the client file missing or unreadable is otherwise
    invisible until the operator's first ack returns 403 — the agent/system count stays
    healthy throughout, so only a line naming the client file specifically catches
    it before then.

    **An unresolvable client store does not abort startup.** It is reported
    here and the service boots, so every request is answered 503 by
    `app.refuse_on_unresolvable_credentials` with a hint naming the fix. That is
    a better thing for an operator to read than a crash-loop traceback, and it
    fails closed either way.
    """
    n = len(_tokens())
    try:
        client_tokens = _client_tokens()
    except CredentialStoreError as exc:
        return (f"{n} credential(s) loaded from {TOKENS}; ERROR: the client "
                f"store {CLIENT_TOKENS} cannot be resolved, so every request "
                f"will be refused 503 until it is fixed — {exc}")
    c = len(client_tokens)
    if n == 0:
        agent_part = (f"WARNING: 0 credentials loaded from {TOKENS} — every "
                      f"agent/system request will be refused 401. "
                      f"LIBRARY_API_TOKENS overrides this path; check the file "
                      f"exists and is readable by this user, or point it "
                      f"elsewhere.")
    else:
        agent_part = f"{n} credential(s) loaded from {TOKENS}"
    if c == 0:
        client_part = (f"WARNING: 0 approved-client credentials loaded from "
                       f"{CLIENT_TOKENS} — every human-reserved call (signal "
                       f"ack/unack, policy write) will be refused. Check the "
                       f"file exists and is readable by this user, or set "
                       f"LIBRARY_CLIENT_TOKENS.")
    else:
        client_part = f"{c} approved-client credential(s) loaded from {CLIENT_TOKENS}"
    dead = _dead_unknown_withholds(client_tokens)
    if dead:
        client_part += (f"; {len(dead)} withholding(s) name a capability no "
                        f"role defines, ignored for authorization: " +
                        "; ".join(dead))
    return f"{agent_part}; {client_part}"


def _dead_unknown_withholds(client_tokens: dict) -> list[str]:
    """One line per (entry, capability) where a client entry's `withholds`
    names a capability no role defines, for the boot log.

    **Logged once, here, rather than wherever `_entry_capabilities` resolves
    an entry** — that runs on every request (`_client_tokens` is re-read per
    request, same as `_tokens`), and this is called only from
    `describe_credentials`, which `app.lifespan` calls once at startup. The
    same information also reaches `dead_withholds` in `credential_report`, for
    a caller that wants it per request rather than at boot.

    Reads `meta` directly rather than going through `_entry_capabilities`:
    `client_tokens` is already the validated return of `_client_tokens()`, so
    every `withholds` here is already proved a list of strings.
    """
    known = _known_capabilities()
    out = []
    for token, meta in client_tokens.items():
        if not isinstance(meta, dict) or not meta:
            continue
        label = _entry_label(token, meta)
        for cap in meta.get("withholds", []):
            if cap not in known:
                out.append(f"{label}: {cap!r}")
    return out


def _tokens() -> dict:
    # RE-READ PER REQUEST, so a granted or revoked token takes effect with no
    # restart — the same no-restart ethos Orient's roles.json has. The fail-closed
    # catch below means a partially-written file refuses everyone rather than
    # admitting the wrong identity, so the update race is safe.
    #
    # Worth retiring at Phase 5 rather than carrying into a higher-traffic service:
    # `POST /tokens/redeem` replaces the file with tokens the Library itself
    # minted, and the read goes away with it.
    #
    # **VALID JSON OF THE WRONG SHAPE FAILS CLOSED TOO** (security-reviewer,
    # PR #49 round 3). A file whose top level is an array rather than an object
    # parses fine, so the catch below never fires — and every `.get()` against
    # it then raises `AttributeError`, taking auth down for EVERY token with a
    # 500 rather than the clean 401 an unreadable file already produces. One
    # hand-edit of that file could do it. The shape check makes a wrong-shaped
    # file behave exactly like an unreadable one.
    try:
        loaded = json.loads(TOKENS.read_text())
    except (OSError, ValueError):
        # FAIL CLOSED. An unreadable token file means nobody authenticates, which
        # takes the Library offline; the alternative is that a corrupted or
        # truncated file silently admits everyone. During the shadow an offline
        # Library costs nothing, because Orient is still serving.
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _client_tokens() -> dict:
    """The approved-client credentials, re-read per request for the same reason
    `_tokens()` is. It is its own file, so a broken client file cannot disturb
    ordinary agent auth: it zeroes out approved clients only, refusing every
    human-reserved call, while `_tokens()` keeps resolving `agent` and `system`
    exactly as before.

    **THREE CASES, AND ONLY THE LAST IS FATAL.**

    - *A file that is missing, unreadable, not JSON, or not an object* is an
      empty store, as it has always been (`tests/test_customer_reader_role.py`
      pins the shape guard). That fails closed in the safe direction: no
      approved client authenticates and none is widened.
    - *A file whose entries are all resolvable* is returned.
    - *A file holding an entry whose `grants`/`holds_reserved` cannot be
      resolved* (a `grants` entry naming a capability no role defines, a
      human-reserved capability in `grants`, wrong shape) raises
      `CredentialStoreError`, and the Library then serves no request
      (`app.refuse_on_unresolvable_credentials`). An unknown capability in
      `withholds` is the one exception (`_entry_capabilities`): it resolves
      rather than raising, because this store is fatal to the whole service
      on any entry it cannot resolve, and a `withholds` entry can go stale
      the moment a role stops defining a name it once held. Skipping an
      unresolvable entry outright, for anything still fatal here, would be
      the one unsafe answer: a withholding dropped as unreadable silently
      widens exactly the credential it narrows. This file is the Library's
      own, read by this process alone, so refusing all of it over anything
      still fatal costs nothing a stranger can trigger.

    **The opposite is right for `api-tokens.json`** (`resolve`, below), which
    this repo does not own — Orient's tooling writes it, on macstudio today — so
    there one bad entry loses that entry only.

    Entries that are not non-empty objects are still skipped rather than
    refused, as `resolve` has always done.

    **Known, and left unguarded: a token present in BOTH credential files.**
    When this file is unreadable the token resolves through `_tokens()` as the
    `agent` role instead, which can regain a capability its client entry
    withheld. Nothing shows that case occurring, so there is no guard.
    """
    try:
        loaded = json.loads(CLIENT_TOKENS.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    for token, meta in loaded.items():
        if isinstance(meta, dict) and meta:
            try:
                label = _entry_label(token, meta)
                _, withholds = _entry_capabilities(meta, "approved_client",
                                                   label)
                _entry_holds_reserved(meta, "approved_client", label, withholds)
                _entry_profile(meta, "approved_client", label)
                _entry_crew(meta, "approved_client", label)
                # Before `_entry_entity`: an entry naming `all_entities`,
                # `crew` and `entity` together is this validator's own
                # "both named" refusal, not `_entry_entity`'s plain
                # crew+entity one — `resolve()`'s agent-file branch relies
                # on the same ordering.
                _entry_all_entities(meta, label)
                _entry_entity(meta, label)
            except _BadEntry as exc:
                raise CredentialStoreError(str(exc))
    return loaded


def credential_store_error() -> str | None:
    """Why the client store cannot be resolved right now, or None."""
    try:
        _client_tokens()
    except CredentialStoreError as exc:
        return str(exc)
    return None


def created_at_stamp(now: _dt.datetime | None = None) -> str:
    """The `created_at` value a credential entry carries: when it was minted,
    in UTC, as `YYYY-MM-DDTHH:MM:SSZ`.

    `mint_credential.py` and `bootstrap_library.py` both write it, so one
    function keeps one format. Nothing on the read path consults it:
    `resolve()` ignores the key, so an entry without one, or with a malformed
    one, authenticates exactly as before. An entry with none reads as minted at
    an unknown time. The token file's mtime is one value for every entry in it,
    and a steward handoff on 2026-09-18 misdated Orient's credential by reading
    it as one entry's age.

    `now` is a naive UTC datetime, the form `bootstrap_library.bootstrap` already
    holds."""
    now = now or _dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None)
    return now.strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_actor(raw) -> str:
    """The `name` field, proved to be a string.

    **`actor` reaches SQLite's parameter binding on roughly twenty write paths**
    (security-reviewer, PR #49). A JSON object or array here does not fail at
    authentication, where it would be legible — it fails on the first
    authenticated WRITE that token attempts, as `sqlite3.InterfaceError:
    unsupported type`, which reads as a database fault rather than a malformed
    credential.

    Falls back to the same `"unknown"` the missing-key case already used, rather
    than stringifying: `str({"a": 1})` would mint an actor named `{'a': 1}` and
    write it into an audit column, which is a worse record than admitting the
    name could not be read.
    """
    return raw if isinstance(raw, str) else "unknown"


def _safe_products(raw) -> frozenset[str]:
    """The `products` field, proved to be a list of strings.

    **TWO DEFECTS, AND THE QUIET ONE IS WORSE** (security-reviewer, PR #49).

    `frozenset(5)`, `frozenset(None)` and `frozenset(True)` all raise
    `TypeError: not iterable`, uncaught on the auth path — a 500 on every
    request that token presents, where the docstring promises a fail-closed
    refusal.

    And `frozenset("reports")` is `{'r','e','p','o','t','s'}`, not
    `{'reports'}`. A `"products": "reports"` typo — a plausible one, since every
    other value in these files is a bare string — silently scopes the token to
    six single-letter products. `in_scope(ident, "reports")` then returns False,
    denying the product actually intended, while `in_scope(ident, "r")` returns
    True, granting one nobody meant to grant. It fails in both directions at
    once and reports neither.

    **Scoped to nothing on anything malformed**, which `_scope_clause` renders as
    `1 = 0`: a credential whose scope cannot be read sees no product, rather than
    seeing a guess. Non-string members are dropped individually for the same
    reason — a list holding one bad entry still yields the entries that ARE
    readable, since discarding them all would turn a typo in one product name
    into a total outage for that token.
    """
    if not isinstance(raw, list):
        return frozenset()
    return frozenset(p for p in raw if isinstance(p, str))


def _resolve_card(token: str, machine: str | None) -> Identity | None:
    """A presented card secret to a `library_card` `Identity`, or `None`.

    **Refuses on `machine is None` before touching the database** — a card
    is accepted on the mutual-TLS listener only, from the machine that
    redeemed it (plan §2), and the plain listener resolves no machine at
    all, so there is nothing here to compare and nothing to look up for.

    **Reads `library_cards` fresh, on its own `store.connect()`, the same
    uncached shape `credential_binding._bound_machine` uses** — a revoked
    or rebound card must be refused on its very next request, and a cache
    would serve the card's state as of whenever it was last loaded rather
    than as of this request.

    Looked up by `secret_sha256`, the unique index on the hash of the
    presented secret — never by `card_id`, which is a wire-visible
    identifier served in `card_dict` and cannot double as the bearer value
    (plan §1). A card is accepted only when its row exists, its `state`
    reads exactly `active`, and its `bound_machine` equals `machine`;
    anything else — no row, `revoked`, a different machine — returns `None`
    and `_identify` answers the one 401 every unresolvable credential gets.

    **Fails closed on a database the lookup itself cannot complete**,
    matching `_bound_machine`'s own two catches: a missing or misconfigured
    vault, and a locked or corrupt one once connected — neither admits a
    card on the strength of never having looked.

    **`reference.read` is withheld when the slip carried no profile.** An
    identity with `profile is None` reads the whole Reference Room to every
    other caller of `_bound_scope_clause` (no profile means no ceiling to
    apply), which is the wrong default for a card with nothing to scope
    to — so a card minted from a profile-less slip keeps the capability out
    of its resolved set entirely, rather than reaching an unscoped read
    through the "no binding" default every other credential relies on.

    **This resolved `Identity` still carries `entity=None`, even though the
    card's own row now carries an entity (contract §2.7, CQ·265).** §2.7
    names exactly two readers for that stored value — redemption's own
    check and the Bosun's read of the row — and says a card's product
    scope is already its one product, so an entity "adds no narrowing to a
    card". It says nothing about what a request this card itself
    authenticates should see, and nothing today reads `ident.entity` on a
    `library_card` identity, so this stays `None` rather than guessing at
    an unspecified case.
    """
    if machine is None:
        return None
    try:
        conn = store.connect()
    except (store.MisconfiguredDatabase, OSError, sqlite3.Error):
        return None
    try:
        row = conn.execute(
            "SELECT * FROM library_cards WHERE secret_sha256 = ?",
            (credential_binding.sha256_token(token),)).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if row is None:
        return None
    if row["state"] != library_cards.STATE_ACTIVE:
        return None
    if row["bound_machine"] != machine:
        return None
    withholds = (frozenset() if row["profile"] is not None
                else frozenset({"reference.read"}))
    return Identity(actor=row["actor"], kind="library_card",
                    products=frozenset({row["product"]}), withholds=withholds,
                    profile=row["profile"], crew=row["crew"],
                    item_id=row["item_id"],
                    protocol_version=row["protocol_version"],
                    # See the docstring above: §2.7 does not settle this.
                    entity=None)


# **A HASHED KEY, `mint_credential.py --hashed`'s shape.** A plain key in
# either token file is the bearer token itself; this is the one exception,
# and it is recognised by shape alone — 64 lowercase hex digits after the
# `sha256:` prefix, SHA-256's own digest length, so a key of any other
# length or case never matches this pattern and is read as a plain token
# instead.
HASHED_KEY_RE = re.compile(r"\Asha256:[0-9a-f]{64}\Z")


def _match_entry(tokens: dict, token: str) -> dict | None:
    """Look up `token` against `tokens`: a plain key equal to the token (the
    fast, exact-match path every credential has always resolved through), or
    a `sha256:<hex>` key whose digest equals the presented token's own
    SHA-256 hex digest.

    **A presented value shaped like a hashed key never takes the exact-match
    path, on purpose.** `mint_credential.py --hashed` writes the entry under
    its digest so the tokens file alone — readable by whoever can read that
    file, which is more processes than hold the `--out` plaintext — is not a
    usable credential. If the exact-match path ran first unconditionally, it
    would authenticate anyone who presents the digest KEY itself as a bearer
    token, with no need to ever have held the real secret, which erases the
    whole point of hashing it. A hashed key can therefore only be reached
    through the digest comparison below, which requires the presented value's
    own SHA-256 to equal it — true only for the genuine secret, vanishingly
    improbable for anything else, including the key string itself.

    **The digest comparison uses `hmac.compare_digest`, not `==` or dict
    lookup**, so confirming a match takes the same time whether the token is
    wildly wrong or differs from the right one in its last byte. A direct
    `tokens.get(digest_key)` would do the same lookup through dict hashing
    and `str.__eq__`, neither of which this module treats as timing-safe
    anywhere else a secret is compared (`_bound_machine`, `_resolve_card`).

    Plain keys resolve exactly as before this existed — this is additive,
    never a second chance for a token that already matched nothing."""
    if not HASHED_KEY_RE.match(token):
        meta = tokens.get(token)
        if meta is not None:
            return meta
    digest_key = "sha256:" + credential_binding.sha256_token(token)
    for key, entry in tokens.items():
        if (isinstance(key, str) and HASHED_KEY_RE.match(key)
                and hmac.compare_digest(key, digest_key)):
            return entry
    return None


def resolve(authorization: str | None, *, machine: str | None = None) -> Identity | None:
    """A bearer token to an identity, or None when it does not authenticate.

    **A token with the `card.` prefix never reaches either file**: it goes
    straight to `_resolve_card`, which is the only way a `library_card`
    identity is ever produced (library/specs/library-card-credential-and-
    revocation-plan §2). `machine` is the caller's job to have already
    resolved from the connection's peer certificate — `app._identify` is the
    one caller that does, and only for a card-shaped token, since every other
    path has no use for it and resolving it costs a certificate read.

    **The client file is consulted first, and a token present in both files
    resolves as `approved_client`.** The alternative ordering would silently
    downgrade a client to an agent whenever the same token also happened to sit
    in the agent/system file — the client authenticates fine and simply cannot do
    the one thing it exists to do, and the symptom is a 403 nobody can explain.

    Past the client file, a token's `kind` resolves to itself when `NAMEABLE_KINDS`
    recognises it; **anything else resolves as agent**, including a kind value
    nobody recognises. That is deliberate fail-closed behaviour: a typo in the
    token file must not mint a role with more capability than the one intended,
    and `agent` is the least of them.

    **`approved_client` is deliberately not nameable here**, whatever a token
    file says. It comes only from the separate client file consulted above, which
    is the whole shape ADR-0038 draws.
    """
    if not authorization or not authorization.startswith("Bearer "):
        return None
    token = authorization[len("Bearer "):].strip()
    if token.startswith(credential_binding.CARD_PREFIX):
        return _resolve_card(token, machine)
    # **THE ENTRY'S SHAPE, NOT ONLY ITS FIELDS** (security-reviewer, PR #49
    # round 3). `{"tok": "oops"}` is valid JSON; a truthy non-dict passes the
    # old `if client_meta:` and then raises `AttributeError` on `.get`, which is
    # a 500 where a malformed credential should be a 401. Guarding the fields
    # inside an entry does nothing if the entry is not a mapping at all.
    client_meta = _match_entry(_client_tokens(), token)
    if isinstance(client_meta, dict) and client_meta:
        # Already validated by `_client_tokens()` above, so this cannot raise
        # `_BadEntry`; a failure to resolve THIS file never reaches here.
        label = _entry_label(token, client_meta)
        grants, withholds = _entry_capabilities(
            client_meta, "approved_client", label)
        raw_products = _safe_products(client_meta.get("products", []))
        entity, products = _resolve_entity_and_products(
            None, _entry_entity(client_meta, label), raw_products)
        return Identity(actor=_safe_actor(client_meta.get("name", "unknown")),
                        kind="approved_client", products=products,
                        entry_products=raw_products,
                        grants=grants, withholds=withholds,
                        holds_reserved=_entry_holds_reserved(
                            client_meta, "approved_client", label, withholds),
                        entity=entity)
    meta = _match_entry(_tokens(), token)
    if not isinstance(meta, dict) or not meta:
        # A non-dict entry is a malformed credential, and a malformed credential
        # authenticates nobody — the same answer an absent one already gets.
        return None
    # **TYPE-CHECKED BEFORE THE MEMBERSHIP TEST** (security-reviewer, PR #49).
    # `in` against a frozenset HASHES the probe, so a `kind` holding a JSON list
    # or object raises `TypeError: unhashable type` — unhandled, on the auth
    # path, which is a 500 on every request that token presents rather than the
    # fail-closed fallback three lines of docstring above promise.
    #
    # The old `== "system"` comparison could not do this; swapping it for a
    # membership test is what reintroduced the class. It is the third time in
    # this service: `privacy_class` reached a frozenset the same way (PR #4) and
    # so did `kind`/`project`/`status`/`visibility` in `reference_admission`
    # (PR #42). The lesson that keeps not sticking is that `in` against a set is
    # a hash, and a caller-shaped value must be proved a string first.
    #
    # `api-tokens.json` is written by whatever mints credentials for this
    # deploy — Orient's tooling, on macstudio today — and this repo does not own
    # what lands in it, so a malformed entry is data this service must
    # survive rather than trust — which is why `name` and `products`
    # take the same treatment through `_safe_actor` and `_safe_products`
    # above, rather than this fix reaching only the field that was
    # reported.
    claimed = meta.get("kind")
    kind = (claimed if isinstance(claimed, str) and claimed in NAMEABLE_KINDS
            else "agent")
    # **A BAD CAPABILITY FIELD HERE REFUSES THE ENTRY, AND NEVER THE SERVICE.**
    # The client store above is fatal to serving because this process alone
    # writes it. This file is not — anyone who can write it, Orient's tooling
    # on macstudio today, could otherwise halt the Library with one bad entry,
    # which is the reason `_safe_actor` and `_safe_products` degrade per entry
    # too. The entry authenticates nobody (401, the answer any malformed
    # credential gets), the log names it, and every other token keeps
    # resolving.
    try:
        label = _entry_label(token, meta)
        grants, withholds = _entry_capabilities(meta, kind, label)
        # Refuses the field on this kind; it is meaningful only on a client.
        _entry_holds_reserved(meta, kind, label, withholds)
        # Refuses the field on no kind here; `_entry_profile` only refuses
        # `kind == "approved_client"`, which `resolve()` never reaches on
        # this branch — this file's entries resolve to `agent`, `system`,
        # `customer_reader` or `orchestrator`, never a client.
        profile = _entry_profile(meta, kind, label)
        # Same reasoning as `profile` immediately above, for `crew`.
        crew = _entry_crew(meta, kind, label)
        # Before `_entry_entity`: an entry naming `all_entities`, `crew`
        # and `entity` together is this validator's own "both named"
        # refusal, not `_entry_entity`'s plain crew+entity one.
        # `_entry_all_entities` also refuses one naming `all_entities`
        # without `crew`.
        all_entities = _entry_all_entities(meta, label)
        # `_entry_all_entities` already refuses `all_entities` alongside
        # `entity`, so `entity` is never read for one — nothing left for
        # `_entry_entity` to refuse or validate on this entry.
        entity_entry = None if all_entities else _entry_entity(meta, label)
        raw_products = _safe_products(meta.get("products", []))
        if all_entities:
            # §2.7: no entity, no narrowing, and no registry row needed —
            # `crew` is already set above, from this entry.
            entity, products = None, raw_products
        else:
            # A registry read failure for a crew credential raises
            # `_BadEntry` here too (§2.7 rule 1, `_resolve_entity_and_
            # products`'s own docstring) — caught below, refusing this one
            # credential rather than falling back to its un-narrowed
            # `raw_products`.
            entity, products = _resolve_entity_and_products(
                crew, entity_entry, raw_products)
    except _BadEntry as exc:
        _log(f"REFUSED a credential in {TOKENS}: {exc}")
        return None
    return Identity(actor=_safe_actor(meta.get("name", "unknown")), kind=kind,
                    products=products, entry_products=raw_products,
                    grants=grants, withholds=withholds, profile=profile,
                    crew=crew, entity=entity)


def authorized(ident: Identity, capability: str) -> bool:
    return capability in resolve_capabilities(ident).caps


def capability_report(ident: Identity) -> dict:
    """What a credential resolves to and where each capability comes from."""
    r = resolve_capabilities(ident)
    return {"role": r.role, "capabilities": sorted(r.caps),
            "from_role": sorted(r.from_role), "from_entry": sorted(r.from_entry),
            "withheld_by_entry": sorted(r.withheld),
            # Reserved capabilities the entry's `holds_reserved` did not list.
            "excluded_by_holds_reserved": sorted(r.excluded_by_holds_reserved),
            # Surfaced so a withholding the role does not yet give is visible
            # before a role change makes it bite.
            "dead_withholds": sorted(r.dead_withholds)}


def credential_report() -> list[dict]:
    """`capability_report` for every credential in both stores, keyed by the
    entry's name and a token hash and never by the token. Read-only."""
    out = []
    client_entries = _client_tokens()
    for source, path, entries in (("client", CLIENT_TOKENS, client_entries),
                                  ("agent", TOKENS, _tokens())):
        for token, meta in entries.items():
            if not isinstance(meta, dict) or not meta:
                continue
            if source == "agent" and token in client_entries:
                continue  # resolves as a client; its client row says so
            ident = resolve(f"Bearer {token}")
            row = {"store": source, "path": str(path),
                   "entry": _entry_label(token, meta)}
            row.update(capability_report(ident) if ident
                       else {"refused": "entry does not resolve"})
            out.append(row)
    return out


if __name__ == "__main__":
    print(json.dumps(credential_report(), indent=2))


def attested_human(ident: Identity, payload: dict) -> tuple[str | None, dict | None]:
    """The human a human-reserved route should record as the actor, or a refusal
    body in the existing refusal shape — the route decides the status code.

    Refuses unless `ident.kind == "approved_client"`. In practice a caller reaches
    this only after the route's own capability check (`signal.ack`, say) has
    already passed, which only an approved client can hold — so this is a second,
    independent gate on the same fact rather than the only one, the same
    belt-and-suspenders shape `insert_signal` uses on `privacy_class`.

    Requires a non-empty `acting_human` on the request body, bounded by
    `store.MAX_ACTOR`. **The caller must never fall back to `ident.actor` when
    this is absent or refused** — that would record the client as having acted,
    which is exactly the identity ADR-0038 draws the line to keep out of this
    field.
    """
    if ident.kind != "approved_client":
        return None, {"error": "acting_human is recorded only for an "
                                "approved-client credential"}
    acting_human = payload.get("acting_human") if isinstance(payload, dict) else None
    if not isinstance(acting_human, str) or not acting_human.strip():
        return None, {"error": "acting_human is required"}
    trimmed = acting_human.strip()
    if len(trimmed) > store.MAX_ACTOR:
        return None, {"error": f"acting_human is longer than {store.MAX_ACTOR} "
                                f"characters"}
    return trimmed, None


def in_scope(ident: Identity, product: str | None) -> bool:
    """Product scoping. `"*"` sees everything; a row with no product is visible to
    a wildcard identity only, since there is no scope it could be checked against
    and guessing would be a leak."""
    if "*" in ident.products:
        return True
    if product is None:
        return False
    return product in ident.products


# `ledger.grant` SETS A SCOPE'S CAP SET, AND IT IS ITS OWN LITERAL ENTRY IN
# THE APPROVED-CLIENT UNION ABOVE, for `policy.write`'s reason rather than by
# analogy to it.
#
# **The operator's call, 2026-08-23: a cap change is a direct human change made through
# Orient.** Spending accumulates a ledger's total and setting caps decides what
# refuses it, and only the second is reserved — `ledger.spend` sits in `agent`
# precisely because `agentctl` streams spend continuously and must never need a
# human's credential to report what a run already cost.
#
# Reserving the cap set is what stops an agent raising its own ceiling. Without
# it the ledger enforces nothing: a worker refused at checkout for a capped
# ledger could raise its own cap and check out again, which is the budget
# equivalent of the connector deny-list's self-widening risk and the same
# boundary answers both.
#
# **`ledger.void` sits beside it for the same reason, added when voiding was
# built** (`issue_01M0B8YCFN4C1CYNANVG87CANG`). Voiding corrects the record
# that gates admission, so an agent able to void its own spend could spend past
# a cap and then erase the evidence — the same "a gate must never trust a field
# its subject controls" rule the ledger's day key already follows, applied to
# the log rather than to one column of it.
#
# **The consequence is deliberate and worth stating, because it is an
# operational cost rather than a free win.** `approved_client` is not a
# `NAMEABLE_KINDS` value, so no token file can mint one — the credential exists
# once, as Orient's. A cap change is therefore settable only by a human through
# Orient's surface, and not from a co session, from `agentctl`, or by any agent
# including one acting on the operator's instruction.
#
# As with `policy.write`, the capability is not the whole control: the write
# route ALSO refuses unconditionally on `ident.kind != "approved_client"`, and
# records the acting human from `attested_human` rather than from `ident.actor`,
# so the change is attributed to the person rather than to the client that
# carried it.
