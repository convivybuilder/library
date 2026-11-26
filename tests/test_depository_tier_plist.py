"""`com.convivy.library.depository.plist` and
`com.convivy.library.depository-check.plist` — the same shape of check
`test_cold_tier_plist.py` and `test_discard_sweep_plist.py` run for their
own siblings: deploy-pinned, not a kept-alive server, state paths outside
the deploy area (library/specs/archives-depository.md slice 5).

`depository_tier.py` opens `LIBRARY_DB` and `LIBRARY_COLD_DB` through
`store.py`, checks `LIBRARY_VECTORS_DB` through `vectors.py` for the
vault's own "still has vectors" skip, and packs/quarantines a blob through
`LIBRARY_BLOB_DIR` — every database variable `discard_sweep.py`'s own
plist carries, plus `LIBRARY_DEPOSITORY_KEY_FILE` and
`LIBRARY_DEPOSITORY_CACHE_DIR`. The device's mount path belongs to one
machine, so no plist names it: all three, the service's included, set
`LIBRARY_DEPOSITORY_DIR_FILE` to the same home-relative file the operator
writes it to (slice 0), and none sets `LIBRARY_DEPOSITORY_DIR` itself.
"""
import os
import plistlib
import subprocess
from pathlib import Path

LAUNCHD = Path(__file__).resolve().parent.parent / "launchd"
PLIST = LAUNCHD / "com.convivy.library.depository.plist"
CHECK_PLIST = LAUNCHD / "com.convivy.library.depository-check.plist"
SERVICE_PLIST = LAUNCHD / "com.convivy.library.plist"
DISCARD_SWEEP_PLIST = LAUNCHD / "com.convivy.library.discard-sweep.plist"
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
        capture_output=True, timeout=60, check=True)
    return plistlib.loads(result.stdout)


# --- com.convivy.library.depository.plist (the daily mover) ---------------


def test_the_mover_plist_points_at_the_deploy_area_not_the_checkout():
    plist = _rendered(PLIST)
    for arg in plist["ProgramArguments"]:
        assert arg.startswith(f"{FIXED_HOME}/.local/deploy/library/"), (
            f"{arg!r} points at a working checkout rather than the deploy area "
            f"— a timer must never invoke the checkout")
    assert plist["WorkingDirectory"].startswith(
        f"{FIXED_HOME}/.local/deploy/library")


def test_the_mover_plist_runs_the_module_root_script_with_no_dry_run():
    plist = _rendered(PLIST)
    assert plist["ProgramArguments"][-1].endswith("/depository_tier.py")
    assert "--dry-run" not in plist["ProgramArguments"]
    assert "--check" not in plist["ProgramArguments"]
    assert "--restore" not in plist["ProgramArguments"]


def test_the_mover_plist_is_a_poll_not_a_kept_alive_server():
    plist = _rendered(PLIST)
    assert "KeepAlive" not in plist, (
        "this job is expected to exit every run; KeepAlive would fight that")


def test_the_mover_plist_runs_daily_by_interval():
    plist = _rendered(PLIST)
    assert "StartCalendarInterval" not in plist
    assert plist["StartInterval"] == 86400


def test_the_mover_plist_s_state_paths_are_outside_the_deploy_area():
    plist = _rendered(PLIST)
    for key in ("StandardOutPath", "StandardErrorPath"):
        assert plist[key].startswith(f"{FIXED_HOME}/.library/"), (
            f"{key} points inside the deploy area, which an atomic install "
            f"swap replaces wholesale and would destroy a log living in it")


def test_the_mover_plist_sets_every_database_variable_it_opens_directly():
    plist = _rendered(PLIST)
    env = plist["EnvironmentVariables"]
    assert env["LIBRARY_DB"]
    assert env["LIBRARY_COLD_DB"]
    assert env["LIBRARY_VECTORS_DB"]
    assert env["LIBRARY_BLOB_DIR"]
    assert env["LIBRARY_WRITES_ENABLED"] == "1"


def test_the_mover_plist_names_the_device_through_the_setting_file():
    """The key file and cache are local and set outright; the device
    directory comes from the setting file, never a literal mount path in
    a template every machine shares."""
    env = _rendered(PLIST)["EnvironmentVariables"]
    assert env["LIBRARY_DEPOSITORY_KEY_FILE"]
    assert env["LIBRARY_DEPOSITORY_CACHE_DIR"]
    assert env["LIBRARY_DEPOSITORY_DIR_FILE"] == (
        f"{FIXED_HOME}/.library/depository-dir")
    assert "LIBRARY_DEPOSITORY_DIR" not in env


def test_every_plist_names_the_same_device_setting_key_and_cache():
    """The mover, the check and the service read one device with one key:
    a mover writing to a directory the service does not read would seal
    volumes no read can fetch."""
    envs = [_rendered(p)["EnvironmentVariables"]
            for p in (SERVICE_PLIST, PLIST, CHECK_PLIST)]
    for name in ("LIBRARY_DEPOSITORY_DIR_FILE", "LIBRARY_DEPOSITORY_KEY_FILE",
                 "LIBRARY_DEPOSITORY_CACHE_DIR"):
        values = {env.get(name) for env in envs}
        assert len(values) == 1 and None not in values, (name, values)
    assert all("LIBRARY_DEPOSITORY_DIR" not in env for env in envs)


def test_the_mover_plist_s_database_variables_match_the_service_s_own():
    env = _rendered(PLIST)["EnvironmentVariables"]
    service_env = _rendered(SERVICE_PLIST)["EnvironmentVariables"]
    for variable in ("LIBRARY_DB", "LIBRARY_COLD_DB", "LIBRARY_VECTORS_DB",
                     "LIBRARY_BLOB_DIR", "LIBRARY_WRITES_ENABLED",
                     "LIBRARY_DEPOSITORY_KEY_FILE",
                     "LIBRARY_DEPOSITORY_CACHE_DIR"):
        assert env[variable] == service_env[variable], (
            f"{variable} differs between the mover's plist and the "
            f"service's own — the mover would act on a different "
            f"depository than the one being served")


def test_the_mover_plist_s_schedule_does_not_collide_with_discard_sweep():
    plist = _rendered(PLIST)
    discard_sweep = _rendered(DISCARD_SWEEP_PLIST)
    assert "StartCalendarInterval" in discard_sweep
    assert "StartCalendarInterval" not in plist


# --- com.convivy.library.depository-check.plist (the monthly check) -------


def test_the_check_plist_points_at_the_deploy_area_not_the_checkout():
    plist = _rendered(CHECK_PLIST)
    for arg in plist["ProgramArguments"]:
        if arg.startswith("--"):
            continue
        assert arg.startswith(f"{FIXED_HOME}/.local/deploy/library/"), (
            f"{arg!r} points at a working checkout rather than the deploy area "
            f"— a timer must never invoke the checkout")
    assert plist["WorkingDirectory"].startswith(
        f"{FIXED_HOME}/.local/deploy/library")


def test_the_check_plist_runs_the_module_root_script_with_check():
    plist = _rendered(CHECK_PLIST)
    args = plist["ProgramArguments"]
    assert any(a.endswith("/depository_tier.py") for a in args)
    assert "--check" in args


def test_the_check_plist_is_a_poll_not_a_kept_alive_server():
    plist = _rendered(CHECK_PLIST)
    assert "KeepAlive" not in plist, (
        "this job is expected to exit every run; KeepAlive would fight that")


def test_the_check_plist_runs_monthly_on_day_1_by_calendar():
    plist = _rendered(CHECK_PLIST)
    assert "StartInterval" not in plist
    interval = plist["StartCalendarInterval"]
    assert interval["Day"] == 1
    assert 0 <= interval["Hour"] <= 23
    assert 0 <= interval["Minute"] <= 59


def test_the_check_plist_s_state_paths_are_outside_the_deploy_area():
    plist = _rendered(CHECK_PLIST)
    for key in ("StandardOutPath", "StandardErrorPath"):
        assert plist[key].startswith(f"{FIXED_HOME}/.library/"), (
            f"{key} points inside the deploy area, which an atomic install "
            f"swap replaces wholesale and would destroy a log living in it")


def test_the_check_plist_sets_every_database_variable_the_module_import_needs():
    """`depository_tier.py` imports `blobs.py` and `vectors.py` at module
    load, and both resolve their own database variable at import with no
    default — a `--check`-only job that omitted one would fail its very
    first import on every scheduled run, before `--check` is even parsed."""
    plist = _rendered(CHECK_PLIST)
    env = plist["EnvironmentVariables"]
    assert env["LIBRARY_DB"]
    assert env["LIBRARY_COLD_DB"]
    assert env["LIBRARY_VECTORS_DB"]
    assert env["LIBRARY_BLOB_DIR"]
    assert env["LIBRARY_WRITES_ENABLED"] == "1"


def test_the_check_plist_names_the_device_through_the_setting_file():
    env = _rendered(CHECK_PLIST)["EnvironmentVariables"]
    assert env["LIBRARY_DEPOSITORY_KEY_FILE"]
    assert env["LIBRARY_DEPOSITORY_CACHE_DIR"]
    assert env["LIBRARY_DEPOSITORY_DIR_FILE"] == (
        f"{FIXED_HOME}/.library/depository-dir")
    assert "LIBRARY_DEPOSITORY_DIR" not in env


def test_the_check_plist_s_database_variables_match_the_mover_s_own():
    env = _rendered(CHECK_PLIST)["EnvironmentVariables"]
    mover_env = _rendered(PLIST)["EnvironmentVariables"]
    for variable in ("LIBRARY_DB", "LIBRARY_COLD_DB", "LIBRARY_VECTORS_DB",
                     "LIBRARY_BLOB_DIR", "LIBRARY_WRITES_ENABLED",
                     "LIBRARY_DEPOSITORY_KEY_FILE",
                     "LIBRARY_DEPOSITORY_CACHE_DIR"):
        assert env[variable] == mover_env[variable], (
            f"{variable} differs between the check's plist and the "
            f"mover's own — the check would verify a different "
            f"depository than the one the mover writes")


def test_the_check_plist_s_schedule_differs_from_the_mover_s_own():
    plist = _rendered(CHECK_PLIST)
    mover = _rendered(PLIST)
    assert "StartInterval" in mover
    assert "StartInterval" not in plist
