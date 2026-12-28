# CLAUDE.md

Guidance for Claude Code when working in this repository. Keep this file
current — when behavior, structure, or conventions change, update this file in
the same commit.

> Maintainer note: environment-specific deployment details and league facts
> live in a local, gitignored `CLAUDE.local.md` (auto-loaded alongside this
> file), not in the public repo.

## Project overview

This is a **Model Context Protocol (MCP) server** that exposes Yahoo Fantasy
Sports data as read-only tools — **baseball and football** (the design is
sport-agnostic; other Yahoo games follow the same paths). It is written in
**Python** and serves a **remote MCP endpoint over streamable HTTP** at the
`/mcp` path. Sport-specific framing (head-to-head **categories** vs **points**
scoring) is derived from each league's own settings at runtime, not hard-coded —
see `build_scoring_config` / `is_points_league` below.

- **Upstream API:** Yahoo Fantasy Sports API (OAuth2). The server holds a Yahoo refresh token and mints access tokens to call Yahoo.
- **Python version:** requires `>=3.13` (`pyproject.toml`), matching CI and the deploy host; avoid relying on syntax/stdlib newer than 3.13.
- **Dependency management:** `uv`

## Key files

The codebase is split across four modules along stable seams — this
modularization is **complete**; respect these boundaries rather than
re-consolidating into one file or splitting further without a clear reason.
Keep each module's concern intact: parsers stay pure (no network/OAuth/MCP),
schemas stay declarative, config stays env-only, and the Yahoo client + tool
wiring stay in `server.py`.

- `server.py` — main server and entrypoint: MCP tool definitions, the Yahoo client, OAuth/token handling, free-agent request-building (`_resolve_sort`, `_fetch_free_agents_raw`, `_season_for`), the batched by-key player fetch `_fetch_players_by_keys` (any sub-resource suffix — `;out=stats`, `/stats;type=week;week=N`, `/draft_analysis`) with `_fetch_player_stats_by_keys` on top, `_format_player`, the transaction extraction helpers (`_txn_extract_name`, `_txn_player_fields`, `_txn_data_fields` — module-level on purpose: they were closures nested two loops deep in the transactions handler, mutating captured dicts), and the `_handle_error` formatter.
- `config.py` — runtime configuration loaded from environment variables (`load_config()` → a frozen `Config` dataclass). `server.py` calls it once at import (`cfg = load_config()`) so misconfiguration fails loudly at startup. `YAHOO_LEAGUE_ID` is **required** (no default — a fork must set its own) and serves as the **default** league; tools also accept a per-call `league_id` override (see below). `YAHOO_SPORT` is a comma-separated list of game codes → `cfg.sports` (a tuple; default `("mlb",)`), with a `default_sport` property (the first entry, used to construct a league key when discovery is unavailable and for the `yfa.Game` game-id lookup). Set it to e.g. `mlb,nfl` to serve both sports from one deployment. `YAHOO_SEASON` is optional (auto-detects the current season when unset) and is deliberately a **fallback**, not the primary source: per-league season resolution goes through `_season_for` (see `yahoo_search_free_agents` below), since one global value can't be right for two sports at once. `YAHOO_OAUTH_FILE` overrides the creds path. `MCP_ALLOWED_HOSTS` is optional (comma-separated): extra `Host` header values the streamable-HTTP transport's DNS-rebinding protection should accept, for serving behind a reverse proxy/tunnel that forwards a non-loopback `Host`. Loopback hosts are always allowed; unset keeps stock loopback-only behavior. The value is deployment-specific, so it stays in the environment, not the repo (the public hostname never enters version control). **Gotcha:** the built-in loopback allowlist only matches `host:port` forms (`localhost:*`, `127.0.0.1:*`), so a proxy/tunnel that forwards a *bare* host with no port — commonly `Host: localhost` — is **not** covered and must be listed explicitly (add `localhost` to `MCP_ALLOWED_HOSTS`). The symptom of a missing entry is `421` with `Invalid Host header: <value>` in the logs; add exactly that value.
- `yahoo_parsers.py` — the pure Yahoo response parsers/normalizers (no network, no OAuth, no MCP): `_to_int`/`_to_number`, `_flatten_raw_yahoo_player`, `_extract_team_summary`, `_parse_matchup_node`, `_points_matchup_node`, `_parse_matchup`, `_parse_scoreboard`, `_parse_team_season_stats`, `_rank_season_categories`, `_parse_standings`, `_parse_team_schedule` (one compact entry per week of `team/{key}/matchups`), `_overall_result` (a matchup's win/loss/tie from `winner_team_key`/`is_tied`, shared by the points framing and the schedule), `_player_flags` (`is_undroppable`/`keeper`, emitted only when set), `_parse_draft_results`, `_team_activity` (normalizes `lg.teams()` waiver/transaction/draft fields), `_value_and_delta` (percent owned/started value + delta), `_resolve_team_key`, and `_parse_my_leagues` (flattens the `users/games/leagues` response into the account's `{league_id, league_key, name, season, game_code}` list). Scoring is **not** hard-coded: `build_scoring_config()` derives a `ScoringConfig` (labels, scored stat_ids in display order, lower-is-better set, **and an `is_points_league` flag**) from the league's own `settings` response, and the labeling/ranking parsers take that config as an argument — so the server adapts to any league's categories **and to its scoring model**. `is_points_league` is detected from a `stat_modifiers` block (points leagues price each stat; a categories league has none) or `scoring_type == "point"`; when true, `_parse_matchup_node` delegates to `_points_matchup_node` (winner from the matchup-level `winner_team_key`/`is_tied`, each team's fantasy total as `points`, stat lines as informational `stat_lines`) instead of the per-category win/loss framing, and standings skip category ranking (`_parse_standings` surfaces `points_for`/`points_against` instead). This is the unit-test target (the repo's main source of bugs); `server.py` imports from it.
- `schemas.py` — the Pydantic input models (`GetRosterInput`, `SearchFreeAgentsInput`, `GetMatchupInput`, the `TransactionType` enum, etc.): the MCP tools' input contract. They share a `LeagueScopedInput` base carrying the optional `league_id` override, so every league-scoped tool advertises it identically (the otherwise-argument-less tools — standings, settings, list-teams — get `GetStandingsInput`/`GetLeagueSettingsInput`/`ListTeamsInput`, which add nothing but that field). The MCP server (`MCPServer`, `mcp.server`) turns these into the JSON schema advertised to clients, so class/field names are part of the public contract — renaming is a breaking change. `server.py` imports the models it annotates handlers with. The base sets `frozen=True`: handlers whose fields are **all** optional take a shared default instance (`params: ListTeamsInput = ListTeamsInput()`, evaluated once at import) so `params` itself is absent from the schema's `required` list and clients can call those tools with `{}` rather than the redundant `{"params": {}}` (added in v2.1.0). Freezing makes the shared default structurally safe — a handler can't mutate it and leak state into later requests. **Keep the two in sync:** a model that gains a *required* field must lose its default in the handler signature, or the tool advertises callable-with-no-args and then fails at validation. The four player-lookup tools (`player_stats`, `player_ownership`, `players_batch`, `player_notes`) carry required fields and therefore still require `params`; `tests/test_server_helpers.py` asserts that split against the real advertised schemas.
- **Yahoo OAuth credentials** load from `oauth2.json` in the repo root (override the path with the `YAHOO_OAUTH_FILE` env var). The file holds the `consumer_key`/`consumer_secret` plus the access + refresh tokens; `yahoo_oauth.OAuth2` refreshes the access token automatically when expired (`_get_oauth_session`). It is **gitignored and must never be committed.** Note that valid credentials are necessary but no longer sufficient — Yahoo also requires the app itself to be approved for Fantasy Sports API access (see "Known issues"), and a blanket `403` despite a healthy token refresh is that, not a credentials fault. Other config comes from env vars via `config.py`: `YAHOO_LEAGUE_ID` is required, `YAHOO_SPORT`/`YAHOO_SEASON`/`YAHOO_OAUTH_FILE` are optional.

## Running locally

```
# from the repo root, with oauth2.json present
YAHOO_LEAGUE_ID=<your-league-id> python server.py
```

This launches the streamable-HTTP server (uvicorn) on `127.0.0.1:8000`
(loopback only), serving MCP at `/mcp`. **`YAHOO_LEAGUE_ID` is required** — the
server exits at startup without it (no baked-in default). Optionally set
`YAHOO_SPORT` (a single game code or a comma-separated list like `mlb,nfl` to
serve multiple sports), `YAHOO_SEASON`, or `YAHOO_OAUTH_FILE`. The server does
no authentication of its own; for non-local use, front it with a TLS-terminating
reverse proxy or tunnel that enforces access control.

## Testing / verifying changes

**Automated unit tests** cover the parsers — the repo's main source of bugs.
They run offline against faithful fixtures (no network, no credentials):

```
uv run pytest          # or: .venv/bin/python -m pytest
uv run ruff check .     # lint: unused imports, undefined names, import order
uv run ruff check --fix .   # auto-fix the fixable ones
```

Ruff config lives in `pyproject.toml` (`[tool.ruff]`), targeting py3.13, with
an **explicit** `select` — pinned rather than inheriting ruff's defaults on
purpose, since 0.16.0 widened those from 59 rules to 413 and a lint policy
change should be deliberate, not something a version bump delivers. The set is
`E4/E7/E9` + `F` + `I` (import sorting), plus `B` (bugbear), `DTZ` (unintended
naive datetimes), and `SIM`/`UP` (modernization). Two rules are globally
ignored, both because they fight deliberate choices here: `B008` flags the
frozen shared `params` default instances, and `UP045` (`Optional[X]` →
`X | None`) is pure churn across the Pydantic schema contract. Two sites carry
a `# noqa` with a reason instead — both `DTZ`, both naive-on-purpose (the
season year tracks the US sports calendar via the local date; a roster `day`
is a bare calendar date). Keep it green — CI runs `ruff check`, then pytest,
then a `pip-audit` dependency scan.

The audit step exports the locked **production** tree (`uv export --no-dev
--no-emit-project`) and runs `pip-audit` on it, so a published advisory against
a pinned dependency **fails the build** rather than waiting on a Dependabot
bump. It complements Dependabot (which bumps versions) with active CVE scanning
at PR/push time. Reproduce it locally with:

```
uv export --frozen --no-dev --no-emit-project --no-hashes --format requirements-txt -o requirements-audit.txt
uvx pip-audit -r requirements-audit.txt
```

`tests/fixtures.py` holds minimal Yahoo responses reproducing the positional
quirks (including `SETTINGS_RAW` for `build_scoring_config`, `MY_LEAGUES_RAW`,
a multi-game/multi-league `users/games/leagues` response for `_parse_my_leagues`,
`PLAYER_ENTRY_OWNED`, a taken-player entry carrying an `ownership` sub-resource,
the **live-shaped** (raw-checked 2026-11-02) `PLAYER_ENTRY_POINTS_WEEK` (weekly
`player_points`), `PLAYER_ENTRY_TRENDING` (list-form percent owned/started),
`DRAFT_RESULTS_RAW` and `PLAYER_ENTRY_DRAFT_ANALYSIS`, `SCHEDULE_RAW_POINTS` /
`SCHEDULE_RAW_CATEGORIES` (full-season matchups), `PLAYER_ENTRY_UNDROPPABLE`,
and a **points-league (fantasy football)** set — `SETTINGS_RAW_POINTS` (a
`stat_modifiers` block, real NFL stat_ids), `MATCHUP_NODE_POINTS` /
`MATCHUP_RAW_POINTS` / `SCOREBOARD_RAW_POINTS`, and `STANDINGS_LIST_POINTS`;
these are **assembled on-spec** ahead of a live NFL league and flagged for
re-verification once one drafts);
`tests/test_parsers.py` covers `build_scoring_config` (label/scored/lower-is-better
derivation, empty fallback, **and `is_points_league` detection** via both
`stat_modifiers` and `scoring_type`), `_to_int`/`_to_number`,
`_extract_team_summary`, `_parse_matchup_node` (both framings, **categories and
points**), `_parse_matchup`, `_parse_scoreboard`, `_parse_team_season_stats`,
`_rank_season_categories` (ranking direction + ties), `_parse_standings`
(categories merge **and points_for/points_against surfacing**),
`_flatten_raw_yahoo_player` (incl. owner-team extraction for taken players,
`points`, `draft_analysis`, `bye_week`, percent owned/started deltas),
`_parse_draft_results`, `_team_activity`, `win_probability` (sent-only,
rounded), `_parse_team_schedule` + `_overall_result` (both scoring models,
ties, sort, unresolvable nodes), `_player_flags` (only-when-set),
`_resolve_team_key`, and `_parse_my_leagues` (multi-league walk, empty
fallback, dict-vs-list league node) — all imported from `yahoo_parsers`
(the test imports that module directly, not `server`).
`tests/test_server_helpers.py` covers the `server.py` helpers: `_resolve_sort`
(incl. strikeouts by position and league-label matching), `_get_league`
resolution (discovery-preferred + degraded fallback, mocked), `_format_player`'s
`pro_team` output, and the transaction extraction helpers
(`_txn_extract_name`, `_txn_player_fields`, `_txn_data_fields` — both Yahoo
shapes, plus the no-state-leaks-between-calls property that the former
closure form put at risk), and `_season_for` (per-league season, including the
two-sports-two-seasons case a single `YAHOO_SEASON` cannot express, and the
`None` returns that hand off to the fallback chain). It also runs the roster
and draft handlers against URL-routing fake sessions: `include_stats`'
season + week/day fetches (and the baseball no-weekly-stats degrade),
draft picks merged with players + `draft_analysis`, and the one-call team
schedule. It also drives the real
ASGI app through starlette's `TestClient` (in-process, no sockets) to pin
**Host validation**: `build_app()` honors a configured allowlist (bare
`localhost` → `200`, unlisted host → `421`) and, with none configured, keeps
the library's stock loopback-only default — which still rejects *bare*
`localhost`, the gotcha `MCP_ALLOWED_HOSTS` exists to work around. Those two
are the only tests that build the app, so they carry an `offline_lifespan`
fixture: entering `TestClient` runs the lifespan, which would otherwise build
a real Yahoo session from `oauth2.json` and call the live API. **Any new test
that builds the app needs that fixture** — without it the suite silently stops
being offline. **Add a case here when you touch a parser** — especially new
stat_ids, response shapes, or scoring models.

Automated tests don't hit Yahoo, so there's still no substitute for exercising
the actual tools against the live league for anything API-facing. After a
change:

1. Start the server locally.
2. Call the affected tool(s) and confirm the JSON shape is intact and values are correct.
3. For anything touching rosters or matchups, verify against the Yahoo web UI for your league.

## Deployment

Deploys are manual and intentional — CI (`.github/workflows/test.yml`) **only
lints, tests, and audits dependencies; it never deploys.** The server is a
long-running streamable-HTTP process (`python server.py`); run it under a
process manager (e.g. systemd) behind a TLS-terminating proxy/tunnel. The
maintainer's environment-specific runbook is in `CLAUDE.local.md` (gitignored).

**Multi-league / multi-sport:** `YAHOO_LEAGUE_ID` sets only the *default*
league. Targeting another league the authenticated account already belongs to —
**including one in a different sport** listed in `YAHOO_SPORT` (e.g. an NFL
league from an `mlb,nfl` deploy) — needs **no redeploy or config change**:
clients pass a per-call `league_id` (see "Tools exposed"), validated against the
account's own leagues. `_get_league` resolves it from the discovered
`league_key`, which already encodes the right game + season, so the same path
serves any sport. Only changing the *default* league (or adding a *new* sport to
`YAHOO_SPORT`) requires updating the env var (and a restart).

## Tools exposed

Keep tool names and input schemas stable — they are the server's public
contract with MCP clients. Renaming a tool or changing a parameter is a
breaking change.

**Multi-league:** every league-scoped tool takes an optional `league_id` (the
bare numeric id) to target a league other than the configured default
(`cfg.league_id`). `_get_league(sc, league_id)` resolves it and validates any
explicit override against the account's own leagues (`_get_my_leagues` →
`_parse_my_leagues`, cached per process — a miss is re-checked once against
fresh discovery via `_refresh_my_leagues`, throttled to once a minute, so a
league joined after startup resolves without a restart), raising a clear error
for a league the token can't see; if discovery is unavailable it degrades
permissive rather than
blocking (constructing the key from `cfg.default_sport`, single-sport). Response
payloads echo the *resolved* league via `_resolved_league_id(lg)`, and the
scoring-config cache (`_scoring_configs`) is keyed by `league_key` so leagues
don't clobber each other's labels **or scoring model** — a categories and a
points league can coexist without cross-contamination.

**Scoring model:** every league-scoped tool's framing follows the resolved
league's `ScoringConfig.is_points_league` (see `yahoo_parsers.py`), so a
head-to-head **categories** league (e.g. baseball) and a **points** league
(typical football) each get correct output from the same tools. Matchup and
scoreboard payloads carry a `scoring` field (`"categories"` or `"points"`)
telling the client which framing to expect.

**Player fields:** every tool that emits a player surfaces the pro-sports team
abbreviation under the sport-neutral key **`pro_team`** (from Yahoo's
`editorial_team_abbr`), set at the single output chokepoint `_format_player`
(plus the transactions/ownership/player-notes handlers that build their own
player dicts). This replaced the baseball-specific `mlb_team` and the raw
`editorial_team_abbr` output key in **v2.0** (a breaking change). The parser
boundary (`_flatten_raw_yahoo_player`) still reads Yahoo's actual
`editorial_team_abbr` field — the neutralization happens at output only.
`_format_player` also flattens Yahoo's raw meta shapes, so `name` is always
the full-name **string** and `eligible_positions` a list of position
**strings** — the player-lookup tools (`player_stats`, `player_ownership`,
`players_batch`, and `player_notes`' own `name`) used to leak
`{"full": ...}` and `[{"position": ...}]`. Since v2.6.0 it also emits, **only
when Yahoo sent them**: `bye_week` (football), `percent_owned_delta`,
`percent_started`/`percent_started_delta` (requested via `;out=` on the
free-agent/waiver/taken paths and the roster's `include_stats` fetch), and
`points` — season (or the fetched coverage's) fantasy points, points leagues
only, from Yahoo's `player_points`. Percent owned/started are Yahoo-wide, not
league-specific. Since v2.7.0, roster-rule flags too — `is_undroppable: true`
and `keeper` (`{status, kept, cost}`) — **only when set**, via
`_player_flags`: Yahoo sends both on every player (`"0"` and an all-false
`is_keeper` outside keeper leagues), so always emitting them would be noise;
absent means false. The NFL league marks 20 elite players undroppable;
neither league uses keepers, so the `keeper` shape is unit-tested only.

- `yahoo_list_my_leagues` — the leagues the authenticated account belongs to (`league_id`, `name`, `season`, `is_default`), plus `default_league_id`. Use it to discover the ids accepted by the other tools' `league_id` parameter. Re-runs discovery (at most once a minute, via `_refresh_my_leagues`) so a newly joined league appears without a restart; if that fails it returns the previous list.
- `yahoo_list_teams` — list all teams (numbers, keys, managers), plus each team's waiver/transaction state from the same `lg.teams()` call via `_team_activity`: `waiver_priority`, `number_of_moves`, `number_of_trades`, `roster_adds` (`{week, count}`), `draft_position`, and — only when Yahoo sends them — `draft_grade`, `clinched_playoffs`, `faab_balance`, `auction_budget_total`/`_spent`. Neither live league uses FAAB or an auction draft, so those last three are untested against a real response.
- `yahoo_get_standings` — league standings. Returns `standings` as a normalized list (via `_parse_standings`): each team has numeric `rank`, `playoff_seed`, a structured `record` (`wins`/`losses`/`ties`/`pct`), and `games_back` (`null` for the leader, and for **every** team in a points league — Yahoo omits the field there entirely, confirmed against the raw standings 2026-09-15; don't compute one). In a **categories** league each team also gets a `categories` list of season totals with the team's league `rank` per category (rate stats like ERA/WHIP ranked low-first), from a separate `league/{key}/teams/stats` call that degrades gracefully (standings still return without `categories` if it fails). In a **points** league that call is skipped (category ranking is meaningless); each team instead carries `points_for`/`points_against` (from Yahoo's `team_standings`) plus a `streak` (`{type, length}`, re-emitted from Yahoo's `{type, value}`). `streak` is surfaced **only when Yahoo sends it** — a categories league gets no `streak` key at all (not a null one), the same rule as `points_for`; verified against the raw standings of both leagues 2026-09-15.
- `yahoo_get_scoreboard` — all matchups for a week. Returns `matchups` as a list of parsed breakdowns (same core parser as `yahoo_get_matchup`, neutral framing), each carrying a `scoring` field. **Categories:** matchup meta, a `teams` list (`name`, `team_key`, `category_points`), and a `categories` list where each entry has per-stat `values` keyed by `team_key`, the winning `team_key` (or `"tie"`/`null` for informational stats), and a `scored` flag. **Points:** `teams` carry `points`/`projected_points`, a top-level `winner` (team_key/`"tie"`/`null`), and informational `stat_lines` (per-stat `values`, no per-stat winner). Each team also carries `win_probability` (0–1, rounded to 4 places — Yahoo emits float noise) **only when Yahoo sends it**: the NFL league does, the MLB league never has. `week` is resolved to the numeric current week when omitted.
- `yahoo_get_matchup` — one team's H2H matchup detail (a structured `matchup` object, not just the opponent key), with a `scoring` field. Common meta: `week`, `week_start`/`week_end`, `status`, `is_playoffs`. **Categories:** both teams (`team`/`opponent` with `name`, `team_key`, `category_points`) and a `categories` list giving each side's value per stat plus `result` (`win`/`loss`/`tie`, from Yahoo's `stat_winner`) and a `scored` flag (informational stats like H/AB and IP are `scored: false`). **Points** (via `_points_matchup_node`): `team`/`opponent` carry `points`/`projected_points` (plus `win_probability` when sent — same rule as the scoreboard), a single overall `result` (`win`/`loss`/`tie`/`null`, from the matchup-level `winner_team_key`/`is_tied`), and informational `stat_lines` (no per-stat win/loss). Parsed by `_parse_matchup` from the raw response, since yfa's `Team.matchup()` only yields the opponent's key.
- `yahoo_get_roster` — a team's roster (supports `day` / `week`). `include_stats=true` makes two batched calls, merged by player_id: season (`;out=stats,percent_owned,percent_started` → `stats`, `points`, `bye_week`, percent owned/started + deltas) and the roster's period — `day_stats` for a `day`, else `week_stats` for `week` or the current week, named in a top-level `stats_week`. In a points league the period also carries `week_points`; starters' `week_points` sum exactly to the matchup total (verified live 2026-11-02, weeks 7 and 8). **Yahoo serves no weekly player stats for baseball** — `type=week` silently returns meta-only players — so an MLB roster gets no `week_stats`/`stats_week` (degrades, not an error); `type=date` works there.
- `yahoo_get_league_settings` — config, rules, scoring
- `yahoo_get_transactions` — recent transaction history
- `yahoo_search_free_agents` — available free agents. Each player includes a `stats` map of season totals per scoring category (labeled via the league-derived `ScoringConfig`, numbers coerced; ratio stats like baseball's H/AB kept as strings), fetched inline via `;out=percent_owned,percent_started,stats` and parsed in `_flatten_raw_yahoo_player`. The `sort` key resolves via `_resolve_sort`: named sorts (AR/OR/…), a numeric stat id, `K`/`SO` by the position filter (SP/RP/P → pitcher `42`, else batter `21` — Yahoo does **not** infer this itself), a category the league scores under that label, the baseball `_STAT_NAME_TO_ID` table (ids from Yahoo's `game/mlb/stat_categories`, re-checked 2026-12-28 after `BS`/`HLD`/`K9` turned out wrong), then any other league label (so football labels like `"Pass Yds"` sort with no per-sport table). Yahoo sorts by each stat's own direction, so lower-is-better stats (`BS`, batter `K`) list the fewest first. `time_period` (`season`/`lastweek`/`lastmonth`/`biweekly`) sets the Yahoo `sort_type` for stat-based sorts — used to surface recent-form pickups; only `season` sends `sort_season`. That season comes from `_season_for` — the **resolved league's own** season from discovery, falling back to a pinned `YAHOO_SEASON` and then the local calendar year. Per-league on purpose: a season belongs to the league, not the wall clock (an NFL season runs into January, so the calendar year is wrong for a football league for weeks), and one deployment serving `mlb,nfl` can need two different seasons at once — which a single configured value cannot express. The displayed `stats` remain season totals; the window only controls ranking order.
- `yahoo_get_waivers` — players currently on the waiver wire (Yahoo `/players` collection with `status=W`, via the same `_fetch_free_agents_raw` path as free agents). Distinct from free agents: these are dropped players serving a waiver period before clearing. Same per-player shape (positions, `pro_team`, percent owned, season `stats`). Read-only — surfaces who to claim; the claim itself is placed in the Yahoo UI.
- `yahoo_get_taken_players` — all rostered (taken) players league-wide (`status=T`), each annotated with the owning fantasy team. The only tool that adds `ownership` (`owner_team_key`/`owner_team_name`) to `;out=` so `_flatten_raw_yahoo_player` emits an `ownership` block — a league-wide owner map for trade-target/category-scarcity analysis without iterating every team's roster. Defaults `count=300` (covers a full league); paginates past Yahoo's 25/page cap.
- `yahoo_get_player_stats` — single player lookup
- `yahoo_get_players_batch` — multiple players in one call; `lookup_errors` (`{name: error}`, only when a lookup failed) separates a Yahoo failure from a name with no match in `unresolved`
- `yahoo_get_player_notes` — a player's injury status (`status`, `status_full`, `injury_note`); no news items, which the API doesn't serve
- `yahoo_get_player_ownership` — who owns a player
- `yahoo_get_team_schedule` — a team's whole season in one `team/{key}/matchups` call, via `_parse_team_schedule`: per week `week`/dates, `status`, `is_playoffs`, `is_consolation`, `team`/`opponent` (same shape as `yahoo_get_matchup`, so `points`/`projected_points`/`win_probability` or `category_points`), the overall `result` (both scoring models — categories nodes carry `winner_team_key`/`is_tied` too), and Yahoo's matchup `grades` when present. Per-category detail is dropped to keep it compact. **A missing week is real:** a playoff bye (MLB 60467 skips week 24 for the #1 seed) or playoff weeks not yet scheduled (NFL lists only weeks 1–15 before seeding). Verified live 2026-11-02: the NFL schedule's results tally to the standings record (2–5).
- `yahoo_get_draft_results` — the draft, pick-ordered (`league/{key}/draftresults` via `_parse_draft_results`), optionally one team's picks (`team_number`). Each pick's player is fetched in batches of 25 with the `/draft_analysis` sub-resource, so `player` carries `draft_analysis` (`average_pick`/`_round`/`_cost`, `percent_drafted`, and `preseason_*`) — **Yahoo-wide** figures, not this league's draft. Picks without a player (pre-draft) come back `player: null`; `cost` appears for auction drafts only.

## Prompts

`@mcp.prompt` templates (in `server.py`, after the tools) that orchestrate the
tools for common multi-step questions: `analyze_matchup`, `waiver_help`,
`weekly_recap`. **Design rule:** the orchestration/strategy lives in the prompt
text (it tells Claude which tools to chain and how to reason), keeping the tools
themselves a thin read-only data layer. Put new "do X for me" workflows here as
prompts rather than baking strategy into tool handlers. `waiver_help` leans on
`yahoo_search_free_agents`' `time_period=lastweek` for recent form. All three
prompts **branch on the matchup's `scoring` field**, so they give correct
guidance for a points (football) league (points margin, weakest starting spots)
as well as a categories league (weak categories) — keep that branching when
editing them.

## Yahoo API gotchas

The Yahoo Fantasy API response format is the main source of bugs in this repo.
Be defensive:

- Responses are **deeply nested and positional** — arrays interleave data objects with empty `[]` placeholders, and collections use **numeric string keys** (`"0"`, `"1"`, ...) plus a `count`. Never assume a fixed index; locate data by key/shape, not by position.
- Stats arrive as `{stat: {stat_id, value}}` lists — map by `stat_id` (labels/scoring come from the league-derived `ScoringConfig`), never by order.
- An **empty collection can arrive as a bare `[]`** instead of a dict with `count: 0` — seen live on `transactions` (`types=trade` in a league with no trades → `"transactions": []`). Check `isinstance(..., dict)` before calling `.items()` on any collection.
- **League-specific player meta is only right on a league-scoped request.** `is_undroppable` reads `"1"` from `league/{key}/players;player_keys=…` but `"0"` from the bare `players;player_keys=…` for the same player (raw-checked 2026-11-02, Josh Allen in NFL 1529868). Any player fetch whose output carries league rules must go through `league/{key}/…` — `yahoo_get_players_batch` used the bare form until v2.7.1. (`yahoo_get_player_stats`' embedded raw `player_stats` blob still comes from the bare endpoint, so its raw `is_undroppable` can disagree with the tool's correct top-level flag; it's a raw passthrough, left as-is.)
- **Never turn a failed Yahoo call into an empty result.** `_fetch_free_agents_raw` raises `YahooAPIError` on any failed page, and name lookups let `lg.player_details()` errors through (yfa returns `[]`, not an exception, for a name with no match). Both used to report an outage as "no players".
- Some endpoints require parameters that look optional. **Default them explicitly in the handler** rather than relying on the upstream call to fill them in.

## Known issues / fragile areas

- **Tool handlers are plain `def`, never `async def`.** Their Yahoo calls block, and mcp runs sync tools on worker threads; an `async def` handler would freeze every other request while it waits. So handlers run concurrently: guard any new module-level mutable state. Existing locks cover the OAuth session build (yahoo_oauth rewrites `oauth2.json` each time), the league-discovery cache, and `objectpath`'s parser (used by yfa; it keeps its position in module globals). `server.py` also lowers rauth's 300 s request timeout to 30 s.
- **Yahoo requires every app to be approved for Fantasy Sports API access — an unapproved app gets `403 "This application is not authorized to perform this action"` on *every* endpoint.** This is a permanent platform change (~2026-07-24), not a past outage: self-serve app creation no longer grants Fantasy Sports permission (`developer.yahoo.com/fantasysports/guide/` 308-redirects to <https://sports.yahoo.com/developer/>), access is granted per-app by request at <https://sports.yahoo.com/developer/access/>, and apps created under the old flow lost access at the cutover. **This deployment's app has access** — it 403'd for ~a day around the cutover and was serving normally again by 2026-07-25 (all 14 tools verified live through the connector; nothing was changed locally). It then **recurred** from 2026-07-27 15:09 EDT, on the same process that had served real data hours earlier with a clean tree, still 403'd at the 2026-08-04 deploys, and was serving again by 2026-09-07 — so a recurrence is a Yahoo-side flap to wait out, not new breakage to debug, and there is no pending action here. But the gate still applies to anyone else: **a fork, a new app, or a re-created app starts unapproved and 403s until Yahoo approves it** — see README §"Get Yahoo API access, credentials, and authenticate". Diagnostic for any blanket `403`: if the `refresh_token` grant against `api.login.yahoo.com/oauth2/get_token` returns **200** but `/fantasy/v2/game/{code}` returns **403**, it is approval/authorization at Yahoo, never local creds — no code, credential, or deploy change fixes it, and regaining access needs no redeploy or restart. **Do not delete or re-create the Yahoo app** (the create form no longer offers the Fantasy Sports permission, so a replacement is strictly worse, and deleting destroys the **App ID** an access request needs). Don't repeat the 2026-07-24 dead ends: re-saving the app with "Fantasy Sports - Read" checked, minting a fresh access token, and a full fresh authorization-code grant all still 403'd.
- **`transport_security` is wired in `build_app()`, not on the `MCPServer` constructor** (since the mcp 2.0 migration in v2.2.0 — `MCPServer.__init__` no longer accepts it). Drop it from `mcp.streamable_http_app(transport_security=_transport_security)` and the transport silently falls back to the loopback-only default, which `421`s every request the tunnel forwards (`Host: localhost`) — a hard outage that presents as "claude.ai can't connect". `build_app()` exists as a seam purely so this is reachable from tests; **keep it callable and keep it reading `_transport_security` at call time**, or the guard tests below stop guarding anything.
- **Yahoo's API serves no per-player projections — only the team total (`team_projected_points`, surfaced as `projected_points`).** Raw-checked 2026-11-02 against the NFL league: `stats;type=projected_week` / `type=projected_season` → 400 "Invalid type"; `;out=projected_stats` and a `/projected_stats` sub-resource → 400 "Invalid player resource"; `;is_projected=1` is **silently ignored** (a mid-week roster came back identical to actuals for all 16 players). The website's player projections aren't on the v2 API. Don't re-probe it.
- Historically regression-prone handlers (verify these still work after changes): transactions handler, free-agent search **sort** parameter, player-notes endpoint, and **roster team-number resolution**.
- **`yahoo_search_free_agents` with `sort=PTS` returns zero results** in a head-to-head **categories** league — Yahoo computes no fantasy-points ranking there. Expected behavior, not a bug; the tool description documents it and steers callers to AR or a stat/category sort. Don't "fix" it. (In a **points** league — typical football — `PTS` *is* the natural sort and returns results; the caveat is categories-specific.)
- **Points-league (football) parsing is live-verified (2026-09-15), with one standing caveat: `stat_lines` is always empty.** The NFL points league on the account (`1529868`, `league_key` `470.l.1529868`) was re-checked against a **settled** week 1 (`status: "postevent"`), closing the piece the 2026-09-07 pass could not reach: **winner resolution works** — `winner_team_key`/`is_tied` are populated at postevent, `yahoo_get_matchup` returned `result: "loss"` for team 4 (103.16 vs 132.1) and `yahoo_get_scoreboard` returned a real `winner` team_key on all five matchups, each the higher-scoring side. Standings also came back correctly coerced (numeric `rank`, `record.pct` `1.0`/`0.0`, real `points_for`/`points_against`) — the empty-string values seen pre-season were a *pre-season* artifact, not a `_parse_standings` coercion bug. Verified earlier and still good: `is_points_league` from a real `stat_modifiers` block, `scoring: "points"`, `points`/`projected_points`, NFL label derivation, `sort=PTS`.
- **`stat_lines` is `[]` in a points league and that is Yahoo's shape, not a parser bug — don't "fix" it by rewriting the parser.** Live NFL matchup/scoreboard team nodes carry `team_points` and `team_projected_points` but **no `team_stats` block**, so `_points_matchup_node` has nothing to build informational stat lines from (the same `team_node[1:]` scan reads `team_points` correctly, which is what rules out a parse failure). Yahoo aggregates points, not stat lines, per fantasy team in a points league. The `*_POINTS` fixtures' `team_stats` blocks were assembled on-spec and model a response shape **never observed live** — they are kept as the "if Yahoo ever serves it" case; `MATCHUP_NODE_POINTS_LIVE` in `tests/fixtures.py` pins the real (no-`team_stats`) shape, and `tests/test_parsers.py` asserts empty `stat_lines` alongside correct winner/points for it. Confirmed against the raw API on 2026-09-15, not just parsed output: the exact URLs yfa builds (`team/{key}/matchups;weeks=1`, `league/{key}/scoreboard;week=1`) carry only `win_probability`, `team_points` and `team_projected_points` per team, and even an explicit `team/{key}/stats;type=week;week=1` request returns just `team_points`/`team_projected_points` — so no `;out=` or alternate team-level call recovers stat lines. The tool descriptions don't promise `stat_lines`; the `yahoo_get_matchup`/`yahoo_get_scoreboard` entries above list the field because the parser emits it, but in practice it is always `[]` for a points league.
- **A team with a playoff **bye** has no matchup node — handled since v2.3.0.** `_parse_matchup` raises `NoMatchupError` (a `ValueError` subclass) and `yahoo_get_matchup` returns `matchup: null` plus a `note` pointing at `yahoo_get_scoreboard`, rather than the old misleading `Error: Resource not found … Check the ID or key.` That's safe because the team key is validated *before* parsing, so a missing node can only mean a legitimate league state. Seen live 2026-09-07 (league 60467 week 24, the #1 seed on a bye). `yahoo_get_team_schedule` shows the same thing as a missing week (60467 skips week 24).
- **`yahoo_get_player_notes` returns injury status only — Yahoo's API serves no player news.** The handler deliberately does *not* fetch a notes sub-resource: Yahoo 400s on `;out=notes` ("Invalid player resource notes requested"), so it returns only `player`, `status`, `status_full`, `injury_note`. Confirmed live 2026-09-07 against a player Yahoo flags with `has_player_notes: 1`. The tool description (which **is** the advertised MCP contract) says so: v2.3.0 removed its promised `notes`/`count` fields, and v2.7.2 its leftover claim to pull the notes sub-resource. Keep the description and handler in sync unless Yahoo starts serving notes.

## Conventions & etiquette

- **Make surgical, reviewable diffs.** Do not rewrite `server.py` wholesale; edit the specific functions that need changing.
- **Atomic commits** with clear messages — one logical change per commit.
- **Preserve tool contracts.** Don't rename tools or change parameter names/types without explicit instruction; downstream MCP clients depend on them.
- **No secrets in the repo.** Yahoo tokens, client IDs/secrets, and any edge/proxy credentials stay out of version control.
- **Security issues go through GitHub private vulnerability reporting**, never a public issue or PR — see `SECURITY.md` for the channel, scope, and the by-design items (no built-in auth, plaintext `oauth2.json`, the `MCP_ALLOWED_HOSTS` bare-`localhost` entry) that are not vulnerabilities.
- **Match existing style.** Follow the patterns already in the file (naming, error handling, response parsing helpers) rather than introducing new ones.
- **Wrap prose at ~80 columns.** Hard-wrap narrative paragraphs (and blockquotes) near 80 chars so edits produce line-granular diffs; keep Markdown **list items** and **fenced code blocks** on a single line each — never wrap them (a wrapped bullet needs fragile continuation-indentation, and wrapped commands change meaning). Count *characters*, not bytes: `—`/`→`/`…` are multibyte in UTF-8, so a visually-fine line can read >80 bytes. No formatter enforces this (no Prettier/markdownlint/`.editorconfig`) — maintain it by hand. Applies to this file and `CLAUDE.local.md`.
