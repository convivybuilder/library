"""`PUT`/`GET /themes/palette` and `PUT /projects/{slug}/theme` / `GET
/themes/projects` (CQ·272, platform/contracts/library-protocol §6.10):
Deck's palette for the ten catalog theme names, and each project's
resolved theme — written by Deck, read by Orient.

**The schema is the real one**, built by `alembic upgrade head` — the
singleton-palette and per-slug-theme shape `693daa8fae8f`'s own docstring
states is the behaviour under test, not a hand-written `CREATE TABLE`
standing in for it.

**Credentials mirror the contract's own split.** `DECK` is an
`approved_client` entry granted `theme.write`, the shape Deck's own
client-token entry takes once this section is served; `ORIENT` is an
`agent`-file entry granted `registry.read`, matching `identity.py`'s own
note that Orient's entry in that file already holds it. `UNGRANTED_CLIENT`
and `UNGRANTED_AGENT` are the same two kinds with no grant at all.
"""
from __future__ import annotations

import hashlib
import json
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

DECK = "deck-client-token"
ORIENT = "orient-agent-token"
UNGRANTED_CLIENT = "ungranted-client-token"
UNGRANTED_AGENT = "ungranted-agent-token"

_THEME_NAMES = ("ember", "amber", "gold", "sage", "teal", "cyan", "azure",
               "indigo", "violet", "rose")


def _migrate(db):
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"], cwd=str(REPO),
        capture_output=True, text=True, check=False,
        env={"PATH": "/usr/bin:/bin", "HOME": str(REPO), "LIBRARY_DB": str(db)})
    assert result.returncode == 0, result.stderr


@pytest.fixture
def client(tmp_path, monkeypatch):
    db = tmp_path / "library.db"
    _migrate(db)

    client_tokens = tmp_path / "client-tokens.json"
    client_tokens.write_text(json.dumps({
        DECK: {"name": "deck", "products": ["*"], "grants": ["theme.write"]},
        UNGRANTED_CLIENT: {"name": "some-client", "products": ["*"]},
    }))

    agent_tokens = tmp_path / "api-tokens.json"
    agent_tokens.write_text(json.dumps({
        ORIENT: {"name": "orient", "products": ["*"],
                 "grants": ["registry.read"]},
        UNGRANTED_AGENT: {"name": "plain-agent", "products": ["*"]},
    }))

    monkeypatch.setattr(store, "DB_PATH", db)
    monkeypatch.setattr(identity, "CLIENT_TOKENS", client_tokens)
    monkeypatch.setattr(identity, "TOKENS", agent_tokens)
    monkeypatch.setattr(store, "WRITES_ENABLED", True)

    registry = tmp_path / "projects.json"
    registry.write_text(json.dumps({
        "oldmill": {"repos": ["oldmill-app"]},
        "quill": {"repos": [], "aliases": ["scribe"]},
        # Same length as "nonexistent" below, so the two refusals' bodies
        # are the same number of bytes and `Content-Length` matches too.
        "privatecrew": {"repos": ["privatecrew-app"], "private": True},
        # A truthy, non-boolean `private`, which `private_repos()` counts
        # and a hand-edited registry file can carry (library#381 round 1).
        "stringprivate": {"repos": ["stringprivate-app"], "private": "true"},
    }))
    monkeypatch.setattr(projects, "REGISTRY_PATH", registry)
    projects.reload()
    test_client = TestClient(libapp.app)
    yield test_client
    projects.reload()


def _h(token):
    return {"Authorization": f"Bearer {token}",
            protocol.HEADER: str(protocol.CURRENT)}


def _full_palette() -> dict:
    """A valid, distinct palette for all ten catalog names."""
    themes = {}
    for i, name in enumerate(_THEME_NAMES):
        base = f"{i:x}" * 5
        themes[name] = {
            "light": {"accent": f"#{base}0", "on_accent": f"#{base}1",
                      "wash": f"#{base}2", "on_wash": f"#{base}3"},
            "dark": {"accent": f"#{base}4", "on_accent": f"#{base}5",
                     "wash": f"#{base}6", "on_wash": f"#{base}7"},
        }
    return themes


def _expected_digest(themes: dict) -> str:
    return hashlib.sha256(
        json.dumps(themes, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


# --- the done-when: Deck writes, Orient reads both back --------------------


def test_deck_writes_a_palette_and_a_theme_and_orient_reads_both_back(client):
    palette = _full_palette()
    r = client.put("/themes/palette", headers=_h(DECK),
                   json={"catalog": "catalog-v1", "themes": palette})
    assert r.status_code == 200, r.text
    assert r.json()["catalog"] == "catalog-v1"
    assert r.json()["themes"] == palette
    assert r.json()["updated_by"] == "deck"

    r = client.put("/projects/oldmill/theme", headers=_h(DECK),
                   json={"theme": "teal", "source": "crews-d"})
    assert r.status_code == 200, r.text
    assert r.json() == {"theme": "teal", "source": "crews-d",
                        "updated_at": r.json()["updated_at"],
                        "updated_by": "deck"}

    r = client.get("/themes/palette", headers=_h(ORIENT))
    assert r.status_code == 200
    assert r.json()["catalog"] == "catalog-v1"
    assert r.json()["themes"] == palette

    r = client.get("/themes/projects", headers=_h(ORIENT))
    assert r.status_code == 200
    assert r.json()["projects"]["oldmill"]["theme"] == "teal"
    assert r.json()["projects"]["oldmill"]["source"] == "crews-d"


# --- the digest formula -----------------------------------------------------


def test_the_digest_matches_the_fixed_formula(client):
    palette = _full_palette()
    expected = _expected_digest(palette)
    r = client.put("/themes/palette", headers=_h(DECK),
                   json={"catalog": "catalog-v1", "themes": palette})
    assert r.status_code == 200
    assert r.json()["digest"] == expected

    r = client.get("/themes/palette", headers=_h(ORIENT))
    assert r.json()["digest"] == expected


def test_a_second_write_with_the_same_themes_reports_the_same_digest(client):
    palette = _full_palette()
    first = client.put("/themes/palette", headers=_h(DECK),
                       json={"catalog": "v1", "themes": palette}).json()
    second = client.put("/themes/palette", headers=_h(DECK),
                        json={"catalog": "v2", "themes": palette}).json()
    assert first["digest"] == second["digest"]
    assert second["catalog"] == "v2"


# --- GET /themes/palette before any write is all-null ----------------------


def test_get_palette_before_any_write_is_all_null(client):
    r = client.get("/themes/palette", headers=_h(ORIENT))
    assert r.status_code == 200
    assert r.json() == {"catalog": None, "themes": None, "digest": None,
                        "updated_at": None, "updated_by": None}


def test_get_projects_before_any_write_has_no_entry(client):
    r = client.get("/themes/projects", headers=_h(ORIENT))
    assert r.status_code == 200
    assert r.json() == {"projects": {}}


# --- 403: theme.write / registry.read missing -------------------------------


def test_a_write_without_theme_write_is_refused_on_palette(client):
    r = client.put("/themes/palette", headers=_h(UNGRANTED_CLIENT),
                   json={"catalog": "v1", "themes": _full_palette()})
    assert r.status_code == 403
    assert "theme.write" in r.json()["error"]


def test_a_write_without_theme_write_is_refused_on_project_theme(client):
    r = client.put("/projects/oldmill/theme", headers=_h(UNGRANTED_CLIENT),
                   json={"theme": "teal", "source": "crews-d"})
    assert r.status_code == 403
    assert "theme.write" in r.json()["error"]


def test_a_read_without_registry_read_is_refused_on_palette(client):
    r = client.get("/themes/palette", headers=_h(UNGRANTED_AGENT))
    assert r.status_code == 403
    assert "registry.read" in r.json()["error"]


def test_a_read_without_registry_read_is_refused_on_projects(client):
    r = client.get("/themes/projects", headers=_h(UNGRANTED_AGENT))
    assert r.status_code == 403
    assert "registry.read" in r.json()["error"]


def test_theme_write_is_on_no_role_set(client):
    assert "theme.write" in identity.GRANT_ONLY_CAPS
    assert not any("theme.write" in caps
                   for caps in identity.ROLE_CAPS.values())


# --- alias and unknown slug are refused 400 ---------------------------------


def test_an_alias_slug_is_refused(client):
    r = client.put("/projects/scribe/theme", headers=_h(DECK),
                   json={"theme": "teal", "source": "crews-d"})
    assert r.status_code == 400
    assert "scribe" in r.json()["error"]
    assert client.get("/themes/projects", headers=_h(ORIENT)
                      ).json()["projects"] == {}


def test_an_unknown_slug_is_refused(client):
    r = client.put("/projects/nonexistent/theme", headers=_h(DECK),
                   json={"theme": "teal", "source": "crews-d"})
    assert r.status_code == 400
    assert "nonexistent" in r.json()["error"]
    assert client.get("/themes/projects", headers=_h(ORIENT)
                      ).json()["projects"] == {}


# --- a private crew's slug is refused exactly like an unknown one ----------
#
# library#380 shipped with `theme.write` able to tell a private crew's slug
# from an unregistered one by status code: 200 for a private slug (written),
# 400 for an unregistered one. `theme.write` carries no `registry.read`, so
# that was an existence oracle of the kind §8's single 404 and §6.4's
# `POST /ledger-entries` both close (knowledge#1328, §6.10 round-1 security
# review).


def test_a_private_slug_is_refused_and_nothing_is_stored(client):
    r = client.put("/projects/privatecrew/theme", headers=_h(DECK),
                   json={"theme": "teal", "source": "crews-d"})
    assert r.status_code == 400
    assert "privatecrew" in r.json()["error"]
    assert client.get("/themes/projects", headers=_h(ORIENT)
                      ).json()["projects"] == {}


def _normalized_refusal_body(response, slug):
    body = response.json()
    body["error"] = body["error"].replace(repr(slug), "<slug>")
    return body


def test_a_private_slugs_refusal_matches_an_unknown_slugs_refusal(client):
    private = client.put("/projects/privatecrew/theme", headers=_h(DECK),
                         json={"theme": "teal", "source": "crews-d"})
    unknown = client.put("/projects/nonexistent/theme", headers=_h(DECK),
                         json={"theme": "teal", "source": "crews-d"})
    assert private.status_code == unknown.status_code == 400
    assert (_normalized_refusal_body(private, "privatecrew")
            == _normalized_refusal_body(unknown, "nonexistent"))
    excluded = {"date", "request-id"}
    assert ({k.lower(): v for k, v in private.headers.items()
            if k.lower() not in excluded}
           == {k.lower(): v for k, v in unknown.headers.items()
               if k.lower() not in excluded})


def test_a_truthy_non_boolean_private_slug_is_refused_as_unknown(client):
    private = client.put("/projects/stringprivate/theme", headers=_h(DECK),
                         json={"theme": "teal", "source": "crews-d"})
    unknown = client.put("/projects/nonexistent/theme", headers=_h(DECK),
                         json={"theme": "teal", "source": "crews-d"})
    assert private.status_code == unknown.status_code == 400
    assert (_normalized_refusal_body(private, "stringprivate")
            == _normalized_refusal_body(unknown, "nonexistent"))
    assert client.get("/themes/projects", headers=_h(ORIENT)
                      ).json()["projects"] == {}


def test_a_registered_black_box_slug_is_refused_as_unknown(
        client, monkeypatch):
    # `oldmill` is public in the registry; a black-box registration alone
    # makes it a black box, as `_black_box_names()` defines one.
    monkeypatch.setattr(store, "black_box_registration_crews",
                        lambda: frozenset({"oldmill"}))
    r = client.put("/projects/oldmill/theme", headers=_h(DECK),
                   json={"theme": "teal", "source": "crews-d"})
    assert r.status_code == 400
    assert (_normalized_refusal_body(r, "oldmill")
            == {"error": "<slug> is not a project slug the registry holds"})
    assert client.get("/themes/projects", headers=_h(ORIENT)
                      ).json()["projects"] == {}


def test_a_public_slug_still_succeeds_alongside_the_private_refusal(client):
    r = client.put("/projects/oldmill/theme", headers=_h(DECK),
                   json={"theme": "teal", "source": "crews-d"})
    assert r.status_code == 200, r.text


def test_the_canonical_slug_for_an_aliased_project_is_accepted(client):
    r = client.put("/projects/quill/theme", headers=_h(DECK),
                   json={"theme": "rose", "source": "hash"})
    assert r.status_code == 200, r.text


def test_an_unreadable_registry_refuses_503_and_writes_nothing(
        client, monkeypatch):
    real_available = projects.available
    monkeypatch.setattr(projects, "available", lambda: False)
    r = client.put("/projects/oldmill/theme", headers=_h(DECK),
                   json={"theme": "teal", "source": "crews-d"})
    assert r.status_code == 503
    monkeypatch.setattr(projects, "available", real_available)
    assert client.get("/themes/projects", headers=_h(ORIENT)
                      ).json()["projects"] == {}


# --- GET /themes/projects filters to the registry's current slugs ----------


def test_get_projects_omits_a_slug_the_registry_no_longer_holds(
        client, tmp_path, monkeypatch):
    r = client.put("/projects/oldmill/theme", headers=_h(DECK),
                   json={"theme": "teal", "source": "crews-d"})
    assert r.status_code == 200, r.text
    assert client.get("/themes/projects", headers=_h(ORIENT)
                      ).json()["projects"] != {}

    registry = tmp_path / "projects-without-oldmill.json"
    registry.write_text(json.dumps({
        "quill": {"repos": [], "aliases": ["scribe"]},
    }))
    monkeypatch.setattr(projects, "REGISTRY_PATH", registry)
    projects.reload()

    r = client.get("/themes/projects", headers=_h(ORIENT))
    assert r.status_code == 200
    assert r.json()["projects"] == {}


def test_get_projects_refuses_503_when_the_registry_is_unreadable(
        client, monkeypatch):
    client.put("/projects/oldmill/theme", headers=_h(DECK),
              json={"theme": "teal", "source": "crews-d"})
    monkeypatch.setattr(projects, "available", lambda: False)
    r = client.get("/themes/projects", headers=_h(ORIENT))
    assert r.status_code == 503


# --- 503: writes disabled ---------------------------------------------------


def test_write_refuses_503_while_writes_are_disabled_on_palette(
        client, monkeypatch):
    monkeypatch.setattr(store, "WRITES_ENABLED", False)
    r = client.put("/themes/palette", headers=_h(DECK),
                   json={"catalog": "v1", "themes": _full_palette()})
    assert r.status_code == 503
    monkeypatch.setattr(store, "WRITES_ENABLED", True)
    assert client.get("/themes/palette", headers=_h(ORIENT)).json() == {
        "catalog": None, "themes": None, "digest": None,
        "updated_at": None, "updated_by": None}


def test_write_refuses_503_while_writes_are_disabled_on_project_theme(
        client, monkeypatch):
    monkeypatch.setattr(store, "WRITES_ENABLED", False)
    r = client.put("/projects/oldmill/theme", headers=_h(DECK),
                   json={"theme": "teal", "source": "crews-d"})
    assert r.status_code == 503
    monkeypatch.setattr(store, "WRITES_ENABLED", True)
    assert client.get("/themes/projects", headers=_h(ORIENT)
                      ).json()["projects"] == {}


# --- every 400 case writes nothing -------------------------------------------


def _bad_palette_body(mutate):
    palette = _full_palette()
    body = {"catalog": "v1", "themes": palette}
    mutate(body, palette)
    return body


def _missing_catalog(body, palette):
    del body["catalog"]


def _extra_key(body, palette):
    body["extra"] = "nope"


def _empty_catalog(body, palette):
    body["catalog"] = ""


def _long_catalog(body, palette):
    body["catalog"] = "x" * 65


def _missing_theme_name(body, palette):
    del body["themes"]["rose"]


def _extra_theme_name(body, palette):
    body["themes"]["not-a-theme"] = body["themes"]["rose"]


def _missing_mode(body, palette):
    del body["themes"]["rose"]["dark"]


def _missing_color_key(body, palette):
    del body["themes"]["rose"]["light"]["wash"]


def _uppercase_color(body, palette):
    body["themes"]["rose"]["light"]["accent"] = "#AABBCC"


def _no_hash_color(body, palette):
    body["themes"]["rose"]["light"]["accent"] = "aabbcc"


def _short_color(body, palette):
    body["themes"]["rose"]["light"]["accent"] = "#abc"


@pytest.mark.parametrize("mutate", [
    _missing_catalog, _extra_key, _empty_catalog, _long_catalog,
    _missing_theme_name, _extra_theme_name, _missing_mode,
    _missing_color_key, _uppercase_color, _no_hash_color, _short_color,
], ids=lambda f: f.__name__)
def test_each_malformed_palette_body_is_refused_400_and_writes_nothing(
        client, mutate):
    body = _bad_palette_body(mutate)
    r = client.put("/themes/palette", headers=_h(DECK), json=body)
    assert r.status_code == 400, r.text
    after = client.get("/themes/palette", headers=_h(ORIENT)).json()
    assert after == {"catalog": None, "themes": None, "digest": None,
                     "updated_at": None, "updated_by": None}


@pytest.mark.parametrize("body", [
    {"theme": "teal"},
    {"theme": "teal", "source": "crews-d", "extra": "nope"},
    {"theme": "not-a-catalog-name", "source": "crews-d"},
    {"theme": "teal", "source": "operator"},
    {"theme": 7, "source": "crews-d"},
], ids=["missing_source", "extra_key", "unknown_theme", "unknown_source",
       "non_string_theme"])
def test_each_malformed_project_theme_body_is_refused_400_and_writes_nothing(
        client, body):
    r = client.put("/projects/oldmill/theme", headers=_h(DECK), json=body)
    assert r.status_code == 400, r.text
    after = client.get("/themes/projects", headers=_h(ORIENT)).json()
    assert after == {"projects": {}}


def test_any_query_parameter_is_refused_on_every_route(client):
    cases = [
        ("put", "/themes/palette?x=1", DECK,
         {"catalog": "v1", "themes": _full_palette()}),
        ("get", "/themes/palette?x=1", ORIENT, None),
        ("put", "/projects/oldmill/theme?x=1", DECK,
         {"theme": "teal", "source": "hash"}),
        ("get", "/themes/projects?x=1", ORIENT, None),
    ]
    for method, path, token, body in cases:
        kwargs = {"headers": _h(token)}
        if body is not None:
            kwargs["json"] = body
        r = getattr(client, method)(path, **kwargs)
        assert r.status_code == 400, (method, path, r.text)
        assert "x" in r.json()["unknown"]


# --- 401: no transport authentication ---------------------------------------


def test_refuses_without_any_transport_authentication(client):
    r = client.get("/themes/palette", headers={protocol.HEADER: str(protocol.CURRENT)})
    assert r.status_code == 401


def test_refuses_an_unresolvable_token(client):
    r = client.get("/themes/palette", headers=_h("not-a-real-token"))
    assert r.status_code == 401
