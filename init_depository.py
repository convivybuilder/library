#!/usr/bin/env python3.11
"""init_depository — the install-time command that creates the Archives
Depository's master key and device marker (library/specs/archives-
depository.md §2, slice 2).

**The only thing allowed to create the key file or the device marker.**
Everything else that reads them (`depository.load_key`, `depository.
DeviceDir.reachable`) only ever reads; nothing else ever writes either one.

**Idempotent — a second run changes nothing it already did.** The key file
and the marker are each created with `O_EXCL`, so a run that finds either
already in place leaves it untouched rather than regenerating it: a
regenerated key would make every volume already written under the old one
unreadable, and a regenerated marker would just be the same id rewritten
(or, if generated fresh every run, an id that stops matching a device whose
disk is already in use). Setting the Time Machine exclusion runs every
time regardless, because `tmutil addexclusion` is itself idempotent
(archives-depository.md §2) and re-checking it catches an exclusion an
operator removed by hand.

**Prints the master key's base64 exactly once, when this run is the one
that created it** — for the operator to put in escrow (archives-depository.md §6,
open question 4). A key generated silently and never written down anywhere
but this one file makes every volume unreadable the day that file (or the
disk it lives on) is lost.

Run once, after the device from slice 0 is mounted and its path is
written, one line, to the file the plists name as
`LIBRARY_DEPOSITORY_DIR_FILE`:

    LIBRARY_DEPOSITORY_KEY_FILE=<path> LIBRARY_DEPOSITORY_DIR_FILE=<path> \\
        .venv/bin/python init_depository.py

`LIBRARY_DEPOSITORY_DIR=<path>` in place of the file variable names the
device directly, and wins when both are set.
"""
from __future__ import annotations

import base64
import os
import platform
import secrets
import subprocess
import sys
from pathlib import Path

import depository
import store_files


class Refused(RuntimeError):
    """The command cannot proceed and nothing was written."""


def _key_file() -> Path:
    raw = os.environ.get("LIBRARY_DEPOSITORY_KEY_FILE")
    if not raw:
        raise Refused(
            "LIBRARY_DEPOSITORY_KEY_FILE is not set. Set it to the "
            "depository's master key file — a fresh path this command "
            "will create.")
    return Path(raw).expanduser()


def _device_dir() -> Path:
    raw = depository.device_dir_setting()
    if not raw:
        raise Refused(
            "Neither LIBRARY_DEPOSITORY_DIR nor the file "
            "LIBRARY_DEPOSITORY_DIR_FILE names holds the depository "
            "device's mounted directory (slice 0). Set one of them.")
    path = Path(raw).expanduser()
    if not path.is_dir():
        raise Refused(
            f"The depository device directory is {path}, which is not a "
            f"mounted directory. This command does not mount anything; "
            f"mount the device first (slice 0).")
    return path


def create_key(path: Path) -> tuple[bool, bytes]:
    """Creates `path` holding a fresh 32-byte master key, if nothing is
    there yet. Returns `(created, key)` — `key` is always the key now at
    `path`, whether this call wrote it or an earlier run did."""
    created = store_files.create_private(path)
    if created:
        key = secrets.token_bytes(depository.MASTER_KEY_BYTES)
        path.write_bytes(key)
        return True, key
    return False, path.read_bytes()


def run_tmutil(args: list[str]) -> subprocess.CompletedProcess:
    """Runs `tmutil` with `args`. A seam tests replace, so a test run never
    touches a real machine's Time Machine configuration."""
    return subprocess.run(["tmutil", *args], capture_output=True, text=True)


def exclude_from_time_machine(path: Path) -> None:
    """Excludes `path` from Time Machine, and confirms the exclusion took —
    otherwise the NAS Time Machine backs up to would end up holding the key
    beside the ciphertext it protects (archives-depository.md §2). A no-op
    off Darwin, where Time Machine does not exist."""
    if platform.system() != "Darwin":
        return
    added = run_tmutil(["addexclusion", str(path)])
    if added.returncode != 0:
        raise Refused(
            f"tmutil addexclusion {path} failed (exit {added.returncode}): "
            f"{added.stderr.strip()}")
    checked = run_tmutil(["isexcluded", str(path)])
    if checked.returncode != 0 or "[Excluded]" not in checked.stdout:
        raise Refused(
            f"{path} is not excluded from Time Machine after "
            f"tmutil addexclusion: {checked.stdout.strip()!r}")


def write_marker(device_dir: Path) -> tuple[bool, str]:
    """Writes the device marker, if one is not already there. Returns
    `(created, depository_id)` — the id now named by the marker, whether
    this call wrote it or an earlier run did."""
    device = depository.DeviceDir(device_dir)
    marker = device.marker_path()
    candidate_id = secrets.token_hex(16)
    created = device.write_marker(candidate_id)
    depository_id = candidate_id if created else marker.read_text().strip()
    return created, depository_id


def main(argv=None) -> int:
    del argv
    try:
        key_path = _key_file()
        device_dir = _device_dir()
        key_created, key = create_key(key_path)
        exclude_from_time_machine(key_path)
        marker_created, depository_id = write_marker(device_dir)
    except Refused as e:
        print(f"init_depository: {e}", file=sys.stderr)
        return 1

    print(f"key: {'created' if key_created else 'already present'}")
    print("time machine exclusion: set")
    print(f"device marker: {'created' if marker_created else 'already present'} "
          f"({depository_id})")
    if key_created:
        print("")
        print("MASTER KEY (escrow this now — it is never printed again):")
        print(base64.b64encode(key).decode("ascii"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
