"""The `reader` credential kind (library epic E46, issue_01M7EA621HHHRG8PJ10G798FXF):
exactly `item.read`, `course.read`, `signal.read` and `reference.read`,
reading the three vaults and writing nothing, with no record of a
black-box crew.

**Three claims, three sections below.** The first mints a reader through
`mint_credential.py` and shows it reading a real item (with its comments), a
real Course, a real signal and a real Reference Room document, through each
vault's list route and its single-record route. The second sweeps every
route this app defines — contract §2.9's closed allow-list — and shows a
reader refused 403 `reader-route` on each route outside it, GET included,
with every vault left exactly as seeded, while every listed route still
answers something else. The third registers `quill` as a project the
registry marks private — a black box by ADR-0043's other declaration path,
already proven for signals and ledgers in `test_black_box_vault_absence.py`
— and shows a wildcard-scoped reader's lists, counts, facets and search
results carry no trace of it, a direct read answers the same 404 an
invented id gets, an alias that resolves to a self-registered black-box
crew is excluded the same way, and the reader is refused outright while the
registry cannot be read.

**Rows for `quill` are seeded directly, bypassing the HTTP routes that would
refuse them**, the same reason `test_handoff_privacy.py` seeds a private
product's handoff directly: `POST /signals` already refuses a black-box
product's write (ADR-0043 clause 7), so a test proving a READER's read-side
wall needs a row that already exists — the shape one written before its
project was marked private, or by a path this service does not itself
gate, would take. `POST /items` and `POST /courses` carry no black-box
check of their own (only `/signals` and the ledger routes do; see `app.py`'s
own comment beside `create_signal`), so `quill`'s item and Course are
seeded through the ordinary routes, as an ordinary caller's would be.
"""
from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app as libapp
import identity
import mint_credential
import projects
import protocol
import reference
import store

REPO = Path(__file__).resolve().parent.parent

WIDE = "agent-token-wide"

ORDINARY = "fennick"
BLACKBOX = "quill"

REGISTRY = {"_meta": {}, ORDINARY: {"repos": []},
           BLACKBOX: {"repos": [], "private": True}}


def _h(token):
    return {"Authorization": f"Bearer {token}",
            protocol.HEADER: str(protocol.CURRENT)}


@pytest.fixture
def client(tmp_path, monkeypatch, vector_index):
    db = tmp_path / "control.db"
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=REPO, capture_output=True, text=True,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "LIBRARY_DB": str(db)})
    assert result.returncode == 0, result.stderr

    index = tmp_path / "index.db"
    iconn = sqlite3.connect(index)
    iconn.executescript("""
        CREATE TABLE docs (
            id TEXT PRIMARY KEY, source_ref TEXT, kind TEXT, project TEXT,
            title TEXT, status TEXT, topics TEXT, audience TEXT,
            applies_to TEXT, last_reviewed TEXT, updated_at TEXT, body TEXT,
            body_hash TEXT);
        CREATE VIRTUAL TABLE docs_fts USING fts5(
            id, title, body, topics, content='docs', content_rowid='rowid');
    """)
    iconn.execute(
        "INSERT INTO docs (id, source_ref, kind, project, title, status, "
        "topics, audience, applies_to, body, body_hash, last_reviewed, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (f"{ORDINARY}/specs/plan", f"{ORDINARY}/specs/plan.md", "spec", ORDINARY,
         "the ordinary plan", "current", "[]", "[]", '["shared/marker.py"]',
         "this document carries the wrenfield marker", "deadbeef",
         "2026-08-01", "2026-08-02"))
    iconn.execute(
        "INSERT INTO docs (id, source_ref, kind, project, title, status, "
        "topics, audience, applies_to, body, body_hash, last_reviewed, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (f"{BLACKBOX}/specs/plan", f"{BLACKBOX}/specs/plan.md", "spec", BLACKBOX,
         "the black-box plan", "current", '["quonsetbray-topic"]', "[]",
         '["shared/marker.py"]',
         "this document carries the quonsetbray marker", "deadbeef",
         "2026-08-01", "2026-08-02"))
    iconn.execute("INSERT INTO docs_fts(rowid, id, title, body, topics) "
                 "SELECT rowid, id, title, body, topics FROM docs")
    iconn.commit()
    iconn.close()

    tokens = tmp_path / "api-tokens.json"
    tokens.write_text(json.dumps({
        WIDE: {"name": "wide-agent", "products": ["*"]},
    }))
    tokens.chmod(0o600)

    registry = tmp_path / "projects.json"
    registry.write_text(json.dumps(REGISTRY))
    monkeypatch.setattr(projects, "REGISTRY_PATH", registry)
    projects.reload()

    vector_index(db)
    monkeypatch.setattr(store, "DB_PATH", db)
    # Never the real `~/.orient-control/control.db` — `_refuse_orients_path`
    # resolves this path on every cold-tier attach, and this suite's own
    # database must not be compared against whatever sits on the machine
    # running it.
    monkeypatch.setattr(store, "ORIENT_DB_DEFAULT", tmp_path / "not-orient.db")
    monkeypatch.setattr(reference, "INDEX_DB", index)
    monkeypatch.setattr(identity, "TOKENS", tokens)
    monkeypatch.setattr(identity, "CLIENT_TOKENS", tmp_path / "absent-client-tokens.json")
    monkeypatch.setattr(store, "WRITES_ENABLED", True)

    # The reader credential itself, minted through the real command rather
    # than hand-written into the token file.
    token = mint_credential.mint(
        file="agents", name="a-reader", products=["*"], kind="reader",
        holds_reserved=None, withholds=[], grants=[], replace=False,
        tokens_file=str(tokens))

    tc = TestClient(libapp.app)
    tc.reader_token = token
    yield tc
    projects.reload()


def _reader(client):
    return _h(client.reader_token)


# =============================================================================
# Section 1 — a reader reads the three vaults
# =============================================================================


def _seed_item(client, *, product=ORDINARY, body="an ordinary item"):
    r = client.post(
        "/items", json={"product": product, "title": "the item",
                        "body": body, "severity": "medium"},
        headers=_h(WIDE))
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _seed_comment(client, item_id, *, body="a comment on the item"):
    r = client.post(f"/items/{item_id}/comments",
                    json={"actor": "wide-agent", "kind": "note", "body": body},
                    headers=_h(WIDE))
    assert r.status_code == 201, r.text
    return r.json()


def _seed_course(client, *, product=ORDINARY):
    r = client.post("/courses", json={"product": product, "title": "the plan"},
                    headers=_h(WIDE))
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _seed_epic(client, *, product=ORDINARY, body="an epic"):
    r = client.post(
        "/items", json={"product": product, "title": "the epic",
                        "body": body, "severity": "medium", "type": "epic"},
        headers=_h(WIDE))
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _seed_signal_through_route(client, *, product=ORDINARY, body="an ordinary signal"):
    r = client.post(
        "/signals", json={"source": "test", "kind": "note", "actor": "test",
                          "product": product, "body": body},
        headers=_h(WIDE))
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_a_reader_reads_an_item_with_its_comments_through_list_and_single_routes(
        client):
    item_id = _seed_item(client)
    _seed_comment(client, item_id)

    listed = client.get("/items", headers=_reader(client))
    assert listed.status_code == 200
    assert item_id in {i["id"] for i in listed.json()["items"]}

    single = client.get(f"/items/{item_id}", headers=_reader(client))
    assert single.status_code == 200
    body = single.json()
    assert body["id"] == item_id
    assert len(body["comments"]) == 1
    assert body["comments"][0]["body"] == "a comment on the item"


def test_a_reader_reads_a_course_through_list_and_single_routes(client):
    course_id = _seed_course(client)

    listed = client.get("/courses", headers=_reader(client))
    assert listed.status_code == 200
    assert course_id in {c["id"] for c in listed.json()["courses"]}

    single = client.get(f"/courses/{course_id}", headers=_reader(client))
    assert single.status_code == 200
    assert single.json()["id"] == course_id


def test_a_reader_reads_a_signal_through_list_and_single_routes(client):
    signal_id = _seed_signal_through_route(client)

    listed = client.get("/signals", headers=_reader(client))
    assert listed.status_code == 200
    assert signal_id in {s["id"] for s in listed.json()["signals"]}

    single = client.get(f"/signals/{signal_id}", headers=_reader(client))
    assert single.status_code == 200
    assert single.json()["id"] == signal_id


def test_a_reader_reads_a_reference_document_through_list_and_single_routes(client):
    doc_id = f"{ORDINARY}/specs/plan"

    listed = client.get("/reference/documents", params={"project": ORDINARY},
                        headers=_reader(client))
    assert listed.status_code == 200
    assert doc_id in {d["id"] for d in listed.json()["documents"]}

    single = client.get(f"/reference/documents/{doc_id}", headers=_reader(client))
    assert single.status_code == 200
    assert single.json()["id"] == doc_id


# =============================================================================
# Section 2 — a reader reaches only its listed routes, and changes nothing
# =============================================================================


def _all_routes():
    """Every (method, path) this app defines, GET included — walked from
    `app.routes` rather than hand-copied, matching `test_library_card_
    credential.py`'s and `test_review_record_writer_role.py`'s own sweeps,
    so a route added next month is swept automatically. `HEAD` and
    `OPTIONS` are Starlette's own automatic additions to a `GET` route,
    never ones anyone registered, so they are excluded the way they
    always were (`_all_write_routes`, this test module's own predecessor)."""
    out = []
    for r in libapp.app.routes:
        methods = getattr(r, "methods", None)
        if not methods or not hasattr(r, "endpoint"):
            continue
        if getattr(r.endpoint, "__module__", "") != libapp.__name__:
            continue
        for method in sorted(methods):
            if method in ("HEAD", "OPTIONS"):
                continue
            out.append((method, r.path))
    return sorted(set(out))


def _fill_path(path_template: str, *, item_id: str, course_id: str) -> str:
    path = path_template.replace("{item_id}", item_id)
    path = path.replace("{course_id}", course_id)
    path = re.sub(r"\{[^}]+\}", "nope", path)
    return path


def _vault_counts(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return {
            "items": conn.execute("SELECT COUNT(*) FROM issue_items").fetchone()[0],
            "comments": conn.execute("SELECT COUNT(*) FROM issue_comments").fetchone()[0],
            "courses": conn.execute("SELECT COUNT(*) FROM courses").fetchone()[0],
            "signals": conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0],
        }
    finally:
        conn.close()


def test_a_reader_is_refused_reader_route_on_every_route_outside_the_list_and_changes_nothing(
        client):
    """**`item_id`/`course_id` NAME REAL, SEEDED ROWS, NEVER A LITERAL
    `"nope"`**, so the two listed routes that read one (`GET /items/
    {item_id}`, `GET /courses/{course_id}`) exercise their ordinary 200
    rather than a resource-not-found 404 that would look like a wall
    refusal too. Every other path parameter is still a literal `"nope"` —
    no listed route besides those two reads one at all.

    The three `POST /people*` routes that used to be exempted here,
    answering every non-qualifying caller the identical 404 regardless of
    capability, are swept like any other unlisted route now: the route
    wall refuses before their handler runs at all, so that 404 — and the
    exemption for it — no longer applies.
    """
    item_id = _seed_item(client)
    course_id = _seed_course(client)
    before = _vault_counts(store.DB_PATH)

    routes = _all_routes()
    assert len(routes) > 50  # sanity: the sweep is not accidentally empty
    failures = []
    for method, path_template in routes:
        path = _fill_path(path_template, item_id=item_id, course_id=course_id)
        r = client.request(method, path, headers=_reader(client), json={})
        is_reader_route_refusal = (
            r.status_code == 403 and r.json().get("error") == "reader-route")
        listed = (method, path_template) in libapp.READER_ROUTES
        if listed and is_reader_route_refusal:
            failures.append(f"{method} {path}: listed route answered reader-route")
        if not listed and not is_reader_route_refusal:
            failures.append(
                f"{method} {path}: expected 403 reader-route, got "
                f"{r.status_code} {r.text[:200]}")
    assert not failures, "\n".join(failures)

    after = _vault_counts(store.DB_PATH)
    assert after == before


def test_a_reader_gets_the_same_health_answer_a_caller_with_no_credential_gets(
        client):
    anonymous = client.get("/health")
    with_reader = client.get("/health", headers=_reader(client))
    assert anonymous.status_code == 200
    assert with_reader.status_code == 200
    assert with_reader.json().get("commit") == anonymous.json().get("commit")


def test_a_reader_is_refused_reader_route_on_get_search_and_corrections_queues(
        client):
    r = client.get("/search", params={"q": "anything"}, headers=_reader(client))
    assert r.status_code == 403
    assert r.json()["error"] == "reader-route"

    r = client.get("/corrections-queues", headers=_reader(client))
    assert r.status_code == 403
    assert r.json()["error"] == "reader-route"


def test_a_route_added_to_the_app_after_it_is_built_is_still_refused_to_a_reader(
        client):
    """The allow-list is closed by construction: a route this test adds to
    `app.routes` itself, never named in `READER_ROUTES`, is refused the
    same as any other unlisted route — proving the wall checks the actual
    matched route rather than a hand-maintained copy of it that a new
    route could simply not appear in."""
    async def _unlisted_test_endpoint():
        return {"ok": True}

    before_routes = len(libapp.app.router.routes)
    libapp.app.get("/test-only/not-a-reader-route")(_unlisted_test_endpoint)
    try:
        r = client.get("/test-only/not-a-reader-route", headers=_reader(client))
        assert r.status_code == 403
        assert r.json()["error"] == "reader-route"

        # An ordinary credential reaches it fine — the wall is a reader's alone.
        r = client.get("/test-only/not-a-reader-route", headers=_h(WIDE))
        assert r.status_code == 200
    finally:
        del libapp.app.router.routes[before_routes:]


def test_every_other_kinds_answer_on_get_search_and_get_leases_is_unaffected(
        client):
    r = client.get("/search", params={"q": "anything"}, headers=_h(WIDE))
    assert r.status_code == 200

    r = client.get("/leases", headers=_h(WIDE))
    assert r.status_code == 200


# =============================================================================
# Section 3 — a reader sees no black-box crew, and a wildcard scope means
# "every product outside the black-box set"
# =============================================================================


def _seed_blackbox_item_and_course(client):
    item_id = _seed_item(client, product=BLACKBOX, body="the black-box item")
    course_id = _seed_course(client, product=BLACKBOX)
    return item_id, course_id


def _seed_blackbox_signal(client):
    """Bypasses `POST /signals`, which already refuses `quill` — see the
    module docstring."""
    row = {
        "id": "sig_quill_seed", "source": "seed", "kind": "note", "actor": "seed",
        "ingested_by": "seed", "product": BLACKBOX, "stream": None,
        "body": "the black-box signal", "refs": "{}", "meta": "{}",
        "privacy_class": "internal", "dedup_key": None, "produced_at": None,
        "acting_human": None,
    }
    status, out = store.insert_signal(row, lambda ex: False)
    assert status == 201
    return out["id"]


def test_a_black_box_items_course_signal_and_document_are_absent_from_a_readers_lists_and_counts(
        client):
    item_id, course_id = _seed_blackbox_item_and_course(client)
    signal_id = _seed_blackbox_signal(client)
    doc_id = f"{BLACKBOX}/specs/plan"

    items = client.get("/items", headers=_reader(client)).json()
    assert item_id not in {i["id"] for i in items["items"]}

    courses = client.get("/courses", headers=_reader(client)).json()
    assert course_id not in {c["id"] for c in courses["courses"]}

    signals = client.get("/signals", headers=_reader(client)).json()
    assert signal_id not in {s["id"] for s in signals["signals"]}
    # Not in the COUNT either — a disclosure through `total`/`count` would
    # be the same leak as listing the row itself (see `_customer_wall`'s
    # own reasoning, which this wall follows).
    assert signals["total"] == 0

    facets = client.get("/signals/facets", headers=_reader(client)).json()
    assert BLACKBOX not in facets["products"]
    assert facets["total"] == 0

    docs = client.get("/reference/documents", params={"project": BLACKBOX},
                      headers=_reader(client)).json()
    assert doc_id not in {d["id"] for d in docs["documents"]}
    assert docs["total"] == 0


def test_a_black_box_signal_and_document_are_absent_from_a_readers_search_results(
        client):
    _seed_blackbox_item_and_course(client)
    _seed_blackbox_signal(client)

    sig_search = client.get(
        "/signals/search", params={"q": "the black-box signal"},
        headers=_reader(client)).json()
    assert sig_search["signals"] == []

    doc_search = client.get(
        "/reference/search", params={"q": "quonsetbray"},
        headers=_reader(client)).json()
    assert doc_search["count"] == 0


def test_a_black_box_document_stays_hidden_from_a_reader_under_applies_to(
        client):
    """`applies_to=marker.py` matches BOTH the ordinary and the black-box
    plan's own path — the wall has to exclude the black-box one even though
    the filter alone would have included it."""
    listed = client.get("/reference/documents",
                        params={"applies_to": "marker.py"},
                        headers=_reader(client)).json()
    ids = {d["id"] for d in listed["documents"]}
    assert f"{ORDINARY}/specs/plan" in ids
    assert f"{BLACKBOX}/specs/plan" not in ids

    searched = client.get(
        "/reference/search",
        params={"q": "wrenfield OR quonsetbray", "applies_to": "marker.py"},
        headers=_reader(client)).json()
    search_ids = {d["id"] for d in searched["documents"]}
    assert f"{ORDINARY}/specs/plan" in search_ids
    assert f"{BLACKBOX}/specs/plan" not in search_ids


def test_a_black_box_projects_topic_stays_hidden_from_a_reader_under_project(
        client):
    """`project=quill` narrows `GET /reference/topics` to the black-box
    plan's own topic — visible to the wide-scoped agent, which carries no
    black-box wall, and hidden from a reader under the same filter."""
    wide = client.get("/reference/topics", params={"project": BLACKBOX},
                      headers=_h(WIDE)).json()
    assert {t["topic"] for t in wide["topics"]} == {"quonsetbray-topic"}

    reader = client.get("/reference/topics", params={"project": BLACKBOX},
                        headers=_reader(client)).json()
    assert reader["topics"] == []


def test_a_direct_read_of_a_black_box_row_answers_the_same_404_an_invented_id_gets(
        client):
    item_id, course_id = _seed_blackbox_item_and_course(client)
    signal_id = _seed_blackbox_signal(client)
    doc_id = f"{BLACKBOX}/specs/plan"

    invented_404 = client.get("/items/nope", headers=_reader(client)).status_code
    assert invented_404 == 404
    assert client.get(f"/items/{item_id}", headers=_reader(client)).status_code == 404
    assert client.get(f"/courses/{course_id}",
                      headers=_reader(client)).status_code == 404
    assert client.get(f"/signals/{signal_id}",
                      headers=_reader(client)).status_code == 404
    assert client.get(f"/reference/documents/{doc_id}",
                      headers=_reader(client)).status_code == 404


def test_a_black_box_crews_entry_in_a_superseded_course_reads_as_missing(client):
    """Security-reviewer round 1 on PR #378, the entries leg: `get_course`'s
    black-box check only ever looked at the Course row's own `product`,
    never at an entry's — so an epic that moved to a black-box crew stayed
    fully disclosed inside a Course still visible to the reader.
    `_leave_course` only strips an epic from the LIVE Course of its old
    product, so a superseded Course (still readable; `get_course` applies
    no status filter) keeps a now-black-box entry forever.
    """
    epic = client.post(
        "/items", json={"product": ORDINARY, "title": "an epic",
                        "body": "the epic's own body, which must not reach "
                                "a reader once the epic is black-box",
                        "severity": "medium", "type": "epic"},
        headers=_h(WIDE))
    assert epic.status_code == 201, epic.text
    epic_id = epic.json()["id"]

    course = client.post(
        "/courses", json={"product": ORDINARY, "title": "the plan",
                          "entries": [epic_id]},
        headers=_h(WIDE))
    assert course.status_code == 201, course.text
    course_id = course.json()["id"]

    superseded = client.post(f"/courses/{course_id}/supersede", json={},
                             headers=_h(WIDE))
    assert superseded.status_code == 200, superseded.text

    moved = client.post(f"/items/{epic_id}/product",
                        json={"product": BLACKBOX}, headers=_h(WIDE))
    assert moved.status_code == 200, moved.text

    r = client.get(f"/courses/{course_id}", headers=_reader(client))
    assert r.status_code == 200, r.text
    # Still visible — the Course's OWN product (ORDINARY) is not black-box —
    # but its entry must read exactly as an out-of-scope one does today:
    # `missing`, never the epic's body.
    assert r.json()["items"] == [{"id": epic_id, "missing": True}]


def test_a_black_box_crews_waypoint_member_in_a_live_course_reads_as_missing(
        client):
    """Security-reviewer round 1 on PR #378, the waypoint leg: `_do_move_
    product` never touches `courses.waypoints`, so a work item named as a
    synthetic waypoint member keeps that membership after it moves to a
    black-box crew, with no supersede step needed."""
    member = client.post(
        "/items", json={"product": ORDINARY, "title": "a waypoint member",
                        "body": "the member's own body", "severity": "medium"},
        headers=_h(WIDE))
    assert member.status_code == 201, member.text
    member_id = member.json()["id"]

    course_id = _seed_course(client)
    added = client.post(f"/courses/{course_id}/waypoints",
                        json={"members": [member_id]}, headers=_h(WIDE))
    assert added.status_code == 201, added.text

    moved = client.post(f"/items/{member_id}/product",
                        json={"product": BLACKBOX}, headers=_h(WIDE))
    assert moved.status_code == 200, moved.text

    r = client.get(f"/courses/{course_id}", headers=_reader(client))
    assert r.status_code == 200, r.text
    progress = r.json()["waypoint_progress"]
    assert len(progress) == 1
    # `missing`, never the member's current state — a direct `GET /items/
    # {member_id}` already 404s for this reader; the waypoint report must
    # not say more than that.
    assert progress[0]["members"] == [{"id": member_id, "missing": True}]
    assert progress[0]["missing"] == 1
    assert progress[0]["by_state"] == {}


def test_a_black_box_crews_prerequisite_reads_as_missing_on_list_and_single_item(
        client):
    """Reviewer and security-reviewer round 2 on PR #378: `store.
    prerequisite_status(es)` decided between a referenced item's title and
    state and `missing` on the caller's `in_scope` alone, with no
    black-box check — and a prerequisite is deliberately cross-product
    (`_validate_prerequisites` enforces only `in_scope`, never
    same-product), so a visible item naming a black-box crew's item as a
    prerequisite disclosed that item's title and state on `GET /items` and
    `GET /items/{item_id}`, where a direct `GET /items/{that_id}` already
    404s for this reader.
    """
    blackbox_item_id = _seed_item(client, product=BLACKBOX,
                                  body="the black-box prerequisite")
    visible = client.post(
        "/items", json={"product": ORDINARY, "title": "the visible item",
                        "body": "an ordinary item", "severity": "medium",
                        "prerequisites": [{"item": blackbox_item_id}]},
        headers=_h(WIDE))
    assert visible.status_code == 201, visible.text
    item_id = visible.json()["id"]

    listed = client.get("/items", headers=_reader(client)).json()
    seen = next(i for i in listed["items"] if i["id"] == item_id)
    assert seen["prerequisites"] == [{"item": blackbox_item_id, "missing": True}]

    single = client.get(f"/items/{item_id}", headers=_reader(client)).json()
    assert single["prerequisites"] == [{"item": blackbox_item_id, "missing": True}]


def test_a_black_box_crews_prerequisite_reads_as_missing_on_a_course_item(client):
    """The same leak, through `GET /courses/{course_id}`'s own batched
    `prerequisite_statuses` call over the Course's entries."""
    blackbox_item_id = _seed_item(client, product=BLACKBOX,
                                  body="the black-box prerequisite")
    epic = client.post(
        "/items", json={"product": ORDINARY, "title": "an epic",
                        "body": "the epic's own body", "severity": "medium",
                        "type": "epic",
                        "prerequisites": [{"item": blackbox_item_id}]},
        headers=_h(WIDE))
    assert epic.status_code == 201, epic.text
    epic_id = epic.json()["id"]

    course = client.post(
        "/courses", json={"product": ORDINARY, "title": "the plan",
                          "entries": [epic_id]},
        headers=_h(WIDE))
    assert course.status_code == 201, course.text
    course_id = course.json()["id"]

    r = client.get(f"/courses/{course_id}", headers=_reader(client))
    assert r.status_code == 200, r.text
    rendered = next(i for i in r.json()["items"] if i["id"] == epic_id)
    assert rendered["prerequisites"] == [{"item": blackbox_item_id, "missing": True}]


def test_a_black_box_crews_item_related_to_a_visible_epic_is_absent_from_related_items(
        client):
    """Reviewer and security-reviewer round 2 on PR #378: `store.
    related_items_for_epic` filtered only by `_scope_clause`, never the
    reader's black-box wall — an epic relation is deliberately
    cross-product (`get_epic_for_relation`'s own comment), unlike a
    `parent_id` child, so a black-box crew's item related to a visible
    epic reached a reader in full through `GET /items/{item_id}`'s
    `related_items` field.
    """
    epic_id = _seed_epic(client)
    blackbox_item_id = _seed_item(client, product=BLACKBOX,
                                  body="the black-box related item")
    related = client.post(f"/items/{blackbox_item_id}/epic-relations",
                          json={"epic_id": epic_id}, headers=_h(WIDE))
    assert related.status_code == 201, related.text

    r = client.get(f"/items/{epic_id}", headers=_reader(client))
    assert r.status_code == 200, r.text
    assert r.json()["related_items"] == []


def test_a_black_box_signal_referencing_a_visible_one_does_not_suppress_it_from_unreferenced_by(
        client):
    """Security-reviewer round 1 on PR #378, the signal leg:
    `_signal_filters`'s `unreferenced_by` subquery applied the scope,
    customer, handoff and post_draft walls to its correlated `ref` side,
    but never the reader's black-box wall — so a black-box crew's signal
    referencing a visible one silently removed the visible signal from an
    "unreferenced" listing, on both `GET /signals` and `GET /signals/
    facets`. `GET /signals/search` carries no `unreferenced_by` filter at
    all (refused as an unknown parameter), so the leak does not reach it.
    """
    visible_id = _seed_signal_through_route(client, body="a visible proposal")
    row = {
        "id": "sig_quill_ref", "source": "seed", "kind": "proposal_decision",
        "actor": "seed", "ingested_by": "seed", "product": BLACKBOX,
        "stream": None, "body": "a black-box decision referencing it",
        "refs": json.dumps([visible_id]), "meta": "{}",
        "privacy_class": "internal", "dedup_key": None, "produced_at": None,
        "acting_human": None,
    }
    status, out = store.insert_signal(row, lambda ex: False)
    assert status == 201, out

    listed = client.get(
        "/signals", params={"kind": "note", "unreferenced_by": "proposal_decision"},
        headers=_reader(client)).json()
    assert visible_id in {s["id"] for s in listed["signals"]}
    assert listed["total"] == 1

    facets = client.get(
        "/signals/facets",
        params={"kind": "note", "unreferenced_by": "proposal_decision"},
        headers=_reader(client)).json()
    assert facets["total"] == 1


def test_an_ordinary_crews_content_is_unaffected_by_the_black_box_wall(client):
    """The positive control: the wall excludes `quill` specifically, not
    every row — an ordinary caller's own content still reaches a reader."""
    item_id = _seed_item(client)
    course_id = _seed_course(client)
    signal_id = _seed_signal_through_route(client)

    items = client.get("/items", headers=_reader(client)).json()
    assert item_id in {i["id"] for i in items["items"]}
    assert client.get(f"/items/{item_id}",
                      headers=_reader(client)).status_code == 200

    courses = client.get("/courses", headers=_reader(client)).json()
    assert course_id in {c["id"] for c in courses["courses"]}

    signals = client.get("/signals", headers=_reader(client)).json()
    assert signal_id in {s["id"] for s in signals["signals"]}

    docs = client.get("/reference/documents", params={"project": ORDINARY},
                      headers=_reader(client)).json()
    assert f"{ORDINARY}/specs/plan" in {d["id"] for d in docs["documents"]}


def test_a_black_box_documents_alias_project_is_absent_from_a_readers_reads(
        client, tmp_path, monkeypatch):
    """Contract §2.9's 2026-11 correction: `docs.project` is tested the way
    `create_signal` tests a signal's `product` — the value as written AND
    the slug the registry resolves it to, each casefolded. The first build
    tested it as written only, so a document seeded under an ALIAS of a
    self-registered black-box crew — never the slug itself, and never
    anything the registry's own `private` flag marks — slipped past it.
    `chisel` carries no `private` entry here; only its alias
    `chiselworks` and the self-registration leg of `_black_box_names()`'s
    union (`store.black_box_registration_crews()`) make it one — the same
    leg `test_review_record_routes.py`'s own `fennick` case exercises,
    without an alias standing between the row and the registered name.
    """
    registry = tmp_path / "projects-alias.json"
    registry.write_text(json.dumps(
        {"_meta": {}, ORDINARY: {"repos": []},
         "chisel": {"repos": [], "aliases": ["chiselworks"]}}))
    monkeypatch.setattr(projects, "REGISTRY_PATH", registry)
    projects.reload()

    conn = sqlite3.connect(store.DB_PATH)
    conn.execute(
        "INSERT INTO black_box_registrations "
        "(crew, model, gateway, created_by, created_at, updated_by, updated_at) "
        "VALUES ('chisel', 'gpt-4', 'openai', 'tester', "
        "'2026-10-24T00:00:00Z', 'tester', '2026-10-24T00:00:00Z')")
    conn.commit()
    conn.close()

    doc_id = "chiselworks/specs/plan"
    iconn = sqlite3.connect(reference.INDEX_DB)
    iconn.execute(
        "INSERT INTO docs (id, source_ref, kind, project, title, status, "
        "topics, audience, body, body_hash, last_reviewed, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (doc_id, f"{doc_id}.md", "spec", "chiselworks", "the alias plan",
         "current", "[]", "[]", "a document seeded under an alias spelling",
         "deadbeef", "2026-08-01", "2026-08-02"))
    iconn.execute(
        "INSERT INTO docs_fts(rowid, id, title, body, topics) "
        "SELECT rowid, id, title, body, topics FROM docs WHERE id = ?",
        (doc_id,))
    iconn.commit()
    iconn.close()

    docs = client.get("/reference/documents", params={"project": "chiselworks"},
                      headers=_reader(client)).json()
    assert doc_id not in {d["id"] for d in docs["documents"]}
    assert docs["total"] == 0

    assert client.get(f"/reference/documents/{doc_id}",
                      headers=_reader(client)).status_code == 404


# -----------------------------------------------------------------------------
# An `issue_items`/`courses` row under an alias spelling — round 3 on PR #378
# -----------------------------------------------------------------------------
#
# `_cross_item_in_scope`, `_cross_item_scope_clause` and the inline existence
# checks in `list_items`, `get_item`, `list_courses` and `get_course` all
# tested `issue_items.product`/`courses.product` as written only, on the
# premise that both columns are canonical by construction: `create_item`,
# `create_course` and `_do_move_product` all resolve through `projects.
# resolve()` on every write today. A live-vault check (round 3 on PR #378)
# found 125 of 3,669 `issue_items` rows carrying a product that is not its
# canonical slug — write-time canonicalization closes the gap going forward,
# not for a row written before it existed or carried over by `migrate.py`.
# These tests seed a row the way one of those would read: a raw `UPDATE`
# after an ordinary, scope-passing write, the same technique `test_a_black_
# box_crews_entry_in_a_superseded_course_reads_as_missing` uses to move a row
# to a black-box product without going through a route that would
# re-canonicalize it.


def _register_chiselworks_alias(client, tmp_path, monkeypatch):
    """`chisel` is a self-registered black-box crew (`store.black_box_
    registration_crews()`'s leg of the union, not the registry's `private`
    flag), known to the registry only by its alias `chiselworks` — the same
    setup `test_a_black_box_documents_alias_project_is_absent_from_a_
    readers_reads` uses for `docs.project`."""
    registry = tmp_path / "projects-alias.json"
    registry.write_text(json.dumps(
        {"_meta": {}, ORDINARY: {"repos": []},
         "chisel": {"repos": [], "aliases": ["chiselworks"]}}))
    monkeypatch.setattr(projects, "REGISTRY_PATH", registry)
    projects.reload()

    conn = sqlite3.connect(store.DB_PATH)
    conn.execute(
        "INSERT INTO black_box_registrations "
        "(crew, model, gateway, created_by, created_at, updated_by, updated_at) "
        "VALUES ('chisel', 'gpt-4', 'openai', 'tester', "
        "'2026-10-24T00:00:00Z', 'tester', '2026-10-24T00:00:00Z')")
    conn.commit()
    conn.close()


def _set_product_raw(item_id, product):
    """Writes `product` directly into `issue_items`, bypassing every route
    (and its canonicalization) the way a row written before `create_item`
    resolved through the registry, or carried over by `migrate.py`, would
    already sit in the live vault."""
    conn = sqlite3.connect(store.DB_PATH)
    conn.execute("UPDATE issue_items SET product = ? WHERE id = ?",
                (product, item_id))
    conn.commit()
    conn.close()


def test_a_black_box_crews_item_under_an_alias_product_is_absent_from_a_readers_list_and_single_read(
        client, tmp_path, monkeypatch):
    _register_chiselworks_alias(client, tmp_path, monkeypatch)

    item = client.post(
        "/items", json={"product": ORDINARY, "title": "an aliased item",
                        "body": "must not reach a reader once its row "
                                "carries the alias spelling",
                        "severity": "medium"},
        headers=_h(WIDE))
    assert item.status_code == 201, item.text
    item_id = item.json()["id"]
    _set_product_raw(item_id, "chiselworks")

    listed = client.get("/items", headers=_reader(client)).json()
    assert item_id not in {i["id"] for i in listed["items"]}
    # Not in the total either — the same reason a disclosure through `total`
    # would be the leak `_customer_wall`'s own reasoning already refuses.
    assert listed["total"] == 0

    single = client.get(f"/items/{item_id}", headers=_reader(client))
    assert single.status_code == 404


def test_a_black_box_crews_item_under_an_alias_product_reads_as_a_missing_prerequisite(
        client, tmp_path, monkeypatch):
    _register_chiselworks_alias(client, tmp_path, monkeypatch)

    aliased = client.post(
        "/items", json={"product": ORDINARY, "title": "the aliased prerequisite",
                        "body": "an item whose row will carry the alias "
                                "spelling", "severity": "medium"},
        headers=_h(WIDE))
    assert aliased.status_code == 201, aliased.text
    aliased_id = aliased.json()["id"]
    _set_product_raw(aliased_id, "chiselworks")

    visible = client.post(
        "/items", json={"product": ORDINARY, "title": "the visible item",
                        "body": "an ordinary item", "severity": "medium",
                        "prerequisites": [{"item": aliased_id}]},
        headers=_h(WIDE))
    assert visible.status_code == 201, visible.text
    item_id = visible.json()["id"]

    listed = client.get("/items", headers=_reader(client)).json()
    seen = next(i for i in listed["items"] if i["id"] == item_id)
    assert seen["prerequisites"] == [{"item": aliased_id, "missing": True}]

    single = client.get(f"/items/{item_id}", headers=_reader(client)).json()
    assert single["prerequisites"] == [{"item": aliased_id, "missing": True}]


def test_a_black_box_crews_item_under_an_alias_product_reads_as_missing_in_a_course_entry(
        client, tmp_path, monkeypatch):
    _register_chiselworks_alias(client, tmp_path, monkeypatch)

    epic = client.post(
        "/items", json={"product": ORDINARY, "title": "an aliased epic",
                        "body": "an epic whose row will carry the alias "
                                "spelling", "severity": "medium",
                        "type": "epic"},
        headers=_h(WIDE))
    assert epic.status_code == 201, epic.text
    epic_id = epic.json()["id"]

    course = client.post(
        "/courses", json={"product": ORDINARY, "title": "the plan",
                          "entries": [epic_id]},
        headers=_h(WIDE))
    assert course.status_code == 201, course.text
    course_id = course.json()["id"]

    # The row is moved to the alias spelling only after it already sits in
    # the Course, the same order `test_a_black_box_crews_entry_in_a_
    # superseded_course_reads_as_missing` uses — `_validate_entries` checks
    # an entry's product against the Course's own at write time, so the row
    # must still read ORDINARY when it is added.
    _set_product_raw(epic_id, "chiselworks")

    r = client.get(f"/courses/{course_id}", headers=_reader(client))
    assert r.status_code == 200, r.text
    assert r.json()["items"] == [{"id": epic_id, "missing": True}]


def test_a_black_box_crews_item_under_an_alias_product_is_absent_from_related_items(
        client, tmp_path, monkeypatch):
    _register_chiselworks_alias(client, tmp_path, monkeypatch)

    epic_id = _seed_epic(client)
    aliased = client.post(
        "/items", json={"product": ORDINARY, "title": "the aliased related item",
                        "body": "an item whose row will carry the alias "
                                "spelling", "severity": "medium"},
        headers=_h(WIDE))
    assert aliased.status_code == 201, aliased.text
    aliased_id = aliased.json()["id"]
    _set_product_raw(aliased_id, "chiselworks")

    related = client.post(f"/items/{aliased_id}/epic-relations",
                          json={"epic_id": epic_id}, headers=_h(WIDE))
    assert related.status_code == 201, related.text

    r = client.get(f"/items/{epic_id}", headers=_reader(client))
    assert r.status_code == 200, r.text
    assert r.json()["related_items"] == []


def test_a_reader_is_refused_when_the_registry_cannot_be_read(
        client, tmp_path, monkeypatch):
    """Fails closed: an unreadable registry cannot tell a black-box crew
    from an ordinary one, so a reader's request is refused outright rather
    than served unfiltered."""
    _seed_item(client)
    monkeypatch.setattr(projects, "REGISTRY_PATH", tmp_path / "missing.json")
    projects.reload()

    r = client.get("/items", headers=_reader(client))
    assert r.status_code == 503

    r = client.get("/signals", headers=_reader(client))
    assert r.status_code == 503

    r = client.get("/reference/documents", headers=_reader(client))
    assert r.status_code == 503

    # An ordinary credential is unaffected — the refusal is a `reader`'s
    # alone, not a service-wide outage.
    r = client.get("/items", headers=_h(WIDE))
    assert r.status_code == 200


def test_a_malformed_client_store_refuses_a_reader_the_same_503_as_every_other_kind(
        client, tmp_path):
    """The route wall's own `_identify` call must not turn a broken client
    store into anything but the 503 `unresolvable_credentials` already
    answers: not its own 403 `reader-route`, and not a bare 500 from
    `identity.CredentialStoreError` escaping the middleware before
    `ExceptionMiddleware` ever sees it. Listed and unlisted routes alike,
    and every other kind, get that same answer, unchanged from before this
    wall existed."""
    (tmp_path / "absent-client-tokens.json").write_text(
        json.dumps({"bad": {"name": "x", "grants": ["no.such.cap"]}}))

    r = client.get("/items", headers=_reader(client))  # listed
    assert r.status_code == 503, r.text

    r = client.get("/search", params={"q": "anything"},
                   headers=_reader(client))  # unlisted
    assert r.status_code == 503, r.text

    r = client.get("/items", headers=_h(WIDE))  # a non-reader kind
    assert r.status_code == 503, r.text
