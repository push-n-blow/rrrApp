#!/usr/bin/env python3
"""
Step 1 (re-run) validation script for the ESPN fallback feed, now that
InCrowd requires an X-APP-ID header we don't have (see espn_client.py's
docstring and spec/overview.md).

Run this yourself and share the FULL output.

Part 1 is a quick sanity check that the `dates=<year>&limit=500` query
shape espn_client.py relies on is still returning data the way it did
when this was validated (2026-12: confirmed a bare year returns ~150
events spanning nearly the whole calendar year; any dash-range shape is
flatly rejected with a 400, so espn_client.py doesn't use one). Part 2
runs the actual espn_client.py normalizer for the current season and
exercises it the same way test_incrowd_fetch.py exercised the old feed.

IMPORTANT - same as test_incrowd_fetch.py: this writes real match
results/scorers to scripts/sample_data/, which is gitignored. Don't
commit anything that script produces.

Usage:
    python scripts/test_espn_fetch.py             # current season
    python scripts/test_espn_fetch.py 202501      # override season
"""

import json
import os
import sys

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import espn_client  # noqa: E402

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SAMPLE_DIR = os.path.join(SCRIPT_DIR, "sample_data")


def probe_query_shapes():
    print("=" * 70)
    print("PART 1: sanity-checking the `dates=<year>` query shape")
    print("=" * 70)

    season = sys.argv[1] if len(sys.argv) > 1 else espn_client.current_season()
    start_year = int(season[:4])

    probes = [
        (f"bare year {start_year}", "https://site.api.espn.com/apis/site/v2/sports/rugby/"
                                     f"{espn_client.LEAGUE_SLUG}/scoreboard?dates={start_year}&limit=500"),
        (f"bare year {start_year + 1}", "https://site.api.espn.com/apis/site/v2/sports/rugby/"
                                         f"{espn_client.LEAGUE_SLUG}/scoreboard?dates={start_year + 1}&limit=500"),
    ]

    for label, url in probes:
        print(f"\n--- {label} ---")
        print(f"URL: {url}")
        try:
            resp = requests.get(url, timeout=30)
            print(f"status: {resp.status_code}")
            if resp.status_code != 200:
                print(f"body: {resp.text[:500]}")
                continue
            events = resp.json().get("events", [])
            dates = sorted(e.get("date", "") for e in events)
            print(f"event count: {len(events)}")
            if dates:
                print(f"date range: {dates[0]} to {dates[-1]}")
            # how many look completed?
            completed = 0
            for e in events:
                comps = e.get("competitions") or [{}]
                status_type = ((comps[0].get("status") or {}).get("type")) or {}
                if status_type.get("completed"):
                    completed += 1
            print(f"completed: {completed} / {len(events)}")
        except requests.RequestException as e:
            print(f"ERROR: {e}")


def main():
    probe_query_shapes()

    print()
    print("=" * 70)
    print("PART 2: espn_client.py normalizer, end to end")
    print("=" * 70)

    season = sys.argv[1] if len(sys.argv) > 1 else espn_client.current_season()
    print(f"\nFetching match list for season {season} (two requests, "
          f"one per calendar year the season spans)...\n")

    matches = espn_client.fetch_match_list(season)
    if not matches:
        print("FAILED or no matches returned - nothing further to check.")
        sys.exit(1)

    print(f"OK: got {len(matches)} matches for season {season}.\n")

    matches_sorted = sorted(matches, key=lambda m: m.get("date", ""))
    print("Last 8 matches in the response:")
    for m in matches_sorted[-8:]:
        home = m.get("homeTeam", {}).get("name")
        away = m.get("awayTeam", {}).get("name")
        status = m.get("status")
        print(f"  {m.get('date')}  {home} vs {away}  [status={status}]")

    completed = [m for m in matches_sorted if espn_client.is_completed(m)]
    print(f"\n{len(completed)} of {len(matches_sorted)} matches are completed.")
    if not completed:
        print("No completed matches found - can't test event detail.")
        return

    last_completed = completed[-1]
    match_id = last_completed["id"]
    print(f"\nMost recent completed match: {match_id} "
          f"({last_completed['homeTeam']['name']} vs {last_completed['awayTeam']['name']}, "
          f"{last_completed['date']})\n")

    detail = espn_client.fetch_match_detail(match_id, season)
    if detail is None:
        print("FAILED: could not fetch match detail.")
        sys.exit(1)

    events = detail.get("events", [])
    print(f"OK: normalized match detail has {len(events)} scoring events.")
    if events:
        print("\nAll scoring events:")
        for e in events:
            print(f"  minute={e.get('minute')} type={e.get('type')} teamId={e.get('teamId')}")

        # Sanity check: does replaying the events match the final score?
        home_id = detail["homeTeam"]["id"]
        away_id = detail["awayTeam"]["id"]
        values = {"Try": 5, "Penalty Try": 5, "Conversion": 2, "Penalty": 3, "Drop goal": 3}
        replay_home = sum(values[e["type"]] for e in events if e["teamId"] == home_id)
        replay_away = sum(values[e["type"]] for e in events if e["teamId"] == away_id)
        print(f"\nReplay check: events replay to {replay_home}-{replay_away}, "
              f"feed's final score is {detail['homeTeam']['score']}-{detail['awayTeam']['score']} "
              f"({'MATCH' if (replay_home, replay_away) == (detail['homeTeam']['score'], detail['awayTeam']['score']) else 'MISMATCH - see warning'})")
    else:
        print("No scoring events found - this would be a problem for our scoring formula.")
        return

    os.makedirs(SAMPLE_DIR, exist_ok=True)
    out_path = os.path.join(SAMPLE_DIR, f"espn_match_{match_id}.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(detail, f, indent=2)
    print(f"\nFull normalized match detail written to: {out_path}")
    print("(gitignored - has the real score in it, don't commit it)")


if __name__ == "__main__":
    main()
