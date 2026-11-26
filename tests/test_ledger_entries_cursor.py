"""`GET /ledger-entries` paging past `MAX_OFFSET` by keyset cursor.

`issue_01M7VDNJ5YCQ9G7M00YTZNSW36`: a day holding more than `MAX_OFFSET`
(10,000) entries has no offset that reaches its tail, the same gap
`tests/test_signal_cursor.py` closed first for `GET /signals`. Served from
Library-Protocol 1.3 (`protocol.MINOR`); below that, `cursor` is refused the
same way any name this route does not read is.
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app as libapp
import identity
import store

REPO = Path(__file__).resolve().parent.parent
AGENT = "agent-token"
NARROW = "narrow-token"


@pytest.fixture
def client(tmp_path, monkeypatch, vector_index):
    db = tmp_path / "ledger.db"
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=REPO, capture_output=True, text=True,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "LIBRARY_DB": str(db)})
    assert result.returncode == 0, result.stderr
    vector_index(db)

    tokens = tmp_path / "api-tokens.json"
    tokens.write_text(json.dumps({
        AGENT: {"name": "an-agent", "products": ["*"]},
        NARROW: {"name": "fennick-only", "products": ["fennick"]}}))
    monkeypatch.setattr(store, "DB_PATH", db)
    monkeypatch.setattr(identity, "TOKENS", tokens)
    monkeypatch.setattr(identity, "CLIENT_TOKENS", tmp_path / "client-tokens.json")
    return TestClient(libapp.app)


def _h(token=AGENT, version="1.3"):
    return {"Library-Protocol": version, "Authorization": f"Bearer {token}"}


def seed(db_path, n, *, same_instant=False, day="2026-11-18",
         product="keel", source="agentctl", products=None):
    """`n` ledger entries, newest (highest `i`) last, on `db_path` directly —
    `report_spend` derives `at` itself and offers no way to pick it, and this
    route's own order and tie-break (`at DESC, id`) is exactly what a keyset
    walk has to be tested against.

    `products` cycles a list across `i` when given, interleaving two products
    in time the way concurrent reporters really would, rather than letting a
    scope filter degenerate into a contiguous slice of the walk.
    """
    conn = sqlite3.connect(db_path)
    for i in range(n):
        at = ("2026-11-18 12:00:00.000000" if same_instant
              else f"2026-11-18 12:00:{i // 60:02d}.{i % 60:06d}")
        row_product = products[i % len(products)] if products else product
        conn.execute(
            "INSERT INTO ledger_entries (id, ledger_id, day, usd_micro, at, "
            " ingested_at, source, product, reported_by) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (f"lde_{i:05d}", "ldg_00", day, 1_000_000, at, at, source,
             row_product, "tester"))
    conn.commit()
    conn.close()


def walk(client, query="", limit=50, headers=None):
    """Page to completion through the cursor, returning every id in order."""
    seen, cursor, pages = [], None, 0
    while True:
        q = f"/ledger-entries?limit={limit}{query}" + (
            f"&cursor={cursor}" if cursor else "")
        body = client.get(q, headers=headers or _h()).json()
        seen += [e["id"] for e in body["entries"]]
        pages += 1
        cursor = body.get("next_cursor")
        if not cursor:
            return seen, pages
        assert pages < 1000, "the walk did not terminate"


# --- the walk crosses the offset ceiling it replaces ------------------------

def test_a_cursor_walk_crosses_the_offset_ceiling_and_reaches_every_row(
        client, monkeypatch):
    """**The failure this exists for.** A real day can hold more than 10,000
    rows; the cap is lowered here rather than seeding that many, because what
    is being tested is that the walk never consults an offset at all."""
    monkeypatch.setattr(libapp, "MAX_OFFSET", 20)
    seed(store.DB_PATH, 120)
    refused = client.get("/ledger-entries?limit=25&offset=25", headers=_h())
    assert refused.status_code == 400, "the offset ceiling is still enforced"
    ids, _ = walk(client, limit=25)
    assert len(ids) == 120, "the cursor walk is bounded by the offset cap"
    assert len(set(ids)) == 120, "the walk repeated a row"
    assert ids == [f"lde_{i:05d}" for i in reversed(range(120))], (
        "newest first, as the listing serves")


def test_rows_sharing_an_instant_are_not_dropped(client):
    """The id half of the key is load-bearing, the same reason it is for
    `GET /signals`: several entries reported inside one second is ordinary,
    and without the id tie-break a page boundary mid-tie would drop every
    tied row but one."""
    seed(store.DB_PATH, 40, same_instant=True)
    ids, _ = walk(client, limit=7)
    assert len(ids) == 40 and len(set(ids)) == 40


# --- concurrency ---------------------------------------------------------

def test_a_row_inserted_mid_walk_does_not_duplicate_or_skip_a_row(client):
    """A row reported while a client pages must not shift what a later page
    returns — the offset-paging failure a keyset walk does not have. The
    cursor names the last row seen; an arrival simply is not in the walk."""
    seed(store.DB_PATH, 30)
    first = client.get("/ledger-entries?limit=10", headers=_h()).json()
    seen = [e["id"] for e in first["entries"]]
    conn = sqlite3.connect(store.DB_PATH)
    conn.execute(
        "INSERT INTO ledger_entries (id, ledger_id, day, usd_micro, at, "
        " ingested_at, source, product, reported_by) VALUES "
        "('lde_99999','ldg_00','2026-11-18',1000000,"
        "'2026-11-18 13:00:00.000000','2026-11-18 13:00:00.000000',"
        "'agentctl','keel','tester')")
    conn.commit()
    conn.close()
    cursor = first["next_cursor"]
    while cursor:
        body = client.get(f"/ledger-entries?limit=10&cursor={cursor}",
                          headers=_h()).json()
        seen += [e["id"] for e in body["entries"]]
        cursor = body.get("next_cursor")
    assert len(seen) == len(set(seen)), "a row was read twice"
    assert "lde_99999" not in seen, (
        "a row written after the walk began joined it")


# --- filters and scope keep working under the cursor ----------------------

def test_the_cursor_respects_the_filter_it_was_taken_under(client):
    """A walk narrowed by `source` stays narrowed — the cursor is a position
    in the listing, not a position in the table."""
    seed(store.DB_PATH, 20, source="agentctl")
    conn = sqlite3.connect(store.DB_PATH)
    for i in range(20, 30):
        conn.execute(
            "INSERT INTO ledger_entries (id, ledger_id, day, usd_micro, at, "
            " ingested_at, source, product, reported_by) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (f"lde_{i:05d}", "ldg_00", "2026-11-18", 1_000_000,
             f"2026-11-18 13:00:{i:02d}.000000",
             f"2026-11-18 13:00:{i:02d}.000000", "app", "keel", "tester"))
    conn.commit()
    conn.close()
    ids, _ = walk(client, query="&source=app", limit=4)
    assert len(ids) == 10
    assert all(int(i.removeprefix("lde_")) >= 20 for i in ids)


def test_a_scoped_credentials_walk_sees_only_its_own_products(client):
    """Scoped in SQL like every other filter on this route — a walk must
    never return a row the caller's scope excludes, interleaved in time with
    rows it does exclude so the scope clause has something to skip over."""
    seed(store.DB_PATH, 120, products=["fennick", "keel"])
    ids, _ = walk(client, headers=_h(NARROW), limit=10)
    assert len(ids) == 60
    assert all(int(i.removeprefix("lde_")) % 2 == 0 for i in ids), (
        "a row from a product outside the credential's scope joined the walk")
    assert ids == [f"lde_{i:05d}" for i in reversed(range(0, 120, 2))]


# --- what the response carries --------------------------------------------

def test_the_last_page_carries_a_null_next_cursor(client):
    seed(store.DB_PATH, 20)
    body = client.get("/ledger-entries?limit=50", headers=_h()).json()
    assert body["truncated"] is False
    assert body["next_cursor"] is None, (
        "a non-null next_cursor on a finished walk is an infinite loop in a "
        "client that trusts it")


def test_an_offset_page_still_offers_the_next_cursor(client):
    """So a caller can switch to the walk at the boundary `MAX_OFFSET` would
    otherwise refuse, without composing a token out of fields it would then
    have to keep composing correctly."""
    seed(store.DB_PATH, 30)
    body = client.get("/ledger-entries?limit=10", headers=_h()).json()
    assert body["next_cursor"]
    assert body["offset"] == 0


def test_a_cursor_page_reports_what_remains_and_no_offset(client):
    seed(store.DB_PATH, 30)
    first = client.get("/ledger-entries?limit=10", headers=_h()).json()
    assert first["total"] == 30
    second = client.get(
        f"/ledger-entries?limit=10&cursor={first['next_cursor']}",
        headers=_h()).json()
    assert second["total"] == 20
    assert "offset" not in second, "a cursor page reports no offset to resume from"


def test_next_cursor_and_the_echoed_cursor_are_different_keys(client):
    """`next_cursor` mints the token for the next page; `cursor` only echoes
    the one the request sent. A page taken by cursor carries both, and they
    must never collapse into the same key the way `_cursor_clause`'s own
    comment says `GET /signals` once let mint and consume disagree."""
    seed(store.DB_PATH, 30)
    first = client.get("/ledger-entries?limit=10", headers=_h()).json()
    assert "cursor" not in first, "the first page's request sent no cursor"
    assert first["next_cursor"]
    second = client.get(
        f"/ledger-entries?limit=10&cursor={first['next_cursor']}",
        headers=_h()).json()
    assert second["cursor"] == first["next_cursor"], (
        "cursor echoes the request's own cursor")
    assert second["next_cursor"] != second["cursor"], (
        "next_cursor mints the following page, a different row than the "
        "one just consumed")


# --- the refusals -----------------------------------------------------------

def test_a_cursor_and_an_offset_together_are_refused(client):
    seed(store.DB_PATH, 5)
    body = client.get("/ledger-entries?limit=2", headers=_h()).json()
    r = client.get(
        f"/ledger-entries?limit=2&offset=2&cursor={body['next_cursor']}",
        headers=_h())
    assert r.status_code == 400
    assert "not both" in r.json()["error"]


def test_an_offset_of_zero_is_still_an_offset(client):
    seed(store.DB_PATH, 10)
    body = client.get("/ledger-entries?limit=4", headers=_h()).json()
    r = client.get(f"/ledger-entries?cursor={body['next_cursor']}&offset=0",
                   headers=_h())
    assert r.status_code == 400
    assert "not both" in r.json()["error"]


@pytest.mark.parametrize("bad", ["nonsense", "|", "2026-11-18 12:00:00|",
                                 "|lde_00001"])
def test_a_malformed_cursor_is_refused_with_400(client, bad):
    seed(store.DB_PATH, 5)
    r = client.get(f"/ledger-entries?cursor={bad}", headers=_h())
    assert r.status_code == 400, bad
    assert "cursor" in r.json()["error"], bad


def test_cursor_at_protocol_1_2_is_refused_as_unrecognised(client):
    """Below 1.3, `cursor` is refused exactly as an unknown parameter is
    today — the additive contract: a client built before this change sees
    nothing different."""
    seed(store.DB_PATH, 5)
    r = client.get("/ledger-entries?cursor=2026-11-18%2012:00:00|lde_00000",
                   headers=_h(version="1.2"))
    assert r.status_code == 400
    assert "cursor" in r.json()["error"]
    assert "Library-Protocol: 1.3" in r.json()["hint"]


def test_a_listing_at_protocol_1_2_carries_no_cursor_field(client):
    """The other half of the same contract: a pre-1.3 client must not see
    either `next_cursor` or `cursor` appear in the body, truncated or not."""
    seed(store.DB_PATH, 30)
    body = client.get("/ledger-entries?limit=10", headers=_h(version="1.2")).json()
    assert "cursor" not in body
    assert "next_cursor" not in body
