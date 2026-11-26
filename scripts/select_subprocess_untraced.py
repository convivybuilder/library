#!/usr/bin/env python3
"""Decide which tests/subprocess_untraced.txt files a change touches.

Every file in that list is force-excluded from pytest-testmon's own
selected-tests step (tests/subprocess_untraced.txt's own header says why),
so testmon's recorded coverage of it is never consulted — this is the only
thing that decides whether one of those files runs on a pull request.

A listed test's own file and its transitive closure of this repository's own
module imports are found here by walking its AST, so a hand-written mapping
no longer has to name a Python module to be caught by it (that hand list used
to miss five of six modules a reviewer actually read the test against). A
hand-written path in tests/subprocess_untraced.txt still matters for what the
walk cannot see: a script or shell file run as a subprocess, a launchd plist
read by path, an alembic migration applied out of process, or a data file
read by path — none of those are a Python import the walk can follow.

An entry with no second field in the file at all has made no attempt to map
its non-Python dependencies and always runs; write `(python-only)` instead
once you've confirmed there are none, so the next reader doesn't have to
wonder whether the blank was deliberate. An import this walk cannot resolve
statically — importlib.import_module/spec_from_file_location,
SourceFileLoader, the builtin __import__, or a sys.path.insert/append, found
anywhere in the test file or any module in its closure — also always runs,
because the walk cannot see what it loads. A change to a path in
ALWAYS_RUN_EVERYTHING selects every entry regardless of its own mapping, the
same fallback ci.yml's testmon step takes (through this script's own
--check-always-run-everything) for a change testmon's own coverage can't see
either — a dependency, a lock, pytest.ini, tests/conftest.py (every test's
coverage trace begins by importing it), or this selection file's own
mapping. ALWAYS_RUN_EVERYTHING below is the one place that list lives; ci.yml
and tests/subprocess_untraced.txt's own header both point here instead of
repeating it.
"""
from __future__ import annotations

import argparse
import ast
import fnmatch
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

ALWAYS_RUN_EVERYTHING = (
    "requirements.txt",
    "requirements.lock",
    "requirements-dev.txt",
    "pytest.ini",
    "tests/conftest.py",
    "tests/subprocess_untraced.txt",
)

# pytest.ini's pythonpath (". bin scripts") plus pytest's own rootdir
# insertion of tests/ (no __init__.py there) is the complete set of
# directories a bare `import name` can resolve against in this repo.
MODULE_SEARCH_DIRS = (".", "bin", "scripts", "tests")

# A call to one of these, by attribute or bare name, loads a module by a
# name or path the walk cannot evaluate; so does any sys.path mutation,
# checked separately below.
_DYNAMIC_IMPORT_CALLS = {"import_module", "__import__", "SourceFileLoader",
                         "spec_from_file_location"}


@dataclass(frozen=True)
class Entry:
    filename: str
    # Hand-written non-Python paths. None: no second field at all, nobody
    # has mapped this file's non-Python dependencies, so it always runs.
    # Empty tuple: mapped, and confirmed to need no non-Python path of its
    # own beyond the import walk (the file wrote `(python-only)`).
    globs: tuple[str, ...] | None


@dataclass(frozen=True)
class Decision:
    filename: str
    run: bool
    reason: str


def parse_mapping(text: str) -> list[Entry]:
    entries = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "\t" in line:
            name, rest = line.split("\t", 1)
            raw_globs = [g.strip() for g in rest.split(",") if g.strip()]
            globs: tuple[str, ...] | None = (
                () if raw_globs == ["(python-only)"] else tuple(raw_globs) or None)
            entries.append(Entry(name.strip(), globs))
        else:
            entries.append(Entry(line.strip(), None))
    return entries


def build_module_index(repo_root: Path) -> dict[str, Path]:
    """Map a bare module name to the repo-root-relative file that `import
    name` resolves to, for every directory this repo's pytest.ini and
    pytest's own rootdir insertion put on sys.path."""
    index: dict[str, Path] = {}
    for sub in MODULE_SEARCH_DIRS:
        directory = repo_root / sub
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.py")):
            index.setdefault(path.stem, path.relative_to(repo_root))
    return index


def _is_sys_path_mutation(call: ast.Call) -> bool:
    func = call.func
    if not isinstance(func, ast.Attribute) or func.attr not in ("insert", "append"):
        return False
    target = func.value
    return (isinstance(target, ast.Attribute) and target.attr == "path"
            and isinstance(target.value, ast.Name) and target.value.id == "sys")


@lru_cache(maxsize=None)
def parse_imports(path: Path) -> tuple[frozenset[str], bool]:
    """This file's imported module names, and whether it also contains an
    import the walk cannot resolve statically.

    Cached: many entries in tests/subprocess_untraced.txt share a module
    (most import app.py, which alone pulls in most of this repo), and a
    single selection run walks every entry's closure, so without this a
    91-module repo gets re-parsed dozens of times over for one PR."""
    tree = ast.parse(path.read_text(), filename=str(path))
    modules: set[str] = set()
    dynamic = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # a relative import; no package exists in this repo
                dynamic = True
            elif node.module:
                modules.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call):
            func = node.func
            name = (func.attr if isinstance(func, ast.Attribute)
                     else func.id if isinstance(func, ast.Name) else None)
            if name in _DYNAMIC_IMPORT_CALLS or _is_sys_path_mutation(node):
                dynamic = True
    return frozenset(modules), dynamic


def transitive_closure(
    start: Path, module_index: dict[str, Path], repo_root: Path,
) -> tuple[frozenset[Path], bool]:
    """Every repo module `start` imports, directly or through another repo
    module it imports, and whether an unresolvable dynamic import was found
    anywhere in that walk (`start` included)."""
    seen = {start}
    closure: set[Path] = set()
    dynamic = False
    queue = [start]
    while queue:
        current = queue.pop()
        full = repo_root / current
        if not full.is_file():
            continue
        modules, is_dynamic = parse_imports(full)
        dynamic = dynamic or is_dynamic
        for name in modules:
            target = module_index.get(name)
            if target is None or target in seen:
                continue
            seen.add(target)
            closure.add(target)
            queue.append(target)
    return frozenset(closure), dynamic


def _first_match(changed: list[str], globs: tuple[str, ...]) -> str | None:
    for path in changed:
        for glob in globs:
            if fnmatch.fnmatch(path, glob):
                return f"{path} matches {glob}"
    return None


def always_run_everything_hits(changed: list[str]) -> list[str]:
    """Every changed path that matches ALWAYS_RUN_EVERYTHING, in the order
    `changed` gave them."""
    return [path for path in changed
            if any(fnmatch.fnmatch(path, glob) for glob in ALWAYS_RUN_EVERYTHING)]


def select(
    entries: list[Entry], changed: list[str], repo_root: Path = Path("."),
) -> list[Decision]:
    """One Decision per entry, in the same order they were given."""
    trigger = _first_match(changed, ALWAYS_RUN_EVERYTHING)
    module_index = build_module_index(repo_root)
    decisions = []
    for entry in entries:
        if trigger:
            decisions.append(Decision(
                entry.filename, True,
                f"a dependency or config change selects everything: {trigger}"))
            continue
        if entry.globs is None:
            decisions.append(Decision(
                entry.filename, True, "no mapping for this file; always runs"))
            continue
        test_path = str(Path("tests") / entry.filename)
        closure, dynamic = transitive_closure(Path(test_path), module_index, repo_root)
        if dynamic:
            decisions.append(Decision(
                entry.filename, True,
                f"{test_path} or a module it imports has an import this walk "
                "can't resolve statically (importlib, __import__ or a "
                "sys.path edit); always runs"))
            continue
        all_paths = (test_path,) + entry.globs + tuple(str(p) for p in sorted(closure))
        hit = _first_match(changed, all_paths)
        if hit:
            decisions.append(Decision(entry.filename, True, hit))
        else:
            decisions.append(Decision(
                entry.filename, False,
                f"none of its mapped paths changed ({', '.join(all_paths)})"))
    return decisions


def format_markdown(decisions: list[Decision]) -> str:
    lines = [
        "### subprocess_untraced selection",
        "| file | ran | reason |",
        "| --- | --- | --- |",
    ]
    for d in decisions:
        lines.append(f"| {d.filename} | {'yes' if d.run else 'no'} | {d.reason} |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mapping", type=Path,
                         default=Path("tests/subprocess_untraced.txt"))
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument(
        "--changed-files-from", type=Path, required=True,
        help="a file listing changed repo-root-relative paths, one per "
             "line (e.g. the output of `git diff --name-only`)")
    parser.add_argument("--format", choices=("paths", "markdown"),
                         default="paths")
    parser.add_argument(
        "--check-always-run-everything", action="store_true",
        help="print each changed path matching ALWAYS_RUN_EVERYTHING, one "
             "per line, and exit 0; exit 1 with no output when none matched "
             "(ignores --mapping, --repo-root and --format)")
    args = parser.parse_args(argv)

    changed = [line.strip() for line in
               args.changed_files_from.read_text().splitlines() if line.strip()]

    if args.check_always_run_everything:
        hits = always_run_everything_hits(changed)
        for hit in hits:
            print(hit)
        return 0 if hits else 1

    entries = parse_mapping(args.mapping.read_text())
    decisions = select(entries, changed, args.repo_root)

    if args.format == "markdown":
        print(format_markdown(decisions))
    else:
        for decision in decisions:
            if decision.run:
                print(decision.filename)
    return 0


if __name__ == "__main__":
    sys.exit(main())
