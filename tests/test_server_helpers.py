"""Unit tests for pure helpers in server.py: the free-agent sort resolver
(a historically regression-prone spot) and the error formatter.

`conftest.py` sets a dummy ``YAHOO_LEAGUE_ID`` so importing ``server`` (which
calls ``load_config()`` at import) works without real config. No network
happens at import — the Yahoo session/league are built lazily in the handlers.
"""

import asyncio

import pytest
from pydantic import ValidationError

import server

# --- league resolution (multi-sport, discovery-driven) --------------------
#
# _get_league prefers a discovered league_key (which already encodes the right
# game/season) so one server resolves MLB and NFL leagues alike, and validates
# an explicit override against the account's own leagues. These fakes stand in
# for yfa.Game so the resolution logic is exercised without any network.


class _FakeGame:
    """Minimal stand-in for yfa.Game: records the game code it was built with
    and hands back a fake League from to_league(); the fallback path uses
    league_ids()/game_id()."""

    def __init__(self, sc, code):
        self.code = code

    def to_league(self, league_key):
        lg = type("_FakeLeague", (), {})()
        lg._from_game_code = self.code  # so tests can assert the resolving game
        return lg

    def league_ids(self, year=None):
        return []

    def game_id(self):
        return "999"


# Shaped like _parse_my_leagues output, including the string ``season`` it
# always emits — _season_for reads it, and the two sports differ deliberately.
_MINE = [
    {
        "league_id": "12345", "league_key": "458.l.12345",
        "name": "MLB", "season": "2026", "game_code": "mlb",
    },
    {
        "league_id": "70000", "league_key": "470.l.70000",
        "name": "NFL", "season": "2026", "game_code": "nfl",
    },
]


def test_get_league_prefers_discovered_key(monkeypatch):
    # An NFL override resolves via the discovered league_key + its game_code —
    # no per-call sport argument, no default-sport assumption.
    monkeypatch.setattr(server, "_get_my_leagues", lambda sc: _MINE)
    monkeypatch.setattr(server.yfa, "Game", _FakeGame)
    lg = server._get_league(None, "70000")
    assert lg.league_key == "470.l.70000"
    assert lg._from_game_code == "nfl"


def test_get_league_rejects_unknown_override(monkeypatch):
    # An explicit override outside the account's leagues is rejected (after
    # the miss triggers a refresh; keep that refresh's globals test-local).
    monkeypatch.setattr(server, "_get_my_leagues", lambda sc: _MINE)
    monkeypatch.setattr(server, "_my_leagues", None)
    monkeypatch.setattr(server, "_my_leagues_refreshed_at", float("-inf"))
    monkeypatch.setattr(server.yfa, "Game", _FakeGame)
    with pytest.raises(ValueError):
        server._get_league(None, "99999")


def _discovery_sequence(monkeypatch, *responses):
    """Make _get_my_leagues honor the module cache like the real one, but
    serve ``responses`` in order on each actual (uncached) fetch."""
    calls = []
    monkeypatch.setattr(server, "_my_leagues", None)
    monkeypatch.setattr(server, "_my_leagues_refreshed_at", float("-inf"))

    def fake(sc):
        if server._my_leagues is not None:
            return server._my_leagues
        resp = responses[min(len(calls), len(responses) - 1)]
        calls.append(resp)
        if resp:
            server._my_leagues = resp
        return resp

    monkeypatch.setattr(server, "_get_my_leagues", fake)
    monkeypatch.setattr(server.yfa, "Game", _FakeGame)
    return calls


_NEW_LEAGUE = {
    "league_id": "88888", "league_key": "475.l.88888",
    "name": "MLB 2027", "season": "2027", "game_code": "mlb",
}


def test_get_league_refreshes_discovery_for_league_joined_after_startup(monkeypatch):
    # The cache predates the new league; one fresh discovery finds it.
    calls = _discovery_sequence(monkeypatch, _MINE, _MINE + [_NEW_LEAGUE])
    server._get_league(None, "12345")  # warm the cache
    lg = server._get_league(None, "88888")
    assert lg.league_key == "475.l.88888"
    assert len(calls) == 2


def test_list_my_leagues_shows_league_joined_after_startup(monkeypatch):
    import json as _json
    calls = _discovery_sequence(monkeypatch, _MINE, _MINE + [_NEW_LEAGUE])
    monkeypatch.setattr(server, "_get_oauth_session", lambda: None)
    server._get_league(None, "12345")  # warm the cache
    for _ in range(2):  # the second call is throttled and served from cache
        out = _json.loads(server.yahoo_list_my_leagues())
        assert "88888" in [lg["league_id"] for lg in out["leagues"]]
    assert len(calls) == 2


def test_get_league_refresh_is_throttled(monkeypatch):
    calls = _discovery_sequence(monkeypatch, _MINE)
    for _ in range(3):
        with pytest.raises(ValueError):
            server._get_league(None, "99999")
    assert len(calls) == 2  # initial fetch + one refresh, not one per call


def test_refresh_keeps_previous_leagues_when_discovery_fails(monkeypatch):
    # A failed refresh must not empty the cache (which would make validation
    # permissive and let an unknown id through).
    _discovery_sequence(monkeypatch, _MINE, [])
    server._get_league(None, "12345")
    with pytest.raises(ValueError):
        server._get_league(None, "99999")
    assert server._my_leagues == _MINE


def test_get_league_falls_back_when_discovery_empty(monkeypatch):
    # Discovery unavailable ([]): construct the key from the default sport's
    # current game id rather than blocking (single-sport fallback). cfg.league_id
    # is the conftest dummy "12345".
    monkeypatch.setattr(server, "_get_my_leagues", lambda sc: [])
    monkeypatch.setattr(server.yfa, "Game", _FakeGame)
    lg = server._get_league(None, None)
    assert lg.league_key == "999.l.12345"
    assert lg._from_game_code == "mlb"


def test_get_league_pinned_season_matches_whole_league_id(monkeypatch):
    # With YAHOO_SEASON pinned and discovery down, the league is looked up
    # among that season's ids. "12345" must not match "458.l.912345" (it used
    # to: the check was a substring test).
    import dataclasses

    class _PinnedGame(_FakeGame):
        def league_ids(self, year=None):
            return ["458.l.912345", "458.l.123456", "458.l.12345"]

    monkeypatch.setattr(server, "cfg", dataclasses.replace(server.cfg, season=2026))
    monkeypatch.setattr(server, "_get_my_leagues", lambda sc: [])
    monkeypatch.setattr(server.yfa, "Game", _PinnedGame)
    assert server._get_league(None, None).league_key == "458.l.12345"


# --- free-agent sort resolution -------------------------------------------

def test_resolve_sort_named_passthrough():
    # Named sorts Yahoo accepts verbatim; not stat ids.
    assert server._resolve_sort("AR") == ("AR", False)
    assert server._resolve_sort("ar") == ("AR", False)   # case-insensitive
    assert server._resolve_sort("PTS") == ("PTS", False)


def test_resolve_sort_stat_name_to_id():
    assert server._resolve_sort("HR") == ("12", True)
    assert server._resolve_sort("era") == ("26", True)    # case-insensitive -> ERA


def test_resolve_sort_numeric_stat_id_passthrough():
    assert server._resolve_sort("7") == ("7", True)


def test_resolve_sort_empty_is_none():
    assert server._resolve_sort(None) == (None, False)
    assert server._resolve_sort("") == (None, False)


def test_resolve_sort_unknown_passes_through_uppercased():
    # Unknown keys are passed to Yahoo as-is (uppercased), not treated as stat ids.
    assert server._resolve_sort("bogus") == ("BOGUS", False)


def test_resolve_sort_strips_surrounding_whitespace():
    # key = sort_key.strip().upper() — padding must not defeat the lookup.
    assert server._resolve_sort("  hr  ") == ("12", True)
    assert server._resolve_sort(" ar ") == ("AR", False)


def test_resolve_sort_digit_leading_stat_name_not_treated_as_id():
    # "2B"/"3B" start with a digit but isdigit() is False, so they must resolve
    # via the stat-name table, not be passed through as a numeric stat id.
    assert server._resolve_sort("2B") == ("10", True)
    assert server._resolve_sort("3b") == ("11", True)


def test_resolve_sort_aliases_collapse_to_same_id():
    # K and SO are both strikeouts -> stat id 21 (batters) with no context.
    assert server._resolve_sort("K") == ("21", True)
    assert server._resolve_sort("SO") == ("21", True)


def test_resolve_sort_underscore_named_sort():
    # O_AR (opponent acquisition rank) is a verbatim named sort, not a stat id.
    assert server._resolve_sort("O_AR") == ("O_AR", False)
    assert server._resolve_sort("o_ar") == ("O_AR", False)


def test_resolve_sort_league_label_fallback_is_sport_neutral():
    # A football league's category labels resolve via the ScoringConfig
    # fallback (case-insensitive), with no hard-coded per-sport table.
    import yahoo_parsers as parsers
    from tests import fixtures as fx
    pts = parsers.build_scoring_config(fx.SETTINGS_RAW_POINTS)
    assert server._resolve_sort("Pass Yds", pts) == ("4", True)
    assert server._resolve_sort("rec td", pts) == ("13", True)
    # Without a scoring config, an unknown key still passes through uppercased.
    assert server._resolve_sort("Pass Yds") == ("PASS YDS", False)


def test_resolve_sort_pitching_ids_match_yahoo():
    # From Yahoo's game/mlb/stat_categories. The old ids were outs (33), hits
    # allowed (34) and opponents' OBP (74).
    assert server._resolve_sort("BS") == ("84", True)
    assert server._resolve_sort("HLD") == ("48", True)
    assert server._resolve_sort("K9") == ("57", True)


@pytest.mark.parametrize("key", ["K", "so"])
def test_resolve_sort_strikeouts_follow_position_then_league(key):
    import yahoo_parsers as parsers
    from tests import fixtures as fx
    mlb = parsers.build_scoring_config(fx.SETTINGS_RAW)  # scores pitcher K only
    assert server._resolve_sort(key, mlb, "SP") == ("42", True)
    assert server._resolve_sort(key, mlb, "rp") == ("42", True)
    assert server._resolve_sort(key, mlb, "OF") == ("21", True)
    assert server._resolve_sort(key, mlb) == ("42", True)
    # A league scoring both kinds is ambiguous: keep the batter default.
    both = parsers.ScoringConfig(
        {"21": "K", "42": "K"}, ["21", "42"], frozenset({"21"}))
    assert server._resolve_sort(key, both) == ("21", True)


def test_resolve_sort_scored_label_beats_baseball_alias():
    # "W" is baseball stat 28; another sport's league means its own "W".
    import yahoo_parsers as parsers
    other = parsers.ScoringConfig({"19": "W"}, ["19"], frozenset())
    assert server._resolve_sort("W", other) == ("19", True)
    # An informational (unscored) label does not outrank the alias.
    info = parsers.ScoringConfig({"19": "W"}, [], frozenset())
    assert server._resolve_sort("W", info) == ("28", True)


# --- player-list errors ----------------------------------------------------

class _FailingPlayersSession:
    """Serves full 25-player pages until ``fail_at``, then HTTP 403."""

    def __init__(self, fail_at):
        self.fail_at = fail_at

    def get(self, url):
        start = int(url.split(";start=")[1].split(";")[0])
        if start >= self.fail_at:
            return type("_Resp", (), {"status_code": 403, "text": "nope"})()
        block = {str(i): {"player": [[{"player_id": str(start + i)}]]}
                 for i in range(25)}
        block["count"] = 25
        body = {"fantasy_content": {"league": [{}, {"players": block}]}}
        return type("_Resp", (), {"status_code": 200, "json": lambda self: body})()


@pytest.mark.parametrize("fail_at", [0, 25])  # first page, later page
def test_player_list_reports_yahoo_error_not_an_empty_list(monkeypatch, fail_at):
    import yahoo_parsers as parsers
    sc = type("_SC", (), {"session": _FailingPlayersSession(fail_at)})()
    lg = type("_LG", (), {"league_key": "470.l.1"})()
    monkeypatch.setattr(server, "_get_oauth_session", lambda: sc)
    monkeypatch.setattr(server, "_get_league", lambda sc, lid: lg)
    monkeypatch.setattr(server, "_season_for", lambda sc, key: 2026)
    monkeypatch.setattr(
        server, "_get_scoring_config", lambda sc, lg: parsers.ScoringConfig.empty())
    out = server.yahoo_search_free_agents(
        server.SearchFreeAgentsInput(count=50))
    assert out.startswith("Error: Access denied")


# --- player-key resolution -------------------------------------------------


class _NoSearchLeague:
    """A league whose name search must not be reached for a key."""

    league_key = "470.l.1529868"

    def player_details(self, name):
        raise AssertionError(f"searched by name for {name!r}")


@pytest.mark.parametrize("key", [
    "470.p.30123",   # numeric game key -- the form Yahoo itself returns
    "nfl.p.30123",   # game-code form
    "mlb.p.8967",
    " 470.p.30123 ",
])
def test_resolve_player_key_passes_keys_through(key):
    assert server._resolve_player_key(_NoSearchLeague(), key) == key.strip()


def test_resolve_player_key_searches_names():
    class _Lg:
        league_key = "470.l.1529868"

        def player_details(self, name):
            return [{"player_id": "30123"}] if name == "Mahomes" else []

    assert server._resolve_player_key(_Lg(), "Mahomes") == "470.p.30123"
    assert server._resolve_player_key(_Lg(), "470.p.notanid") is None


class _LookupLeague:
    """Name search that fails for "Down", as yfa does on a Yahoo 403 (a
    RuntimeError of the body), and matches nothing for any other name."""

    league_key = "470.l.1"

    def player_details(self, name):
        if name == "Down":
            raise RuntimeError(b"This application is not authorized")
        return []


@pytest.mark.parametrize("tool, model", [
    ("yahoo_get_player_stats", "GetPlayerStatsInput"),
    ("yahoo_get_player_ownership", "GetPlayerOwnershipInput"),
    ("yahoo_get_player_notes", "GetPlayerNotesInput"),
])
def test_player_lookup_separates_failure_from_no_match(monkeypatch, tool, model):
    monkeypatch.setattr(server, "_get_oauth_session", lambda: None)
    monkeypatch.setattr(server, "_get_league", lambda sc, lid: _LookupLeague())

    def call(name):
        return getattr(server, tool)(getattr(server, model)(player_name=name))

    assert call("Down").startswith("Error: Access denied")
    assert "Nobody" in call("Nobody") and "Access denied" not in call("Nobody")


def test_players_batch_reports_why_a_lookup_failed(monkeypatch):
    import json as _json
    monkeypatch.setattr(server, "_get_oauth_session", lambda: None)
    monkeypatch.setattr(server, "_get_league", lambda sc, lid: _LookupLeague())

    def call(*names):
        return _json.loads(server.yahoo_get_players_batch(
            server.GetPlayersBatchInput(player_names=list(names))))

    out = call("Down", "Nobody")
    assert out["unresolved"] == ["Down", "Nobody"]
    assert list(out["lookup_errors"]) == ["Down"]
    assert "Access denied" in out["lookup_errors"]["Down"]
    assert "lookup_errors" not in call("Nobody")


# --- worker-thread safety --------------------------------------------------

def test_tools_are_sync_so_they_run_on_worker_threads():
    # An `async def` handler would block the event loop on every Yahoo call.
    async_tools = [t.name for t in server.mcp._tool_manager.list_tools() if t.is_async]
    assert async_tools == []


def test_oauth_session_setup_is_serialized(monkeypatch, tmp_path):
    # Each session build rewrites oauth2.json; overlapping builds could read a
    # partial file.
    import dataclasses
    import time
    from concurrent.futures import ThreadPoolExecutor
    creds = tmp_path / "oauth2.json"
    creds.write_text("{}")
    creds.chmod(0o600)
    active, peak = [], []

    class _SlowOAuth:
        def __init__(self, *a, **kw):
            active.append(1)
            peak.append(len(active))
            time.sleep(0.01)
            active.pop()

        def token_is_valid(self):
            return True

    monkeypatch.setattr(server, "cfg", dataclasses.replace(server.cfg, oauth_file=str(creds)))
    monkeypatch.setattr(server, "OAuth2", _SlowOAuth)
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda _: server._get_oauth_session(), range(8)))
    assert max(peak) == 1


def test_objectpath_parsing_survives_concurrency(monkeypatch):
    import sys
    from concurrent.futures import ThreadPoolExecutor

    import objectpath
    monkeypatch.setattr(server._objectpath_interpreter, "EXPR_CACHE", {})
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)  # force thread switches inside the parser
    try:
        def look_up(i):
            return objectpath.Tree({f"k{i}": i}).execute(f"$.k{i}")
        with ThreadPoolExecutor(8) as pool:
            assert list(pool.map(look_up, range(300))) == list(range(300))
    finally:
        sys.setswitchinterval(interval)


def test_yahoo_requests_use_the_short_timeout():
    import rauth.session
    assert rauth.session.OAUTH2_DEFAULT_TIMEOUT == server._YAHOO_TIMEOUT


# --- player formatting (sport-neutral pro_team output) --------------------

def test_format_player_emits_pro_team_not_sport_specific_key():
    # _format_player surfaces Yahoo's editorial_team_abbr under the neutral
    # key pro_team (v2 rename), so the output reads correctly for any sport.
    out = server._format_player({
        "name": "Patrick Mahomes",
        "editorial_team_abbr": "KC",
        "player_id": "5",
        "eligible_positions": ["QB"],
    })
    assert out["pro_team"] == "KC"
    assert out["name"] == "Patrick Mahomes"
    # the old/sport-specific keys must not leak into the output contract
    assert "editorial_team_abbr" not in out
    assert "mlb_team" not in out


def test_format_player_flattens_raw_yahoo_player_meta():
    # lg.player_details() / the batch endpoint hand over Yahoo's raw meta:
    # name as a dict and positions as [{"position": ...}]. The player-lookup
    # tools used to emit those verbatim, unlike every other tool.
    out = server._format_player({
        "name": {"full": "Patrick Mahomes", "first": "Patrick", "last": "Mahomes"},
        "editorial_team_abbr": "KC",
        "player_id": "30123",
        "eligible_positions": [{"position": "QB"}, {"position": "SUPERFLEX"}],
    })
    assert out["name"] == "Patrick Mahomes"
    assert out["eligible_positions"] == ["QB", "SUPERFLEX"]


def test_format_player_bye_week_and_percent_fields():
    # Raw meta (player-lookup paths) carries bye_weeks as {"week": "10"}.
    out = server._format_player({"name": "X", "bye_weeks": {"week": "10"}})
    assert out["bye_week"] == 10
    # Flattened players-collection fields pass through; a 0 delta is kept.
    out = server._format_player({
        "name": "Y", "bye_week": 6, "percent_owned": 100,
        "percent_owned_delta": 0, "percent_started": 91,
        "percent_started_delta": 18,
    })
    assert (out["bye_week"], out["percent_owned_delta"], out["percent_started"],
            out["percent_started_delta"]) == (6, 0, 91, 18)
    # Baseball: nothing sent, nothing emitted.
    out = server._format_player({"name": "Z"})
    assert not {"bye_week", "percent_started", "percent_owned_delta"} & set(out)


def test_format_player_keeps_already_flat_shape():
    # roster/free-agent input is already flat and must pass through unchanged.
    out = server._format_player({
        "name": "Aaron Judge", "eligible_positions": ["OF", "Util"],
    })
    assert out["name"] == "Aaron Judge"
    assert out["eligible_positions"] == ["OF", "Util"]


def test_format_player_name_dict_without_full_falls_back():
    assert server._format_player({"name": {}})["name"] == "Unknown"


def test_player_notes_emits_name_as_string(monkeypatch):
    # yahoo_get_player_notes builds its own player dict from the raw
    # player resource, so it needs the same flattening as _format_player.
    import json as _json
    body = {"fantasy_content": {"player": [[
        {"player_key": "470.p.30123"},
        {"name": {"full": "Patrick Mahomes", "first": "Patrick"}},
        {"editorial_team_abbr": "KC"},
        {"status": "Q"},
    ]]}}
    resp = type("_Resp", (), {
        "ok": True, "status_code": 200,
        "headers": {"Content-Type": "application/json"},
        "json": lambda self: body,
    })()
    sc = type("_SC", (), {})()
    sc.session = type("_S", (), {"get": lambda self, url, params=None: resp})()
    monkeypatch.setattr(server, "_get_oauth_session", lambda: sc)
    monkeypatch.setattr(server, "_get_league", lambda sc, lid: None)
    monkeypatch.setattr(server, "_resolve_player_key", lambda lg, n: "470.p.30123")
    out = _json.loads(server.yahoo_get_player_notes(
        server.GetPlayerNotesInput(player_name="Mahomes")
    ))
    assert out["player"]["name"] == "Patrick Mahomes"
    assert out["player"]["pro_team"] == "KC"
    assert out["status"] == "Q"


# --- error formatting ------------------------------------------------------

def test_handle_error_classifies_auth():
    assert "Authentication failed" in server._handle_error(Exception("401 Unauthorized"))


def test_handle_error_classifies_not_found():
    assert "not found" in server._handle_error(Exception("404 not found")).lower()


def test_handle_error_generic_includes_type_and_message():
    msg = server._handle_error(ValueError("boom"))
    assert "ValueError" in msg and "boom" in msg


def test_handle_error_ignores_status_like_digits_inside_ids():
    # League ids containing 401/403/404 used to be misread as HTTP statuses —
    # the first told the caller to delete working credentials.
    for lid in ("1440123", "2403", "60404"):
        msg = server._handle_error(
            ValueError(f"League id '{lid}' is not one of your leagues.")
        )
        assert msg.startswith("Error: ValueError — "), msg
        assert lid in msg


class _FakeHTTPError(Exception):
    """Shaped like requests.HTTPError: carries .response.status_code."""

    def __init__(self, status, text="boom"):
        super().__init__(text)
        self.response = type("_Resp", (), {"status_code": status})()


def test_handle_error_classifies_by_http_status_when_present():
    assert "Authentication failed" in server._handle_error(_FakeHTTPError(401))
    assert "Access denied" in server._handle_error(_FakeHTTPError(403))
    assert "Resource not found" in server._handle_error(_FakeHTTPError(404))
    assert server._handle_error(_FakeHTTPError(500)).startswith("Error: _FakeHTTPError")


def test_handle_error_classifies_yahoo_body_phrases():
    # yfa raises RuntimeError(response.content) — Yahoo's body, no status code.
    expired = RuntimeError(b'{"error":{"description":"oauth_problem=\\"token_expired\\""}}')
    assert "Authentication failed" in server._handle_error(expired)
    unapproved = RuntimeError(
        b'{"error":{"description":"This application is not authorized '
        b'to perform this action"}}'
    )
    assert "Access denied" in server._handle_error(unapproved)


def test_handle_error_missing_credentials_file_is_not_a_bad_id():
    msg = server._handle_error(
        FileNotFoundError("OAuth credentials file not found at /x/oauth2.json.")
    )
    assert "Check the ID or key" not in msg
    assert "oauth2.json" in msg


# --- advertised input schemas (the public MCP contract) --------------------
#
# Tools whose fields are ALL optional take a shared default `params` instance
# so `params` itself is absent from the schema's `required` list — a client
# can call them with `{}` instead of the redundant `{"params": {}}`. Tools
# with a genuinely required field (player lookups) must keep requiring it.

# tools callable with no arguments at all
_FULLY_OPTIONAL_TOOLS = {
    "yahoo_get_roster",
    "yahoo_get_standings",
    "yahoo_get_scoreboard",
    "yahoo_search_free_agents",
    "yahoo_get_waivers",
    "yahoo_get_taken_players",
    "yahoo_get_league_settings",
    "yahoo_get_matchup",
    "yahoo_get_transactions",
    "yahoo_list_teams",
    "yahoo_get_draft_results",
    "yahoo_get_team_schedule",
    "yahoo_list_my_leagues",  # takes no params argument at all
}

# tools that must still demand `params`, since it carries a required field
_PARAMS_REQUIRED_TOOLS = {
    "yahoo_get_player_stats",
    "yahoo_get_player_ownership",
    "yahoo_get_players_batch",
    "yahoo_get_player_notes",
}


def _tool_schemas():
    """Ask the MCP server for the schemas it actually advertises to clients."""
    async def _collect():
        # mcp 2.0 snake_cased the model attribute (`inputSchema` -> `input_schema`);
        # the serialized wire field is still spec camelCase `inputSchema`.
        return {t.name: t.input_schema for t in await server.mcp.list_tools()}
    return asyncio.run(_collect())


def test_fully_optional_tools_do_not_require_params():
    schemas = _tool_schemas()
    for name in _FULLY_OPTIONAL_TOOLS:
        assert name in schemas, f"{name} is no longer registered"
        assert "params" not in schemas[name].get("required", []), (
            f"{name} requires `params` but all its fields are optional"
        )


def test_player_lookup_tools_still_require_params():
    schemas = _tool_schemas()
    for name in _PARAMS_REQUIRED_TOOLS:
        assert "params" in schemas[name].get("required", []), (
            f"{name} must keep requiring `params` (it carries a required field)"
        )


def test_input_models_are_frozen():
    # the shared default instances are safe only while nothing can mutate them
    p = server.ListTeamsInput()
    with pytest.raises(ValidationError):
        p.league_id = "99999"


# --- transaction player/data extraction -----------------------------------
#
# These were closures defined inside the transactions handler's nested loops,
# mutating dicts they captured from the enclosing scope (which ruff flags as
# B023). They are now module-level functions taking the target dict
# explicitly, so the tests below pin both the parsing and the property that
# made the closure form risky: no state carries between calls.


def test_txn_extract_name_handles_dict_and_string():
    assert server._txn_extract_name({"full": "Shohei Ohtani"}) == "Shohei Ohtani"
    assert server._txn_extract_name("Mookie Betts") == "Mookie Betts"
    # a dict without "full" degrades to a string rather than raising
    assert server._txn_extract_name({"first": "Mookie"}) == "{'first': 'Mookie'}"


def test_txn_player_fields_maps_pro_team_and_position():
    info = {}
    server._txn_player_fields(
        {
            "name": {"full": "Corbin Burnes"},
            "editorial_team_abbr": "BAL",
            "display_position": "SP",
        },
        info,
    )
    assert info == {"name": "Corbin Burnes", "pro_team": "BAL", "position": "SP"}


def test_txn_player_fields_ignores_absent_keys():
    info = {}
    server._txn_player_fields({"editorial_team_abbr": "LAD"}, info)
    assert info == {"pro_team": "LAD"}


def test_txn_data_fields_reads_dict_form():
    txn = {}
    server._txn_data_fields(
        {
            "transaction_data": {
                "type": "add",
                "destination_team_name": "Lincolnshire Poachers",
                "destination_team_key": "422.l.60467.t.5",
            }
        },
        txn,
    )
    assert txn["action"] == "add"
    assert txn["destination_team"] == "Lincolnshire Poachers"
    assert txn["destination_team_key"] == "422.l.60467.t.5"
    # no source on a waiver add
    assert "source_team" not in txn


def test_txn_data_fields_merges_list_wrapped_form():
    # Yahoo sometimes wraps transaction_data in a list of partial dicts
    txn = {}
    server._txn_data_fields(
        {
            "transaction_data": [
                {"type": "add/drop", "source_team_name": "Bangers"},
                {"source_team_key": "422.l.60467.t.2"},
            ]
        },
        txn,
    )
    assert txn["action"] == "add/drop"
    assert txn["source_team"] == "Bangers"
    assert txn["source_team_key"] == "422.l.60467.t.2"


def test_txn_data_fields_ignores_unusable_shape():
    txn = {}
    server._txn_data_fields({"transaction_data": "nonsense"}, txn)
    assert txn == {}


def test_txn_helpers_do_not_leak_state_between_calls():
    # the regression the closure form invited: one player's fields bleeding
    # into the next player's dict
    first, second = {}, {}
    server._txn_player_fields(
        {"name": {"full": "A"}, "editorial_team_abbr": "NYY"}, first
    )
    server._txn_player_fields({"name": {"full": "B"}}, second)
    assert first == {"name": "A", "pro_team": "NYY"}
    assert second == {"name": "B"}


def _txn_response(league1):
    return {"fantasy_content": {"league": [{"league_key": "470.l.1"}, league1]}}


def test_txn_block_reads_dict_and_list_wrapped_forms():
    block = {"count": 1, "0": {"transaction": []}}
    assert server._txn_block(_txn_response({"transactions": block})) == block
    assert server._txn_block(
        _txn_response([{"other": 1}, {"transactions": block}])
    ) == block


def test_txn_block_empty_list_when_nothing_matches_is_empty_dict():
    # Live 2026-11-02: types=trade in a league with no trades returns
    # "transactions": [] -- which crashed the handler on .items().
    assert server._txn_block(_txn_response({"transactions": []})) == {}


def test_txn_block_tolerates_malformed_responses():
    assert server._txn_block({}) == {}
    assert server._txn_block({"fantasy_content": {"league": [{}]}}) == {}
    assert server._txn_block(_txn_response("nope")) == {}


# --- transactions: client-side filtering + paging --------------------------
#
# Yahoo's own filters can't be trusted here (verified live 2026-11-02):
# ;types= lumps add and drop together, 400s on add/drop, and is ignored next
# to ;team_key=. So the handler filters exact types itself and pages back
# until it has `count` matches.

_LK = "470.l.1"


def _txn(tid, ttype, team):
    """One raw Yahoo transaction entry moving a player to/from ``team``."""
    td = (
        {"type": "drop", "source_team_key": f"{_LK}.t.{team}",
         "source_team_name": f"T{team}"}
        if ttype == "drop" else
        {"type": "add", "destination_team_key": f"{_LK}.t.{team}",
         "destination_team_name": f"T{team}"}
    )
    return {"transaction": [
        {"transaction_id": str(tid), "type": ttype, "status": "successful",
         "timestamp": str(1000 + tid)},
        {"players": {"count": 1, "0": {"player": [
            [{"name": {"full": f"P{tid}"}}],
            {"transaction_data": [td]},
        ]}}},
    ]}


def test_txn_parse_block_keeps_order_and_fields():
    block = {"0": _txn(9, "add", 4), "1": _txn(8, "drop", 2), "count": 2}
    out = server._txn_parse_block(block)
    assert [t["type"] for t in out] == ["add", "drop"]
    assert out[0]["players"][0]["destination_team_key"] == f"{_LK}.t.4"
    assert out[1]["players"][0]["source_team_key"] == f"{_LK}.t.2"


def test_txn_involves_matches_source_or_destination():
    add, drop = server._txn_parse_block({"0": _txn(1, "add", 4), "1": _txn(2, "drop", 4)})
    assert server._txn_involves(add, f"{_LK}.t.4")
    assert server._txn_involves(drop, f"{_LK}.t.4")
    assert not server._txn_involves(add, f"{_LK}.t.5")


class _PagedSession:
    """Serves a newest-first transaction list in pages, honoring ;count= and
    ;start= like Yahoo, and records each URL requested."""

    def __init__(self, txns):
        self.txns, self.urls = txns, []

    def get(self, url):
        import re
        self.urls.append(url)
        count = int(re.search(r";count=(\d+)", url).group(1))
        start = int(re.search(r";start=(\d+)", url).group(1))
        page = self.txns[start:start + count]
        block = {str(i): t for i, t in enumerate(page)}
        block["count"] = len(page)
        body = _txn_response({"transactions": block if page else []})
        return type("_Resp", (), {"status_code": 200, "json": lambda self: body})()


def _run_transactions(monkeypatch, txns, **kw):
    import json as _json
    session = _PagedSession(txns)
    sc = type("_SC", (), {"session": session})()
    lg = type("_LG", (), {"league_key": _LK})()
    lg.teams = lambda: {f"{_LK}.t.{n}": {} for n in range(1, 11)}
    monkeypatch.setattr(server, "_get_oauth_session", lambda: sc)
    monkeypatch.setattr(server, "_get_league", lambda sc, lid: lg)
    out = server.yahoo_get_transactions(
        server.GetTransactionsInput(**kw)
    )
    return _json.loads(out), session.urls


def test_transactions_type_filter_is_exact_and_pages_back(monkeypatch):
    # 60 add/drop-family moves; the only pure drops are deep in the history.
    txns = [_txn(100 - i, "add", 3) for i in range(60)]
    txns[45] = _txn(55, "drop", 3)
    txns[52] = _txn(48, "drop", 3)
    res, urls = _run_transactions(
        monkeypatch, txns, transaction_types=["drop"], count=2
    )
    assert [t["type"] for t in res["transactions"]] == ["drop", "drop"]
    assert len(urls) == 3  # paged 0, 25, 50 to find both
    assert all(";types=" not in u for u in urls)  # Yahoo's types filter unused


def test_transactions_skipped_entry_does_not_end_paging(monkeypatch):
    # An entry with no players section is skipped by the parser; the page it
    # was on is still full, so later pages must still be read.
    txns = [_txn(100 - i, "add", 3) for i in range(30)]
    txns[3] = {"transaction": [{"type": "commish"}]}
    txns[28] = _txn(72, "drop", 3)
    res, urls = _run_transactions(
        monkeypatch, txns, transaction_types=["drop"], count=1)
    assert res["count"] == 1
    assert len(urls) == 2


def test_transactions_add_does_not_include_add_drop(monkeypatch):
    txns = [_txn(3, "add/drop", 1), _txn(2, "add", 1), _txn(1, "add/drop", 1)]
    res, _ = _run_transactions(monkeypatch, txns, transaction_types=["add"])
    assert [t["type"] for t in res["transactions"]] == ["add"]


def test_transactions_team_filter_is_sent_to_yahoo(monkeypatch):
    txns = [_txn(i, "add", 4) for i in range(5)]
    res, urls = _run_transactions(monkeypatch, txns, team_number=4, count=3)
    assert res["count"] == 3
    assert f";team_key={_LK}.t.4" in urls[0]


def test_transactions_trade_only_narrows_server_side(monkeypatch):
    _, urls = _run_transactions(monkeypatch, [], transaction_types=["trade"])
    assert ";types=trade" in urls[0]


def test_transactions_null_count_defaults(monkeypatch):
    txns = [_txn(i, "add", 1) for i in range(30)]
    res, urls = _run_transactions(monkeypatch, txns, count=None)
    assert res["count"] == 25
    assert ";count=None" not in urls[0]


# --- per-league season resolution -----------------------------------------
#
# The season a stat sort should target belongs to the league, not the wall
# clock: an NFL season runs into January, so the calendar year is wrong for a
# football league for weeks. Discovery already carries each league's own
# season, and it stays right for an MLB and an NFL league simultaneously --
# which a single configured YAHOO_SEASON cannot.


def test_season_for_reads_the_leagues_own_season(monkeypatch):
    monkeypatch.setattr(server, "_get_my_leagues", lambda sc: _MINE)
    assert server._season_for(None, "470.l.70000") == 2026
    assert server._season_for(None, "458.l.12345") == 2026


def test_season_for_is_per_league_not_global(monkeypatch):
    # the case a single env var cannot serve: two sports, two seasons at once
    mixed = [
        {**_MINE[0], "season": "2027"},   # MLB has rolled over
        {**_MINE[1], "season": "2026"},   # NFL is still mid-season in January
    ]
    monkeypatch.setattr(server, "_get_my_leagues", lambda sc: mixed)
    assert server._season_for(None, "458.l.12345") == 2027
    assert server._season_for(None, "470.l.70000") == 2026


def test_season_for_returns_none_for_unknown_key(monkeypatch):
    monkeypatch.setattr(server, "_get_my_leagues", lambda sc: _MINE)
    assert server._season_for(None, "999.l.00000") is None


def test_season_for_returns_none_when_discovery_unavailable(monkeypatch):
    # [] means discovery failed -- caller falls back rather than guessing
    monkeypatch.setattr(server, "_get_my_leagues", lambda sc: [])
    assert server._season_for(None, "470.l.70000") is None


def test_season_for_tolerates_missing_or_unparsable_season(monkeypatch):
    # _parse_my_leagues emits "" when Yahoo omits the field
    monkeypatch.setattr(
        server,
        "_get_my_leagues",
        lambda sc: [{"league_key": "470.l.70000", "season": ""}],
    )
    assert server._season_for(None, "470.l.70000") is None

    monkeypatch.setattr(
        server,
        "_get_my_leagues",
        lambda sc: [{"league_key": "470.l.70000", "season": "not-a-year"}],
    )
    assert server._season_for(None, "470.l.70000") is None


# --- team listing -----------------------------------------------------------
#
# Yahoo wraps each manager as {"manager": {...}} inside the managers list;
# reading the nickname off the list item itself made every team "Unknown".


def test_team_manager_name_unwraps_yahoo_manager_node():
    tinfo = {"managers": [{"manager": {"manager_id": "4", "nickname": "Kyle"}}]}
    assert server._team_manager_name(tinfo) == "Kyle"


def test_team_manager_name_takes_first_of_co_managers():
    tinfo = {"managers": [
        {"manager": {"nickname": "Primary"}},
        {"manager": {"nickname": "Co"}},
    ]}
    assert server._team_manager_name(tinfo) == "Primary"


def test_team_manager_name_falls_back_to_unknown():
    assert server._team_manager_name({}) == "Unknown"
    assert server._team_manager_name({"managers": []}) == "Unknown"
    assert server._team_manager_name({"managers": [{"manager": {}}]}) == "Unknown"
    # Yahoo hides some nicknames as "--hidden--"; that is still a real value.
    hidden = {"managers": [{"manager": {"nickname": "--hidden--"}}]}
    assert server._team_manager_name(hidden) == "--hidden--"


# --- roster stats enrichment ------------------------------------------------
#
# include_stats fetches season totals (;out=stats) and, unless a single 'day'
# was asked for, the scoring week's stats (/stats;type=week;week=N). In a
# points league both carry player_points, surfaced as points / week_points.


def _players_response(entries):
    block = {str(i): {"player": e} for i, e in enumerate(entries)}
    block["count"] = len(entries)
    return {"fantasy_content": {"league": [{"league_key": _LK}, {"players": block}]}}


def _with_points(entry, total, stats=None):
    import copy
    e = copy.deepcopy(entry)
    e[1]["player_points"]["total"] = total
    if stats is not None:
        e[1]["player_stats"]["stats"] = stats
    return e


class _StatsSession:
    """Serves season vs per-period (week/date) player stats by URL shape and
    records each URL requested."""

    def __init__(self, season, period):
        self.season, self.period, self.urls = season, period, []

    def get(self, url):
        self.urls.append(url)
        body = self.period if "/stats;type=" in url else self.season
        return type("_Resp", (), {"status_code": 200, "json": lambda self: body})()


def _run_roster(monkeypatch, *, period_empty=False, **kw):
    import json as _json

    from tests import fixtures as fx
    from yahoo_parsers import build_scoring_config

    season = _players_response([_with_points(
        fx.PLAYER_ENTRY_POINTS_WEEK, "175.60",
        [{"stat": {"stat_id": "4", "value": "2101"}}],
    )])
    # Baseball's weekly response: the player comes back with meta only.
    period = (_players_response([[fx.PLAYER_ENTRY_POINTS_WEEK[0]]])
              if period_empty else _players_response([fx.PLAYER_ENTRY_POINTS_WEEK]))
    session = _StatsSession(season, period)
    sc = type("_SC", (), {"session": session})()
    tk = f"{_LK}.t.4"
    team = type("_TM", (), {})()
    team.roster = lambda **kw: [{"player_id": "32671", "name": "Joe Burrow"}]
    lg = type("_LG", (), {"league_key": _LK})()
    lg.teams = lambda: {tk: {"name": "Poachers", "is_owned_by_current_login": 1}}
    lg.to_team = lambda key: team
    lg.current_week = lambda: 8
    monkeypatch.setattr(server, "_get_oauth_session", lambda: sc)
    monkeypatch.setattr(server, "_get_league", lambda sc, lid: lg)
    monkeypatch.setattr(server, "_get_scoring_config",
                        lambda sc, lg: build_scoring_config(fx.SETTINGS_RAW_POINTS))
    out = server.yahoo_get_roster(server.GetRosterInput(**kw))
    return _json.loads(out), session.urls


def test_roster_include_stats_adds_season_and_current_week_points(monkeypatch):
    res, urls = _run_roster(monkeypatch, include_stats=True)
    p = res["players"][0]
    assert p["stats"] == {"Pass Yds": 2101}
    assert p["points"] == 175.6
    assert p["week_stats"] == {"Pass Yds": 462, "Pass TD": 5, "Int": 3}
    assert p["week_points"] == 42.48
    assert res["stats_week"] == 8  # resolved to the current week
    assert any("/stats;type=week;week=8" in u for u in urls)
    assert p["bye_week"] == 6  # from the season fetch's player meta
    season_url = next(u for u in urls if "/stats;type=" not in u)
    assert ";out=stats,percent_owned,percent_started" in season_url


def test_roster_include_stats_uses_requested_week(monkeypatch):
    res, urls = _run_roster(monkeypatch, include_stats=True, week=3)
    assert res["stats_week"] == 3
    assert any("/stats;type=week;week=3" in u for u in urls)


def test_roster_include_stats_with_day_fetches_that_day(monkeypatch):
    res, urls = _run_roster(monkeypatch, include_stats=True, day="2026-11-01")
    p = res["players"][0]
    assert p["points"] == 175.6
    assert p["day_stats"] == {"Pass Yds": 462, "Pass TD": 5, "Int": 3}
    assert "week_stats" not in p and "week_points" not in p
    assert "stats_week" not in res
    assert any("/stats;type=date;date=2026-11-01" in u for u in urls)
    assert not any("type=week" in u for u in urls)


def test_roster_weekly_stats_absent_when_sport_serves_none(monkeypatch):
    # Baseball: Yahoo answers type=week with meta-only players. The roster
    # still returns season stats and simply omits the weekly fields.
    res, _ = _run_roster(monkeypatch, include_stats=True, period_empty=True)
    p = res["players"][0]
    assert p["stats"] == {"Pass Yds": 2101}
    assert "week_stats" not in p and "week_points" not in p
    assert "stats_week" not in res


def test_roster_without_include_stats_makes_no_stats_calls(monkeypatch):
    res, urls = _run_roster(monkeypatch)
    assert urls == []
    assert "points" not in res["players"][0]
    assert "stats_week" not in res


# --- draft results ----------------------------------------------------------


class _DraftSession:
    """Serves draftresults and the players/draft_analysis lookup; records URLs."""

    def __init__(self, draft, players):
        self.draft, self.players, self.urls = draft, players, []

    def get(self, url):
        self.urls.append(url)
        body = self.draft if "/draftresults" in url else self.players
        resp = type("_Resp", (), {"status_code": 200, "json": lambda self: body})()
        resp.raise_for_status = lambda: None
        return resp


def _run_draft(monkeypatch, **kw):
    import json as _json

    from tests import fixtures as fx
    from yahoo_parsers import build_scoring_config

    session = _DraftSession(
        fx.DRAFT_RESULTS_RAW, _players_response([fx.PLAYER_ENTRY_DRAFT_ANALYSIS])
    )
    sc = type("_SC", (), {"session": session})()
    lk = "470.l.1529868"
    lg = type("_LG", (), {"league_key": lk})()
    lg.teams = lambda: {f"{lk}.t.{n}": {"name": f"Team {n}"} for n in range(1, 11)}
    monkeypatch.setattr(server, "_get_oauth_session", lambda: sc)
    monkeypatch.setattr(server, "_get_league", lambda sc, lid: lg)
    monkeypatch.setattr(server, "_resolved_league_id", lambda lg: "1529868")
    monkeypatch.setattr(server, "_get_scoring_config",
                        lambda sc, lg: build_scoring_config(fx.SETTINGS_RAW_POINTS))
    out = server.yahoo_get_draft_results(server.GetDraftResultsInput(**kw))
    if out.startswith("Error:"):
        return out, session.urls
    return _json.loads(out), session.urls


def test_draft_results_merges_players_and_analysis(monkeypatch):
    res, urls = _run_draft(monkeypatch)
    assert res["pick_count"] == 3
    assert [p["pick"] for p in res["picks"]] == [1, 2, 3]
    bijan = res["picks"][1]
    assert bijan["team_name"] == "Team 4"
    assert bijan["player"]["name"] == "Bijan Robinson"
    assert bijan["player"]["pro_team"] == "Atl"
    assert bijan["player"]["draft_analysis"]["average_pick"] == 2.1
    # all three keys fetched in one batched /draft_analysis call
    assert sum("/draft_analysis" in u for u in urls) == 1
    # a player the lookup didn't return still shows its key, not a crash
    assert res["picks"][0]["player"] == {"player_key": "470.p.40059"}


def test_draft_results_team_filter(monkeypatch):
    res, _ = _run_draft(monkeypatch, team_number=4)
    assert res["team_key"] == "470.l.1529868.t.4"
    assert [p["pick"] for p in res["picks"]] == [2]


def test_draft_results_unknown_team_is_an_error(monkeypatch):
    monkeypatch.setattr(server, "_resolve_team_key", lambda lg, teams, n: None)
    res, urls = _run_draft(monkeypatch, team_number=30)
    assert res.startswith("Error: Team number 30 not found")
    assert urls == []  # rejected before any Yahoo call


# --- team schedule ----------------------------------------------------------


def _run_schedule(monkeypatch, **kw):
    import json as _json

    from tests import fixtures as fx
    from yahoo_parsers import build_scoring_config

    urls = []

    class _S:
        def get(self, url):
            urls.append(url)
            r = type("_Resp", (), {"status_code": 200,
                                   "json": lambda self: fx.SCHEDULE_RAW_POINTS})()
            r.raise_for_status = lambda: None
            return r

    sc = type("_SC", (), {"session": _S()})()
    lk = "470.l.1529868"
    lg = type("_LG", (), {"league_key": lk})()
    lg.teams = lambda: {
        f"{lk}.t.{n}": {"name": f"Team {n}", "is_owned_by_current_login": int(n == 4)}
        for n in range(1, 11)
    }
    monkeypatch.setattr(server, "_get_oauth_session", lambda: sc)
    monkeypatch.setattr(server, "_get_league", lambda sc, lid: lg)
    monkeypatch.setattr(server, "_resolved_league_id", lambda lg: "1529868")
    monkeypatch.setattr(server, "_get_scoring_config",
                        lambda sc, lg: build_scoring_config(fx.SETTINGS_RAW_POINTS))
    out = server.yahoo_get_team_schedule(server.GetTeamScheduleInput(**kw))
    return (out if out.startswith("Error:") else _json.loads(out)), urls


def test_team_schedule_defaults_to_own_team_in_one_call(monkeypatch):
    res, urls = _run_schedule(monkeypatch)
    assert res["team_key"] == "470.l.1529868.t.4"
    assert res["scoring"] == "points"
    assert res["week_count"] == 2 and [w["week"] for w in res["weeks"]] == [1, 15]
    assert len(urls) == 1 and urls[0].endswith("team/470.l.1529868.t.4/matchups?format=json")


def test_team_schedule_unknown_team_is_an_error(monkeypatch):
    monkeypatch.setattr(server, "_resolve_team_key", lambda lg, teams, n: None)
    res, urls = _run_schedule(monkeypatch, team_number=30)
    assert res.startswith("Error: Team number 30 not found") and urls == []


def test_players_batch_is_league_scoped_and_surfaces_flags(monkeypatch):
    # is_undroppable is league-specific: the bare players;player_keys=
    # endpoint says "0" for a player the league marks undroppable, so the
    # batch must ask in the league's context and read league[1].players.
    import json as _json

    from tests import fixtures as fx

    urls = []
    entry = fx.PLAYER_ENTRY_UNDROPPABLE + [{"player_stats": {"stats": []}}]
    body = _players_response([entry])

    class _S:
        def get(self, url):
            urls.append(url)
            r = type("_Resp", (), {"status_code": 200, "text": "x",
                                   "json": lambda self: body})()
            r.raise_for_status = lambda: None
            return r

    sc = type("_SC", (), {"session": _S()})()
    lg = type("_LG", (), {"league_key": _LK})()
    monkeypatch.setattr(server, "_get_oauth_session", lambda: sc)
    monkeypatch.setattr(server, "_get_league", lambda sc, lid: lg)
    monkeypatch.setattr(server, "_resolve_player_key", lambda lg, n: "470.p.30977")
    out = _json.loads(server.yahoo_get_players_batch(
        server.GetPlayersBatchInput(player_names=["Josh Allen"])))
    assert urls[0].startswith(
        f"https://fantasysports.yahooapis.com/fantasy/v2/league/{_LK}/players;")
    assert out["players"][0]["name"] == "Josh Allen"
    assert out["players"][0]["is_undroppable"] is True


def test_format_player_surfaces_flags_from_raw_meta():
    # Player-lookup paths hand _format_player raw meta.
    out = server._format_player({
        "name": "Josh Allen", "is_undroppable": "1",
        "is_keeper": {"status": False, "cost": False, "kept": False},
    })
    assert out["is_undroppable"] is True and "keeper" not in out
    assert "is_undroppable" not in server._format_player(
        {"name": "X", "is_undroppable": "0"})


# --- Host validation on the built ASGI app --------------------------------
#
# The transport_security wiring in build_app() is a production-only failure
# mode: lose it and the transport falls back to a loopback-only allowlist,
# which 421s every request the tunnel forwards as bare `Host: localhost` --
# a hard outage that looks like "claude.ai can't connect". Nothing else in
# the suite builds the ASGI app, so these drive it through starlette's
# TestClient (in-process, no sockets, no network) and assert the actual
# status codes rather than that some argument was passed.

_INIT_REQUEST = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}


@pytest.fixture
def offline_lifespan(monkeypatch):
    """Keep app startup off the network.

    Entering TestClient runs the app's lifespan, which would otherwise build a
    real Yahoo session from the repo-root ``oauth2.json`` and call the live
    API. ``app_lifespan`` already degrades gracefully on failure, so raising
    here keeps these tests offline without special-casing anything.
    """

    def _no_session():
        raise RuntimeError("offline test: no Yahoo session")

    monkeypatch.setattr(server, "_get_oauth_session", _no_session)


def _status_for_host(host):
    """POST an initialize request with an explicit Host header.

    Builds a fresh app per call: the streamable-HTTP session manager refuses
    to run twice, so one app cannot serve two requests here.
    """
    from starlette.testclient import TestClient

    with TestClient(server.build_app()) as client:
        return client.post(
            "/mcp",
            json=_INIT_REQUEST,
            headers={"Host": host, "Accept": "application/json, text/event-stream"},
        ).status_code


def test_build_app_honors_configured_allowed_hosts(offline_lifespan, monkeypatch):
    # Stands in for MCP_ALLOWED_HOSTS=localhost on the deployment: the bare
    # host the cloudflared tunnel actually forwards must be accepted, and
    # anything unlisted must still be rejected (allowlist live, not bypassed).
    monkeypatch.setattr(
        server,
        "_transport_security",
        server.TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=server._LOOPBACK_HOSTS + ["localhost"],
            allowed_origins=server._LOOPBACK_ORIGINS,
        ),
    )
    assert _status_for_host("localhost") == 200
    assert _status_for_host("evil.example") == 421


def test_build_app_without_config_keeps_stock_loopback_only(
    offline_lifespan, monkeypatch
):
    # MCP_ALLOWED_HOSTS unset -> None -> the library's stock allowlist. Pins
    # the gotcha the deployment depends on: the built-in loopback entries are
    # `host:port` forms, so a *bare* `localhost` (no port) is NOT covered and
    # must be listed explicitly. If a future mcp release starts accepting it,
    # this test fails and the deployment note needs revisiting.
    monkeypatch.setattr(server, "_transport_security", None)
    assert _status_for_host("localhost") == 421
    assert _status_for_host("127.0.0.1:8000") == 200


# --- app lifespan -------------------------------------------------------------
#
# Only setup is guarded. With the yield inside the try, an exception thrown
# into the running lifespan was caught and answered with a second yield, which
# asynccontextmanager reports as "generator didn't stop after athrow()" --
# hiding the real error.


async def _raise_inside_lifespan(exc):
    async with server.app_lifespan(None) as state:
        assert state is not None
        raise exc


@pytest.mark.parametrize("init_ok", [True, False])
def test_lifespan_propagates_errors_raised_while_running(monkeypatch, init_ok):
    if init_ok:
        monkeypatch.setattr(server, "_get_oauth_session", lambda: object())
        monkeypatch.setattr(server, "_get_league", lambda sc, lid: object())
    else:
        def _fail():
            raise RuntimeError("offline test: no Yahoo session")
        monkeypatch.setattr(server, "_get_oauth_session", _fail)
    with pytest.raises(KeyError, match="while serving"):
        asyncio.run(_raise_inside_lifespan(KeyError("while serving")))


def test_lifespan_degrades_when_setup_fails(monkeypatch):
    def _fail():
        raise RuntimeError("no creds")
    monkeypatch.setattr(server, "_get_oauth_session", _fail)

    async def _enter():
        async with server.app_lifespan(None) as state:
            return state

    state = asyncio.run(_enter())
    assert state["sc"] is None and state["init_error"] == "no creds"
