"""`init_depository.py`: the install-time command that creates the Archives
Depository's master key and device marker (library/specs/archives-
depository.md §2, CQ·275 slice 2).

**No subprocess ever actually runs `tmutil` here.** `run_tmutil` is a seam
every test below replaces with a stub, the same reason
`tests/test_store_owner.py` never lets the real `sudo` near its own suite —
a test run must never touch a real machine's Time Machine configuration.
"""
from __future__ import annotations

import base64
import subprocess
import stat as stat_module

import pytest

import depository
import init_depository


# --- create_key -----------------------------------------------------------


def test_create_key_writes_a_fresh_32_byte_key(tmp_path):
    path = tmp_path / "depository.key"
    created, key = init_depository.create_key(path)
    assert created is True
    assert len(key) == depository.MASTER_KEY_BYTES
    assert path.read_bytes() == key
    assert stat_module.S_IMODE(path.stat().st_mode) == 0o600


def test_create_key_a_second_run_is_a_no_op(tmp_path):
    path = tmp_path / "depository.key"
    _, first_key = init_depository.create_key(path)
    created, key = init_depository.create_key(path)
    assert created is False
    assert key == first_key


# --- write_marker -----------------------------------------------------------


def test_write_marker_creates_a_fresh_id(tmp_path):
    created, depository_id = init_depository.write_marker(tmp_path)
    assert created is True
    assert depository.DeviceDir(tmp_path).reachable(depository_id)


def test_write_marker_a_second_run_is_a_no_op_and_keeps_the_same_id(tmp_path):
    _, first_id = init_depository.write_marker(tmp_path)
    created, depository_id = init_depository.write_marker(tmp_path)
    assert created is False
    assert depository_id == first_id


# --- exclude_from_time_machine --------------------------------------------


def test_exclude_from_time_machine_skips_off_darwin(tmp_path, monkeypatch):
    monkeypatch.setattr(init_depository.platform, "system", lambda: "Linux")

    def _must_not_run(_args):
        raise AssertionError("run_tmutil must never be called off Darwin")

    monkeypatch.setattr(init_depository, "run_tmutil", _must_not_run)
    init_depository.exclude_from_time_machine(tmp_path / "depository.key")


def test_exclude_from_time_machine_succeeds_when_tmutil_confirms(tmp_path, monkeypatch):
    monkeypatch.setattr(init_depository.platform, "system", lambda: "Darwin")
    calls = []

    def stub(args):
        calls.append(args)
        if args[0] == "addexclusion":
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="[Excluded]   /path\n", stderr="")

    monkeypatch.setattr(init_depository, "run_tmutil", stub)
    path = tmp_path / "depository.key"
    init_depository.exclude_from_time_machine(path)
    assert calls == [["addexclusion", str(path)], ["isexcluded", str(path)]]


def test_exclude_from_time_machine_refuses_when_addexclusion_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(init_depository.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(
        init_depository, "run_tmutil",
        lambda args: subprocess.CompletedProcess(args, 1, stdout="", stderr="nope"))
    with pytest.raises(init_depository.Refused):
        init_depository.exclude_from_time_machine(tmp_path / "depository.key")


def test_exclude_from_time_machine_refuses_when_not_confirmed(tmp_path, monkeypatch):
    monkeypatch.setattr(init_depository.platform, "system", lambda: "Darwin")

    def stub(args):
        if args[0] == "addexclusion":
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="[Included]   /path\n", stderr="")

    monkeypatch.setattr(init_depository, "run_tmutil", stub)
    with pytest.raises(init_depository.Refused):
        init_depository.exclude_from_time_machine(tmp_path / "depository.key")


# --- main -------------------------------------------------------------------


def test_main_creates_key_prints_it_once_and_writes_the_marker(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(init_depository.platform, "system", lambda: "Linux")
    key_path = tmp_path / "depository.key"
    device_dir = tmp_path / "device"
    device_dir.mkdir()
    monkeypatch.setenv("LIBRARY_DEPOSITORY_KEY_FILE", str(key_path))
    monkeypatch.setenv("LIBRARY_DEPOSITORY_DIR", str(device_dir))

    rc = init_depository.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert "key: created" in out
    assert "MASTER KEY" in out
    printed_key = base64.b64decode(out.strip().splitlines()[-1])
    assert printed_key == key_path.read_bytes()
    assert (device_dir / depository.MARKER_NAME).exists()

    rc = init_depository.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert "key: already present" in out
    assert "MASTER KEY" not in out


def test_main_refuses_when_the_key_file_variable_is_unset(
        tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("LIBRARY_DEPOSITORY_KEY_FILE", raising=False)
    monkeypatch.setenv("LIBRARY_DEPOSITORY_DIR", str(tmp_path))
    rc = init_depository.main([])
    err = capsys.readouterr().err
    assert rc == 1
    assert "LIBRARY_DEPOSITORY_KEY_FILE is not set" in err


def test_main_refuses_when_the_device_directory_does_not_exist(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LIBRARY_DEPOSITORY_KEY_FILE", str(tmp_path / "depository.key"))
    monkeypatch.setenv("LIBRARY_DEPOSITORY_DIR", str(tmp_path / "not-mounted"))
    rc = init_depository.main([])
    err = capsys.readouterr().err
    assert rc == 1
    assert "not a mounted directory" in err
    assert not (tmp_path / "depository.key").exists()


def test_main_finds_the_device_through_the_setting_file(
        tmp_path, monkeypatch, capsys):
    """The shipped plists name the device only through
    LIBRARY_DEPOSITORY_DIR_FILE, so the one-time setup must read it too."""
    monkeypatch.setattr(init_depository.platform, "system", lambda: "Linux")
    device_dir = tmp_path / "device"
    device_dir.mkdir()
    setting = tmp_path / "depository-dir"
    setting.write_text(f"{device_dir}\n", encoding="utf-8")
    monkeypatch.setenv("LIBRARY_DEPOSITORY_KEY_FILE", str(tmp_path / "depository.key"))
    monkeypatch.delenv("LIBRARY_DEPOSITORY_DIR", raising=False)
    monkeypatch.setenv("LIBRARY_DEPOSITORY_DIR_FILE", str(setting))
    rc = init_depository.main([])
    capsys.readouterr()
    assert rc == 0
    assert (device_dir / depository.MARKER_NAME).exists()


def test_main_refuses_when_no_device_is_named(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LIBRARY_DEPOSITORY_KEY_FILE", str(tmp_path / "depository.key"))
    monkeypatch.delenv("LIBRARY_DEPOSITORY_DIR", raising=False)
    monkeypatch.setenv("LIBRARY_DEPOSITORY_DIR_FILE", str(tmp_path / "absent"))
    rc = init_depository.main([])
    err = capsys.readouterr().err
    assert rc == 1
    assert "LIBRARY_DEPOSITORY_DIR_FILE" in err
    assert not (tmp_path / "depository.key").exists()
