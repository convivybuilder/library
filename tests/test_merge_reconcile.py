"""`POST /items/{id}/merge-reconcile` (library-protocol §6.9) — closing a
`pr-open` item once its own linked PR has merged, confirmed on GitHub by the
caller rather than by the Library.

**It sets aside two rules every other item write keeps.** ADR-0026's force
rule — breaking a live lease is reserved to a human — and
`_hold_for_write`'s crew binding (CQ·10), for the one lease taken for the
item being reconciled. Every OTHER live lease the walk finds still refuses,
crew or no crew, exactly as every other write does.

**Reserved to one credential.** `item.merge_reconcile` is granted to no
role, so an ordinary `agent` token — which holds `item.resolve` and
`item.claim` — still gets 403 here.
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

import app as libapp
import identity
import lease
import projects
import protocol
import store

AGENT = "agent-token-fennick"
MERGE_BOT = "agent-token-merge-bot"
NARROW_MERGE_BOT = "agent-token-merge-bot-narrow"

# **library-protocol §6.9: the mint withholds every `agent`-role capability
# but `item.read`**, so the credential holds `item.read` and
# `item.merge_reconcile` and nothing else. Derived from `ROLE_CAPS` rather
# than written out by hand, so a role change can't silently widen the
# fixture's credential past what the contract allows.
_WITHHOLD_ALL_BUT_ITEM_READ = sorted(
    identity.ROLE_CAPS["agent"] - {"item.read"})


def _ts(**delta):
    return (dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
            - dt.timedelta(**delta)).isoformat(" ")


def _refs(n):
    return json.dumps({"pr": n, "url": f"https://github.com/acme/widget/pull/{n}"})


@pytest.fixture
def client(tmp_path, monkeypatch, ledger_tables):
    db = tmp_path / "control.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE issue_items (
            id TEXT PRIMARY KEY, product TEXT, title TEXT, body TEXT, refs TEXT,
            severity TEXT, state TEXT, claimed_by TEXT, claimed_by_crew TEXT, claimed_at TEXT,
            resolution TEXT, resolved_by TEXT, resolved_at TEXT, outcome_note TEXT,
            once_key TEXT UNIQUE, created_by TEXT, created_at TEXT, run_id TEXT,
            type TEXT, created_by_kind TEXT, needs TEXT, park_reason TEXT,
            unpark_condition TEXT, parked_at TEXT, embedded_at TEXT,
            parent_id TEXT, topics TEXT, maturity TEXT, specification TEXT,
            definition_of_done TEXT, prerequisites TEXT,
            model_choice TEXT, model_reason TEXT, model_set_by_client TEXT,
            model_acting_human TEXT, model_set_at TEXT, found_during TEXT, item_key TEXT, short_description TEXT);
        CREATE TABLE issue_item_key_counters (
            scope_kind TEXT, scope_id TEXT, next_value INTEGER,
            PRIMARY KEY (scope_kind, scope_id));
        CREATE TABLE issue_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT, actor TEXT,
            from_state TEXT, to_state TEXT, at TEXT, note TEXT);
        CREATE TABLE issue_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT, actor TEXT,
            kind TEXT, body TEXT, run_id TEXT, at TEXT);
        CREATE TABLE issue_leases (
            id TEXT PRIMARY KEY, root_id TEXT, taken_for TEXT, holder TEXT, holder_crew TEXT,
            run_id TEXT, taken_at TEXT, heartbeat_at TEXT, released_at TEXT,
            release_reason TEXT, released_by TEXT, note TEXT);
        CREATE UNIQUE INDEX ix_live_root ON issue_leases (root_id)
            WHERE released_at IS NULL;
        CREATE TABLE lease_refusals (
            id TEXT PRIMARY KEY, at TEXT, requested_item_id TEXT, product TEXT,
            requester TEXT, actor TEXT, blocking_lease_id TEXT,
            blocking_root_id TEXT, blocking_holder TEXT, blocks_by TEXT, blocking_taken_for TEXT);
        CREATE TABLE call_slips (
            id TEXT PRIMARY KEY, item_id TEXT, product TEXT, claim_owner_label TEXT,
            issued_at TEXT, expires_at TEXT, grant_json TEXT, crew TEXT,
            entity TEXT);
        CREATE TABLE project_registry (
            id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE,
            entry TEXT NOT NULL, updated_at TEXT NOT NULL,
            updated_by TEXT NOT NULL);
    """)
    # A crew-bound credential now needs a registry row to resolve at all
    # (§2.7 rule 1) — unassigned (no `entity`), so `bosun` narrows exactly
    # as before this change.
    conn.execute(
        "INSERT INTO project_registry (slug, entry, updated_at, updated_by) "
        "VALUES (?,?,?,?)",
        ("bosun", json.dumps({"repos": []}), _ts(), "t"))
    conn.executemany(
        "INSERT INTO issue_items (id, product, title, type, state, needs, "
        "created_by_kind, parent_id, created_at, refs, maturity) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [
         # An approved epic, itself still open, with two pr-open children.
         ("epic_v", "fennick", "An epic", "epic", "open", "agent", "agent",
          None, _ts(days=3), "{}", "approved"),
         ("task_a", "fennick", "Task A", None, "pr-open", "agent", "agent",
          "epic_v", _ts(days=2), _refs(101), None),
         ("task_b", "fennick", "Task B", None, "pr-open", "agent", "agent",
          "epic_v", _ts(days=2), _refs(102), None),
         # A nested epic, for the descendant-lease case, and its own child.
         ("sub_epic", "fennick", "Sub epic", "epic", "open", "agent", "agent",
          "epic_v", _ts(days=2), "{}", "approved"),
         ("deep", "fennick", "Deep task", None, "pr-open", "agent", "agent",
          "sub_epic", _ts(days=2), _refs(103), None),
         # The epic itself is the item being merge-reconciled, and it has
         # its own nested epic for the downward (descendant) lease case.
         ("epic_pr", "fennick", "An epic, itself pr-open", "epic", "pr-open",
          "agent", "agent", None, _ts(days=1), _refs(104), "approved"),
         ("epic_pr_child", "fennick", "A nested epic beneath it", "epic",
          "open", "agent", "agent", "epic_pr", _ts(days=1), "{}", "approved"),
         ("epic_pr_grandchild", "fennick", "Beneath the nested epic", None,
          "open", "agent", "agent", "epic_pr_child", _ts(days=1), "{}", None),
         ("epic_pr_unapproved", "fennick", "Not yet approved", "epic",
          "pr-open", "agent", "agent", None, _ts(days=1), _refs(105), None),
         ("lone", "fennick", "Parentless", None, "pr-open", "agent", "agent",
          None, _ts(days=1), _refs(106), None),
         ("done", "fennick", "Already done", None, "fixed", "agent", "agent",
          None, _ts(days=1), _refs(107), None),
         ("not_open", "fennick", "Still open", None, "open", "agent", "agent",
          None, _ts(days=1), "{}", None),
         ("no_url", "fennick", "No PR linked", None, "pr-open", "agent",
          "agent", None, _ts(days=1), "{}", None),
         ("other", "marlow", "Other product", None, "pr-open", "agent",
          "agent", None, _ts(days=1), _refs(108), None),
         # Untouched by any merge-reconcile test, for the smoke test that
         # /resolve, /release and /reconcile-pr still behave as before.
         ("resolve_smoke", "fennick", "Resolve smoke", None, "open", "agent",
          "agent", None, _ts(days=1), "{}", None),
         ("reconcile_smoke", "fennick", "Reconcile smoke", None, "pr-open",
          "agent", "agent", None, _ts(days=1), _refs(109), None),
        ])
    conn.executemany(
        "INSERT INTO issue_items (id, product, title, type, state, needs, "
        "created_by_kind, parent_id, created_at, refs, maturity, "
        "prerequisites) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        [
         # CQ·87 (2026-11-15): pr-open with an unmet text prerequisite.
         ("blocked_unmet_text", "fennick", "Blocked by an unmet text", None,
          "pr-open", "agent", "agent", None, _ts(days=1), _refs(110), None,
          json.dumps([{"text": "the migration ran", "met": False}])),
         ("blocked_met_text", "fennick", "Unblocked, its text met", None,
          "pr-open", "agent", "agent", None, _ts(days=1), _refs(111), None,
          json.dumps([{"text": "the migration ran", "met": True,
                       "judged_by": "someone", "judged_at": _ts(hours=1)}])),
         ("blocked_unmet_item", "fennick", "Blocked by an unresolved item",
          None, "pr-open", "agent", "agent", None, _ts(days=1), _refs(112),
          None, json.dumps([{"item": "not_open"}])),
         ("blocked_with_lease", "fennick", "Blocked, and leased", None,
          "pr-open", "agent", "agent", None, _ts(days=1), _refs(113), None,
          json.dumps([{"text": "the migration ran", "met": False}])),
         # A prerequisite item ("task_a") outside NARROW_MERGE_BOT's
         # "marlow" scope, for the disclosure test below.
         ("other_blocked", "marlow", "Blocked by an out-of-scope item", None,
          "pr-open", "agent", "agent", None, _ts(days=1), _refs(114), None,
          json.dumps([{"item": "task_a"}])),
        ])
    conn.execute(
        "INSERT INTO issue_items (id, product, title, type, state, needs, "
        "created_by_kind, parent_id, created_at, refs, maturity, claimed_by, "
        "claimed_at) VALUES ('release_smoke','fennick','Release smoke',NULL,"
        "'claimed','agent','agent',NULL,?,'{}',NULL,'fennick-agent',?)",
        (_ts(days=1), _ts(days=1)))
    conn.execute(
        "INSERT INTO issue_leases (id, root_id, taken_for, holder, "
        "holder_crew, taken_at, heartbeat_at) VALUES "
        "('lease_release_smoke','release_smoke','release_smoke',"
        "'fennick-agent',NULL,?,?)", (_ts(minutes=5), _ts(minutes=5)))
    conn.commit()
    conn.close()

    tokens = tmp_path / "api-tokens.json"
    tokens.write_text(json.dumps({
        AGENT: {"name": "fennick-agent", "products": ["fennick"]},
        MERGE_BOT: {"name": "merge-bot", "products": ["*"],
                   "grants": ["item.merge_reconcile"],
                   "withholds": _WITHHOLD_ALL_BUT_ITEM_READ,
                   "crew": "bosun"},
        NARROW_MERGE_BOT: {"name": "merge-bot-narrow", "products": ["marlow"],
                          "grants": ["item.merge_reconcile"],
                          "withholds": _WITHHOLD_ALL_BUT_ITEM_READ,
                          "crew": "bosun"},
    }))
    ledger_tables(db)
    monkeypatch.setattr(store, "DB_PATH", db)
    monkeypatch.setattr(identity, "TOKENS", tokens)
    monkeypatch.setattr(store, "WRITES_ENABLED", True)
    monkeypatch.setattr(lease, "TUNABLES", tmp_path / "absent.json")
    registry = tmp_path / "projects.json"
    registry.write_text(json.dumps({"_meta": {}}))
    monkeypatch.setattr(projects, "REGISTRY_PATH", registry)
    projects.reload()
    yield TestClient(libapp.app)
    projects.reload()


def _h(token=MERGE_BOT):
    return {"Authorization": f"Bearer {token}",
            protocol.HEADER: str(protocol.CURRENT)}


def _body(**over):
    body = {"pr_url": "https://github.com/acme/widget/pull/101",
            "merge_commit_sha": "a" * 40,
            "merged_at": "2026-11-01T12:00:00Z",
            "merged_by": "octocat",
            "owner": "merge-bot-session"}
    body.update(over)
    return body


def _reconcile(client, item, token=MERGE_BOT, **over):
    return client.post(f"/items/{item}/merge-reconcile", json=_body(**over),
                       headers=_h(token))


def _db():
    conn = sqlite3.connect(store.DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _row(item_id):
    conn = _db()
    row = conn.execute("SELECT * FROM issue_items WHERE id = ?",
                       (item_id,)).fetchone()
    conn.close()
    return row


def _take_lease(root_id, taken_for, holder, *, holder_crew=None, dead=False):
    conn = _db()
    taken = _ts(hours=9) if dead else _ts(minutes=5)
    conn.execute(
        "INSERT INTO issue_leases (id, root_id, taken_for, holder, "
        "holder_crew, taken_at, heartbeat_at) VALUES (?,?,?,?,?,?,?)",
        (f"lease_{root_id}_{taken_for}", root_id, taken_for, holder,
         holder_crew, taken, taken))
    conn.commit()
    conn.close()


def _live_leases(root_id):
    """Live leases on one root, so a count here is never thrown off by the
    fixture's own, unrelated `release_smoke` lease."""
    conn = _db()
    rows = conn.execute(
        "SELECT * FROM issue_leases WHERE released_at IS NULL "
        "AND root_id = ?", (root_id,)).fetchall()
    conn.close()
    return rows


# --- the capability and product scope ---------------------------------------


def test_a_token_without_the_capability_is_403(client):
    r = _reconcile(client, "task_a", token=AGENT)
    assert r.status_code == 403
    assert "item.merge_reconcile" in r.json()["error"]
    assert _row("task_a")["state"] == "pr-open"


def test_a_token_scoped_outside_the_product_is_404(client):
    r = _reconcile(client, "task_a", token=NARROW_MERGE_BOT)
    assert r.status_code == 404
    assert r.json()["error"] == "no such item"
    assert _row("task_a")["state"] == "pr-open"


def test_an_item_out_of_scope_is_404(client):
    # NARROW_MERGE_BOT is scoped to "marlow", where "other" lives.
    r = _reconcile(client, "other", token=NARROW_MERGE_BOT,
                   pr_url="https://github.com/acme/widget/pull/108")
    assert r.status_code == 200
    r2 = _reconcile(client, "task_a", token=NARROW_MERGE_BOT)
    assert r2.status_code == 404


# --- the body: five required, non-empty-string keys --------------------------


@pytest.mark.parametrize("key", ["pr_url", "merge_commit_sha", "merged_at",
                                 "merged_by", "owner"])
def test_a_missing_field_is_400(client, key):
    body = _body()
    del body[key]
    r = client.post("/items/task_a/merge-reconcile", json=body, headers=_h())
    assert r.status_code == 400
    assert key in r.json()["error"]
    assert _row("task_a")["state"] == "pr-open"


@pytest.mark.parametrize("key", ["pr_url", "merge_commit_sha", "merged_at",
                                 "merged_by", "owner"])
def test_an_empty_field_is_400(client, key):
    r = _reconcile(client, "task_a", **{key: ""})
    assert r.status_code == 400
    assert _row("task_a")["state"] == "pr-open"


@pytest.mark.parametrize("key", ["pr_url", "merge_commit_sha", "merged_at",
                                 "merged_by", "owner"])
def test_a_non_string_field_is_400(client, key):
    r = _reconcile(client, "task_a", **{key: 123})
    assert r.status_code == 400
    assert _row("task_a")["state"] == "pr-open"


@pytest.mark.parametrize("bad_sha", [
    "a" * 39, "a" * 41, "A" * 40, "g" * 40, "not-a-sha-at-all-but-forty-chars!!!!!!!!",
])
def test_a_malformed_merge_commit_sha_is_400(client, bad_sha):
    r = _reconcile(client, "task_a", merge_commit_sha=bad_sha)
    assert r.status_code == 400
    assert "merge_commit_sha" in r.json()["error"]
    assert _row("task_a")["state"] == "pr-open"


@pytest.mark.parametrize("bad_at", [
    "2026-11-01", "2026-11-01T12:00:00", "2026-11-01T12:00:00+00:00",
    "not-a-timestamp",
])
def test_a_malformed_merged_at_is_400(client, bad_at):
    r = _reconcile(client, "task_a", merged_at=bad_at)
    assert r.status_code == 400
    assert "merged_at" in r.json()["error"]
    assert _row("task_a")["state"] == "pr-open"


def test_an_unrecognised_key_is_400(client):
    """§6.9: the body is five keys, "anything else is 400"."""
    r = _reconcile(client, "task_a", force=True)
    assert r.status_code == 400
    assert "force" in r.json()["error"]
    assert _row("task_a")["state"] == "pr-open"


def test_a_non_object_body_is_400(client):
    r = client.post("/items/task_a/merge-reconcile", json=[1, 2, 3],
                    headers=_h())
    assert r.status_code == 400
    assert _row("task_a")["state"] == "pr-open"


def test_unparseable_json_on_an_out_of_scope_item_is_404_not_400(client):
    """library-protocol §6.9 orders the capability and the item's product
    scope (404) before the body (400). `task_a` lives in "fennick",
    outside NARROW_MERGE_BOT's "marlow" scope, so even a body that fails
    to parse as JSON at all must read 404, not 400 (reviewer, PR #360)."""
    r = client.post("/items/task_a/merge-reconcile", content=b"not json",
                    headers=_h(NARROW_MERGE_BOT))
    assert r.status_code == 404
    assert r.json()["error"] == "no such item"
    assert _row("task_a")["state"] == "pr-open"


# --- pr-open, and only pr-open --------------------------------------------


def test_a_terminal_item_is_already_state(client):
    r = _reconcile(client, "done", pr_url="https://github.com/acme/widget/pull/107")
    assert r.status_code == 409
    assert r.json()["error"] == "already fixed"
    assert _row("done")["state"] == "fixed"


def test_a_second_call_after_success_reads_already_fixed(client):
    first = _reconcile(client, "lone", pr_url="https://github.com/acme/widget/pull/106")
    assert first.status_code == 200
    second = _reconcile(client, "lone", pr_url="https://github.com/acme/widget/pull/106")
    assert second.status_code == 409
    assert second.json()["error"] == "already fixed"


def test_a_non_pr_open_item_names_its_state(client):
    r = _reconcile(client, "not_open", pr_url="https://github.com/acme/widget/pull/999")
    assert r.status_code == 409
    assert r.json()["error"] == "not pr-open (state open)"
    assert _row("not_open")["state"] == "open"


# --- an epic is merge-reconciled only once approved --------------------------


def test_an_unapproved_epic_is_refused(client):
    r = _reconcile(client, "epic_pr_unapproved",
                   pr_url="https://github.com/acme/widget/pull/105")
    assert r.status_code == 409
    assert "not approved" in r.json()["error"]
    assert "approve" in r.json()["hint"] and "decline" in r.json()["hint"]
    assert _row("epic_pr_unapproved")["state"] == "pr-open"


def test_an_approved_epic_itself_may_be_reconciled(client):
    r = _reconcile(client, "epic_pr", pr_url="https://github.com/acme/widget/pull/104")
    assert r.status_code == 200
    assert r.json()["state"] == "fixed"


def test_an_epic_unapproved_after_the_first_read_is_refused(client, monkeypatch):
    """An epic can lose its approval between the route's first read and its
    write lock (`/items/{id}/repropose` un-approves a pr-open epic without
    changing its state, so the final state compare cannot see it). The
    route re-checks the item under the lock."""
    real = libapp._validate_merge_reconcile_body

    def unapprove_meanwhile(payload):
        other = sqlite3.connect(store.DB_PATH)
        other.execute("UPDATE issue_items SET maturity = 'proposed' "
                      "WHERE id = 'epic_pr'")
        other.commit()
        other.close()
        return real(payload)

    monkeypatch.setattr(libapp, "_validate_merge_reconcile_body",
                        unapprove_meanwhile)
    r = _reconcile(client, "epic_pr", pr_url="https://github.com/acme/widget/pull/104")
    assert r.status_code == 409
    assert "not approved" in r.json()["error"]
    assert _row("epic_pr")["state"] == "pr-open"


# --- pr_url must match the item's own linked url ----------------------------


def test_a_mismatched_pr_url_is_refused(client):
    r = _reconcile(client, "task_a",
                   pr_url="https://github.com/acme/widget/pull/999")
    assert r.status_code == 409
    assert r.json()["reason"] == "pr-mismatch"
    assert _row("task_a")["state"] == "pr-open"


def test_an_item_with_no_linked_url_is_refused_as_mismatch(client):
    r = _reconcile(client, "no_url", pr_url="https://github.com/acme/widget/pull/1")
    assert r.status_code == 409
    assert r.json()["reason"] == "pr-mismatch"
    assert _row("no_url")["state"] == "pr-open"


def test_a_matching_pr_url_succeeds(client):
    r = _reconcile(client, "task_a", pr_url="https://github.com/acme/widget/pull/101")
    assert r.status_code == 200


# --- a blocked item never resolves (CQ·87) -----------------------------------


def test_an_unmet_text_prerequisite_blocks(client):
    r = _reconcile(client, "blocked_unmet_text",
                   pr_url="https://github.com/acme/widget/pull/110")
    assert r.status_code == 409
    assert r.json()["reason"] == "blocked"
    assert "unmet prerequisites" in r.json()["error"]
    assert "/prerequisites/verdict" in r.json()["hint"]
    assert r.json()["prerequisites"] == [
        {"text": "the migration ran", "met": False, "judged_by": None,
         "judged_at": None}]
    row = _row("blocked_unmet_text")
    assert row["state"] == "pr-open"
    assert row["resolution"] is None
    conn = _db()
    events = conn.execute(
        "SELECT * FROM issue_events WHERE item_id = 'blocked_unmet_text'"
    ).fetchall()
    conn.close()
    assert events == []
    assert _live_leases("blocked_unmet_text") == []


def test_each_prerequisite_met_resolves_fixed_as_today(client):
    r = _reconcile(client, "blocked_met_text",
                   pr_url="https://github.com/acme/widget/pull/111")
    assert r.status_code == 200
    assert r.json()["state"] == "fixed"
    assert r.json()["blocked"] is False


def test_an_unresolved_item_prerequisite_also_blocks(client):
    r = _reconcile(client, "blocked_unmet_item",
                   pr_url="https://github.com/acme/widget/pull/112")
    assert r.status_code == 409
    assert r.json()["reason"] == "blocked"
    assert r.json()["prerequisites"] == [
        {"item": "not_open", "state": "open", "title": "Still open"}]
    assert _row("blocked_unmet_item")["state"] == "pr-open"


def test_a_live_lease_on_a_blocked_item_is_not_released_by_a_refused_call(
        client):
    _take_lease("blocked_with_lease", "blocked_with_lease", "session-other",
               holder_crew="other-crew")
    r = _reconcile(client, "blocked_with_lease",
                   pr_url="https://github.com/acme/widget/pull/113")
    assert r.status_code == 409
    assert r.json()["reason"] == "blocked"
    assert _row("blocked_with_lease")["state"] == "pr-open"
    live = _live_leases("blocked_with_lease")
    assert len(live) == 1
    assert live[0]["holder"] == "session-other"
    assert live[0]["released_at"] is None


def test_an_out_of_scope_item_prerequisite_blocks_without_its_title(client):
    """`task_a` lives in "fennick", outside NARROW_MERGE_BOT's "marlow"
    scope: it still counts toward `blocked` (`store.prerequisite_statuses`'s
    rule), and only its title stays hidden."""
    r = _reconcile(client, "other_blocked", token=NARROW_MERGE_BOT,
                   pr_url="https://github.com/acme/widget/pull/114")
    assert r.status_code == 409
    assert r.json()["reason"] == "blocked"
    assert r.json()["prerequisites"] == [{"item": "task_a", "missing": True}]
    assert "Task A" not in r.text


# --- leases -------------------------------------------------------------------


def test_a_merge_releases_another_crews_live_lease_taken_for_the_item(client):
    """The crew binding `_hold_for_write` otherwise enforces (CQ·10) is set
    aside for exactly this one lease."""
    _take_lease("epic_v", "task_a", "session-other", holder_crew="other-crew")
    r = _reconcile(client, "task_a", pr_url="https://github.com/acme/widget/pull/101")
    assert r.status_code == 200
    assert r.json()["state"] == "fixed"
    released = r.json()["lease_released"]
    assert released is not None
    assert released["root_id"] == "epic_v"
    conn = _db()
    row = conn.execute("SELECT holder, holder_crew, release_reason FROM "
                       "issue_leases WHERE taken_for = 'task_a'").fetchone()
    conn.close()
    assert row["holder"] == "session-other"
    assert row["holder_crew"] == "other-crew"
    assert row["release_reason"] == "merged", (
        "the merge ending must stay distinguishable from released/resolved")


def test_the_event_records_the_merge_fields_and_the_released_holder(client):
    _take_lease("epic_v", "task_a", "session-other", holder_crew="other-crew")
    r = _reconcile(client, "task_a", pr_url="https://github.com/acme/widget/pull/101",
                  merge_commit_sha="b" * 40, merged_by="hubot",
                  merged_at="2026-11-02T09:30:00Z")
    assert r.status_code == 200
    conn = _db()
    ev = conn.execute("SELECT note FROM issue_events WHERE item_id = 'task_a'"
                      ).fetchone()
    conn.close()
    note = ev["note"]
    assert "pr_url=https://github.com/acme/widget/pull/101" in note
    assert f"merge_commit_sha={'b' * 40}" in note
    assert "merged_at=2026-11-02T09:30:00Z" in note
    assert "merged_by=hubot" in note
    assert "session-other" in note and "other-crew" in note


def test_a_lease_taken_for_the_epic_itself_refuses(client):
    """`task_a`'s root is `epic_v`; a lease taken FOR the epic fences `task_a`
    without claiming it, and merge-reconcile may only clear a lease taken
    for the item it is closing."""
    _take_lease("epic_v", "epic_v", "session-other", holder_crew="other-crew")
    r = _reconcile(client, "task_a", pr_url="https://github.com/acme/widget/pull/101")
    assert r.status_code == 409
    assert r.json()["reason"] == "held"
    assert r.json()["lease"]["taken_for"] == "epic_v"
    assert _row("task_a")["state"] == "pr-open"
    assert len(_live_leases("epic_v")) == 1


def test_a_lease_taken_for_a_sibling_refuses(client):
    _take_lease("epic_v", "task_b", "session-other", holder_crew="other-crew")
    r = _reconcile(client, "task_a", pr_url="https://github.com/acme/widget/pull/101")
    assert r.status_code == 409
    assert r.json()["reason"] == "held"
    assert r.json()["lease"]["taken_for"] == "task_b"
    assert _row("task_a")["state"] == "pr-open"
    assert len(_live_leases("epic_v")) == 1


def test_an_epic_items_own_lease_on_a_descendant_refuses(client):
    """`epic_pr` is the item being merge-reconciled; the live lease sits on
    `epic_pr_child`, a nested epic beneath it, with its own root distinct
    from `epic_pr`'s own — the DOWNWARD walk `live_conflicts` runs via
    `subtree_ids`, not the ancestor walk the sibling/epic-itself tests
    above already exercise."""
    _take_lease("epic_pr_child", "epic_pr_grandchild", "session-other",
               holder_crew="other-crew")
    r = _reconcile(client, "epic_pr", pr_url="https://github.com/acme/widget/pull/104")
    assert r.status_code == 409
    assert r.json()["reason"] == "held"
    assert r.json()["lease"]["root_id"] == "epic_pr_child"
    assert _row("epic_pr")["state"] == "pr-open"


def test_a_blocking_lease_outside_the_callers_scope_withholds_its_holder(
        client):
    """`_lease_root_visible`, as at every other disclosure site in this
    file (reviewer, PR #360). Only a write that bypassed `_validate_parent`
    could put a leaf under an epic in another product, so the fixture
    makes that write directly: `other`'s own product ("marlow") is the
    narrow token's scope, but the lease blocking it sits on `epic_v`
    ("fennick"), which is not."""
    conn = _db()
    conn.execute(
        "UPDATE issue_items SET parent_id = 'epic_v' WHERE id = 'other'")
    conn.commit()
    conn.close()
    _take_lease("epic_v", "epic_v", "session-other", holder_crew="other-crew")
    r = _reconcile(client, "other", token=NARROW_MERGE_BOT,
                   pr_url="https://github.com/acme/widget/pull/108")
    assert r.status_code == 409
    assert r.json()["reason"] == "held"
    assert "session-other" not in r.text
    assert "lease" not in r.json()
    assert _row("other")["state"] == "pr-open"


def test_a_dead_lease_taken_for_the_item_still_releases(client):
    _take_lease("lone", "lone", "session-gone", holder_crew="other-crew",
               dead=True)
    r = _reconcile(client, "lone", pr_url="https://github.com/acme/widget/pull/106")
    assert r.status_code == 200
    assert r.json()["lease_released"] is not None
    conn = _db()
    row = conn.execute("SELECT release_reason FROM issue_leases "
                       "WHERE taken_for = 'lone'").fetchone()
    conn.close()
    assert row["release_reason"] == "merged"


def test_a_dead_lease_taken_for_a_sibling_does_not_block(client):
    _take_lease("epic_v", "task_b", "session-gone", holder_crew="other-crew",
               dead=True)
    r = _reconcile(client, "task_a", pr_url="https://github.com/acme/widget/pull/101")
    assert r.status_code == 200
    assert r.json()["lease_released"] is None


def test_with_no_lease_the_item_still_resolves(client):
    r = _reconcile(client, "lone", pr_url="https://github.com/acme/widget/pull/106")
    assert r.status_code == 200
    assert r.json()["lease_released"] is None
    assert r.json()["state"] == "fixed"


# --- the capability is unreachable from role --------------------------------


def test_an_ordinary_agent_or_system_role_never_holds_it(client):
    """No role grants `item.merge_reconcile` — it reaches a credential only
    through that entry's own `grants` (identity.py). An ordinary `agent` or
    `system` token, with none of this file's capability tests touching the
    role tables at all, still gets 403 above; this is the table those tests
    rely on."""
    for role in ("agent", "system", "approved_client"):
        assert "item.merge_reconcile" not in identity.ROLE_CAPS.get(
            role, frozenset())


def test_mint_credential_grants_it_and_the_minted_token_works(
        tmp_path, monkeypatch, capsys):
    """`mint_credential.py --grants item.merge_reconcile --withholds <every
    agent-role capability but item.read> --crew bosun` (library-protocol
    §6.9) mints a credential that holds `item.read` and
    `item.merge_reconcile` and nothing else — exercised end to end through
    `mint_credential.main`, the same entry point the command line calls,
    rather than only the validator it shares with every other `--grants`
    capability."""
    import mint_credential

    agents_path = tmp_path / "api-tokens.json"
    monkeypatch.setattr(identity, "TOKENS", agents_path)
    monkeypatch.setenv("LIBRARY_API_TOKENS", str(agents_path))
    # A crew-bound credential now needs a registry row to resolve at all
    # (§2.7 rule 1) — unassigned (no `entity`), so `bosun` narrows exactly
    # as before this change.
    db = tmp_path / "control.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE project_registry (
            id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE,
            entry TEXT NOT NULL, updated_at TEXT NOT NULL,
            updated_by TEXT NOT NULL);
    """)
    conn.execute(
        "INSERT INTO project_registry (slug, entry, updated_at, updated_by) "
        "VALUES (?,?,?,?)",
        ("bosun", json.dumps({"repos": []}), _ts(), "t"))
    conn.commit()
    conn.close()
    monkeypatch.setattr(store, "DB_PATH", db)
    rc = mint_credential.main([
        "--file", "agents", "--name", "merge-reconcile-job",
        "--grants", "item.merge_reconcile",
        "--withholds", ",".join(_WITHHOLD_ALL_BUT_ITEM_READ),
        "--crew", "bosun"])
    out, err = capsys.readouterr()
    assert rc == 0, err
    token = out.strip()

    ident = identity.resolve(f"Bearer {token}")
    assert ident is not None
    assert ident.crew == "bosun"
    assert identity.authorized(ident, "item.merge_reconcile")
    # **THE NARROWING IS THE POINT** (security-reviewer): a mint that
    # dropped `--withholds` would still pass every assertion above, since
    # it also grants the whole `agent` role. Assert the effective set
    # directly, rather than only the one capability the route needs.
    resolved = identity.resolve_capabilities(ident)
    assert resolved.caps == frozenset({"item.read", "item.merge_reconcile"})
    assert not identity.authorized(ident, "item.create")
    assert not identity.authorized(ident, "merge.admit")


# --- /resolve, /release and /reconcile-pr behave as before -------------------


def test_release_is_unaffected(client):
    """A smoke test that the new route and the new `LEASE_MERGED` reason did
    not disturb the existing write paths that share `lease.py` with it."""
    r = client.post("/items/release_smoke/release",
                    json={"owner": "fennick-agent"}, headers=_h(AGENT))
    assert r.status_code == 200
    assert r.json()["state"] == "open"
    assert r.json()["lease_released"]["release_reason"] == "released"


def test_reconcile_pr_is_unaffected(client):
    r = client.post("/items/reconcile_smoke/reconcile-pr",
                    json={"outcome": "closed"}, headers=_h(AGENT))
    assert r.status_code == 200
    assert r.json()["state"] == "open"


def test_resolve_is_unaffected(client):
    r = client.post("/items/resolve_smoke/resolve",
                    json={"resolution": "fixed"}, headers=_h(AGENT))
    assert r.status_code == 200
    assert r.json()["state"] == "fixed"


def test_writes_are_refused_while_the_shadow_is_running(client, monkeypatch):
    monkeypatch.setattr(store, "WRITES_ENABLED", False)
    r = _reconcile(client, "lone", pr_url="https://github.com/acme/widget/pull/106")
    assert r.status_code == 503
