"""Pydantic input models for the MCP tools — the server's input contract.

These declare and validate the arguments each ``@mcp.tool`` handler accepts;
the MCP server turns them into the JSON schema advertised to clients, so the
class and field names are part of the public contract (don't rename without
treating it as a breaking change). Pure declarations — no validators and no
dependency on the Yahoo client or parsers — so they live apart from
``server.py``, which imports the ones it annotates handlers with.
"""

from enum import StrEnum
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

# Shared description for the per-call league override so it reads consistently
# across every tool's schema.
_LEAGUE_ID_DESC = (
    "Yahoo numeric league id (e.g. '60467') to target a specific league. "
    "Omit to use the server's default league. Call yahoo_list_my_leagues to "
    "discover the leagues this account belongs to."
)

# A league id is a bare integer in Yahoo's URLs; enforce that here so a crafted
# value can't inject extra path/filter segments when it's interpolated into a
# Yahoo API URL (the override is otherwise only validated against the account's
# leagues when league discovery succeeds — see _get_league).
_LEAGUE_ID_PATTERN = r"^\d+$"

# Sport-neutral position and sort help, shared across the player-collection
# tools. Position codes and stat abbreviations differ by sport, so these give
# examples for both baseball and football rather than assuming one.
_POSITION_DESC = (
    "Filter by position using your league's position codes. Baseball: C, 1B, "
    "2B, 3B, SS, OF, Util, SP, RP. Football: QB, RB, WR, TE, K, DEF (plus flex "
    "W/R/T). If omitted, returns all positions."
)
_SORT_DESC = (
    "Sort order. Named values Yahoo accepts verbatim: AR (actual rank, "
    "default), OR (overall rank), NAME, PTS, O_AR. Stat abbreviations translate "
    "to Yahoo stat IDs server-side — baseball has a built-in table (R, H, HR, "
    "RBI, SB, BB, K, AVG, OBP, SLG, OPS, TB, 2B, 3B; IP, W, L, SV, BS, HLD, "
    "ERA, WHIP, K9; K means pitcher strikeouts with an SP/RP/P position "
    "filter, batter strikeouts with any other, and the league's own scored K "
    "with none), and any league's own category labels also resolve (e.g. "
    "football 'Pass Yds', 'Rec TD'). A numeric Yahoo stat ID (e.g. '7') always "
    "works. Note: PTS returns no results in a head-to-head *categories* league "
    "(e.g. this baseball league) — sort by AR or a stat there — but is the "
    "natural sort in a *points* league (typical fantasy football)."
)


class LeagueScopedInput(BaseModel):
    """Base for tools that operate on a single league.

    Carries the optional ``league_id`` override (falling back to the server's
    configured default) plus the shared model config, so every league-scoped
    tool advertises the field identically. Subclasses add their own fields.

    ``frozen=True`` because handlers whose fields are all optional take a
    shared default instance (``params: ListTeamsInput = ListTeamsInput()``,
    evaluated once at import) so the ``params`` object itself is not required
    in the advertised schema. Freezing makes that sharing structurally safe:
    a handler cannot mutate the default and leak state into later requests.
    Handlers only read ``params``, so nothing depends on mutability.
    """
    model_config = ConfigDict(
        str_strip_whitespace=True, extra="forbid", frozen=True
    )

    league_id: Optional[str] = Field(
        default=None, description=_LEAGUE_ID_DESC, pattern=_LEAGUE_ID_PATTERN
    )


class GetStandingsInput(LeagueScopedInput):
    """Input for retrieving league standings (league override only)."""


class GetLeagueSettingsInput(LeagueScopedInput):
    """Input for retrieving league settings (league override only)."""


class ListTeamsInput(LeagueScopedInput):
    """Input for listing teams (league override only)."""


class GetRosterInput(LeagueScopedInput):
    """Input for retrieving a team's roster."""

    team_number: Optional[int] = Field(
        default=None,
        description=(
            "Team number in the league (1-based). "
            "If omitted, returns the authenticated user's team roster."
        ),
        ge=1,
        le=30,
    )
    week: Optional[int] = Field(
        default=None,
        description="Scoring week number. If omitted, returns the current week.",
        ge=1,
        le=26,
    )
    day: Optional[str] = Field(
        default=None,
        description=(
            "Specific date in YYYY-MM-DD format to view the roster as it was "
            "(or is) set for that day. Useful for checking past lineups or "
            "planning future ones. Mutually exclusive with 'week'; if both are "
            "provided, 'day' takes precedence."
        ),
        pattern=r"^\d{4}-\d{2}-\d{2}$",
    )
    include_stats: bool = Field(
        default=False,
        description=(
            "When true, enrich each rostered player with their season totals "
            "('stats') plus the roster's period: 'day_stats' when 'day' is "
            "given, else 'week_stats' for 'week' or the current week "
            "(football only — Yahoo serves no weekly player stats for "
            "baseball). In a points league players also get season and "
            "weekly fantasy points ('points', 'week_points'). Also adds "
            "'bye_week' (football), percent owned/started with their deltas, "
            "and 'is_undroppable' / 'keeper' when set. Two extra batched "
            "calls. Default false keeps the roster lightweight."
        ),
    )


class SearchFreeAgentsInput(LeagueScopedInput):
    """Input for searching free agents."""

    position: Optional[str] = Field(default=None, description=_POSITION_DESC)
    sort: Optional[str] = Field(default="AR", description=_SORT_DESC)
    count: Optional[int] = Field(
        default=25,
        description="Number of results to return (default 25, max 50).",
        ge=1,
        le=50,
    )
    status: Optional[str] = Field(
        default="FA",
        description=(
            "Player availability status. FA = free agents only, "
            "W = waivers, A = all available (FA + W). Default: FA."
        ),
    )
    time_period: Optional[Literal["season", "lastweek", "lastmonth", "biweekly"]] = Field(
        default=None,
        description=(
            "Time window for stat/category sorts: season (default), lastweek, "
            "lastmonth, or biweekly (last two weeks). Use lastweek/biweekly to "
            "surface players in good recent form for waiver pickups. Only "
            "affects stat-based sorts; ignored for AR/OR/NAME. (Displayed stats "
            "remain season totals; the window controls the ranking order.)"
        ),
    )


class GetWaiversInput(LeagueScopedInput):
    """Input for listing players currently on waivers."""

    position: Optional[str] = Field(default=None, description=_POSITION_DESC)
    sort: Optional[str] = Field(default="AR", description=_SORT_DESC)
    count: Optional[int] = Field(
        default=25,
        description="Number of results to return (default 25, max 50).",
        ge=1,
        le=50,
    )
    time_period: Optional[Literal["season", "lastweek", "lastmonth", "biweekly"]] = Field(
        default=None,
        description=(
            "Time window for stat/category sorts: season (default), lastweek, "
            "lastmonth, or biweekly. Use lastweek/biweekly to surface players "
            "in good recent form. Only affects stat-based sorts; displayed "
            "stats remain season totals."
        ),
    )


class GetTakenPlayersInput(LeagueScopedInput):
    """Input for listing all rostered (taken) players across the league."""

    position: Optional[str] = Field(default=None, description=_POSITION_DESC)
    sort: Optional[str] = Field(default="AR", description=_SORT_DESC)
    count: Optional[int] = Field(
        default=300,
        description=(
            "Number of results to return (default 300 — enough to cover every "
            "rostered player in a typical league; max 500)."
        ),
        ge=1,
        le=500,
    )
    time_period: Optional[Literal["season", "lastweek", "lastmonth", "biweekly"]] = Field(
        default=None,
        description=(
            "Time window for stat/category sorts: season (default), lastweek, "
            "lastmonth, or biweekly. Only affects stat-based sorts; displayed "
            "stats remain season totals."
        ),
    )


class GetPlayerStatsInput(LeagueScopedInput):
    """Input for getting player statistics."""

    player_name: str = Field(
        ...,
        description="Full or partial player name to search for (e.g. 'Ohtani', 'Mahomes').",
        min_length=2,
        max_length=100,
    )


class GetPlayerOwnershipInput(LeagueScopedInput):
    """Input for looking up player ownership."""

    player_name: str = Field(
        ...,
        description="Full or partial player name to look up (e.g. 'Ohtani', 'Mahomes').",
        min_length=2,
        max_length=100,
    )


class GetScoreboardInput(LeagueScopedInput):
    """Input for retrieving the league scoreboard."""

    week: Optional[int] = Field(
        default=None,
        description="Scoring week number. If omitted, returns the current week.",
        ge=1,
        le=26,
    )


class GetMatchupInput(LeagueScopedInput):
    """Input for getting a specific team's matchup details."""

    team_number: Optional[int] = Field(
        default=None,
        description=(
            "Team number (1-based) to get matchup for. "
            "If omitted, returns the authenticated user's matchup."
        ),
        ge=1,
        le=30,
    )
    week: Optional[int] = Field(
        default=None,
        description="Scoring week. If omitted, returns the current week.",
        ge=1,
        le=26,
    )


class TransactionType(StrEnum):
    """Types of transactions to filter by."""
    ADD = "add"
    DROP = "drop"
    ADD_DROP = "add/drop"
    TRADE = "trade"


class GetTransactionsInput(LeagueScopedInput):
    """Input for retrieving league transaction history."""

    transaction_types: Optional[list[TransactionType]] = Field(
        default=None,
        description=(
            "Filter by transaction type(s). Options: add, drop, add/drop, trade. "
            "If omitted, returns all transaction types."
        ),
    )
    team_number: Optional[int] = Field(
        default=None,
        description=(
            "Filter to transactions involving a specific team (1-based). "
            "If omitted, returns transactions for all teams."
        ),
        ge=1,
        le=30,
    )
    count: Optional[int] = Field(
        default=25,
        description="Number of transactions to return (default 25, max 50).",
        ge=1,
        le=50,
    )


class GetTeamScheduleInput(LeagueScopedInput):
    """Input for a team's full-season schedule of matchups."""

    team_number: Optional[int] = Field(
        default=None,
        description=(
            "Team number (1-based). If omitted, returns the authenticated "
            "user's team schedule."
        ),
        ge=1,
        le=30,
    )


class GetDraftResultsInput(LeagueScopedInput):
    """Input for retrieving the league's draft results."""

    team_number: Optional[int] = Field(
        default=None,
        description=(
            "Limit to one team's picks (1-based team number). "
            "If omitted, returns every pick in the draft."
        ),
        ge=1,
        le=30,
    )


class GetPlayersBatchInput(LeagueScopedInput):
    """Input for batch player lookup."""

    player_names: list[str] = Field(
        ...,
        description="List of player names to resolve and fetch in one batched Yahoo API call.",
        min_length=1,
        max_length=25,
    )


class GetPlayerNotesInput(LeagueScopedInput):
    """Input for fetching a single player's notes / injury status."""

    player_name: str = Field(
        ...,
        description="Full or partial player name. A player_key (e.g. '470.p.12345', 'nfl.p.12345') is also accepted.",
        min_length=1,
    )
