"""Core value model: builds a recency-weighted, opponent-adjusted projection
for every player/market we have odds for, converts sportsbook odds to a
no-vig implied probability, and reports the edge between the two.

Output: data/props.json (the list the frontend renders) and data/meta.json
(run metadata: season/week, odds source, generated_at).
"""
import json
import os
import statistics
from collections import Counter

import pandas as pd
from scipy.stats import gamma, norm

import confidence as pick_confidence

from common import (
    DATA_DIR,
    MARKETS,
    RECENCY_DECAY,
    STATS_VERSION,
    SEASON_DECAY,
    american_to_implied_prob,
    game_weights,
    normalize_name,
    pick_units,
    remove_vig_two_way,
    utcnow_iso,
    weighted_mean_std,
)

MIN_GAMES = 3
DEFENSE_FACTOR_BOUNDS = (0.75, 1.25)
# See weighted_defense_factors. Backtested on 2,270 graded 2026 wk3-5
# picks (projections rebuilt from only the data available before each
# week): 4 left blended accuracy unchanged within noise for props and
# improved it for Anytime TD, while narrowing passing-yards factors from
# 0.80-1.23 to 0.88-1.14 -- a 3-4 game early-season run no longer swings
# a projection 11-15%.
DEFENSE_SHRINK_K = 4.0
MIN_ROWS_FOR_POSITION_FACTOR = 8
TD_PROB_BOUNDS = (0.02, 0.95)

# How much the final probability trusts the stat model vs the market's
# no-vig price (the rest). The raw model is badly overconfident on its own
# -- picks it called 90%+ hit ~66% -- while the market already prices in
# injuries, role changes and matchups the model can't see. Fit by log loss
# on 1,484 graded 2026 wk3-4 picks, the best weight was 0.20 (0.15-0.25
# out of sample), but that made edges small enough to feel like the model
# had no opinion. 0.40 is a deliberate middle ground: about the largest
# weight that still scored as well as the market alone (log loss 0.681 vs
# 0.682; 0.20 scored 0.677, the raw model 0.801). Anytime TD fit best
# lower (0.10), so it gets half the main weight. Refit as more weeks are
# graded -- snapshots keep raw_model_prob for exactly that.
MODEL_WEIGHT = 0.40
MODEL_WEIGHT_ANYTIME_TD = 0.20
# A side priced at or beyond this is never recommended: the payout is so
# small that even a confident edge over the no-vig probability loses
# money at the price (e.g. Novig's thinly traded "No TD" at -3233 against
# +733 to score -- 0.03u to win, 1u to lose). Sportsbooks rarely go here;
# it mainly screens one-sided exchange quotes.
MIN_RECOMMENDED_PRICE = -1000

TREND_WINDOW = 10
TREND_MIN_GAMES = 4
TREND_MIN_HIT_RATE = 0.7
MATCHUP_TREND_MIN_GAMES = 3
MATCHUP_TREND_MIN_HIT_RATE = 0.7

# A player who hasn't taken a confirmed snap in this many "league weeks"
# (roughly: games) is treated as inactive/injured/retired and excluded
# entirely, regardless of how good their old stat line looks. Loose enough
# to tolerate a bye week or a short-term injury blip, tight enough to catch
# someone who's been out for a month or missed a full offseason.
INACTIVE_GAMES_MISSED_THRESHOLD = 4
WEEKS_PER_SEASON = 18


def games_missed(last_active_season, last_active_week, upcoming_season, upcoming_week):
    return (upcoming_season - last_active_season) * WEEKS_PER_SEASON + (
        upcoming_week - last_active_week
    )

USAGE_MIN = {
    "player_pass_yds": ("attempts", 5),
    "player_pass_tds": ("attempts", 5),
    "player_pass_attempts": ("attempts", 5),
    "player_pass_interceptions": ("attempts", 5),
    "player_rush_yds": ("carries", 2),
    "player_rush_attempts": ("carries", 2),
    "player_receptions": ("targets", 1),
    "player_reception_yds": ("targets", 1),
    "player_rush_reception_yds": (None, 0),
    "player_anytime_td": (None, 0),
}


def build_player_baselines(stats_df, current_season):
    """Returns {(norm_name, market_key): {mean, std, games, team, recent_games}}."""
    stats_df = stats_df.sort_values(["season", "week"], ascending=False)
    baselines = {}
    team_by_player = {}

    for player_id, group in stats_df.groupby("player_id"):
        display_name = group["player_display_name"].iloc[0]
        position = group["position"].iloc[0]
        norm_name = normalize_name(display_name)
        team_by_player[norm_name] = group["recent_team"].iloc[0]
        weights = game_weights(group["season"].tolist(), current_season)

        for mkey, cfg in MARKETS.items():
            if position not in cfg["position_group"]:
                continue
            usage_col, usage_min = USAGE_MIN[mkey]
            rows = group

            if cfg.get("binary"):
                per_game = (rows[cfg["stat_cols"]].fillna(0).sum(axis=1) > 0).astype(float).tolist()
            else:
                per_game = rows[cfg["stat_cols"]].fillna(0).sum(axis=1).tolist()

            if len(per_game) < MIN_GAMES:
                continue
            if usage_col is not None and rows[usage_col].fillna(0).mean() < usage_min:
                continue

            mean, std, n = weighted_mean_std(per_game, weights)
            floor = max(std, 0.2 * abs(mean), 0.5 if not cfg.get("binary") else 0.03)
            game_log_df = rows[["season", "week", "opponent_team"]].copy()
            game_log_df["value"] = per_game
            game_log = game_log_df.to_dict("records")

            baselines[(norm_name, mkey)] = {
                "player_id": player_id,
                "mean": mean,
                "std": floor,
                "games": n,
                "team": group["recent_team"].iloc[0],
                "position": position,
                "display_name": display_name,
                "game_log": game_log,
                "recent_games": game_log[:8],
                "last_active_season": int(group["season"].iloc[0]),
                "last_active_week": int(group["week"].iloc[0]),
            }
    return baselines, team_by_player


def weighted_defense_factors(rows, current_season, league_avg, shrink_k=0.0):
    """Each opponent's recency/season-weighted allowed rate for `rows`'
    stat, relative to `league_avg` -- same game_weights a player's own
    baseline uses, applied here so
    a defense's current-season games count significantly more than last
    season's at the same recency. A defense's personnel and scheme turn
    over between seasons just like an offense's can, so there's no reason
    to weight "how good is this defense" any differently than "how good is
    this player." Bounded the same as every other matchup factor in this
    file.

    `shrink_k` pulls the factor toward neutral by how much (weighted)
    history it rests on: factor = 1 + (raw - 1) * W / (W + shrink_k), where
    W is the summed game weight of the defense's games. A defense's first
    three or four games of a season are mostly noise, yet they dominate
    its weight: they carry W of ~3 on their own, against ~6 for its whole
    history.

    Unlike a player's own game log (one row per week), each week here has
    one row per opposing skill player who touched the ball against this
    defense -- game_weights' games-back index has to be computed off the
    defense's distinct (season, week) games, not off row position, or
    everything from the single most recent game (its ~10 rows) would eat
    nearly the whole decay curve meant for "10 games back."
    """
    factors = {}
    for team, group in rows.groupby("opponent_team"):
        game_keys = (
            group[["season", "week"]].drop_duplicates().sort_values(["season", "week"], ascending=False)
        )
        weights_by_game = game_weights(game_keys["season"].tolist(), current_season)
        game_weight_by_key = dict(zip(map(tuple, game_keys.itertuples(index=False, name=None)), weights_by_game))
        row_weights = [
            game_weight_by_key[(season, week)]
            for season, week in zip(group["season"], group["week"])
        ]
        mean, _, _ = weighted_mean_std(group["_val"].tolist(), row_weights)
        raw = mean / league_avg
        evidence = sum(weights_by_game)
        factor = 1 + (raw - 1) * evidence / (evidence + shrink_k)
        factors[team] = min(max(factor, DEFENSE_FACTOR_BOUNDS[0]), DEFENSE_FACTOR_BOUNDS[1])
    return factors


def qb_team_games(per_game):
    """Collapses QB rows to one row per offense per game. When two QBs play
    in one game (injury, benching, garbage time -- about a fifth of
    team-games), counting each as its own game makes the defense look far
    stingier (or, flipped, far more generous) than it was."""
    qb = per_game[per_game["position"] == "QB"]
    games = qb.groupby(["season", "week", "recent_team", "opponent_team"], as_index=False)["_val"].sum()
    return games.assign(position="QB")


def build_defense_factors(stats_df, current_season, shrink_k=None):
    """{market_key: {"overall": {team: factor}, "by_position": {position: {team: factor}}}}

    How much a defense inflates or suppresses opponents' production in a
    stat, relative to league average -- split by the offensive player's own
    position (QB/RB/WR/TE) wherever there's enough sample to trust it, so a
    defense's rushing/receiving-TD funnel to running backs is judged
    separately from its funnel to receivers and tight ends. This also means
    a running back's receiving production is judged against what a defense
    allows to running backs specifically, not blended in with wideouts.
    Falls back to one blended team factor (all positions combined) when a
    position-specific bucket is too thin to trust.

    QB-only markets are judged per offense per game (see qb_team_games),
    and `shrink_k` pulls thin-history factors toward neutral (see
    weighted_defense_factors).
    """
    if shrink_k is None:
        shrink_k = DEFENSE_SHRINK_K
    stats_df = stats_df.sort_values(["season", "week"], ascending=False)
    factors = {}
    for mkey, cfg in MARKETS.items():
        per_game = stats_df.copy()
        if cfg.get("binary"):
            per_game["_val"] = (per_game[cfg["stat_cols"]].fillna(0).sum(axis=1) > 0).astype(float)
        else:
            per_game["_val"] = per_game[cfg["stat_cols"]].fillna(0).sum(axis=1)

        if cfg["position_group"] == {"QB"}:
            per_game = qb_team_games(per_game)

        league_avg = per_game["_val"].mean()
        if not league_avg:
            continue

        overall_factors = weighted_defense_factors(per_game, current_season, league_avg, shrink_k)

        by_position = {}
        for position in cfg["position_group"]:
            pos_rows = per_game[per_game["position"] == position]
            pos_league_avg = pos_rows["_val"].mean()
            if not pos_league_avg:
                continue
            row_counts = pos_rows.groupby("opponent_team")["_val"].count()
            pos_factors = weighted_defense_factors(pos_rows, current_season, pos_league_avg, shrink_k)
            by_position[position] = {
                team: value
                for team, value in pos_factors.items()
                if row_counts.get(team, 0) >= MIN_ROWS_FOR_POSITION_FACTOR
            }

        factors[mkey] = {"overall": overall_factors, "by_position": by_position}
    return factors


def defense_factor_for(defense_factors, market, position, opponent):
    """Position-specific factor when there's enough sample, else the
    blended-across-all-positions factor, else neutral (1.0)."""
    market_factors = defense_factors.get(market, {})
    factor = market_factors.get("by_position", {}).get(position, {}).get(opponent)
    if factor is not None:
        return factor
    return market_factors.get("overall", {}).get(opponent, 1.0)


def split_defense_tiers(defense_factors, market, position):
    """Split this market/position's opponent defenses into two tiers by
    their factor relative to the league median: bottom-half (factor at or
    above the median -- they allow more of this stat than a typical
    defense, an easier matchup for the Over) and top-half (factor below
    the median -- a tougher matchup, relevant for the Under).
    """
    market_factors = defense_factors.get(market, {})
    factors = market_factors.get("by_position", {}).get(position) or market_factors.get("overall", {})
    if not factors:
        return set(), set()
    median = statistics.median(factors.values())
    bottom_half = {team for team, factor in factors.items() if factor >= median}
    top_half = {team for team, factor in factors.items() if factor < median}
    return bottom_half, top_half


def side_hits(binary, side, line, value):
    """Whether a real per-game stat `value` would have hit the given side
    of a line -- shared between the trend-insight hit rate below and the
    historical pick-grading further down.
    """
    if binary:
        return value > 0 if side == "over" else value <= 0
    return value > line if side == "over" else value < line


def build_trend_insights(game_log, cfg, line, side, bottom_half_set, top_half_set):
    """Notable, plain-English hit-rate patterns for the recommended side,
    e.g. "Over 3.5 receptions in 4 of last 5 games" or the same measured
    only against bottom-half defenses for an Over (top-half defenses for
    an Under, since a tough defense is what makes an Under likely to
    hit). Returns [] when nothing clears the bar -- most players won't
    have a notable trend, and that's fine.
    """
    if not game_log:
        return []

    binary = cfg.get("binary", False)

    def is_hit(value):
        return side_hits(binary, side, line, value)

    if binary:
        verb = "Scored a TD" if side == "over" else "Held without a TD"
    else:
        verb = f"{'Over' if side == 'over' else 'Under'} {line} {cfg['noun']}"

    insights = []

    window = game_log[:TREND_WINDOW]
    n = len(window)
    hits = sum(1 for g in window if is_hit(g["value"]))
    if n >= TREND_MIN_GAMES and hits / n >= TREND_MIN_HIT_RATE:
        insights.append(f"{verb} in {hits} of last {n} games")

    matchup_set = bottom_half_set if side == "over" else top_half_set
    tier_label = "bottom-half" if side == "over" else "top-half"
    matchup_games = [g for g in game_log if g["opponent_team"] in matchup_set]
    if matchup_games != window:
        m = len(matchup_games)
        m_hits = sum(1 for g in matchup_games if is_hit(g["value"]))
        if m >= MATCHUP_TREND_MIN_GAMES and m_hits / m >= MATCHUP_TREND_MIN_HIT_RATE:
            insights.append(f"{verb} in {m_hits} of {m} games vs. {tier_label} defenses")

    return insights


HISTORY_DIR = os.path.join(DATA_DIR, "history")


def snapshot_current_week_picks(props, season, week):
    """Writes data/history/picks_{season}_wk{week}.json: a compact record of
    every current recommendation (side, line, model probability, edge,
    confidence), so it can be graded against what actually happened once
    a game is played.

    A given game's picks refresh on every run right up until that game's
    own kickoff -- the model's own inputs (odds, injuries, usage) can
    still change during the week, so the last snapshot before a game
    starts is the one that actually gets graded. But an NFL week spans
    Thursday through Monday, and a book stops quoting a game's props the
    moment it kicks off, so `props` on any given run only ever contains
    still-upcoming games within the week. Overwriting the whole file with
    just that would silently erase an earlier game's frozen picks (e.g.
    Thursday night's) the moment its odds disappeared, well before the
    rest of the week is even played -- so this merges instead: a team
    with no props in this run (its game has already started) keeps
    whatever was last snapshotted for it, and only teams still present in
    `props` get refreshed.
    """
    os.makedirs(HISTORY_DIR, exist_ok=True)
    path = os.path.join(HISTORY_DIR, f"picks_{season}_wk{week}.json")

    fresh_teams = {p["team"] for p in props}
    carried_over = []
    if os.path.exists(path):
        with open(path) as f:
            previous = json.load(f)
        carried_over = [pick for pick in previous.get("picks", []) if pick["team"] not in fresh_teams]

    fresh_picks = [
        {
            "player_id": p["player_id"],
            "player_name": p["player_name"],
            "position": p["position"],
            "team": p["team"],
            "opponent": p["opponent"],
            "market": p["market"],
            "line": p["line"],
            "side": p["recommended_side"],
            "model_prob": p["model_prob_over"] if p["recommended_side"] == "over" else p["model_prob_under"],
            # Pre-blend, so MODEL_WEIGHT can be refit against outcomes later
            # (the market's probability is model_prob - edge).
            "raw_model_prob": (
                p["raw_model_prob_over"] if p["recommended_side"] == "over" else p["raw_model_prob_under"]
            ),
            "edge": p["recommended_edge"],
            "confidence": p["confidence"],
            # The signals confidence.py scores, so each week's graded picks
            # become training data for the next refit.
            "conf_features": p["confidence_features"],
            # The recommended side's price at snapshot time, so units won
            # can later be computed against what was actually offered
            # rather than an assumed standard vig.
            "price": p["price_over"] if p["recommended_side"] == "over" else p["price_under"],
            "stats_version": STATS_VERSION,
            # Every book's own line and prices (fetch_odds._book_quotes), to
            # test book disagreement as a confidence signal once enough
            # weeks are graded.
            "book_quotes": p.get("book_quotes"),
        }
        for p in props
    ]
    picks = carried_over + fresh_picks
    with open(path, "w") as f:
        json.dump({"season": season, "week": week, "generated_at": utcnow_iso(), "picks": picks}, f)


def actual_value_for(stats_df, player_id, season, week, market):
    """The real per-game value for this player/market in a week whose
    game has already finished (summed from the same stat columns the
    projection itself is built from), or None if they have no row for
    that week at all -- didn't play (inactive, injury, healthy scratch),
    so there's nothing to grade a pick against. Callers are expected to
    only call this once the player's own game is confirmed finished (see
    completed_game_teams) -- a missing row can't otherwise be told apart
    from "hasn't played yet this week."
    """
    rows = stats_df[
        (stats_df["player_id"] == player_id) & (stats_df["season"] == season) & (stats_df["week"] == week)
    ]
    if rows.empty:
        return None
    cfg = MARKETS[market]
    total = rows[cfg["stat_cols"]].fillna(0).sum(axis=1).iloc[0]
    if cfg.get("binary"):
        return float(total > 0)
    return float(total)


def completed_game_teams(games_df, season, week):
    """{team, ...} for every team whose (season, week) game already has a
    final score. An NFL week's games finish on staggered days (Thursday
    night, Sunday early/late, Sunday night, Monday), so this is checked
    per game rather than assuming a whole week is done at once.
    """
    if games_df.empty:
        return set()
    rows = games_df[
        (games_df["season"] == season)
        & (games_df["week"] == week)
        & games_df["home_score"].notna()
        & (games_df["home_score"] != "")
    ]
    teams = set()
    for g in rows.itertuples():
        teams.add(g.home_team)
        teams.add(g.away_team)
    return teams


def grade_past_weeks(stats_df, games_df, current_season, current_week):
    """Grades every snapshotted pick whose own game has already finished,
    across every week up through the one currently being projected for --
    updating progressively as games complete throughout the week (e.g.
    Thursday night's picks can be graded while Sunday's are still to come)
    rather than waiting for an entire week to be over. Idempotent and
    cheap to call on every run: a week whose results are already fully
    graded is skipped, and a week still in progress is recomputed from
    scratch each time so newly finished games are picked up without
    needing to merge with a prior partial result.
    """
    if current_week is None or not os.path.isdir(HISTORY_DIR):
        return
    for fname in sorted(os.listdir(HISTORY_DIR)):
        if not fname.startswith("picks_") or not fname.endswith(".json"):
            continue
        with open(os.path.join(HISTORY_DIR, fname)) as f:
            snapshot = json.load(f)
        season, week = snapshot["season"], snapshot["week"]
        if (season, week) > (current_season, current_week):
            continue  # future week, nothing to grade yet

        results_path = os.path.join(HISTORY_DIR, fname.replace("picks_", "results_", 1))
        if os.path.exists(results_path):
            with open(results_path) as f:
                previous = json.load(f)
            # A week graded before the latest stats fix is regraded once
            # against the corrected stats.
            if previous.get("fully_graded") and previous.get("stats_version", 1) >= STATS_VERSION:
                continue

        finished_teams = completed_game_teams(games_df, season, week)
        graded = []
        pending = 0
        for pick in snapshot["picks"]:
            if pick["team"] not in finished_teams:
                pending += 1
                continue
            actual = actual_value_for(stats_df, pick["player_id"], season, week, pick["market"])
            if actual is None:
                continue
            binary = MARKETS[pick["market"]].get("binary", False)
            hit = side_hits(binary, pick["side"], pick["line"], actual)
            # Signed distance between the actual value and the line, in the
            # direction the pick needed: positive means it cleared the line
            # (matches hit=True, and shows by how much), negative means it
            # fell short by that much -- so abs(margin) on a miss is exactly
            # "how close it came." Not meaningful for a binary yes/no market
            # (Anytime TD has no line to measure distance from).
            if binary:
                margin = None
            else:
                margin = round((actual - pick["line"]) if pick["side"] == "over" else (pick["line"] - actual), 1)
            graded.append({**pick, "actual_value": round(actual, 1), "hit": hit, "margin": margin})

        # Don't freeze a week on play-by-play fallback totals while the
        # official stats for one of its games are still to come.
        awaiting_official = False
        if "stats_source" in stats_df.columns:
            season_rows = stats_df[stats_df["season"] == season]
            if (season_rows["stats_source"] == "official").any():
                week_rows = season_rows[season_rows["week"] == week]
                official_teams = set(week_rows.loc[week_rows["stats_source"] == "official", "recent_team"])
                awaiting_official = any(team not in official_teams for team in finished_teams)
        fully_graded = pending == 0 and not awaiting_official
        with open(results_path, "w") as f:
            json.dump(
                {
                    "season": season,
                    "week": week,
                    "graded_at": utcnow_iso(),
                    "fully_graded": fully_graded,
                    "stats_version": STATS_VERSION,
                    "picks": graded,
                },
                f,
            )
        if fully_graded:
            status = "fully graded"
        elif pending:
            status = f"{pending} picks still pending (games not final yet)"
        else:
            status = "all games final; regrading until the official stats cover every game"
        print(f"  Graded {season} wk{week}: {len(graded)}/{len(snapshot['picks'])} picks ({status})")


def build_track_record(market_filter=None):
    """Rolls up every graded week into overall + per-confidence-tier hit
    rates. Fully derived from data/history/results_*.json, so unlike that
    directory this doesn't need to be committed anywhere -- it's rebuilt
    fresh from the committed source of truth on every run.

    `market_filter`, if given, is a predicate(pick) -> bool applied before
    aggregating -- used to build separate track records for the main
    player-prop markets and for Anytime TD (see
    cap_anytime_td_high_confidence) out of the same underlying graded-pick
    history, without maintaining two separate history directories. A
    week's `fully_graded` flag is whole-file (every market together), so
    it's reused as-is for both scoped views -- a week can be "not fully
    graded" for one view because a pick in the *other* view is still
    pending, which is an acceptable imprecision rather than worth a
    separate completion flag per market slice.
    """
    def summarize(picks):
        if not picks:
            return None
        hits = sum(1 for p in picks if p["hit"])
        # Picks snapshotted before the price field was added have no odds
        # to compute units from -- left out of the units total (and its
        # own count) rather than assumed at some made-up price, so an
        # early-season total only reflects picks that actually carry a
        # recorded price.
        unit_results = [pick_units(p.get("price"), p["hit"]) for p in picks]
        priced = [u for u in unit_results if u is not None]
        return {
            "picks": len(picks),
            "hits": hits,
            "hit_rate": round(hits / len(picks), 3),
            "units": round(sum(priced), 2) if priced else None,
            "priced_picks": len(priced),
        }

    all_picks = []
    weeks_graded = 0
    week_in_progress = False
    if os.path.isdir(HISTORY_DIR):
        for fname in sorted(os.listdir(HISTORY_DIR)):
            if not fname.startswith("results_") or not fname.endswith(".json"):
                continue
            with open(os.path.join(HISTORY_DIR, fname)) as f:
                data = json.load(f)
            shown = [p for p in data["picks"] if not p.get("backfilled")]
            if data["picks"] and not shown:
                continue  # a reconstructed week (see backfill_history.py), never shown live
            picks = [p for p in shown if market_filter(p)] if market_filter else shown
            # A week's picks count toward the hit rate the moment their
            # own game is graded, even before the rest of that week's
            # games are final -- only the "N graded weeks" figure below
            # waits for a week to be fully done.
            all_picks.extend(picks)
            if data.get("fully_graded"):
                weeks_graded += 1
            elif picks:
                week_in_progress = True

    by_confidence = {}
    for tier in ("High", "Medium", "Low"):
        summary = summarize([p for p in all_picks if p["confidence"] == tier])
        if summary:
            by_confidence[tier] = summary

    return {
        "overall": summarize(all_picks),
        "by_confidence": by_confidence,
        "weeks_graded": weeks_graded,
        "week_in_progress": week_in_progress,
        "updated_at": utcnow_iso(),
    }


def comparable_edge(pick):
    """A graded pick's edge recomputed at the current MODEL_WEIGHT, so the
    track record's Min. edge filter stays on one scale no matter which
    weight (or no blend at all) was live when the pick was snapshotted.
    The market's probability is model_prob - edge either way; picks from
    before the blend have no raw_model_prob, but their model_prob was the
    raw model's."""
    weight = MODEL_WEIGHT_ANYTIME_TD if MARKETS[pick["market"]].get("binary") else MODEL_WEIGHT
    market_prob = pick["model_prob"] - pick["edge"]
    raw_prob = pick.get("raw_model_prob", pick["model_prob"])
    return round(weight * (raw_prob - market_prob), 4)


def build_track_record_detail(market_filter=None):
    """Every graded pick, with enough detail to show which ones hit and how
    close the misses were (see the `margin` field grade_past_weeks writes).
    Kept in its own file rather than folded into track_record.json's small
    summary, since this grows every week all season and should only be
    fetched when a user actually opens the track record panel.

    `market_filter`: see build_track_record.
    """
    picks = []
    if os.path.isdir(HISTORY_DIR):
        for fname in sorted(os.listdir(HISTORY_DIR)):
            if not fname.startswith("results_") or not fname.endswith(".json"):
                continue
            with open(os.path.join(HISTORY_DIR, fname)) as f:
                data = json.load(f)
            for p in data["picks"]:
                if p.get("backfilled") or (market_filter and not market_filter(p)):
                    continue
                picks.append(
                    {
                        "season": data["season"],
                        "week": data["week"],
                        "player_name": p["player_name"],
                        "position": p["position"],
                        "team": p["team"],
                        "opponent": p["opponent"],
                        "market_label": MARKETS[p["market"]]["label"],
                        "line": p["line"],
                        "side": p["side"],
                        "confidence": p["confidence"],
                        "edge": comparable_edge(p),
                        "actual_value": p["actual_value"],
                        "hit": p["hit"],
                        "margin": p["margin"],
                        "price": p.get("price"),
                    }
                )
    picks.sort(key=lambda p: (p["season"], p["week"]), reverse=True)
    return {"updated_at": utcnow_iso(), "picks": picks}


def classify_time_slot(weekday, gametime):
    """A human-recognizable NFL broadcast window from a game's weekday and
    ET kickoff time (games.csv gives both already in Eastern time). Every
    day gets the same early / afternoon / night split, so an unusual slate
    -- a Wednesday opener, three Thanksgiving games, Black Friday,
    late-season Saturdays, Christmas -- still sorts each game into its own
    window. A normal week reads as before: Thursday Night, the Sunday
    windows, Monday Night."""
    try:
        hour = int(str(gametime).split(":")[0])
    except (ValueError, IndexError):
        return weekday or "Other"
    if not weekday:
        return "Other"
    if weekday == "Sunday":
        if hour < 12:
            return "Sunday Morning (International)"
        if hour < 14:
            return "Sunday Early (1:00 PM ET)"
        if hour < 18:
            return "Sunday Afternoon"
        return "Sunday Night"
    if hour < 14:
        return f"{weekday} Early"
    if hour < 18:
        return f"{weekday} Afternoon"
    return f"{weekday} Night"


def confidence_label(games, mean, std):
    cv = std / mean if mean else 1.0
    if games >= 8 and cv < 0.6:
        return "High"
    if games >= 5:
        return "Medium"
    return "Low"


CONFIDENCE_TIERS = ["Low", "Medium", "High"]


def espn_projected_value(market, espn_stats):
    """Our own market keys don't line up 1:1 with ESPN's stat categories
    (rush+rec yards and anytime TD are both combinations), so this maps
    each market to the ESPN stat(s) that estimate the same thing. Returns
    None when ESPN has no relevant projection for this player at all,
    rather than treating a genuinely missing stat as zero.
    """
    if espn_stats is None:
        return None
    if market == "player_rush_reception_yds":
        if "rush_yd" not in espn_stats and "rec_yd" not in espn_stats:
            return None
        return espn_stats.get("rush_yd", 0) + espn_stats.get("rec_yd", 0)
    if market == "player_anytime_td":
        if "rush_td" not in espn_stats and "rec_td" not in espn_stats:
            return None
        return espn_stats.get("rush_td", 0) + espn_stats.get("rec_td", 0)
    return espn_stats.get(
        {
            "player_pass_yds": "pass_yd",
            "player_pass_tds": "pass_td",
            "player_rush_yds": "rush_yd",
            "player_receptions": "rec",
            "player_reception_yds": "rec_yd",
        }.get(market)
    )


def espn_agreement_level(our_value, espn_value, line=None, recommended_side=None):
    """How closely ESPN's independent projection matches our own.

    For a numeric-line market, raw percentage closeness between the two
    projections isn't actually the right test: two values can be close in
    percentage terms while still landing on opposite sides of a line that
    sits between them (e.g. our own 155.3 vs. ESPN's 212.9 on a 190.5
    line -- only a 31% relative spread, but one implies Under and the
    other implies Over). That's a real disagreement about the bet, not
    "roughly agrees," so when ESPN's own number crosses to the opposite
    side of the line from the side we're recommending, this always
    reports "split" regardless of how close the raw numbers are. Only
    same-side pairs get graded by relative spread into "strong"/
    "moderate" (<=15% / <=35%, else "split"), the same bucketing as a
    working reference implementation that blends multiple fantasy
    projection sources this same way. Binary markets (no line, e.g.
    Anytime TD) fall back to that plain percentage comparison, since
    there's no line for ESPN's number to cross.
    """
    if our_value is None or espn_value is None:
        return None
    if line is not None and recommended_side is not None:
        espn_side = "over" if espn_value >= line else "under"
        if espn_side != recommended_side:
            return "split"
    avg = (our_value + espn_value) / 2
    if avg <= 0:
        return None
    rel_spread = abs(our_value - espn_value) / avg
    if rel_spread <= 0.15:
        return "strong"
    if rel_spread <= 0.35:
        return "moderate"
    return "split"


def adjust_confidence(label, agreement):
    """A second, independent projection system agreeing closely is
    evidence the model's estimate isn't a fluke; one that's way off is
    reason for more caution -- shifts the confidence tier by at most one
    step either way, never overriding it outright.
    """
    if agreement not in ("strong", "split"):
        return label
    idx = CONFIDENCE_TIERS.index(label)
    idx = idx + 1 if agreement == "strong" else idx - 1
    return CONFIDENCE_TIERS[max(0, min(idx, len(CONFIDENCE_TIERS) - 1))]


# Below this many current-season games logged for a market, "0-for-N" is
# just coin-flip noise (a single miss is a plausible outcome even for a
# genuinely good bet) and shouldn't move confidence at all.
COLD_STREAK_MIN_GAMES = 3


def cap_confidence_if_cold_this_season(confidence, game_log, current_season, binary, side, line):
    """A High label comes from the full, season-recency-weighted game log,
    but the plain-English trend badges elsewhere (e.g. "Over 3.5
    receptions in 7 of last 10 games") count games across seasons without
    that weighting -- so a player whose role changed can carry a
    misleadingly strong-looking trend into a season where the same bet
    hasn't hit even once. Caps (never raises) confidence at Medium when
    there are enough current-season games on record for this market and
    none of them would have hit this side of the line.
    """
    if confidence != "High":
        return confidence
    season_games = [g for g in game_log if g["season"] == current_season]
    if len(season_games) < COLD_STREAK_MIN_GAMES:
        return confidence
    if any(side_hits(binary, side, line, g["value"]) for g in season_games):
        return confidence
    return "Medium"


# Anytime TD is close to a coin flip for most players and highly dependent
# on in-game factors the model can't see (game script, red zone role on a
# given week, goal-line packages) -- the track record bears this out: High-
# confidence Anytime TD picks have hit at a far lower rate than every other
# market's High tier. Capping how much of the slate can carry a High label
# keeps it meaningfully selective rather than a routine tag most TD props
# end up with.
ANYTIME_TD_MAX_HIGH_SHARE = 0.10


def cap_anytime_td_high_confidence(props):
    """Mutates `props` in place: if more than ANYTIME_TD_MAX_HIGH_SHARE of
    this week's Anytime TD props are labeled High, keeps High only for the
    highest-edge ones up to that share and demotes the rest to Medium.
    Never raises a prop's confidence, and no-ops entirely if the share is
    already at or under the cap.
    """
    td_props = [p for p in props if p["market"] == "player_anytime_td"]
    high = [p for p in td_props if p["confidence"] == "High"]
    max_high = int(len(td_props) * ANYTIME_TD_MAX_HIGH_SHARE)
    if len(high) <= max_high:
        return
    high.sort(key=lambda p: p["recommended_edge"], reverse=True)
    for p in high[max_high:]:
        p["confidence"] = "Medium"


# Yardage is right-skewed -- lots of quiet games, a few huge ones -- so its
# median sits below its mean, and a bell curve centered on the mean
# overrates the Over. A gamma curve with the same mean and spread fixes
# that. Rebuilt on 3,341 graded 2026 wk1-6 props (only pre-week data):
# with a bell curve the model took the Over on 61% of yardage props
# against an actual Over rate under 49%; with gamma, 40%, and probability
# accuracy improved slightly (log loss 0.6833 vs 0.6839 blended at 15%).
# Count markets (receptions, attempts, TDs) stay on the bell curve, where
# gamma made no difference.
SKEWED_MARKETS = {"player_pass_yds", "player_rush_yds", "player_reception_yds", "player_rush_reception_yds"}


def project_probabilities(mean, std, line, binary=False, market=None):
    if binary:
        p_yes = min(max(mean, TD_PROB_BOUNDS[0]), TD_PROB_BOUNDS[1])
        return p_yes, 1 - p_yes
    if market in SKEWED_MARKETS and mean > 0:
        p_over = float(gamma.sf(line, (mean / std) ** 2, scale=std**2 / mean))
    else:
        p_over = 1 - norm.cdf(line, loc=mean, scale=std)
    return p_over, 1 - p_over


def blend_with_market(model_prob, market_prob, model_weight):
    """Shrinks the model's probability toward the market's no-vig one (see
    MODEL_WEIGHT). A side with no market price is left as the raw model
    value -- it has no edge either way, so it's never recommended."""
    if market_prob is None:
        return model_prob
    return model_weight * model_prob + (1 - model_weight) * market_prob


def main():
    stats_df = pd.read_csv(os.path.join(DATA_DIR, "player_stats_recent.csv"), low_memory=False)
    with open(os.path.join(DATA_DIR, "season_week.json")) as f:
        season_week = json.load(f)
    with open(os.path.join(DATA_DIR, "odds_meta.json")) as f:
        odds_meta = json.load(f)
    with open(os.path.join(DATA_DIR, "odds_quotes.json")) as f:
        quotes = json.load(f)
    with open(os.path.join(DATA_DIR, "player_activity.json")) as f:
        player_activity = json.load(f)
    injury_report_path = os.path.join(DATA_DIR, "injury_report.json")
    injury_report = {}
    if os.path.exists(injury_report_path):
        with open(injury_report_path) as f:
            injury_report = json.load(f)
    espn_projections_path = os.path.join(DATA_DIR, "espn_projections.json")
    espn_projections = {}
    if os.path.exists(espn_projections_path):
        with open(espn_projections_path) as f:
            espn_projections = json.load(f)

    games_path = os.path.join(DATA_DIR, "games_recent.csv")
    games = pd.read_csv(games_path, low_memory=False) if os.path.exists(games_path) else pd.DataFrame()

    game_lookup = {}
    matchup_options = []
    time_slots_in_order = []
    if season_week["upcoming_season"] is not None and not games.empty:
        slate = games[
            (games["season"] == season_week["upcoming_season"])
            & (games["week"] == season_week["upcoming_week"])
        ].sort_values(["gameday", "gametime"])
        for g in slate.itertuples():
            matchup = f"{g.away_team} @ {g.home_team}"
            time_slot = classify_time_slot(g.weekday, g.gametime)
            time_slots_in_order.append(time_slot)
            info = {
                "matchup": matchup,
                "game_date": g.gameday,
                "time_slot": time_slot,
            }
            game_lookup[frozenset((g.home_team, g.away_team))] = info
            matchup_options.append(matchup)

    # The season being projected for, not the (possibly stale, see
    # baseline_season above) season nflverse's player_stats release has
    # fully caught up to -- that's the season current-season weighting
    # should actually mean. Falls back to the newest season on file for
    # the rare offseason case where there's no upcoming week at all.
    current_season = season_week["upcoming_season"] or int(stats_df["season"].max())
    baselines, team_by_player = build_player_baselines(stats_df, current_season)
    defense_factors = build_defense_factors(stats_df, current_season)
    defense_tier_cache = {}
    pick_confidence.backfill_share_trend(HISTORY_DIR, stats_df)
    share_ctx = pick_confidence.ShareContext(stats_df)
    confidence_model = pick_confidence.fit_model(HISTORY_DIR)
    if confidence_model:
        print(
            f"Confidence model fit on {confidence_model['n']} graded props "
            f"(High at >= {confidence_model['high_cut'] * 100:.1f} pts over market)"
        )
    else:
        print("Not enough graded props with recorded signals yet; using the fallback confidence label")

    inactive_players = set()
    ruled_out_players = set()
    if season_week["upcoming_season"] is not None:
        active_baselines = {}
        for key, base in baselines.items():
            injury = injury_report.get(base["player_id"])
            if injury and injury["status"] in ("Out", "Doubtful"):
                ruled_out_players.add(base["display_name"])
                inactive_players.add(base["display_name"])
                continue

            last_season, last_week = base["last_active_season"], base["last_active_week"]
            pbp_seen = player_activity.get(base["player_id"])
            if pbp_seen and (pbp_seen["season"], pbp_seen["week"]) > (last_season, last_week):
                last_season, last_week = pbp_seen["season"], pbp_seen["week"]

            missed = games_missed(
                last_season, last_week, season_week["upcoming_season"], season_week["upcoming_week"]
            )
            if missed > INACTIVE_GAMES_MISSED_THRESHOLD:
                inactive_players.add(base["display_name"])
                continue
            active_baselines[key] = base
        baselines = active_baselines
        print(
            f"Excluded {len(inactive_players)} players total: "
            f"{len(ruled_out_players)} ruled Out/Doubtful this week, "
            f"{len(inactive_players) - len(ruled_out_players)} with no confirmed snap in the last "
            f"{INACTIVE_GAMES_MISSED_THRESHOLD} games"
        )

    quote_counts = Counter(q["market"] for q in quotes)
    drop_no_baseline = Counter()
    drop_team_mismatch = Counter()
    drop_no_candidates = Counter()

    props = []
    for q in quotes:
        norm_name = normalize_name(q["player_name"])
        key = (norm_name, q["market"])
        base = baselines.get(key)
        if base is None:
            drop_no_baseline[q["market"]] += 1
            continue

        player_team = base["team"]
        if player_team == q["home_team"]:
            opponent = q["away_team"]
        elif player_team == q["away_team"]:
            opponent = q["home_team"]
        else:
            # Player's team on file doesn't match either side of this game
            # (likely a stale roster snapshot) -- skip rather than guess.
            drop_team_mismatch[q["market"]] += 1
            continue

        game_info = game_lookup.get(frozenset((player_team, opponent)), {})

        cfg = MARKETS[q["market"]]
        factor = defense_factor_for(defense_factors, q["market"], base["position"], opponent)
        projected_mean = base["mean"] * factor

        raw_model_over, raw_model_under = project_probabilities(
            projected_mean, base["std"], q["point"], binary=cfg.get("binary", False), market=q["market"]
        )

        raw_over = american_to_implied_prob(q["price_over"])
        raw_under = american_to_implied_prob(q["price_under"])
        if raw_over is not None and raw_under is not None:
            novig_over, novig_under = remove_vig_two_way(raw_over, raw_under)
        else:
            novig_over, novig_under = raw_over, raw_under

        model_weight = MODEL_WEIGHT_ANYTIME_TD if cfg.get("binary") else MODEL_WEIGHT
        model_over = blend_with_market(raw_model_over, novig_over, model_weight)
        model_under = blend_with_market(raw_model_under, novig_under, model_weight)

        edge_over = (model_over - novig_over) if novig_over is not None else None
        edge_under = (model_under - novig_under) if novig_under is not None else None

        candidates = [
            (side, edge)
            for side, edge, price in (
                ("over", edge_over, q["price_over"]),
                ("under", edge_under, q["price_under"]),
            )
            if edge is not None and price is not None and price > MIN_RECOMMENDED_PRICE
        ]
        if not candidates:
            drop_no_candidates[q["market"]] += 1
            continue
        recommended_side, recommended_edge = max(candidates, key=lambda x: x[1])

        tier_key = (q["market"], base["position"])
        if tier_key not in defense_tier_cache:
            defense_tier_cache[tier_key] = split_defense_tiers(defense_factors, q["market"], base["position"])
        bottom_half_set, top_half_set = defense_tier_cache[tier_key]
        trends = build_trend_insights(
            base["game_log"], cfg, q["point"], recommended_side, bottom_half_set, top_half_set
        )

        injury = injury_report.get(base["player_id"])
        injury_status = None
        if injury and injury["status"] == "Questionable":
            injury_status = f"Questionable ({injury['injury']})" if injury.get("injury") else "Questionable"

        espn_value = espn_projected_value(q["market"], espn_projections.get(base["player_id"]))
        agreement = espn_agreement_level(projected_mean, espn_value, q["point"], recommended_side)
        conf_features = None
        conf_reasons = []
        if not cfg.get("binary"):
            conf_features = pick_confidence.pick_features(
                base["game_log"], recommended_side, q["point"], factor, recommended_edge
            )
            conf_features.update(pick_confidence.share_features(
                share_ctx, base["player_id"], player_team, season_week["upcoming_season"],
                season_week["upcoming_week"], q["market"], base["position"], recommended_side,
            ))
        if conf_features and confidence_model:
            market_prob = novig_over if recommended_side == "over" else novig_under
            confidence, conf_reasons, _ = pick_confidence.assess(
                confidence_model, conf_features, market_prob, recommended_side, q["point"], opponent, cfg["noun"]
            )
        else:
            # Anytime TD (nothing tested beat the market there), or not
            # enough graded history yet: the older games/consistency label.
            confidence = adjust_confidence(
                confidence_label(base["games"], base["mean"], base["std"]), agreement
            )
            confidence = cap_confidence_if_cold_this_season(
                confidence, base["game_log"], current_season, cfg.get("binary", False), recommended_side, q["point"]
            )

        props.append(
            {
                "player_id": base["player_id"],
                "player_name": base["display_name"],
                "position": base["position"],
                "team": player_team,
                "opponent": opponent,
                "matchup": game_info.get("matchup"),
                "game_date": game_info.get("game_date"),
                "time_slot": game_info.get("time_slot"),
                "market": q["market"],
                "market_label": cfg["label"],
                "line": q["point"],
                "book_over": q["book_over"],
                "book_under": q["book_under"],
                "book_quotes": q.get("book_quotes"),
                "price_over": q["price_over"],
                "price_under": q["price_under"],
                "model_prob_over": round(model_over, 4),
                "model_prob_under": round(model_under, 4),
                "raw_model_prob_over": round(raw_model_over, 4),
                "raw_model_prob_under": round(raw_model_under, 4),
                "implied_prob_over": round(novig_over, 4) if novig_over is not None else None,
                "implied_prob_under": round(novig_under, 4) if novig_under is not None else None,
                "edge_over": round(edge_over, 4) if edge_over is not None else None,
                "edge_under": round(edge_under, 4) if edge_under is not None else None,
                "recommended_side": recommended_side,
                "recommended_edge": round(recommended_edge, 4),
                "projected_value": round(projected_mean, 1),
                "defense_factor": round(factor, 3),
                "sample_games": base["games"],
                "confidence": confidence,
                "confidence_reasons": conf_reasons,
                "confidence_features": conf_features,
                "recent_games": base["recent_games"],
                "trends": trends,
                "injury_status": injury_status,
                "espn_projected_value": round(espn_value, 1) if espn_value is not None else None,
                "espn_agreement": agreement,
            }
        )

    props.sort(key=lambda p: p["recommended_edge"], reverse=True)
    cap_anytime_td_high_confidence(props)

    final_counts = Counter(p["market"] for p in props)
    print("Per-market quote -> prop funnel:")
    for mkey in MARKETS:
        print(
            f"  {mkey}: {quote_counts.get(mkey, 0)} quotes -> "
            f"no_baseline={drop_no_baseline.get(mkey, 0)} "
            f"team_mismatch={drop_team_mismatch.get(mkey, 0)} "
            f"no_candidates={drop_no_candidates.get(mkey, 0)} -> "
            f"{final_counts.get(mkey, 0)} final props"
        )

    agreement_counts = Counter(p["espn_agreement"] for p in props if p["espn_agreement"])
    print(
        f"ESPN second-opinion agreement: {len(espn_projections):,} players with ESPN projections, "
        f"{sum(agreement_counts.values())} props compared -- "
        f"strong={agreement_counts.get('strong', 0)} "
        f"moderate={agreement_counts.get('moderate', 0)} "
        f"split={agreement_counts.get('split', 0)}"
    )

    anytime_td_by_price = sorted(
        (p for p in props if p["market"] == "player_anytime_td" and p["price_over"] is not None),
        key=lambda p: p["price_over"],
    )
    if anytime_td_by_price:
        print("Shortest anytime_td prices (most likely to score):")
        for p in anytime_td_by_price[:10]:
            print(
                f"  {p['player_name']} ({p['position']}, {p['team']} vs {p['opponent']}): "
                f"{p['price_over']} via {p['book_over']}, sample_games={p['sample_games']}, "
                f"projected={p['projected_value']}"
            )
        print("Longest anytime_td prices (least likely to score):")
        for p in anytime_td_by_price[-10:]:
            print(
                f"  {p['player_name']} ({p['position']}, {p['team']} vs {p['opponent']}): "
                f"{p['price_over']} via {p['book_over']}, sample_games={p['sample_games']}, "
                f"projected={p['projected_value']}"
            )
        high_share = sum(1 for p in anytime_td_by_price if p["confidence"] == "High") / len(anytime_td_by_price)
        print(f"Anytime TD High-confidence share: {high_share:.1%} (cap is {ANYTIME_TD_MAX_HIGH_SHARE:.0%})")

    # Anytime TD gets pulled into its own tab (see cap_anytime_td_high_confidence
    # above for why it's also held to a stricter confidence bar): a near-
    # coin-flip, game-script-dependent market skews the standard player-prop
    # track record enough on its own to be worth tracking completely
    # separately, not just filtering client-side.
    td_props = [p for p in props if p["market"] == "player_anytime_td"]
    player_props = [p for p in props if p["market"] != "player_anytime_td"]

    with open(os.path.join(DATA_DIR, "props.json"), "w") as f:
        json.dump(player_props, f)
    with open(os.path.join(DATA_DIR, "anytime_td_props.json"), "w") as f:
        json.dump(td_props, f)

    non_td_markets = {k: v["label"] for k, v in MARKETS.items() if k != "player_anytime_td"}
    books = sorted({p[side] for p in props for side in ("book_over", "book_under") if p[side]})
    shared_meta = {
        "generated_at": utcnow_iso(),
        "baseline_season": season_week["baseline_season"],
        "upcoming_season": season_week["upcoming_season"],
        "upcoming_week": season_week["upcoming_week"],
        "odds_source": odds_meta["source"],
        "odds_fetched_at": odds_meta["fetched_at"],
        "inactive_players_excluded": len(inactive_players),
        "matchups": matchup_options,
        # In kickoff order (the slate is sorted by date and time), so the
        # filter lists whatever windows this week has, unusual days included.
        "time_slots": list(dict.fromkeys(time_slots_in_order)),
        "books": books,
    }
    meta = {**shared_meta, "prop_count": len(player_props), "markets": non_td_markets}
    with open(os.path.join(DATA_DIR, "meta.json"), "w") as f:
        json.dump(meta, f)

    anytime_td_meta = {
        **shared_meta,
        "prop_count": len(td_props),
        "markets": {"player_anytime_td": MARKETS["player_anytime_td"]["label"]},
    }
    with open(os.path.join(DATA_DIR, "anytime_td_meta.json"), "w") as f:
        json.dump(anytime_td_meta, f)

    print(f"Wrote {len(player_props)} props -> data/props.json, {len(td_props)} Anytime TD props -> data/anytime_td_props.json")
    print(meta)

    if odds_meta["source"] == "sample":
        # Sample odds are synthetic lines built from the players' own
        # stats -- recent enough to include games already played this
        # week -- so grading them would be grading made-up bets with
        # hindsight. And sample props cover every team on the slate, so
        # snapshotting them would also overwrite the frozen real picks of
        # games that have already kicked off. (This happened to 2026 week
        # 12: a run during Monday Night Football, with every game already
        # started and no live props left, replaced the week's real picks.)
        print("Sample odds: not snapshotting picks into history.")
    elif season_week["upcoming_season"] is not None and season_week["upcoming_week"] is not None:
        # Snapshots every market together (Anytime TD included) -- grading
        # and both track records are derived from this same combined
        # history, split apart only when read (see build_track_record's
        # market_filter).
        snapshot_current_week_picks(props, season_week["upcoming_season"], season_week["upcoming_week"])
        print(
            f"Snapshotted {len(props)} picks for {season_week['upcoming_season']} "
            f"wk{season_week['upcoming_week']} -> data/history/"
        )
    grade_past_weeks(stats_df, games, current_season, season_week["upcoming_week"])

    def is_anytime_td(p):
        return p["market"] == "player_anytime_td"

    def is_not_anytime_td(p):
        return p["market"] != "player_anytime_td"

    track_record = build_track_record(is_not_anytime_td)
    with open(os.path.join(DATA_DIR, "track_record.json"), "w") as f:
        json.dump(track_record, f)
    print(f"Wrote track record ({track_record['weeks_graded']} weeks graded) -> data/track_record.json")

    track_record_detail = build_track_record_detail(is_not_anytime_td)
    with open(os.path.join(DATA_DIR, "track_record_detail.json"), "w") as f:
        json.dump(track_record_detail, f)
    print(
        f"Wrote track record detail ({len(track_record_detail['picks'])} graded picks) "
        "-> data/track_record_detail.json"
    )

    anytime_td_track_record = build_track_record(is_anytime_td)
    with open(os.path.join(DATA_DIR, "anytime_td_track_record.json"), "w") as f:
        json.dump(anytime_td_track_record, f)
    print(
        f"Wrote Anytime TD track record ({anytime_td_track_record['weeks_graded']} weeks graded) "
        "-> data/anytime_td_track_record.json"
    )

    anytime_td_track_record_detail = build_track_record_detail(is_anytime_td)
    with open(os.path.join(DATA_DIR, "anytime_td_track_record_detail.json"), "w") as f:
        json.dump(anytime_td_track_record_detail, f)
    print(
        f"Wrote Anytime TD track record detail ({len(anytime_td_track_record_detail['picks'])} graded picks) "
        "-> data/anytime_td_track_record_detail.json"
    )

    pick_confidence.write_backtest(HISTORY_DIR, DATA_DIR, comparable_edge)


if __name__ == "__main__":
    main()
