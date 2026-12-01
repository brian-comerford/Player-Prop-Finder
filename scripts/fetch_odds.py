"""Fetch player prop odds for the upcoming week's games.

Live mode (default once configured): calls The Odds API
(https://the-odds-api.com), which has a free tier (500 credits/month).
Requires an ODDS_API_KEY environment variable / GitHub Actions secret.

Sample mode (automatic fallback): if no API key is set, or the API call
fails, this generates clearly-labeled sample odds derived from each
player's own recent stat average with a randomized line/vig, so the app
has something to show without any account signup. The output JSON always
records which mode produced it (`meta.source`) and the frontend surfaces
that to the user.

Either way the output is a flat list of "quotes":
{
  player_name, team, opponent, market, point,
  price_over, price_under,   # American odds; price_over/price_under are
                              # reused as price_yes/price_no for the
                              # binary "anytime_td" market
  book_over, book_under      # which book each price came from, e.g.
                              # "draftkings" / "fanduel" / "fliff" / "kalshi" / "sample"
}
written to data/odds_quotes.json alongside data/odds_meta.json.
"""
import json
import os
import random
import time
from collections import Counter

import pandas as pd
import requests

from common import DATA_DIR, event_not_started, slate_game_not_started, MARKETS, TEAM_CODE_TO_NAME, TEAM_NAME_TO_CODE, utcnow_iso
from kalshi import fetch_kalshi_quotes

ODDS_API_BASE = "https://api.the-odds-api.com/v4"
SPORT_KEY = "americanfootball_nfl"
# Restricted to the books and exchanges the site's user can actually bet
# on (see the "book_over"/"book_under" fields for which of these a given
# price came from). Novig, Kalshi and Polymarket are exchanges (The Odds
# API's "us_ex" region): little or no vig when there's liquidity, which
# matters because the vig ate most of the High tier's edge. The Odds API
# bills a bookmakers list by groups of 10 (each group = one region), so up
# to 10 books cost the same as one; fetch_live logs the actual per-event
# cost to confirm.
BOOKMAKERS = "draftkings,fanduel,fliff,novig,kalshi,polymarket"
ODDS_FORMAT = "american"
EXCHANGES = {"novig", "kalshi", "polymarket"}
EXCHANGE_MAX_OVERROUND = 1.10
EXCHANGE_PLACEHOLDER_PRICE = -2000


def load_upcoming_slate():
    with open(os.path.join(DATA_DIR, "season_week.json")) as f:
        meta = json.load(f)
    season, week = meta["upcoming_season"], meta["upcoming_week"]
    if season is None:
        return meta, pd.DataFrame()
    games = pd.read_csv(os.path.join(DATA_DIR, "games_recent.csv"), low_memory=False)
    slate = games[(games["season"] == season) & (games["week"] == week)].copy()
    return meta, slate


def fetch_live(slate, api_key):
    quotes = []
    events_url = f"{ODDS_API_BASE}/sports/{SPORT_KEY}/events"
    resp = requests.get(events_url, params={"apiKey": api_key}, timeout=30)
    resp.raise_for_status()
    events = resp.json()

    # Match the exact matchup, not just "both teams appear somewhere in the
    # slate" -- books post lines for future weeks too, and two teams that
    # are each playing this week aren't necessarily playing *each other*
    # this week, which was silently pulling in (and paying credits for)
    # other weeks' games.
    slate_matchups = {
        frozenset((TEAM_CODE_TO_NAME.get(g.home_team), TEAM_CODE_TO_NAME.get(g.away_team)))
        for g in slate.itertuples()
    }
    relevant_events = [
        e for e in events
        if frozenset((e["home_team"], e["away_team"])) in slate_matchups and event_not_started(e)
    ]
    print(f"Found {len(relevant_events)} relevant events out of {len(events)} total")

    market_keys = ",".join(MARKETS.keys())
    for event in relevant_events:
        url = f"{ODDS_API_BASE}/sports/{SPORT_KEY}/events/{event['id']}/odds"
        params = {
            "apiKey": api_key,
            "bookmakers": BOOKMAKERS,
            "markets": market_keys,
            "oddsFormat": ODDS_FORMAT,
        }
        try:
            r = requests.get(url, params=params, timeout=30)
            r.raise_for_status()
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else "?"
            body = exc.response.text[:300] if exc.response is not None else ""
            print(f"  skipping event {event['id']} ({status}: {body})")
            if status == 401:
                print(
                    "  401 from every event usually means the free-tier monthly quota "
                    "(500 credits) is used up, or the key itself is invalid -- check "
                    "https://the-odds-api.com/account/. Stopping further calls this run "
                    "and falling back to sample odds instead of retrying a key that's "
                    "already failing."
                )
                break
            continue
        except requests.RequestException as exc:
            print(f"  skipping event {event['id']} ({exc})")
            continue
        payload = r.json()
        if not quotes:
            print(
                f"  Odds API cost per event: {r.headers.get('x-requests-last')} credits "
                f"({r.headers.get('x-requests-remaining')} remaining)"
            )
        quotes.extend(_parse_event_odds(payload))
        time.sleep(0.25)  # be polite / stay well under rate limits
    return quotes


def _parse_event_odds(payload):
    """Flatten one event's bookmaker odds into per-(player, market) quotes,
    keeping the best (most favorable to the bettor) price at the most
    common line across books.
    """
    home = payload.get("home_team")
    away = payload.get("away_team")
    home_code = TEAM_NAME_TO_CODE.get(home)
    away_code = TEAM_NAME_TO_CODE.get(away)

    # market -> player -> side -> list of (point, price, book)
    buckets = {}
    for bm in payload.get("bookmakers", []):
        for market in bm.get("markets", []):
            mkey = market["key"]
            if mkey not in MARKETS:
                continue
            outcomes = market.get("outcomes", [])
            if bm.get("key") in EXCHANGES:
                outcomes = _drop_empty_exchange_quotes(outcomes, MARKETS[mkey].get("binary", False))
            for outcome in outcomes:
                player = outcome.get("description")
                if not player:
                    continue
                side = outcome.get("name", "").lower()  # "over"/"under" or "yes"/"no"
                point = outcome.get("point")
                price = outcome.get("price")
                buckets.setdefault(mkey, {}).setdefault(player, {}).setdefault(side, []).append(
                    (point, price, bm.get("key"))
                )

    quotes = []
    for mkey, players in buckets.items():
        binary = MARKETS[mkey].get("binary", False)
        for player, sides in players.items():
            if binary:
                yes = sides.get("yes", [])
                no = sides.get("no", [])
                if not yes:
                    continue
                price_yes, book_yes = _best_price(yes)
                price_no, book_no = _best_price(no) if no else (None, None)
                prices_no = {bk: pr for _, pr, bk in no}
                quotes.append(
                    {
                        "player_name": player,
                        "home_team": home_code,
                        "away_team": away_code,
                        "market": mkey,
                        "point": None,
                        "price_over": price_yes,
                        "price_under": price_no,
                        "book_over": book_yes,
                        "book_under": book_no,
                        "book_quotes": [
                            {"book": bk, "point": None, "over": pr, "under": prices_no.get(bk)}
                            for _, pr, bk in yes
                        ],
                    }
                )
                continue

            over = sides.get("over", [])
            under = sides.get("under", [])
            if not over or not under:
                continue
            points = [p for p, _, _ in over + under if p is not None]
            if not points:
                continue
            consensus_point = sorted(points)[len(points) // 2]  # median
            over_at_point = [(pr, bk) for pt, pr, bk in over if pt == consensus_point]
            under_at_point = [(pr, bk) for pt, pr, bk in under if pt == consensus_point]
            if not over_at_point or not under_at_point:
                continue
            price_over, book_over = max(over_at_point, key=lambda x: x[0])
            price_under, book_under = max(under_at_point, key=lambda x: x[0])
            quotes.append(
                {
                    "player_name": player,
                    "home_team": home_code,
                    "away_team": away_code,
                    "market": mkey,
                    "point": consensus_point,
                    "price_over": price_over,
                    "price_under": price_under,
                    "book_over": book_over,
                    "book_under": book_under,
                    "book_quotes": _book_quotes(over, under, consensus_point),
                }
            )
    return quotes


def _implied(price):
    return 100 / (price + 100) if price > 0 else -price / (-price + 100)


def _drop_empty_exchange_quotes(outcomes, binary):
    """An exchange with nobody on one side still posts a placeholder price
    (Polymarket shows -9900 on both sides of an empty Anytime TD market),
    which would otherwise read as a real price. Drops a player/line whose
    two sides imply more than EXCHANGE_MAX_OVERROUND together, or whose
    only side is priced at EXCHANGE_PLACEHOLDER_PRICE or worse. For
    over/under markets a one-sided exchange line is dropped outright: it's
    a lone resting order (Novig once showed Over 10.5 at +120 while every
    book had it near -110), not a market."""
    by_key = {}
    for o in outcomes:
        by_key.setdefault((o.get("description"), o.get("point")), []).append(o)
    kept = []
    for group in by_key.values():
        prices = [o.get("price") for o in group if o.get("price") is not None]
        if len(prices) >= 2 and sum(_implied(p) for p in prices) > EXCHANGE_MAX_OVERROUND:
            continue
        if len(prices) == 1 and (not binary or prices[0] <= EXCHANGE_PLACEHOLDER_PRICE):
            continue
        kept.extend(group)
    return kept


def _book_quotes(over, under, consensus_point):
    """Each book's own line and both prices, at the line it offers closest
    to the consensus one -- kept so how much the books disagree can be
    tested as a signal (the best price alone hides that)."""
    by_book = {}
    for pt, pr, bk in over:
        by_book.setdefault(bk, {}).setdefault(pt, {})["over"] = pr
    for pt, pr, bk in under:
        by_book.setdefault(bk, {}).setdefault(pt, {})["under"] = pr
    out = []
    for bk, lines in by_book.items():
        two_sided = [pt for pt, sides in lines.items() if pt is not None and "over" in sides and "under" in sides]
        if not two_sided:
            continue
        pt = min(two_sided, key=lambda x: abs(x - consensus_point))
        out.append({"book": bk, "point": pt, "over": lines[pt]["over"], "under": lines[pt]["under"]})
    return out


def _best_price(entries):
    """`entries` is a list of (point, price, book); returns the most
    bettor-favorable (price, book) pair."""
    _, price, book = max(entries, key=lambda e: e[1])
    return price, book


def generate_sample(slate, stats_df):
    """Build plausible-looking sample odds from real recent player stats so
    the app is fully demo-able without any API key. Clearly not real
    sportsbook lines -- the frontend labels this mode prominently.
    """
    rng = random.Random(42)
    quotes = []
    team_codes = set(slate["home_team"]) | set(slate["away_team"])
    opponent_of = {}
    for _, g in slate.iterrows():
        opponent_of[g["home_team"]] = g["away_team"]
        opponent_of[g["away_team"]] = g["home_team"]

    recent_teams = stats_df.sort_values(["season", "week"]).groupby("player_id").tail(1)
    active = recent_teams[recent_teams["recent_team"].isin(team_codes)]

    for _, row in active.iterrows():
        team = row["recent_team"]
        if team not in opponent_of:
            continue
        player_games = stats_df[stats_df["player_id"] == row["player_id"]]
        for mkey, cfg in MARKETS.items():
            if row["position"] not in cfg["position_group"]:
                continue
            if cfg.get("binary"):
                rate = (player_games[cfg["stat_cols"]].sum(axis=1) > 0).mean()
                if pd.isna(rate) or len(player_games) < 2:
                    continue
                price_yes = _prob_to_american(min(max(rate * rng.uniform(0.85, 1.15), 0.05), 0.9))
                quotes.append(
                    {
                        "player_name": row["player_display_name"],
                        "home_team": team,
                        "away_team": opponent_of[team],
                        "market": mkey,
                        "point": None,
                        "price_over": price_yes,
                        "price_under": None,
                        "book_over": "sample",
                        "book_under": None,
                    }
                )
                continue

            values = player_games[cfg["stat_cols"]].sum(axis=1)
            if len(values) < 2 or values.mean() <= 0:
                continue
            avg = values.mean()
            increment = 0.5 if avg < 30 else 5.0 if avg < 150 else 10.0
            noisy_line = avg * rng.uniform(0.88, 1.12)
            line = round(noisy_line / increment) * increment
            price_over = rng.choice([-110, -115, -105, 100, -120])
            price_under = rng.choice([-110, -105, -115, -105])
            quotes.append(
                {
                    "player_name": row["player_display_name"],
                    "home_team": team,
                    "away_team": opponent_of[team],
                    "market": mkey,
                    "point": line,
                    "price_over": price_over,
                    "price_under": price_under,
                    "book_over": "sample",
                    "book_under": "sample",
                }
            )
    return quotes


def _prob_to_american(p):
    if p >= 0.5:
        return round(-100 * p / (1 - p))
    return round(100 * (1 - p) / p)


def main():
    meta, slate = load_upcoming_slate()
    stats_df = pd.read_csv(os.path.join(DATA_DIR, "player_stats_recent.csv"), low_memory=False)

    api_key = os.environ.get("ODDS_API_KEY")
    source = "sample"
    quotes = []

    if slate.empty:
        print("No upcoming slate found; writing empty odds file.")
    elif api_key:
        try:
            quotes = fetch_live(slate, api_key)
            if quotes:
                source = "live"
                by_market = Counter(q["market"] for q in quotes)
                print(f"  live quotes by market: {dict(by_market)}")
                missing = [m for m in MARKETS if by_market[m] == 0]
                if missing:
                    print(f"  no live quotes at all for: {missing}")
            else:
                # A working feed with nothing to quote -- e.g. Monday night
                # once every game of the week has kicked off, before books
                # post next week's props. That's a real "no props right
                # now", not a missing feed, so don't paper over it with
                # synthetic lines.
                source = "live"
                print("Live odds call returned no player-prop quotes (nothing upcoming to quote yet).")
        except requests.RequestException as exc:
            print(f"Live odds fetch failed ({exc}); falling back to sample data.")

    if source == "sample" and not slate.empty:
        quotes = generate_sample(slate, stats_df)

    kalshi_quotes = []
    # Kalshi keeps trading through a game, so only quote games still ahead
    # of kickoff -- the same rule fetch_live applies to the Odds API.
    upcoming = slate[[slate_game_not_started(g) for _, g in slate.iterrows()]] if not slate.empty else slate
    if not upcoming.empty:
        try:
            kalshi_quotes = fetch_kalshi_quotes(upcoming, stats_df)
        except Exception as exc:  # best-effort supplementary source; never break the run over it
            print(f"Kalshi fetch failed ({type(exc).__name__}: {exc}); continuing without it.")
    quotes = quotes + kalshi_quotes

    with open(os.path.join(DATA_DIR, "odds_quotes.json"), "w") as f:
        json.dump(quotes, f)

    with open(os.path.join(DATA_DIR, "odds_meta.json"), "w") as f:
        json.dump(
            {
                "source": source,
                "fetched_at": utcnow_iso(),
                "quote_count": len(quotes),
                "kalshi_quote_count": len(kalshi_quotes),
            },
            f,
        )

    print(f"Wrote {len(quotes)} odds quotes (source={source}, {len(kalshi_quotes)} from Kalshi)")


if __name__ == "__main__":
    main()
