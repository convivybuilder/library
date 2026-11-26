"""scripts/select_subprocess_untraced.py — which tests/subprocess_untraced.txt
file a pull request's diff needs to run.

No case here shells out to a subprocess (ast.parse reads a file's own text,
never executes it), so this file itself carries no entry in
tests/subprocess_untraced.txt — testmon traces it like any other test."""
from __future__ import annotations

from pathlib import Path

import pytest

import select_subprocess_untraced as sel

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_a_diff_touching_a_mapped_path_selects_that_file():
    entries = sel.parse_mapping("test_foo.py\tstore.py,app.py\n")
    decisions = sel.select(entries, ["store.py"])
    assert decisions == [sel.Decision("test_foo.py", True, "store.py matches store.py")]


def test_an_unrelated_diff_skips_a_mapped_file():
    entries = sel.parse_mapping("test_foo.py\tstore.py,app.py\n")
    decisions = sel.select(entries, ["identity.py"])
    assert decisions[0].run is False
    assert "store.py" in decisions[0].reason and "app.py" in decisions[0].reason


def test_an_unmapped_entry_always_runs():
    entries = sel.parse_mapping("test_foo.py\n")
    decisions = sel.select(entries, ["totally_unrelated.py"])
    assert decisions == [sel.Decision(
        "test_foo.py", True, "no mapping for this file; always runs")]


@pytest.mark.parametrize("changed", [
    "requirements.txt", "requirements.lock", "requirements-dev.txt",
    "pytest.ini", "tests/conftest.py", "tests/subprocess_untraced.txt",
])
def test_a_dependency_or_config_change_selects_everything(changed):
    entries = sel.parse_mapping(
        "test_foo.py\tstore.py\ntest_bar.py\tapp.py\ntest_baz.py\n")
    decisions = sel.select(entries, [changed])
    assert all(d.run for d in decisions)
    assert all("selects everything" in d.reason for d in decisions)


def test_a_glob_matches_a_directory_prefix():
    entries = sel.parse_mapping("test_foo.py\talembic/**\n")
    decisions = sel.select(entries, ["alembic/versions/0001_initial.py"])
    assert decisions[0].run is True


def test_parse_mapping_ignores_blank_lines_and_comments():
    entries = sel.parse_mapping(
        "# a comment\n\ntest_foo.py\tstore.py\n# another\n")
    assert entries == [sel.Entry("test_foo.py", ("store.py",))]


def test_parse_mapping_reads_the_real_file_with_no_unmapped_surprise():
    """Every entry in the real file either has a mapping, was deliberately
    left without one, or wrote `(python-only)` — this just proves the real
    file still parses, not that any entry's mapping is correct (an editor's
    job, confirmed by reading the test file it names)."""
    real = Path(__file__).parent / "subprocess_untraced.txt"
    entries = sel.parse_mapping(real.read_text())
    assert len(entries) == 73
    assert all(e.filename for e in entries)


def test_parse_mapping_python_only_is_mapped_with_no_extra_globs():
    entries = sel.parse_mapping("test_foo.py\t(python-only)\n")
    assert entries == [sel.Entry("test_foo.py", ())]


def test_format_markdown_names_every_entry():
    entries = sel.parse_mapping("test_foo.py\tstore.py\ntest_bar.py\n")
    decisions = sel.select(entries, [])
    markdown = sel.format_markdown(decisions)
    assert "test_foo.py" in markdown
    assert "test_bar.py" in markdown


# --- the import walk: finds a repo module a test imports, directly or
# transitively, without it being named in tests/subprocess_untraced.txt ------

def test_the_walk_finds_every_module_a_reviewer_read_test_agent_roster_reload_against():
    """Round 1's blocking finding: the hand mapping for this file named
    agent_sync.py, app.py and crew_profiles.py but missed six modules the
    test actually imports and asserts against. The walk has to find all
    six, against the real file, not a fixture."""
    module_index = sel.build_module_index(REPO_ROOT)
    closure, dynamic = sel.transitive_closure(
        Path("tests/test_agent_roster_reload.py"), module_index, REPO_ROOT)
    assert dynamic is False
    for name in ("store.py", "identity.py", "protocol.py", "reference.py",
                 "crew_registry.py", "profile_sync.py"):
        assert Path(name) in closure, f"{name} missing from the closure"


def test_the_walk_finds_vectors_for_test_search():
    """Round 1's blocking finding: the hand mapping for test_search.py
    omitted vectors.py, which the file imports and reads/writes directly."""
    module_index = sel.build_module_index(REPO_ROOT)
    closure, _ = sel.transitive_closure(
        Path("tests/test_search.py"), module_index, REPO_ROOT)
    assert Path("vectors.py") in closure


def test_the_walk_finds_app_for_test_launchd_plist():
    """Round 1's blocking finding: the hand mapping for test_launchd_plist.py
    omitted app.py, which the file imports and asserts
    ExitTimeOut > app._DRAIN_DEADLINE_SECONDS against."""
    module_index = sel.build_module_index(REPO_ROOT)
    closure, _ = sel.transitive_closure(
        Path("tests/test_launchd_plist.py"), module_index, REPO_ROOT)
    assert Path("app.py") in closure


def test_select_against_the_real_mapping_catches_the_reviewers_three_findings():
    """End to end: a PR touching any one of these modules now selects the
    test the hand mapping used to miss, through the real mapping file. One
    combined `changed` list, not one `select` call per module — `select`
    walks every entry's closure on every call, and this repo's own modules
    are numerous enough that doing that once per case here (rather than
    once total, as a real PR's diff does) turned this test alone into most
    of this file's run time."""
    real = Path(__file__).parent / "subprocess_untraced.txt"
    entries = sel.parse_mapping(real.read_text())
    changed = ["store.py", "identity.py", "protocol.py", "reference.py",
               "crew_registry.py", "profile_sync.py", "vectors.py", "app.py"]
    decisions = sel.select(entries, changed, REPO_ROOT)
    for expected_file in ("test_agent_roster_reload.py", "test_search.py",
                          "test_launchd_plist.py"):
        decision = next(d for d in decisions if d.filename == expected_file)
        assert decision.run, f"{expected_file} should have been selected: {decision.reason}"


def test_a_transitive_import_two_levels_deep_selects_the_test(tmp_path):
    """test_x.py imports mod_a, which imports mod_b: mod_b is two import
    hops from the test and is never named in its own hand mapping."""
    (tmp_path / "mod_a.py").write_text("import mod_b\n")
    (tmp_path / "mod_b.py").write_text("VALUE = 1\n")
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_x.py").write_text("import mod_a\n")

    module_index = sel.build_module_index(tmp_path)
    closure, dynamic = sel.transitive_closure(
        Path("tests/test_x.py"), module_index, tmp_path)
    assert dynamic is False
    assert Path("mod_a.py") in closure
    assert Path("mod_b.py") in closure

    entries = [sel.Entry("test_x.py", ())]
    decisions = sel.select(entries, ["mod_b.py"], tmp_path)
    assert decisions[0].run is True


# --- an import the walk can't resolve statically always runs --------------

@pytest.mark.parametrize("snippet", [
    "import importlib\nimportlib.import_module(name)\n",
    "import importlib.util\nimportlib.util.spec_from_file_location(a, b)\n",
    "from importlib.machinery import SourceFileLoader\nSourceFileLoader(a, b)\n",
    "__import__(name)\n",
    "import sys\nsys.path.insert(0, p)\n",
    "import sys\nsys.path.append(p)\n",
])
def test_parse_imports_flags_each_unresolvable_dynamic_pattern(tmp_path, snippet):
    mod = tmp_path / "mod.py"
    mod.write_text(snippet)
    _, dynamic = sel.parse_imports(mod)
    assert dynamic is True


def test_the_walk_flags_test_library_deploy_watchs_dynamic_load():
    """A real occurrence, not a fixture: this file loads
    bin/library-deploy-watch (no .py suffix) through
    importlib.machinery.SourceFileLoader at a computed path."""
    _, dynamic = sel.parse_imports(REPO_ROOT / "tests" / "test_library_deploy_watch.py")
    assert dynamic is True


def test_an_unresolvable_dynamic_import_always_runs(tmp_path):
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_x.py").write_text(
        "import importlib\nimportlib.import_module('computed')\n")
    entries = [sel.Entry("test_x.py", ("some_other_path.py",))]
    decisions = sel.select(entries, ["totally_unrelated.py"], tmp_path)
    assert decisions[0].run is True
    assert "can't resolve statically" in decisions[0].reason
