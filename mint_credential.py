#!/usr/bin/env python3.11
"""mint_credential — the local command that adds one credential to the
Library's own token files and prints it once, in the shape of
`bootstrap_library.py`.

**Run on the machine that serves the Library**, the same family as
`bootstrap_library.py` and `bind_credential.py`: it writes the file directly
rather than going through a route, because there is no route for this yet and
because a fresh install has no credential to authenticate one with.

    LIBRARY_API_TOKENS=~/.library/api-tokens.json ./mint_credential.py --file agents --name orient --out ~/.orient-control/library-token
    LIBRARY_CLIENT_TOKENS=~/.library/client-tokens.json ./mint_credential.py --file clients --name orient --out ~/.orient-control/library-client-token

Both commands above name the variable explicitly rather than relying on its
default so the example works verbatim on a shell that does not already have
it set — see `--tokens-file` below for the alternative.

`--out PATH` writes the token straight to PATH, atomically, at mode 0600 from creation, and stdout
stays empty. Redirecting stdout with `>` instead — still supported, for scripting — creates the
file at the shell's umask (usually 0644, world-readable) until something chmods it afterward.

**The token reaches `--out` before anything is committed to the credential store.** If the store
write then fails, the `--out` file is removed again, so a failure never leaves a live credential in
the store that nobody saw. `--out` refuses a PATH that resolves — symlinks included — to either
credential store file itself, and refuses a dangling symlink rather than writing through it.

`--file agents` writes an entry to `identity.TOKENS` (`LIBRARY_API_TOKENS`,
or `~/.library/api-tokens.json` when that variable is unset); `--file
clients` writes to `identity.CLIENT_TOKENS` (`LIBRARY_CLIENT_TOKENS`, the
same way). **Refused, writing nothing, when neither the variable nor
`--tokens-file PATH` names the target** — the running Library's own
environment can point either file somewhere other than `identity`'s default,
and a mint run from a shell missing the variable used to land silently on
that default and report success, writing a credential the running Library
never read (CQ·244). `--tokens-file PATH` overrides the variable for this
one run; either way, the resolved path is printed, before anything is
written, on every mint and every `--revoke`.

`--file agents` resolves as `agent` unless `--kind system` is given —
`approved_client` is never nameable there (`identity.NAMEABLE_KINDS`) — and
there alone `--crew` names which crew took the credential (CQ·10), and
`--all-entities`, given only with `--crew`, marks that crew's credential as
acting across every entity rather than being narrowed to one
(library-protocol §2.7). `--file clients`'s every entry resolves as
`approved_client` regardless of what it says, and there alone
`--holds-reserved` narrows the human-reserved
capabilities a client credential carries. `--withholds` narrows either
file's role capabilities; on `--file agents`, a name no role defines or a
human-reserved one is refused at mint time, the same refusal `identity`
raises reading the file back, while on `--file clients` an unknown name is
written as a no-op (`identity` tolerates it there, since nothing can hold a
capability no role defines). `--grants` adds capabilities beyond the role's
own in either file — all of these validated with `identity`'s own load-time
validators, so this command cannot write an entry `identity` would then
refuse to serve.

**The token is generated here with `secrets.token_urlsafe(32)`, printed on
stdout, and nothing else is.** Status goes to stderr, so
`TOKEN=$(./mint_credential.py --file agents --name orient)` captures the
credential and only that. `--products` is a comma list, `"*"` (every
product) by default. A `--name` already present in the target file is
refused unless `--replace` is given, and no other entry's token is ever
printed or logged.

**`identity` re-reads both files per request, so no restart is needed** for
a credential minted this way to take effect.

**`--revoke --name NAME` removes that entry instead of minting one** — the
same file, resolved through the same rule above (the variable, or
`--tokens-file`, required just the same):

    ./mint_credential.py --file agents --revoke --name orient
    ./mint_credential.py --file clients --revoke --name orient

It deletes the entry whose `name` field equals NAME, atomically, and leaves
every other entry byte-for-byte as it was. Refused, writing nothing and
exiting non-zero, when no entry carries that name, or when more than one
does — the refusal says how many, never which. `identity` re-reads the file
per request (see above), so a credential already in use is refused with 401
on its very next request, no restart needed. Stdout stays empty; the name
and the file revoked from go to stderr, never a token. `--revoke` takes only
`--file`, `--name` and `--tokens-file`; it is refused at argument parsing
alongside `--out`, `--replace`, `--products`, `--kind`, `--grants`,
`--holds-reserved` or `--withholds`, none of which apply to removing an
entry.

**Importing `identity` is deferred past the one line that settles the
environment it needs, and that line is not optional.** `identity` imports
`store`, whose module top level runs `DB_PATH, DB_SOURCE = resolve_db()`
unconditionally — the same chain that made `init_vectors.py` crash with a
raw `store.MisconfiguredDatabase` traceback on a fresh install instead of
its own message (reviewer, library#155), because that command, like this
one, has no database to open and no business requiring `LIBRARY_DB` or
`ORIENT_CONTROL_DB` to be set at all. An adopter's shell running this
command for the first time is exactly the shell with neither exported. The
placeholder below is provably not a real database — `tests/conftest.py`
sets the same one, for the same reason — so `resolve_db()` succeeds without
ever opening it, and only `setdefault`, so a `LIBRARY_DB` the caller did set
is left alone.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import stat
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("LIBRARY_DB", "/nonexistent/mint-credential-placeholder.db")

import credential_binding  # noqa: E402  (see the module docstring's note above)
import identity  # noqa: E402  (see the module docstring's note above)

FILES = {"agents": lambda: identity.TOKENS, "clients": lambda: identity.CLIENT_TOKENS}

# The variable `identity` itself reads for each file (see `identity.py`'s own
# `resolve_tokens()` and its `CLIENT_TOKENS` assignment) — the one `_resolve_target`
# below requires, since it is the one the running Library's environment sets.
TOKENS_ENV_VAR = {"agents": "LIBRARY_API_TOKENS", "clients": "LIBRARY_CLIENT_TOKENS"}


class Refused(RuntimeError):
    """The credential cannot be written and nothing was."""


def _resolve_target(file: str, tokens_file: str | None) -> Path:
    """The file this run mints into or revokes from: `--tokens-file` if
    given, else `FILES[file]()` — but only once `TOKENS_ENV_VAR[file]` is
    confirmed set in this process's environment. Refuses otherwise, writing
    nothing: `identity.TOKENS`/`identity.CLIENT_TOKENS` fall back to a file
    under `~/.library` even when the running Library's own environment
    points its half of this pair elsewhere, so minting without the variable
    (or `--tokens-file`) would silently write a credential the Library never
    reads (CQ·244).

    Reads `FILES[file]()` by attribute at call time, same as `_build_entry`
    used to — see that function's history — so a test that monkeypatches
    `identity.TOKENS`/`identity.CLIENT_TOKENS` after import still reaches the
    same path this resolves to."""
    if tokens_file is not None:
        return Path(tokens_file).expanduser()
    env_var = TOKENS_ENV_VAR[file]
    if env_var not in os.environ:
        raise Refused(
            f"neither {env_var} nor --tokens-file names the {file} token "
            f"file; refusing to guess at identity's own default "
            f"({FILES[file]()}), which the running Library may not be "
            f"reading from. Set {env_var} — the same variable the running "
            f"Library's own environment sets — or pass --tokens-file PATH. "
            f"Nothing was written.")
    return FILES[file]()


def _check_mode(path: Path) -> None:
    """Refuse a target file that already exists wider than 0600 — writing a
    credential into it would inherit permissions weaker than the file is
    supposed to have."""
    if not path.exists():
        return
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & ~0o600:
        raise Refused(
            f"{path} exists with mode {oct(mode)}, wider than 0600. Fix its "
            f"permissions (chmod 600 {path}) and run this again — nothing "
            f"was written.")


def _load_entries(path: Path) -> dict:
    """The existing token → entry map, or `{}` if the file does not exist yet.
    Never discards entries it cannot parse: a file that is not valid JSON, or
    not a JSON object, is refused rather than silently overwritten."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    try:
        loaded = json.loads(raw)
    except ValueError as exc:
        raise Refused(
            f"{path} exists and is not valid JSON ({exc}); refusing to "
            f"overwrite what it holds. Move it aside or fix it, then run "
            f"this again — nothing was written.") from None
    if not isinstance(loaded, dict):
        raise Refused(
            f"{path} exists and is not a JSON object of credentials; "
            f"refusing to overwrite what it holds. Move it aside or fix it, "
            f"then run this again — nothing was written.")
    return loaded


def _tokens_named(entries: dict, name: str) -> list[str]:
    """Every token in `entries` whose `name` field equals `name`, in no
    particular order. Shared by the duplicate-name check `_build_entry` makes
    before minting and the lookup `_revoke_entry` makes before removing."""
    return [tok for tok, meta in entries.items()
            if isinstance(meta, dict) and meta.get("name") == name]


def _atomic_write(path: Path, data: bytes, *, keep_owner: bool = False) -> None:
    """Replace `path` with `data`, mode 0600, never leaving a half-written
    file where `identity._tokens()`/`identity._client_tokens()` would read
    it. `mkstemp` creates its file 0600, and the rename is atomic within the
    directory — the same shape `bootstrap_library.py`'s own `_atomic_write`
    uses. `os.replace` never follows a symlink at `path`: rename(2) replaces
    the directory entry itself, not whatever it points to.

    **`keep_owner` makes the new file keep the replaced file's owner and
    group**, set on the temporary file before the rename, so the store is
    never owned by anyone else for an instant. The token stores pass it,
    because a scope_operator credential is minted as root
    (platform/specs/e20-kb-through-the-library-plan), and the running
    Library re-reads its store on every request as the account that owns
    it: a root-owned store fails closed, and every credential then answers
    401. A caller that cannot set that owner gets `PermissionError`, and
    nothing is written. `--out` does not pass it, because the plaintext file
    must belong to whoever wrote it, never to a pre-existing file's owner."""
    owner = None
    if keep_owner:
        try:
            st = os.lstat(path)
            owner = (st.st_uid, st.st_gid)
        except FileNotFoundError:
            owner = None
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        if owner is not None and owner != (os.geteuid(), os.getegid()):
            os.fchown(fd, *owner)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _ensure_private_dir(dir_path: Path) -> None:
    """Create `dir_path` and every missing ancestor at 0700, one level at a
    time. `Path.mkdir(parents=True, mode=0o700)` applies `mode` only to the
    leaf directory it creates — an ancestor `parents=True` also creates
    along the way is left at the umask's default, usually 0755. `mkdir`'s
    own `mode` argument is masked by the umask too, so each level gets an
    explicit `chmod` after creation to land on 0700 regardless."""
    missing = []
    cur = dir_path
    while not cur.exists():
        missing.append(cur)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    for d in reversed(missing):
        d.mkdir(mode=0o700)
        os.chmod(d, 0o700)


def _check_out_not_store(path: Path, target: Path) -> None:
    """Refuse a `--out` PATH that resolves — following symlinks, via
    `os.path.realpath` — to either credential store, `identity.TOKENS` or
    `identity.CLIENT_TOKENS`, regardless of which one `--file` targets, or
    to `target`, the store this run writes, which `--tokens-file` can point
    outside both: `--out` writes a bare token, not JSON, and landing it on a
    store file destroys every credential that file holds with no warning
    beyond this one."""
    out_real = os.path.realpath(str(path))
    for store_path in (identity.TOKENS, identity.CLIENT_TOKENS, target):
        if out_real == os.path.realpath(str(store_path)):
            raise Refused(
                f"--out {path} resolves to {store_path}, a credential "
                f"store; refusing to overwrite it with a bare token. "
                f"Nothing was written.")


def _check_out_dangling(path: Path) -> None:
    """Refuse a `--out` PATH that is a symlink with no target.
    `path.exists()` follows symlinks and reports a dangling one as absent —
    exactly the signal an ordinary new PATH gives — so a dangling symlink
    needs its own check rather than being written through as though it were
    new."""
    if path.is_symlink() and not path.exists():
        raise Refused(
            f"{path} is a symlink with no target; refusing to write "
            f"through it. Nothing was written.")


def _check_out_replace_target(path: Path) -> None:
    """Under `--replace`, refuse a PATH that is not already a private
    regular file — the rule `_check_mode` already applies to the credential
    store. `_write_out` renames PATH's previous contents aside before
    writing the new token; if PATH were a symlink, that rename would only
    ever touch the symlink itself (`os.replace`/`rename(2)` never follows
    one), but a *permissions* fix applied afterward to the backup would —
    `os.chmod` does follow symlinks — and land on whatever the symlink
    pointed at. Requiring PATH to already be a private regular file before
    any of this runs removes the need for that chmod entirely: the existing
    file is already 0600, and `os.replace` keeps it private at every
    instant from here on."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise Refused(
            f"--out {path} is a symlink; refusing to replace it — replacing "
            f"through a symlink risks changing the target's permissions "
            f"instead of the link's. Point --out at the target directly, or "
            f"remove the symlink, then run this again. Nothing was written.")
    if not stat.S_ISREG(st.st_mode):
        raise Refused(
            f"--out {path} exists and is not a regular file; refusing to "
            f"replace it. Nothing was written.")
    mode = stat.S_IMODE(st.st_mode)
    if mode & ~0o600:
        raise Refused(
            f"--out {path} exists with mode {oct(mode)}, wider than 0600. "
            f"Fix its permissions (chmod 600 {path}) and run this again — "
            f"nothing was written.")


def _write_out(path: Path, token: str, replace: bool) -> Path | None:
    """Write `token` alone to `path`, mode 0600 from creation. Every failure
    comes back as `Refused` — a directory at PATH, a permissions error, a
    race with another writer — so the caller never sees a bare traceback.

    Without `--replace`, PATH must not already exist. Opened with
    `O_CREAT | O_EXCL`, which POSIX guarantees fails closed on any existing
    directory entry at PATH — symlink included — regardless of what, if
    anything, it points to, so there is no window between a separate
    existence check and this write for a concurrent writer to land in.
    Returns `None`.

    With `--replace`, PATH may or may not exist. By the time this runs,
    `_check_out_replace_target` has already confirmed that if PATH exists it
    is a private (mode 0600) regular file, so no chmod is ever needed here —
    `os.replace` keeps whatever is at PATH private at every instant. If PATH
    exists, its previous contents are renamed aside first, to a predictable
    `<PATH>.mint-backup` name in the same directory, reserved with
    `O_CREAT | O_EXCL` so a stale backup left by an earlier crash is never
    silently overwritten. That backup path is returned so the caller can
    remove it once the store commit that follows also succeeds, or rename it
    back over PATH if that commit fails — a store-commit failure must never
    delete a PATH that held a working credential the store still serves.
    Written through `_atomic_write`, which is atomic within the directory
    and never follows a symlink at PATH; on failure the backup, if any, is
    restored before `Refused` is raised — and if that restore itself fails,
    `Refused` says so and names the backup's path rather than letting the
    exception escape as a bare traceback. Returns `None` when PATH did not
    exist beforehand."""
    try:
        _ensure_private_dir(path.parent)
    except OSError as exc:
        raise Refused(
            f"could not create {path.parent}: {exc}. Nothing was "
            f"written.") from None

    data = f"{token}\n".encode("utf-8")

    if replace:
        backup: Path | None = None
        if path.exists():
            backup = path.parent / f"{path.name}.mint-backup"
            try:
                fd = os.open(str(backup),
                             os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                raise Refused(
                    f"a stale backup already exists at {backup} from an "
                    f"earlier run and may hold a previous token; move it "
                    f"aside, then run this again. Nothing was written."
                ) from None
            os.close(fd)
            try:
                os.replace(path, backup)
            except OSError as exc:
                backup.unlink(missing_ok=True)
                raise Refused(
                    f"could not preserve the existing {path} before "
                    f"replacing it: {exc}. Nothing was written.") from None
        try:
            _atomic_write(path, data)
        except OSError as exc:
            if backup is not None:
                try:
                    os.replace(backup, path)
                except OSError as restore_exc:
                    raise Refused(
                        f"could not write the token to {path}: {exc}. "
                        f"Restoring it from the backup then also failed: "
                        f"{restore_exc}. The previous, still-valid token was "
                        f"left at {backup}; move it back to {path} by "
                        f"hand.") from None
            raise Refused(
                f"could not write the token to {path}: {exc}. Nothing was "
                f"written.") from None
        return backup

    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise Refused(
            f"{path} already exists; pass --replace to overwrite it with "
            f"the new token. Nothing was written.") from None
    except OSError as exc:
        raise Refused(
            f"could not create {path}: {exc}. Nothing was written.") from None
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except OSError as exc:
        Path(path).unlink(missing_ok=True)
        raise Refused(
            f"could not write the token to {path}: {exc}. Nothing was "
            f"written.") from None
    return None


def _split_caps(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [c.strip() for c in raw.split(",") if c.strip()]


def _client_fields(withholds: list[str], holds_reserved: list[str] | None,
                   grants: list[str], label: str) -> dict:
    """`{"withholds": [...]}`, `{"grants": [...]}` and optionally
    `{"holds_reserved": [...]}`,
    validated with `identity`'s own load-time validators so this command
    cannot write an entry `identity.resolve` would then refuse to serve.
    `_entry_capabilities`/`_entry_holds_reserved` are the exact functions
    `identity._client_tokens()` calls over every entry at read time."""
    meta: dict = {"withholds": withholds, "grants": grants}
    try:
        grants_fs, withholds_fs = identity._entry_capabilities(
            meta, "approved_client", label)
    except identity._BadEntry as exc:
        raise Refused(str(exc)) from None
    fields: dict = {}
    if withholds_fs:
        fields["withholds"] = sorted(withholds_fs)
    if grants_fs:
        fields["grants"] = sorted(grants_fs)
    if holds_reserved is not None:
        meta["holds_reserved"] = holds_reserved
        try:
            holds_fs = identity._entry_holds_reserved(
                meta, "approved_client", label, withholds_fs)
        except identity._BadEntry as exc:
            raise Refused(str(exc)) from None
        fields["holds_reserved"] = sorted(holds_fs)
    return fields


def _agent_fields(grants: list[str], withholds: list[str], kind: str,
                  label: str) -> dict:
    """`{"grants": [...]}` and/or `{"withholds": [...]}`, each present only
    when non-empty — validated with `identity`'s own load-time validator so
    this command cannot write an entry `identity.resolve` would then refuse
    to serve. `_entry_capabilities` is the exact function `identity.resolve()`
    calls over every agents-file entry at read time; it refuses an unknown
    capability (in either list), a human-reserved one, and `roster.write` or
    `registry.write` in `grants` on any kind but `orchestrator`, so none of
    those rules are repeated here."""
    if not grants and not withholds:
        return {}
    try:
        grants_fs, withholds_fs = identity._entry_capabilities(
            {"grants": grants, "withholds": withholds}, kind, label)
    except identity._BadEntry as exc:
        raise Refused(str(exc)) from None
    fields: dict = {}
    if grants_fs:
        fields["grants"] = sorted(grants_fs)
    if withholds_fs:
        fields["withholds"] = sorted(withholds_fs)
    return fields


def _profile_field(profile: str | None, kind: str, label: str) -> dict:
    """`{"profile": "<project>/<variant>"}`, or `{}` when `--profile` was not
    given — validated with `identity._entry_profile`, the exact function
    `identity.resolve()` calls over every agents-file entry at read time, so
    this command cannot write a binding that function would then refuse to
    serve (issue_01M35QG0VANA5P1XE3PH6A7PS4). `--file agents` only; `main()`
    refuses `--profile` outright for `--file clients` before this is ever
    called, and `kind` here is never `"approved_client"` for the same
    reason."""
    if profile is None:
        return {}
    try:
        validated = identity._entry_profile({"profile": profile}, kind, label)
    except identity._BadEntry as exc:
        raise Refused(str(exc)) from None
    return {"profile": validated}


def _crew_field(crew: str | None, kind: str, label: str) -> dict:
    """`{"crew": "<slug>"}`, or `{}` when `--crew` was not given — validated
    with `identity._entry_crew`, the exact function `identity.resolve()`
    calls over every agents-file entry at read time, so this command cannot
    write a crew name that function would then refuse to serve (CQ·10).
    `--file agents` only; `main()` refuses `--crew` outright for `--file
    clients` before this is ever called, and `kind` here is never
    `"approved_client"` for the same reason."""
    if crew is None:
        return {}
    try:
        validated = identity._entry_crew({"crew": crew}, kind, label)
    except identity._BadEntry as exc:
        raise Refused(str(exc)) from None
    return {"crew": validated}


def _entity_field(entity: str | None, label: str) -> dict:
    """`{"entity": "<slug>"}`, or `{}` when `--entity` was not given —
    validated with `identity._entry_entity`, the exact function
    `identity.resolve()` calls over every entry at read time, so this
    command cannot write a value that function would then refuse to serve
    (§2.7). Available on either `--file`, unlike `--profile`/`--crew`;
    `main()` and `_build_entry` both refuse `--entity` together with
    `--crew` before this is ever called, since a crew credential's entity
    comes from its crew, read from the registry, never from its own entry."""
    if entity is None:
        return {}
    try:
        validated = identity._entry_entity({"entity": entity}, label)
    except identity._BadEntry as exc:
        raise Refused(str(exc)) from None
    return {"entity": validated}


def _all_entities_field(all_entities: bool, crew: str | None,
                         label: str) -> dict:
    """`{"all_entities": True}`, or `{}` when `--all-entities` was not
    given — validated with `identity._entry_all_entities`, the exact
    function `identity.resolve()` calls over every agents-file entry at
    read time, so this command cannot write a value that function would
    then refuse to serve (§2.7). `--file agents` only, and only with
    `--crew`; `main()` and `_build_entry` both refuse `--all-entities`
    without `--crew`, and together with `--entity`, before this is ever
    called."""
    if not all_entities:
        return {}
    try:
        validated = identity._entry_all_entities(
            {"all_entities": True, "crew": crew}, label)
    except identity._BadEntry as exc:
        raise Refused(str(exc)) from None
    return {"all_entities": validated}


def _build_entry(*, file: str, path: Path, name: str, products: list[str],
                  kind: str, holds_reserved: list[str] | None,
                  withholds: list[str], grants: list[str],
                  profile: str | None, crew: str | None,
                  entity: str | None = None,
                  all_entities: bool = False,
                  replace: bool, hashed: bool = False) -> tuple[dict, str]:
    """Validate everything `mint()` would write and generate the token, but
    write nothing: returns `(entries, token)`, where `entries` is the exact
    dict `path` should end up holding. Splitting build from commit lets the
    caller land `--out` before the store file is touched at all.

    `path` is the caller's job to resolve, through `_resolve_target` —
    refusing a call that names no tokens file happens there, before this
    function ever runs.

    **`hashed` picks the key `entries` stores the new entry under, never the
    value `mint()`/`main()` return.** `False` (the default, every caller
    before this flag existed): the raw token itself, as always.  `True`: its
    `sha256:<hex>` digest (`identity.HASHED_KEY_RE`'s shape), so the returned
    token — which `main()` then refuses to let reach anywhere but `--out` —
    is the only place the plaintext exists once this returns."""
    if entity is not None and crew is not None:
        # The same refusal `main()` gives before argument parsing is done;
        # repeated here for a caller of `mint()`/`_build_entry` directly,
        # since the alternative is writing an entry `identity._entry_entity`
        # would then refuse to serve (§2.7 rule 1).
        raise Refused(
            "--entity and --crew are mutually exclusive; a crew credential's "
            "entity comes from its crew, read from the registry, never from "
            "--entity")
    if all_entities and entity is not None:
        raise Refused(
            "--all-entities and --entity are mutually exclusive; an "
            "--all-entities credential has no single entity to narrow to")
    if all_entities and crew is None:
        raise Refused(
            "--all-entities requires --crew; it is the crew's credential "
            "that acts across every entity, not an entity-less credential")
    _check_mode(path)
    entries = _load_entries(path)

    existing = _tokens_named(entries, name)
    if existing and not replace:
        label = identity._entry_label(existing[0], entries[existing[0]])
        raise Refused(
            f"{name!r} already has a credential in {path} ({label}); pass "
            f"--replace to replace it. Nothing was written.")

    entry: dict = {"name": name, "products": products,
                   "created_at": identity.created_at_stamp()}
    if file == "agents":
        if kind != "agent":
            entry["kind"] = kind
        entry.update(_agent_fields(grants, withholds, kind, f"{name!r} (new)"))
        entry.update(_profile_field(profile, kind, f"{name!r} (new)"))
        entry.update(_crew_field(crew, kind, f"{name!r} (new)"))
        entry.update(_all_entities_field(all_entities, crew, f"{name!r} (new)"))
    else:
        entry.update(_client_fields(withholds, holds_reserved, grants, f"{name!r} (new)"))
    entry.update(_entity_field(entity, f"{name!r} (new)"))

    token = secrets.token_urlsafe(32)
    for tok in existing:
        del entries[tok]
    key = f"sha256:{credential_binding.sha256_token(token)}" if hashed else token
    entries[key] = entry
    return entries, token


def _commit(path: Path, entries: dict) -> None:
    """Write `entries` to `path` atomically — the store commit, meant to run
    last, after `--out` (if any) has already fully landed."""
    _ensure_private_dir(path.parent)
    _atomic_write(path, json.dumps(entries, indent=2).encode("utf-8"),
                  keep_owner=True)


def _revoke_entry(path: Path, name: str) -> None:
    """Remove the entry named `name` from `path`, atomically, leaving every
    other entry byte-for-byte as it was. Refuses, writing nothing, when no
    entry carries that name or more than one does — naming how many, never
    which token, since the file's keys are the bearer tokens themselves.
    Runs the same `_check_mode` guard the mint path runs, so a store file
    already wider than 0600 halts here too rather than being silently
    rewritten at 0600 by `_atomic_write`."""
    _check_mode(path)
    entries = _load_entries(path)
    matches = _tokens_named(entries, name)
    if not matches:
        raise Refused(
            f"no credential named {name!r} in {path}; nothing was written.")
    if len(matches) > 1:
        raise Refused(
            f"{len(matches)} credentials are named {name!r} in {path}; "
            f"refusing to guess which one to remove. Nothing was written.")
    del entries[matches[0]]
    _atomic_write(path, json.dumps(entries, indent=2).encode("utf-8"),
                  keep_owner=True)


def mint(*, file: str, name: str, products: list[str], kind: str,
         holds_reserved: list[str] | None, withholds: list[str],
         grants: list[str] = (), profile: str | None = None,
         crew: str | None = None, entity: str | None = None,
         all_entities: bool = False, replace: bool,
         tokens_file: str | None = None, hashed: bool = False) -> str:
    """Add one credential to `identity.TOKENS` or `identity.CLIENT_TOKENS`;
    return the raw token. `main` does not call this directly — it needs the
    build and the commit as separate steps to sequence `--out` between them
    — but it stays as the one-call shape for anything else that mints a
    credential with no `--out` to land first. Resolves the target through
    `_resolve_target`, the same gate `main()` applies (CQ·244): refused when
    neither `tokens_file` nor the variable `identity` reads for `file` is
    set.

    **`hashed=True` stores the entry under its digest, as `main()`'s
    `--hashed` does** — `main()` additionally refuses that flag without
    `--out`; this function does not, since its caller already has the
    returned token in hand rather than reading it off stdout."""
    path = _resolve_target(file, tokens_file)
    entries, token = _build_entry(
        file=file, path=path, name=name, products=products, kind=kind,
        holds_reserved=holds_reserved, withholds=withholds, grants=list(grants),
        profile=profile, crew=crew, entity=entity, all_entities=all_entities,
        replace=replace, hashed=hashed)
    _commit(path, entries)
    return token


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--file", required=True, choices=("agents", "clients"),
                   help="which token file to write to")
    p.add_argument("--name", required=True,
                   help="the credential's name, recorded in audit columns; "
                        "under --revoke, the name of the entry to remove")
    p.add_argument("--revoke", action="store_true",
                   help="remove the entry named --name from the file instead "
                        "of minting one; refused, writing nothing, if no "
                        "entry or more than one entry carries that name. "
                        "Incompatible with --out, --replace, --products, "
                        "--kind, --grants, --profile, --crew, "
                        "--holds-reserved, --withholds and --hashed.")
    p.add_argument("--products", default=None,
                   help="comma-separated product scope (default: *, every product)")
    p.add_argument("--kind", choices=("agent", "system", "review_record_writer",
                                      "registrar", "reader", "scope_operator"),
                   default=None,
                   help="--file agents only (default: agent); approved_client "
                        "is never nameable in the agents file. "
                        "review_record_writer is a private crew's verdict-only "
                        "credential (CQ·237): it needs exactly one product in "
                        "--products, never '*', and takes no --grants, "
                        "--profile or --crew. registrar holds registry.write "
                        "alone (CQ·246) and takes no --grants, --profile or "
                        "--crew. reader holds item.read, course.read, "
                        "signal.read and reference.read alone (library epic "
                        "E46) and takes no --grants; --profile, --crew and "
                        "--entity are unaffected and scope it like any other "
                        "agents-file credential. scope_operator holds "
                        "registry.scope alone (platform/decisions/0107), "
                        "takes no --grants, --profile or --crew, and is "
                        "refused without --hashed")
    p.add_argument("--holds-reserved", default=None,
                   help="--file clients only: comma-separated human-reserved "
                        "capabilities this client holds (default: all of them)")
    p.add_argument("--withholds", default=None,
                   help="comma-separated capabilities this entry's role "
                        "grants but does not hold, on either --file; refused "
                        "if a name is unknown to every role, or is "
                        "human-reserved and --file is agents")
    p.add_argument("--grants", default=None,
                   help="comma-separated capability "
                        "names to add to the role's capabilities — "
                        "identity.resolve_capabilities computes "
                        "(role_caps | grants) - withholds, so --kind agent "
                        "--grants review_record.create yields the agent "
                        "role plus that one capability")
    p.add_argument("--profile", default=None, metavar="PROJECT/VARIANT",
                   help="--file agents only: bind this credential to one "
                        "dispatch profile, '<project>/<variant>' — every "
                        "/reference/* read (and the Reference Room half of "
                        "GET /search) then scopes to what that profile's "
                        "include rules select, fail-closed if the profile "
                        "does not resolve. Omit for a credential that reads "
                        "the whole Reference Room, as every credential "
                        "does today.")
    p.add_argument("--crew", default=None, metavar="SLUG",
                   help="--file agents only: which crew took this "
                        "credential — lowercase letters, digits and "
                        "hyphens only. The Library records it beside a held "
                        "item's claim and an epic lease's holder, and "
                        "refuses a release, resolve, reopen, checkout or "
                        "claim from a different crew's credential (CQ·10). "
                        "Omit for a credential bound to no crew, which "
                        "keeps today's behaviour.")
    p.add_argument("--entity", default=None, metavar="SLUG",
                   help="either --file: which entity this credential "
                        "belongs to — must be one of the install's entities "
                        "(project_registry.install_entities()); refused "
                        "together with --crew, since a crew credential's "
                        "entity comes from its crew, read from the registry "
                        "(library-protocol §2.7). Narrows --products to the "
                        "entity's own names, intersected with whatever "
                        "--products names. Omit for a credential with no "
                        "entity, which keeps today's unnarrowed behaviour.")
    p.add_argument("--all-entities", action="store_true",
                   help="--file agents only, and only with --crew: this "
                        "crew credential acts across every entity instead "
                        "of being narrowed to one (library-protocol §2.7). "
                        "Refused together with --entity, and refused "
                        "without --crew.")
    p.add_argument("--hashed", action="store_true",
                   help="store this entry under the sha256:<hex> digest of "
                        "its token rather than the token itself, so the "
                        "tokens file alone is never a usable credential; "
                        "identity.py matches a presented token against that "
                        "digest. Refused without --out — the plaintext must "
                        "land somewhere, and this flag forbids it from "
                        "landing in the tokens file. Required for --kind "
                        "scope_operator.")
    p.add_argument("--out", default=None, metavar="PATH",
                   help="write the token to PATH instead of stdout, atomically, "
                        "at mode 0600 from creation, creating its parent "
                        "directory (and every missing ancestor) at 0700 if "
                        "missing; refuses an existing PATH unless --replace "
                        "is given, refuses a dangling symlink at PATH, and "
                        "refuses a PATH that resolves to either credential "
                        "store file. Without --out, the token goes to "
                        "stdout alone, at whatever mode a redirect (`>`) or "
                        "pipe gives the resulting file — typically the "
                        "shell's umask, not 0600.")
    p.add_argument("--replace", action="store_true",
                   help="replace an existing credential of the same --name, "
                        "and overwrite --out if it already exists; --out "
                        "must already be a regular file at mode 0600 or "
                        "narrower (chmod it first otherwise), and while the "
                        "replacement is in flight the previous contents sit "
                        "at <PATH>.mint-backup — if the command crashes, "
                        "that file may still be there holding the old, "
                        "still-valid token")
    p.add_argument("--tokens-file", default=None, metavar="PATH",
                   help="the token file to mint into or revoke from, "
                        "overriding LIBRARY_API_TOKENS (--file agents) or "
                        "LIBRARY_CLIENT_TOKENS (--file clients). Required "
                        "when that variable is not set in this shell's "
                        "environment: without one or the other, this command "
                        "refuses to guess at identity's own default, which "
                        "the running Library may not be reading from "
                        "(CQ·244). Compatible with --revoke.")
    args = p.parse_args(argv)

    name = args.name.strip()
    if not name:
        print("mint_credential: --name must not be empty", file=sys.stderr)
        return 2

    if args.revoke:
        conflicts = []
        if args.out is not None:
            conflicts.append("--out")
        if args.replace:
            conflicts.append("--replace")
        if args.products is not None:
            conflicts.append("--products")
        if args.kind is not None:
            conflicts.append("--kind")
        if args.grants is not None:
            conflicts.append("--grants")
        if args.profile is not None:
            conflicts.append("--profile")
        if args.crew is not None:
            conflicts.append("--crew")
        if args.holds_reserved is not None:
            conflicts.append("--holds-reserved")
        if args.withholds is not None:
            conflicts.append("--withholds")
        if args.entity is not None:
            conflicts.append("--entity")
        if args.all_entities:
            conflicts.append("--all-entities")
        if args.hashed:
            conflicts.append("--hashed")
        if conflicts:
            print(f"mint_credential: --revoke is incompatible with "
                  f"{', '.join(conflicts)}", file=sys.stderr)
            return 2
        try:
            path = _resolve_target(args.file, args.tokens_file)
        except Refused as e:
            print(f"mint_credential: {e}", file=sys.stderr)
            return 1
        print(f"mint_credential: target file: {path}", file=sys.stderr)
        try:
            _revoke_entry(path, name)
        except Refused as e:
            print(f"mint_credential: {e}", file=sys.stderr)
            return 1
        except OSError as exc:
            print(f"mint_credential: could not write {path}: {exc}.",
                  file=sys.stderr)
            return 1
        print(f"revoked {name!r} from {path}", file=sys.stderr)
        return 0

    if args.file == "clients" and args.kind is not None:
        print("mint_credential: --kind applies only to --file agents; every "
              "entry in the approved-client file resolves as approved_client "
              "regardless of what it says", file=sys.stderr)
        return 2
    if args.file == "agents" and args.holds_reserved is not None:
        print("mint_credential: --holds-reserved applies only to --file "
              "clients", file=sys.stderr)
        return 2
    if args.file == "clients" and args.profile is not None:
        print("mint_credential: --profile applies only to --file agents; a "
              "client credential has no single dispatch profile to bind to",
              file=sys.stderr)
        return 2
    if args.file == "clients" and args.crew is not None:
        print("mint_credential: --crew applies only to --file agents; every "
              "entry in the approved-client file resolves as "
              "approved_client, not as one crew's", file=sys.stderr)
        return 2
    if args.entity is not None and args.crew is not None:
        print("mint_credential: --entity and --crew are mutually exclusive; "
              "a crew credential's entity comes from its crew, read from "
              "the registry, never from --entity", file=sys.stderr)
        return 2
    if args.all_entities and args.entity is not None:
        print("mint_credential: --all-entities and --entity are mutually "
              "exclusive; an --all-entities credential has no single "
              "entity to narrow to", file=sys.stderr)
        return 2
    if args.all_entities and args.crew is None:
        print("mint_credential: --all-entities requires --crew; it is the "
              "crew's credential that acts across every entity, not an "
              "entity-less credential", file=sys.stderr)
        return 2
    if args.hashed and args.out is None:
        print("mint_credential: --hashed requires --out; the plaintext "
              "token must land somewhere, and --hashed forbids it from "
              "landing in the tokens file", file=sys.stderr)
        return 2
    if args.kind == "scope_operator" and not args.hashed:
        print("mint_credential: --kind scope_operator requires --hashed; "
              "its credential must never sit in the tokens file as "
              "plaintext", file=sys.stderr)
        return 2

    products_raw = args.products if args.products is not None else "*"
    products = [x.strip() for x in products_raw.split(",") if x.strip()]
    if not products:
        print("mint_credential: --products must name at least one product, "
              "or '*'", file=sys.stderr)
        return 2

    # A `review_record_writer` credential is handed to one private crew's
    # review dispatch, so it holds `review_record.create` for that crew alone:
    # a second product, '*', or any widening flag would make it more than the
    # verdict-only credential the private crew's wall allows (CQ·237).
    if args.kind == "review_record_writer":
        widening = [flag for flag, value in (("--grants", args.grants),
                                             ("--profile", args.profile),
                                             ("--crew", args.crew))
                    if value is not None]
        if widening:
            print(f"mint_credential: --kind review_record_writer holds "
                  f"review_record.create alone and takes no "
                  f"{', '.join(widening)}", file=sys.stderr)
            return 2
        if len(products) != 1 or products[0] == "*":
            print("mint_credential: --kind review_record_writer needs exactly "
                  "one product in --products, never '*'", file=sys.stderr)
            return 2

    # A `registrar` credential holds `registry.write` and nothing else
    # (CQ·246); any widening flag would make it more than that.
    if args.kind == "registrar":
        widening = [flag for flag, value in (("--grants", args.grants),
                                             ("--profile", args.profile),
                                             ("--crew", args.crew))
                    if value is not None]
        if widening:
            print(f"mint_credential: --kind registrar holds registry.write "
                  f"alone and takes no {', '.join(widening)}", file=sys.stderr)
            return 2

    # A `scope_operator` credential holds `registry.scope` and nothing else
    # (platform/decisions/0107); any widening flag would make it more than
    # that, the same reasoning `registrar` above gives.
    if args.kind == "scope_operator":
        widening = [flag for flag, value in (("--grants", args.grants),
                                             ("--profile", args.profile),
                                             ("--crew", args.crew))
                    if value is not None]
        if widening:
            print(f"mint_credential: --kind scope_operator holds "
                  f"registry.scope alone and takes no "
                  f"{', '.join(widening)}", file=sys.stderr)
            return 2

    # A `reader`'s capability set is the fixed literal `identity.
    # ROLE_CAPS["reader"]` (library epic E46); `--grants` would widen it,
    # which `identity._entry_capabilities` refuses once `_build_entry` below
    # reaches it. Refused here too, before the token file is even read, for
    # the same early-and-cheap reason `--kind review_record_writer` and
    # `--kind registrar` refuse their own widening flags above.
    # `--profile`, `--crew` and `--entity` are not refused: a reader scopes
    # like any other agents-file credential.
    if args.kind == "reader" and args.grants is not None:
        print("mint_credential: --kind reader holds item.read, course.read, "
              "signal.read and reference.read alone and takes no --grants",
              file=sys.stderr)
        return 2

    try:
        path = _resolve_target(args.file, args.tokens_file)
    except Refused as e:
        print(f"mint_credential: {e}", file=sys.stderr)
        return 1
    print(f"mint_credential: target file: {path}", file=sys.stderr)

    out_path = Path(args.out).expanduser() if args.out is not None else None
    if out_path is not None:
        try:
            _check_out_not_store(out_path, path)
            _check_out_dangling(out_path)
            if args.replace:
                _check_out_replace_target(out_path)
        except Refused as e:
            print(f"mint_credential: {e}", file=sys.stderr)
            return 1

    try:
        entries, token = _build_entry(
            file=args.file, path=path, name=name, products=products,
            kind=args.kind or "agent",
            holds_reserved=(_split_caps(args.holds_reserved)
                            if args.holds_reserved is not None else None),
            withholds=_split_caps(args.withholds),
            grants=_split_caps(args.grants),
            profile=args.profile,
            crew=args.crew,
            entity=args.entity,
            all_entities=args.all_entities,
            replace=args.replace, hashed=args.hashed)
    except Refused as e:
        print(f"mint_credential: {e}", file=sys.stderr)
        return 1

    # The token reaches --out fully written, fsynced and renamed before the
    # store commit below ever runs — so a store-commit failure never leaves
    # a live credential sitting in --out that nobody saw, and a --out
    # failure never leaves a live credential committed to the store either.
    # If --replace overwrote a PATH that already held a working credential,
    # _write_out kept it aside as `backup_path`; the store still serves that
    # credential until the commit below lands, so a commit failure restores
    # it rather than leaving PATH empty.
    backup_path = None
    if out_path is not None:
        try:
            backup_path = _write_out(out_path, token, args.replace)
        except Refused as e:
            print(f"mint_credential: {e}", file=sys.stderr)
            return 1

    try:
        _commit(path, entries)
    except OSError as exc:
        if out_path is not None and backup_path is not None:
            try:
                os.replace(backup_path, out_path)
            except OSError as restore_exc:
                print(f"mint_credential: could not write the credential to "
                      f"{path}: {exc}. Restoring {out_path} from the backup "
                      f"then also failed: {restore_exc}. The previous, "
                      f"still-valid token was left at {backup_path}; move it "
                      f"back to {out_path} by hand.", file=sys.stderr)
                return 1
            note = (f" {out_path} was restored to its previous contents; "
                    "nothing else was written.")
        elif out_path is not None:
            out_path.unlink(missing_ok=True)
            note = (f" The token already written to {out_path} was removed. "
                    "Nothing was left behind.")
        else:
            note = " Nothing was left behind."
        print(f"mint_credential: could not write the credential to {path}: "
              f"{exc}.{note}", file=sys.stderr)
        return 1

    if backup_path is not None:
        backup_path.unlink(missing_ok=True)

    print(f"credential added to {path} as {name!r}; present it as "
          f"`Authorization: Bearer <token>`. identity re-reads this file "
          f"per request, so no restart is needed.", file=sys.stderr)
    if out_path is not None:
        print(f"token written to {out_path}, mode 0600.", file=sys.stderr)
    else:
        print(token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
