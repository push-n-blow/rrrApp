"""
ESPN rugby feed client - replacement for feed_client.py (InCrowd Sports),
which started requiring an X-APP-ID header we don't have access to (see
spec/overview.md, "Step 6" data-source notes, Nov 2026 - InCrowd now
rejects every request without it, confirmed against the live feed and
independently against the transientlunatic/Rugby-Data reference project,
which hit the exact same wall and fell back to ESPN for URC).

Schema confirmed empirically (2026-12) via live ESPN scoreboard
responses for completed URC matches (league id 270557):

    {
      "events": [
        {
          "id": "602592", "date": "2026-01-01T15:00Z", ...
          "competitions": [
            {
              "playByPlayAvailable": true,
              "status": {
                "type": {"name": "STATUS_FINAL", "completed": true, ...}
              },
              "competitors": [
                {"homeAway": "home", "score": "28",
                 "team": {"id": "25967", "name": "Dragons", ...}},
                {"homeAway": "away", "score": "...", "team": {...}}
              ],
              "details": [
                {"type": {"id": "1", "text": "try"},
                 "clock": {"value": 463.0, "displayValue": "8'"},
                 "team": {"id": "25967"}, "athletesInvolved": [...]},
                ...
              ]
            }
          ]
        }
      ]
    }

`details[].clock.value` is in seconds (confirmed: 463s -> displayed as
"8'"). `details[].type.text` values confirmed so far: "try", "conversion",
"penalty goal", "drop goal", "penalty try" (scoring), "yellow card",
"red card", "substitute on", "player substituted" (non-scoring, skipped).

Confirmed (2026-12, live local run via test_espn_fetch.py): a bare
`dates=<year>&limit=500` returns ~150 events spanning nearly the entire
calendar year in one call (verified: 153 events, 2026-01-01 to
2026-12-27). Any dash-range shape (`dates=<from>-<to>`, whatever the
granularity) is flatly rejected by this endpoint with a 400
`"Failed to get events endpoint."` - not merely unsupported for our
case, just not a valid shape at all. So fetching a season is just two
calls - one per calendar year it spans - filtered down to the Aug-Jul
window that season actually covers.

This module exposes the SAME interface as feed_client.py, so nothing
downstream (scoring_engine.py, build_elo_ratings.py, run_pipeline.py)
needs to change - just swap the import. The normalizer below reshapes
ESPN's fields into the exact match/event shape those modules already
expect: homeTeam/awayTeam {id, name, score}, events[] with
{minute, second, type, teamId} where `type` is one of "Try",
"Penalty Try", "Conversion", "Penalty", "Drop goal" (matching
scoring_engine.SCORING_VALUES keys exactly).
"""

import time
from datetime import datetime, timezone

import requests

LEAGUE_SLUG = "270557"  # United Rugby Championship, ESPN's rugby league id
BASE_URL = "https://site.api.espn.com/apis/site/v2/sports/rugby"
TIMEOUT = 30
MAX_RETRIES = 3
RETRY_DELAY = 5

# ESPN scoring-event type.text -> our internal event "type" strings,
# matching scripts/scoring_engine.py's SCORING_VALUES keys exactly.
EVENT_TYPE_MAP = {
    "try": "Try",
    "penalty try": "Penalty Try",
    "conversion": "Conversion",
    "penalty goal": "Penalty",
    "drop goal": "Drop goal",
}


def current_season() -> str:
    """Same 'YYYY01' season-code format as feed_client.py (URC season runs
    Aug-Jun), so season_results_*.json / ledger / run_pipeline.py CLI
    usage are unaffected by the provider swap."""
    now = datetime.now(timezone.utc)
    start_year = now.year if now.month >= 8 else now.year - 1
    return f"{start_year}01"


def _fetch_with_retry(url: str):
    for attempt in range(MAX_RETRIES):
        try:
            resp = requests.get(url, timeout=TIMEOUT)
            resp.raise_for_status()
            return resp
        except requests.RequestException as e:
            if attempt < MAX_RETRIES - 1:
                print(f"  Retry {attempt + 1}/{MAX_RETRIES - 1} after error: {e}")
                time.sleep(RETRY_DELAY * (attempt + 1))
            else:
                print(f"  Failed after {MAX_RETRIES} attempts: {e}")
                return None
    return None


def _is_completed_raw(comp: dict) -> bool:
    status_type = ((comp.get("status") or {}).get("type")) or {}
    if status_type.get("completed") is True:
        return True
    return "FINAL" in (status_type.get("name") or "").upper()


def _extract_team(competitor: dict) -> dict:
    team = competitor.get("team", {})
    score = competitor.get("score")
    if isinstance(score, dict):
        score = score.get("value")
    return {
        "id": team.get("id"),
        "name": team.get("displayName") or team.get("name"),
        "score": int(score) if score not in (None, "") else None,
    }


def _normalize_events(comp: dict) -> list:
    out = []
    for d in comp.get("details", []) or []:
        etype_text = ((d.get("type") or {}).get("text") or "").lower()
        mapped = EVENT_TYPE_MAP.get(etype_text)
        if mapped is None:
            continue  # non-scoring marker (card/sub) or unrecognized type
        team_id = (d.get("team") or {}).get("id")
        clock_seconds = (d.get("clock") or {}).get("value")
        minute = int(clock_seconds // 60) if clock_seconds is not None else 0
        second = int(clock_seconds % 60) if clock_seconds is not None else 0
        out.append({"minute": minute, "second": second, "type": mapped, "teamId": team_id})
    return out


def _normalize_match(espn_event: dict):
    comps = espn_event.get("competitions") or []
    if not comps:
        return None
    comp = comps[0]
    competitors = comp.get("competitors", [])
    home = next((c for c in competitors if c.get("homeAway") == "home"), None)
    away = next((c for c in competitors if c.get("homeAway") == "away"), None)
    if home is None or away is None:
        return None

    return {
        "id": espn_event.get("id"),
        "date": espn_event.get("date"),
        "status": "result" if _is_completed_raw(comp) else "scheduled",
        "homeTeam": _extract_team(home),
        "awayTeam": _extract_team(away),
        "events": _normalize_events(comp),
    }


_detail_cache: dict = {}  # match_id (str) -> normalized match dict (events included)


def _fetch_year(year: int):
    url = f"{BASE_URL}/{LEAGUE_SLUG}/scoreboard?dates={year}&limit=500"
    resp = _fetch_with_retry(url)
    if resp is None:
        return []
    return resp.json().get("events", [])


def fetch_match_list(season: str):
    """Returns the match list for a season, normalized to the same shape
    feed_client.fetch_match_list() returned. Also stashes each match's
    full normalized detail (events included) in _detail_cache, since ESPN
    gives us both in the one scoreboard call - no separate detail request
    needed (see fetch_match_detail below).

    A URC season (e.g. 202601) spans two calendar years (Aug 2026-Jul
    2027), so this makes two calls - one per year - and filters down to
    the actual Aug-Jul window, since each `dates=<year>` call returns
    roughly the whole calendar year, including the tail of the previous
    season and/or the start of the next one."""
    start_year = int(season[:4])
    window_start = f"{start_year}-08-01"
    window_end = f"{start_year + 1}-08-01"

    raw_by_id = {}
    for year in (start_year, start_year + 1):
        for ev in _fetch_year(year):
            raw_by_id[ev.get("id")] = ev

    results = []
    for ev in raw_by_id.values():
        normalized = _normalize_match(ev)
        if normalized is None:
            continue
        date_str = normalized.get("date") or ""
        if not (window_start <= date_str < window_end):
            continue
        _detail_cache[str(normalized["id"])] = normalized
        results.append(normalized)

    return results


def fetch_match_detail(match_id, season: str):
    """Returns the normalized match detail (homeTeam/awayTeam/events) for
    one match. ESPN gives us this for free in the scoreboard call, so
    this just serves it from the cache fetch_match_list() populates,
    re-fetching the season if this match_id isn't cached yet."""
    key = str(match_id)
    if key not in _detail_cache:
        fetch_match_list(season)
    return _detail_cache.get(key)


def is_completed(match: dict) -> bool:
    return match.get("status") == "result"
