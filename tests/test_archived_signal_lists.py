"""Protocol version 1.1 and archived rows in lists (library/specs/archives-
depository.md §4, Depository slice 4, CQ·278).

Mapped to the plan's slice 4 test list:

- "A 1.0 list leaves an archived row out" -> `test_1_0_excludes_an_archived_row_from_rows_total_and_facets`
- "A 1.0 request with archived=include gets a 400" -> `test_1_0_sending_archived_is_refused_naming_1_1`
- "At 1.1 with include ... the keyset walk crosses the tier boundary" -> `test_1_1_include_shows_the_archived_row_and_the_walk_crosses_the_boundary`
- "An archived row ... carries no dedup_key, no embedded_at, no body and no
  meta, and its other keys equal a live row's" -> `test_archived_row_fields_match_a_live_rows_except_body_meta_dedup_embedded`
- "A header of 1.2 is refused, naming what this build serves" -> `test_1_2_is_refused_naming_what_this_build_serves`
- "EXPLAIN QUERY PLAN on the three-arm list order" -> `test_explain_query_plan_on_the_three_arm_source`

LEFT OUT, per the build instructions: `POST /signals`'s idempotent reply for
an archived row's `dedup_key` — that needs slice 3's dedup lookup (not built
here) and an open decision from the operator (archives-depository.md §6.3).

Built on a REAL migrated `main` and a REAL cold file, the same reason
`test_archives_cold_tier_reads.py` is: the three-arm source depends on
`depository_catalogue`'s real columns and `signals`' real schema, which a
hand-written fixture schema would have to duplicate and could drift from.
Slice 4 never runs the mover (slice 5), so an archived row is seeded
directly into `depository_catalogue`, standing in for one the mover has
already sealed into a volume.
"""
from __future__ import annotations

import datetime as _dt
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app as libapp
import identity
import projects
import protocol
import store

REPO = Path(__file__).resolve().parent.parent

AGENT = "agent-token-fennick"
CUSTOMER_READER = "customer-reader-token-fennick"
READER = "reader-token-wide"

BLACKBOX_PRODUCT = "quill"

REGISTRY = {
    "_meta": {},
    "fennick": {"repos": []},
    "marlow": {"repos": []},
    BLACKBOX_PRODUCT: {"repos": [], "private": True},
}


def _h(version: str = "1"):
    return {"Authorization": f"Bearer {AGENT}", protocol.HEADER: version}


def _headers(token: str, version: str = "1.1"):
    return {"Authorization": f"Bearer {token}", protocol.HEADER: version}


def _ts(**delta):
    return (_dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None)
            - _dt.timedelta(**delta)).isoformat(" ")


def _insert_signal(db_path, sig_id, kind, *, product="fennick", body="body",
                   meta=None, ingested_at=None, dedup_key=None,
                   privacy_class="internal"):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO signals (id, source, kind, actor, ingested_by, "
        "product, refs, body, meta, privacy_class, ingested_at, dedup_key) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (sig_id, "test", kind, "someone", "someone", product,
         json.dumps([]), body, json.dumps(meta or {}), privacy_class,
         ingested_at or _ts(days=1), dedup_key))
    conn.commit()
    conn.close()


def _insert_catalogue_row(db_path, sig_id, kind, *, product="fennick",
                         ingested_at=None, dedup_key=None,
                         privacy_class="internal", volume_id="v1"):
    """A row standing in for one the mover already sealed into a volume —
    the read side's own fixture, since slice 4 never runs the mover."""
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO depository_catalogue (id, source, kind, actor, "
        "ingested_by, product, refs, privacy_class, dedup_key, ingested_at, "
        "volume_id, row_sha256, body_bytes, meta_bytes) VALUES "
        "(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (sig_id, "test", kind, "someone", "someone", product,
         json.dumps([]), privacy_class, dedup_key,
         ingested_at or _ts(days=200), volume_id, "deadbeef", 0, 0))
    conn.commit()
    conn.close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = tmp_path / "library.db"
    cold = tmp_path / "cold.db"
    env_vars = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
               "LIBRARY_DB": str(db)}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(REPO), capture_output=True, text=True, env=env_vars)
    assert result.returncode == 0, result.stderr
    result = subprocess.run(
        [sys.executable, "init_cold.py"], cwd=str(REPO),
        capture_output=True, text=True,
        env={**env_vars, "LIBRARY_COLD_DB": str(cold)})
    assert result.returncode == 0, result.stderr

    tokens = tmp_path / "api-tokens.json"
    tokens.write_text(json.dumps({
        AGENT: {"name": "fennick-agent", "products": ["fennick"]},
        CUSTOMER_READER: {"name": "fennick-customer-reader",
                          "products": ["fennick"], "kind": "customer_reader"},
        READER: {"name": "wide-reader", "products": ["*"], "kind": "reader"},
    }))

    monkeypatch.setattr(store, "DB_PATH", db)
    monkeypatch.setattr(identity, "TOKENS", tokens)
    monkeypatch.setenv("LIBRARY_COLD_DB", str(cold))

    registry = tmp_path / "projects.json"
    registry.write_text(json.dumps(REGISTRY))
    monkeypatch.setattr(projects, "REGISTRY_PATH", registry)
    projects.reload()
    yield db, cold
    projects.reload()


# --- 1.0 never sees an archived row ---------------------------------------


def test_1_0_excludes_an_archived_row_from_rows_total_and_facets(env):
    db, cold = env
    _insert_signal(db, "sig_live", "note")
    _insert_catalogue_row(db, "sig_arch", "note")

    client = TestClient(libapp.app)
    r = client.get("/signals", headers=_h("1"))
    assert r.status_code == 200
    body = r.json()
    assert [s["id"] for s in body["signals"]] == ["sig_live"]
    assert body["total"] == 1
    assert body["count"] == 1
    assert "archived" not in body["signals"][0]

    r = client.get("/signals/facets", headers=_h("1"))
    assert r.status_code == 200
    facets = r.json()
    assert facets["total"] == 1
    assert dict(facets["by_kind"]) == {"note": 1}


def test_1_0_sending_archived_is_refused_naming_1_1(env):
    db, cold = env
    client = TestClient(libapp.app)
    r = client.get("/signals", params={"archived": "include"}, headers=_h("1"))
    assert r.status_code == 400
    body = r.json()
    assert "archived" in body["error"]
    assert "1.1" in body["hint"]

    r = client.get("/signals/facets", params={"archived": "include"}, headers=_h("1"))
    assert r.status_code == 400
    assert "1.1" in r.json()["hint"]


def test_1_1_archived_outside_exclude_include_only_is_refused(env):
    db, cold = env
    client = TestClient(libapp.app)
    r = client.get("/signals", params={"archived": "bogus"}, headers=_h("1.1"))
    assert r.status_code == 400
    body = r.json()
    assert "archived" in body["error"]
    assert body["archived"] == "bogus"
    assert body["supported"] == ["exclude", "include", "only"]

    r = client.get("/signals/facets", params={"archived": "bogus"}, headers=_h("1.1"))
    assert r.status_code == 400
    body = r.json()
    assert "archived" in body["error"]
    assert body["archived"] == "bogus"
    assert body["supported"] == ["exclude", "include", "only"]


# --- 1.1 serves archived rows on request -----------------------------------


def test_1_1_include_shows_the_archived_row_and_the_walk_crosses_the_boundary(env):
    db, cold = env
    # Newest to oldest: two live rows, then two archived rows, then one more
    # live row — so a 2-per-page keyset walk crosses from the live tier into
    # the catalogue tier mid-walk and back out again.
    _insert_signal(db, "sig_live_1", "note", ingested_at=_ts(days=1))
    _insert_signal(db, "sig_live_2", "note", ingested_at=_ts(days=2))
    _insert_catalogue_row(db, "sig_arch_1", "note", ingested_at=_ts(days=3))
    _insert_catalogue_row(db, "sig_arch_2", "note", ingested_at=_ts(days=4))
    _insert_signal(db, "sig_live_3", "note", ingested_at=_ts(days=5))

    client = TestClient(libapp.app)
    r = client.get("/signals", params={"archived": "include"}, headers=_h("1.1"))
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 5
    by_id = {s["id"]: s for s in body["signals"]}
    assert by_id["sig_arch_1"]["archived"] is True
    assert "body" not in by_id["sig_arch_1"]
    assert by_id["sig_live_1"]["archived"] is False
    assert by_id["sig_live_1"]["body"] == "body"

    # The keyset walk, two rows per page, through every tier boundary.
    seen = []
    cursor = None
    for _ in range(10):
        params = {"archived": "include", "limit": 2}
        if cursor:
            params["cursor"] = cursor
        r = client.get("/signals", params=params, headers=_h("1.1"))
        assert r.status_code == 200
        page = r.json()
        seen += [s["id"] for s in page["signals"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert sorted(seen) == sorted(
        ["sig_live_1", "sig_live_2", "sig_arch_1", "sig_arch_2", "sig_live_3"])
    assert len(seen) == len(set(seen)), "the walk repeated a row"


def test_1_1_every_row_carries_an_explicit_archived_flag(env):
    db, cold = env
    _insert_signal(db, "sig_live", "note")
    _insert_catalogue_row(db, "sig_arch", "note")

    client = TestClient(libapp.app)
    r = client.get("/signals", params={"archived": "include"}, headers=_h("1.1"))
    assert r.status_code == 200
    by_id = {s["id"]: s for s in r.json()["signals"]}
    assert by_id["sig_live"]["archived"] is False
    assert by_id["sig_arch"]["archived"] is True


def test_archived_row_fields_match_a_live_rows_except_body_meta_dedup_embedded(env):
    db, cold = env
    at = _ts(days=1)
    _insert_signal(db, "sig_live", "note", ingested_at=at)
    _insert_catalogue_row(db, "sig_arch", "note", ingested_at=at)

    client = TestClient(libapp.app)
    r = client.get("/signals", params={"archived": "include"}, headers=_h("1.1"))
    assert r.status_code == 200
    by_id = {s["id"]: s for s in r.json()["signals"]}
    live, archived = by_id["sig_live"], by_id["sig_arch"]

    for key in ("dedup_key", "embedded_at", "body", "meta"):
        assert key not in archived
    assert "dedup_key" not in live
    assert "embedded_at" not in live

    # Every key the archived row carries, a live row carries too — the
    # catalogue adds nothing of its own to the response shape.
    assert set(archived) <= set(live)
    for key in set(archived) - {"id", "archived"}:
        assert live[key] == archived[key], key


def test_1_1_only_shows_just_the_archived_row(env):
    db, cold = env
    _insert_signal(db, "sig_live", "note")
    _insert_catalogue_row(db, "sig_arch", "note")

    client = TestClient(libapp.app)
    r = client.get("/signals", params={"archived": "only"}, headers=_h("1.1"))
    assert r.status_code == 200
    body = r.json()
    assert [s["id"] for s in body["signals"]] == ["sig_arch"]
    assert body["total"] == 1

    r = client.get("/signals/facets", params={"archived": "only"}, headers=_h("1.1"))
    assert r.status_code == 200
    assert r.json()["total"] == 1


# --- a live row's key order is untouched by this PR -------------------------


def test_a_live_rows_key_order_matches_main_on_a_non_list_route(env):
    """`GET /signals/{signal_id}` calls `store.signal_dict` with the default
    `archived=None`, exactly as every caller but the two list routes does —
    this pins that shape against `main`'s own key order, literal, since the
    two are expected to still match byte-for-byte."""
    db, cold = env
    _insert_signal(db, "sig_live", "note")

    client = TestClient(libapp.app)
    r = client.get("/signals/sig_live", headers=_h("1.1"))
    assert r.status_code == 200
    assert list(r.json().keys()) == [
        "id", "source", "stream", "kind", "actor", "ingested_by", "product",
        "body", "refs", "meta", "privacy_class", "produced_at", "ingested_at",
    ]
    assert "archived" not in r.json()


def test_an_archived_rows_key_order_omits_body_and_meta_without_reordering(env):
    db, cold = env
    _insert_catalogue_row(db, "sig_arch", "note")

    client = TestClient(libapp.app)
    r = client.get("/signals", params={"archived": "only"}, headers=_h("1.1"))
    assert r.status_code == 200
    assert list(r.json()["signals"][0].keys()) == [
        "id", "source", "stream", "kind", "actor", "ingested_by", "product",
        "refs", "privacy_class", "produced_at", "ingested_at", "archived",
    ]


# --- repo cannot be combined with an archived catalogue read ----------------


def test_repo_with_archived_include_or_only_is_refused(env):
    db, cold = env
    _insert_signal(db, "sig_live", "note", meta={"repo": "convivy/library"})
    _insert_catalogue_row(db, "sig_arch", "note")

    client = TestClient(libapp.app)
    for archived in ("include", "only"):
        r = client.get(
            "/signals",
            params={"repo": "convivy/library", "archived": archived},
            headers=_h("1.1"))
        assert r.status_code == 400
        body = r.json()
        assert "repo" in body["error"]
        assert "archived" in body["error"]
        assert body["repo"] == ["convivy/library"]
        assert body["archived"] == archived

        r = client.get(
            "/signals/facets",
            params={"repo": "convivy/library", "archived": archived},
            headers=_h("1.1"))
        assert r.status_code == 400
        body = r.json()
        assert "repo" in body["error"]
        assert "archived" in body["error"]
        assert body["repo"] == ["convivy/library"]
        assert body["archived"] == archived


def test_repo_with_archived_exclude_is_unchanged(env):
    db, cold = env
    _insert_signal(db, "sig_match", "note", meta={"repo": "convivy/library"})
    _insert_signal(db, "sig_other", "note", meta={"repo": "convivy/other"})
    _insert_catalogue_row(db, "sig_arch", "note")

    client = TestClient(libapp.app)
    r = client.get(
        "/signals", params={"repo": "convivy/library", "archived": "exclude"},
        headers=_h("1.1"))
    assert r.status_code == 200
    assert [s["id"] for s in r.json()["signals"]] == ["sig_match"]

    r = client.get(
        "/signals/facets",
        params={"repo": "convivy/library", "archived": "exclude"},
        headers=_h("1.1"))
    assert r.status_code == 200
    assert r.json()["total"] == 1

    # The default, with no `archived` sent at all, is unaffected too.
    r = client.get("/signals", params={"repo": "convivy/library"},
                   headers=_h("1.1"))
    assert r.status_code == 200
    assert [s["id"] for s in r.json()["signals"]] == ["sig_match"]


# --- the walls hold for an archived row --------------------------------------


def test_archived_row_outside_the_callers_product_is_absent(env):
    db, cold = env
    _insert_signal(db, "sig_live", "note", product="fennick")
    _insert_catalogue_row(db, "sig_arch_other", "note", product="marlow")

    client = TestClient(libapp.app)
    r = client.get("/signals", params={"archived": "include"}, headers=_h("1.1"))
    assert r.status_code == 200
    body = r.json()
    assert "sig_arch_other" not in {s["id"] for s in body["signals"]}
    assert body["total"] == 1

    r = client.get("/signals/facets", params={"archived": "include"},
                   headers=_h("1.1"))
    assert r.status_code == 200
    facets = r.json()
    assert facets["total"] == 1
    assert "marlow" not in facets["products"]


def test_archived_customer_class_row_is_withheld_without_signal_customer(env):
    db, cold = env
    _insert_signal(db, "sig_live", "note")
    _insert_catalogue_row(db, "sig_arch_customer", "note",
                         privacy_class="customer")

    client = TestClient(libapp.app)
    r = client.get("/signals", params={"archived": "include"}, headers=_h("1.1"))
    assert r.status_code == 200
    body = r.json()
    assert "sig_arch_customer" not in {s["id"] for s in body["signals"]}
    assert body["total"] == 1

    r = client.get("/signals/facets", params={"archived": "include"},
                   headers=_h("1.1"))
    assert r.json()["total"] == 1

    # The wall is what withholds it, not some other reason an archived row
    # is invisible: a caller holding `signal.customer` sees it, exactly as a
    # live customer-class row is seen.
    r = client.get("/signals", params={"archived": "include"},
                   headers=_headers(CUSTOMER_READER))
    assert r.status_code == 200
    assert "sig_arch_customer" in {s["id"] for s in r.json()["signals"]}


def test_archived_black_box_products_row_is_withheld_from_a_reader(env):
    db, cold = env
    _insert_signal(db, "sig_live", "note", product="fennick")
    _insert_catalogue_row(db, "sig_arch_blackbox", "note",
                         product=BLACKBOX_PRODUCT)

    client = TestClient(libapp.app)
    r = client.get("/signals", params={"archived": "include"},
                   headers=_headers(READER))
    assert r.status_code == 200
    ids = {s["id"] for s in r.json()["signals"]}
    assert "sig_arch_blackbox" not in ids
    assert "sig_live" in ids

    r = client.get("/signals/facets", params={"archived": "include"},
                   headers=_headers(READER))
    assert r.status_code == 200
    assert BLACKBOX_PRODUCT not in r.json()["products"]


# --- protocol negotiation ---------------------------------------------------


def test_negotiate_accepts_a_bare_major_as_minor_zero():
    version, minor, err = protocol.negotiate("1")
    assert (version, minor, err) == (1, 0, None)


def test_negotiate_accepts_1_1():
    version, minor, err = protocol.negotiate("1.1")
    assert (version, minor, err) == (1, 1, None)


def test_negotiate_accepts_1_2():
    """Library-Protocol 1.2 (library's read-scope slice 1, platform/
    decisions/0107) widened `MINOR[1]` from 1 to 2, so this is now served
    rather than refused."""
    version, minor, err = protocol.negotiate("1.2")
    assert (version, minor, err) == (1, 2, None)


def test_negotiate_accepts_1_3():
    """Library-Protocol 1.3 (`GET /ledger-entries`'s keyset cursor,
    `issue_01M7VDNJ5YCQ9G7M00YTZNSW36`) widened `MINOR[1]` from 2 to 3, so
    this is now served rather than refused."""
    version, minor, err = protocol.negotiate("1.3")
    assert (version, minor, err) == (1, 3, None)


def test_negotiate_accepts_1_4():
    """Library-Protocol 1.4 (the ledger's subscription cap,
    platform/decisions/0109) widened `MINOR[1]` from 3 to 4, so this is now
    served rather than refused."""
    version, minor, err = protocol.negotiate("1.4")
    assert (version, minor, err) == (1, 4, None)


def test_negotiate_accepts_1_5():
    """Library-Protocol 1.5 (the policy record's extra read directories,
    issue_01M8CHFBYSAKS1VCXMG600EBF7) widened `MINOR[1]` from 4 to 5, so
    this is now served rather than refused."""
    version, minor, err = protocol.negotiate("1.5")
    assert (version, minor, err) == (1, 5, None)


def test_1_6_is_refused_naming_what_this_build_serves():
    version, minor, err = protocol.negotiate("1.6")
    assert version is None
    assert minor is None
    assert "1.6" in err["error"]
    assert err["supported"] == [1]
    assert err["minor"] == {"1": 5}


def test_1_2_header_is_accepted_over_the_app(env):
    client = TestClient(libapp.app)
    r = client.get("/signals", headers=_h("1.2"))
    assert r.status_code == 200


def test_1_6_header_is_refused_over_the_app(env):
    client = TestClient(libapp.app)
    r = client.get("/signals", headers=_h("1.6"))
    assert r.status_code == 400
    assert "1.6" in r.json()["error"]


def test_health_reports_protocol_minor():
    client = TestClient(libapp.app)
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["protocol"]["minor"] == {"1": 5}
    assert r.json()["protocol"]["current"] == 1
    assert r.json()["protocol"]["supported"] == [1]


# --- the three-arm query plan ----------------------------------------------


def test_explain_query_plan_on_the_three_arm_source(env, capsys):
    db, cold = env
    conn = sqlite3.connect(db)
    conn.execute("ATTACH DATABASE ? AS cold", (str(cold),))
    source = store.signals_source(include_archived=True)
    rows = conn.execute(
        f"EXPLAIN QUERY PLAN SELECT * FROM {source} AS signals WHERE 1 = 1 "
        f"ORDER BY ingested_at DESC, id LIMIT 50 OFFSET 0").fetchall()
    conn.close()
    plan = "\n".join(str(tuple(r)) for r in rows)
    with capsys.disabled():
        print("\n--- EXPLAIN QUERY PLAN, three-arm list order ---")
        print(plan)
        print("--- end plan ---\n")
    assert rows, "the query produced no plan at all"
