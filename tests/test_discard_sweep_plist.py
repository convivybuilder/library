"""`com.convivy.library.discard-sweep.plist` — the same shape of check
`test_cold_tier_plist.py` runs for its own sibling: deploy-pinned, not a
kept-alive server, state paths outside the deploy area.

`discard_sweep.py` opens `LIBRARY_DB` and `LIBRARY_COLD_DB` through
`store.py`, `LIBRARY_VECTORS_DB` through `vectors.connect_rw`, and
`LIBRARY_BLOB_DIR` through `blobs.py` to quarantine and finalize an
unreferenced blob — every database variable `cold_tier.py`'s own plist
carries, plus `LIBRARY_BLOB_DIR`, which that mover never needs because it
never touches a blob.
"""
import os
import plistlib
import subprocess
from pathlib import Path

LAUNCHD = Path(__file__).resolve().parent.parent / "launchd"
PLIST = LAUNCHD / "com.convivy.library.discard-sweep.plist"
SERVICE_PLIST = LAUNCHD / "com.convivy.library.plist"
COLD_TIER_PLIST = LAUNCHD / "com.convivy.library.cold-tier.plist"
INSTALLER = Path(__file__).resolve().parent.parent / "bin" / "install-library"

# A synthetic, fixed home — never this developer's own — that every case
# below renders the checked-in template against, through install-library's
# own `--internal-render-plist` entry point (never a reimplementation of the
# substitution): launchd does not expand `$HOME` or `~`, so the file in the
# repo carries a placeholder, not a literal path, and this is what
# install-library would write to ~/Library/LaunchAgents on a machine whose
# home is this one.
FIXED_HOME = "/srv/fixture-home"


def _rendered(path: Path) -> dict:
    result = subprocess.run(
        [str(INSTALLER), "--internal-render-plist", str(path)],
        env={**os.environ, "HOME": FIXED_HOME},
        capture_output=True, timeout=10, check=True)
    return plistlib.loads(result.stdout)


def test_the_plist_points_at_the_deploy_area_not_the_checkout():
    plist = _rendered(PLIST)
    for arg in plist["ProgramArguments"]:
        assert arg.startswith(f"{FIXED_HOME}/.local/deploy/library/"), (
            f"{arg!r} points at a working checkout rather than the deploy area "
            f"— a timer must never invoke the checkout")
    assert plist["WorkingDirectory"].startswith(
        f"{FIXED_HOME}/.local/deploy/library")


def test_the_plist_runs_the_module_root_script():
    plist = _rendered(PLIST)
    assert plist["ProgramArguments"][-1].endswith("/discard_sweep.py")


def test_the_plist_applies_rather_than_dry_running():
    """A sweep nobody applies thins nothing — `--dry-run` writes nothing at
    all (`discard_sweep.run`), so a scheduled job that passed it would never
    remove or thin a single row."""
    plist = _rendered(PLIST)
    assert "--dry-run" not in plist["ProgramArguments"]


def test_the_plist_is_a_sweep_not_a_kept_alive_server():
    plist = _rendered(PLIST)
    assert "KeepAlive" not in plist, (
        "this job is expected to exit every run; KeepAlive would fight that")


def test_the_plist_runs_daily_by_calendar_not_by_interval():
    """The thinning rule this sweep runs is keyed to the past 48 hours and a
    calendar week (library PR #358), so once a day at a fixed hour is
    enough — unlike cold-tier's own `StartInterval` poll, which exists to
    catch up quickly after a restart on a day-granularity move."""
    plist = _rendered(PLIST)
    assert "StartInterval" not in plist
    interval = plist["StartCalendarInterval"]
    assert 0 <= interval["Hour"] <= 23
    assert 0 <= interval["Minute"] <= 59


def test_the_plist_s_schedule_does_not_collide_with_cold_tier():
    """cold-tier runs on a `StartInterval` poll, this job on a fixed
    `StartCalendarInterval` time — different mechanisms, asserted here so a
    future edit of either cannot quietly turn this into the same poll
    cadence cold-tier already owns."""
    plist = _rendered(PLIST)
    cold_tier = _rendered(COLD_TIER_PLIST)
    assert "StartCalendarInterval" not in cold_tier
    assert "StartInterval" not in plist


def test_the_plist_s_state_paths_are_outside_the_deploy_area():
    plist = _rendered(PLIST)
    for key in ("StandardOutPath", "StandardErrorPath"):
        assert plist[key].startswith(f"{FIXED_HOME}/.library/"), (
            f"{key} points inside the deploy area, which an atomic install "
            f"swap replaces wholesale and would destroy a log living in it")


def test_the_plist_sets_the_database_variables_the_sweep_opens_directly():
    """`discard_sweep.py` has no HTTP client and no default for any of
    these — `store.resolve_db`, `store.resolve_cold_db_path`,
    `vectors.resolve_vectors_db_path` and `blobs.resolve_blob_dir` all
    refuse an unset variable, and a real (non-`--dry-run`) sweep needs
    `LIBRARY_WRITES_ENABLED=1` or `vectors.connect_rw` refuses through the
    same `store.connect_rw` check every other write path hits."""
    plist = _rendered(PLIST)
    env = plist["EnvironmentVariables"]
    assert env["LIBRARY_DB"]
    assert env["LIBRARY_COLD_DB"]
    assert env["LIBRARY_VECTORS_DB"]
    assert env["LIBRARY_BLOB_DIR"]
    assert env["LIBRARY_WRITES_ENABLED"] == "1"


def test_the_plist_s_database_variables_match_the_service_s_own():
    """The one property that makes this job sweep the SAME vault the
    running service serves, rather than a differently-configured copy."""
    env = _rendered(PLIST)["EnvironmentVariables"]
    service_env = _rendered(SERVICE_PLIST)["EnvironmentVariables"]
    for variable in ("LIBRARY_DB", "LIBRARY_COLD_DB", "LIBRARY_VECTORS_DB",
                      "LIBRARY_BLOB_DIR", "LIBRARY_WRITES_ENABLED"):
        assert env[variable] == service_env[variable], (
            f"{variable} differs between the sweep's plist and the "
            f"service's own — the sweep would act on a different database "
            f"than the one being served")


def test_the_plist_carries_no_knowledge_root_or_api_tokens():
    """`discard_sweep.py` never imports `reference_admission.py` or
    `identity.py` — the two service-only variables the running service's
    plist sets for routes this sweep has no equivalent of."""
    env = _rendered(PLIST)["EnvironmentVariables"]
    assert "LIBRARY_KNOWLEDGE_ROOT" not in env
    assert "LIBRARY_API_TOKENS" not in env


def test_library_cold_db_differs_from_library_db():
    env = _rendered(PLIST)["EnvironmentVariables"]
    assert env["LIBRARY_COLD_DB"] != env["LIBRARY_DB"]
