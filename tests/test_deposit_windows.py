"""vectors.DEPOSIT_WINDOW_DAYS and vectors.ROUTE_LOOKBACK_DAYS —
library/decisions/0001-what-the-archives-keep-embed-and-move-cold's "The
Depository's deposit windows" section, library/specs/archives-depository
Slice 1. Nothing reads either dict yet; these tests pin their values
against the decision, not against any behaviour.
"""
from __future__ import annotations

import vectors

# Tag: library/decisions/0001-what-the-archives-keep-embed-and-move-cold's
# body_sha256 is 3d1aa433657c603f13f68dc7699a94d10d1c11751ea7195b38c58e795
# fc40256 (confirmed via kb_get on 2026-11-19, the day this slice merged).
# A later revision of the decision's "The Depository's deposit windows"
# table changes that hash — the failure below is the signal to re-copy the
# table into `_DECISION_TABLE_ROWS` and update this tag to match.
DECISION_BODY_SHA256 = (
    "3d1aa433657c603f13f68dc7699a94d10d1c11751ea7195b38c58e795fc40256")

# A copy of the decision's table, by row: (kinds, window_days). Kept
# row-shaped, matching the decision's own text, rather than flattened
# straight into a dict literal, so a reviewer can line each row up against
# the decision by eye.
_DECISION_TABLE_ROWS = [
    (("changelog",), 180),
    (("model_resolution",), 180),
    (("alert", "ops-alert", "deploy_failure", "capability-restored",
      "session-follow-leak-recovered"), 180),
    (("review_verdict", "review_comment", "review-completed"), 270),
    (("notification",), 180),
    (("cost-report",), 180),
    (("security-report", "warrant-report"), 180),
    (("activity-outcomes",), 180),
]

DECISION_DEPOSIT_WINDOW_DAYS = {
    kind: window for kinds, window in _DECISION_TABLE_ROWS for kind in kinds
}


def test_deposit_window_kinds_are_kept_not_embedded():
    assert not (set(vectors.DEPOSIT_WINDOW_DAYS)
                & vectors.EMBEDDED_SIGNAL_KINDS)
    assert (set(vectors.DEPOSIT_WINDOW_DAYS)
            <= vectors.KEPT_NOT_EMBEDDED_SIGNAL_KINDS)


def test_window_is_at_least_the_hot_window_and_the_lookback():
    for kind, window in vectors.DEPOSIT_WINDOW_DAYS.items():
        lookback = vectors.ROUTE_LOOKBACK_DAYS.get(kind)
        assert lookback is not None, (
            f"{kind!r} has a deposit window but an unbounded (None) "
            f"lookback")
        hot_window = vectors.HOT_WINDOW_DAYS.get(
            kind, vectors.DEFAULT_HOT_WINDOW_DAYS)
        assert window >= hot_window
        assert window >= lookback


def test_unbounded_lookback_kind_gets_no_window():
    for kind, lookback in vectors.ROUTE_LOOKBACK_DAYS.items():
        if lookback is None:
            assert kind not in vectors.DEPOSIT_WINDOW_DAYS


def test_deletion_record_gets_no_window():
    assert "deletion-record" not in vectors.DEPOSIT_WINDOW_DAYS


def test_matches_the_decisions_table():
    assert vectors.DEPOSIT_WINDOW_DAYS == DECISION_DEPOSIT_WINDOW_DAYS, (
        f"DEPOSIT_WINDOW_DAYS has drifted from the pinned copy of "
        f"library/decisions/0001's table (tagged body_sha256 "
        f"{DECISION_BODY_SHA256}); re-copy the table and update the tag")
