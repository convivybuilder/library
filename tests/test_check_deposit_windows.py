"""bin/check_deposit_windows.py — the Archives Depository's post-merge
check for Slice 1 (library/specs/archives-depository). It is not run by
CI; these tests exercise its parsing and comparison directly, against a
fixture copy of library/decisions/0001's table
(tests/fixtures/deposit_windows_section.md), never against a live
knowledge checkout.
"""
from __future__ import annotations

from pathlib import Path

import pytest

import check_deposit_windows as cdw

FIXTURE_PATH = str(Path(__file__).parent / "fixtures"
                    / "deposit_windows_section.md")
FIXTURE = Path(FIXTURE_PATH).read_text(encoding="utf-8")

EXPECTED = {
    "changelog": 180,
    "model_resolution": 180,
    "alert": 180,
    "ops-alert": 180,
    "deploy_failure": 180,
    "capability-restored": 180,
    "session-follow-leak-recovered": 180,
    "review_verdict": 270,
    "review_comment": 270,
    "review-completed": 270,
    "notification": 180,
    "cost-report": 180,
    "security-report": 180,
    "warrant-report": 180,
    "activity-outcomes": 180,
}


def test_parses_the_fixture_table():
    assert cdw.parse_deposit_window_table(cdw.read_body(FIXTURE_PATH)) == (
        EXPECTED)


def test_frontmatter_is_stripped_before_parsing():
    # The fixture's own frontmatter block holds no `## ` heading, so a
    # parse that forgot to strip it would still find the table — this
    # instead asserts what `read_body` returns has no frontmatter left in
    # it, the thing a forgotten strip would get wrong.
    body = cdw.read_body(FIXTURE_PATH)
    assert not body.startswith("---")
    assert "id: library/decisions/0001" not in body


def test_ignores_tables_outside_the_section():
    parsed = cdw.parse_deposit_window_table(FIXTURE)
    assert "Index" not in parsed
    assert "Job" not in parsed
    assert "run_retention.py" not in parsed


def test_missing_heading_raises_check_failed():
    with pytest.raises(cdw.CheckFailed):
        cdw.parse_deposit_window_table("# Nothing here\n\nno table at all")


def test_heading_with_no_table_raises_check_failed():
    with pytest.raises(cdw.CheckFailed):
        cdw.parse_deposit_window_table(
            "## The Depository's deposit windows\n\njust prose, no table\n")


def test_doc_path_matches_the_knowledge_tree_layout():
    assert cdw.doc_path("/tree") == (
        "/tree/projects/library/decisions/"
        "0001-what-the-archives-keep-embed-and-move-cold.md")


def test_diff_is_empty_when_matched():
    assert cdw.diff(EXPECTED, dict(EXPECTED)) == []


def test_diff_names_a_changed_window():
    changed = dict(EXPECTED, changelog=181)
    lines = cdw.diff(EXPECTED, changed)
    assert len(lines) == 1
    assert "changelog" in lines[0]


def test_diff_names_a_kind_only_the_decision_has():
    missing = dict(EXPECTED)
    del missing["activity-outcomes"]
    lines = cdw.diff(EXPECTED, missing)
    assert any("activity-outcomes" in line for line in lines)


def test_diff_names_a_kind_only_the_code_has():
    extra = dict(EXPECTED, **{"not-in-the-decision": 180})
    lines = cdw.diff(EXPECTED, extra)
    assert any("not-in-the-decision" in line for line in lines)


def test_run_against_the_fixture_matches_the_coded_table(monkeypatch, tmp_path):
    root = tmp_path / "knowledge"
    doc = (root / "projects" / "library" / "decisions")
    doc.mkdir(parents=True)
    (doc / "0001-what-the-archives-keep-embed-and-move-cold.md").write_text(
        FIXTURE, encoding="utf-8")
    monkeypatch.setattr(cdw.vectors, "DEPOSIT_WINDOW_DAYS", EXPECTED)
    assert cdw.run(str(root)) == 0


def test_run_reports_nonzero_on_a_mismatch(monkeypatch, tmp_path, capsys):
    root = tmp_path / "knowledge"
    doc = (root / "projects" / "library" / "decisions")
    doc.mkdir(parents=True)
    (doc / "0001-what-the-archives-keep-embed-and-move-cold.md").write_text(
        FIXTURE, encoding="utf-8")
    monkeypatch.setattr(cdw.vectors, "DEPOSIT_WINDOW_DAYS",
                        dict(EXPECTED, changelog=1))
    assert cdw.run(str(root)) == 1
    assert "changelog" in capsys.readouterr().err


def test_run_reports_nonzero_when_the_document_is_missing(tmp_path):
    assert cdw.run(str(tmp_path / "nonexistent-root")) == 1


def test_main_refuses_without_library_knowledge_root(monkeypatch):
    monkeypatch.delenv("LIBRARY_KNOWLEDGE_ROOT", raising=False)
    assert cdw.main([]) == 1


def test_main_refuses_arguments(monkeypatch, tmp_path):
    monkeypatch.setenv("LIBRARY_KNOWLEDGE_ROOT", str(tmp_path))
    assert cdw.main(["--whatever"]) == 1
