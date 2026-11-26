#!/usr/bin/env python3.11
"""check_deposit_windows — the Archives Depository's post-merge check for
Slice 1 (library/specs/archives-depository, library/decisions/0001-what-
the-archives-keep-embed-and-move-cold). Reads the decision's "The
Depository's deposit windows" table from `LIBRARY_KNOWLEDGE_ROOT` and
compares it with `vectors.DEPOSIT_WINDOW_DAYS`, naming each kind where the
two disagree.

**Not run by CI.** The co runs this by hand once both this slice's PR and
any later amendment to the decision have merged, and records the result as
the item's met text prerequisite. A revision of the decision's table with
no matching change to `vectors.py` is exactly the drift this exists to
catch — `tests/test_deposit_windows.py`'s own pinned-copy test catches the
same drift inside this repository, between a commit and the decision as it
stood when that commit was written; this script catches it against the
decision as it stands now, in the knowledge checkout, independent of git
history.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

# `vectors` sits at the repo root — matching `cert_expiry_check.py`'s own
# pattern, for a script launchd and the co invoke directly rather than
# through pytest's `pythonpath`.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import vectors  # noqa: E402

DOC_ID = "library/decisions/0001-what-the-archives-keep-embed-and-move-cold"

SECTION_HEADING = "## The Depository's deposit windows"

# Matches `agent_sync.py`'s own `_FRONTMATTER`: a line of exactly `---`, the
# YAML block, then a closing `---` on its own line (or end of file).
_FRONTMATTER = re.compile(r"\A---[ \t]*\r?\n(.*?\r?\n)---[ \t]*(?:\r?\n|\Z)",
                          re.S)

_TABLE_ROW = re.compile(r"^\|(.+)\|\s*$")


class CheckFailed(RuntimeError):
    """The document, or its table, could not be read or parsed."""


def doc_path(root: str, doc_id: str = DOC_ID) -> str:
    """`doc_id`'s file under `root`'s knowledge checkout: the same mapping
    `agent_sync.source_missing` uses, `crew/rest...` to
    `root/projects/crew/rest....md`."""
    crew, _, rest = doc_id.partition("/")
    return os.path.join(root, "projects", crew, *rest.split("/")) + ".md"


def read_body(path: str) -> str:
    """The document's body: its file's text with the YAML frontmatter block
    stripped, matching what `kb_get` serves as `body`."""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError as e:
        raise CheckFailed(f"{path} could not be read: {e}") from e
    m = _FRONTMATTER.match(text)
    return text[m.end():] if m else text


def _split_row(line: str) -> list[str]:
    """One table row's cells, trimmed. The row's leading and trailing `|`
    make the first and last `split('|')` entries empty, so they are
    dropped."""
    return [c.strip() for c in line.split("|")[1:-1]]


def _kinds(cell: str) -> list[str]:
    """One row's `Kind` cell as its bare kind strings: comma-separated,
    each one backtick-quoted in the source."""
    return [part.strip().strip("`") for part in cell.split(",")]


def parse_deposit_window_table(body: str) -> dict[str, int]:
    """The decision's "The Depository's deposit windows" table as `{kind:
    window_days}` — one entry per kind named in the `Kind` column, a row
    naming several kinds contributing one entry per kind, all sharing that
    row's window.

    Raises `CheckFailed` when the heading, or a table under it, is not
    found: a document this cannot read is a result worth stopping for, not
    one to silently read as "no windows named"."""
    try:
        start = body.index(SECTION_HEADING)
    except ValueError:
        raise CheckFailed(
            f"{SECTION_HEADING!r} heading not found") from None
    rest = body[start + len(SECTION_HEADING):]
    next_heading = rest.find("\n## ")
    section = rest if next_heading == -1 else rest[:next_heading]
    table_lines = [ln for ln in section.splitlines() if _TABLE_ROW.match(ln)]
    # The first matched line is the header row, the second its `|---|...|`
    # separator; neither is data.
    data_rows = [_split_row(ln) for ln in table_lines[2:]]
    if not data_rows:
        raise CheckFailed(f"no table rows found under {SECTION_HEADING!r}")
    out: dict[str, int] = {}
    for row in data_rows:
        window = int(row[3])
        for kind in _kinds(row[0]):
            out[kind] = window
    return out


def diff(parsed: dict[str, int], coded: dict[str, int]) -> list[str]:
    """One line per kind where `parsed` (the decision's table) and `coded`
    (`vectors.DEPOSIT_WINDOW_DAYS`) disagree, including a kind either names
    and the other does not."""
    lines = []
    for kind in sorted(set(parsed) | set(coded)):
        p, c = parsed.get(kind), coded.get(kind)
        if p != c:
            lines.append(f"{kind}: decision says {p!r}, code says {c!r}")
    return lines


def run(root: str) -> int:
    path = doc_path(root)
    try:
        parsed = parse_deposit_window_table(read_body(path))
    except CheckFailed as e:
        print(f"check_deposit_windows: {e}", file=sys.stderr)
        return 1
    differences = diff(parsed, vectors.DEPOSIT_WINDOW_DAYS)
    if differences:
        print("check_deposit_windows: DEPOSIT_WINDOW_DAYS disagrees with "
              f"{DOC_ID}:", file=sys.stderr)
        for line in differences:
            print(f"  {line}", file=sys.stderr)
        return 1
    print(f"check_deposit_windows: {len(parsed)} kind(s) match {DOC_ID}")
    return 0


def main(argv=None) -> int:
    ap_argv = sys.argv[1:] if argv is None else list(argv)
    if ap_argv:
        print("check_deposit_windows: takes no arguments", file=sys.stderr)
        return 1
    root = os.environ.get("LIBRARY_KNOWLEDGE_ROOT")
    if not root:
        print("check_deposit_windows: LIBRARY_KNOWLEDGE_ROOT is not set",
              file=sys.stderr)
        return 1
    return run(root)


if __name__ == "__main__":
    raise SystemExit(main())
