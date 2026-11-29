"""
Matchup Finder: the candidate-discovery workflow, point in time.

    1. Bottom-10 defenses      opponent defensive rating (worst 10 of 30)
    2. Bottom-10 vs position   opponent fantasy points allowed to the player's
                               position group (worst 10 of 30)
    3. Real opportunity        minutes and the stat's own opportunity volume
    4. Probability             the frozen candidate model (no matchup boost added;
                               earlier tests found boosts hurt accuracy)
    5. Price                   break-even probability, edge, expected ROI

Positions: BALLDONTLIE lists G / F / C (and hybrids). Hybrids count toward
both groups (G-F is a guard and a forward). Five-slot PG/SG/SF/PF/C labels
are not used because the data does not support them.

Fantasy points here = PTS + 1.2 REB + 1.5 AST + 0.5 3PM (steals, blocks and
turnovers are not in the historical box data).

Everything is ranked from games strictly before the slate date. Teams with
fewer than MIN_TEAM_GAMES this season are not ranked.

Opportunity thresholds (fixed before any backtest; last 10 games):
    all          minutes >= 26
    points       usage >= 20% and FGA >= 12
    threes       3PA >= 5
    assists      passes >= 40 or assists >= 5
    rebounds     rebound chances >= 12
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date

from engine.backtest.profiles import team_game_rate

BOTTOM_N = 10
MIN_TEAM_GAMES = 5
GROUPS = ("G", "F", "C")
STATS = ("points", "rebounds", "assists", "threes")
_FIELD = {"points": "pts", "rebounds": "reb", "assists": "ast", "threes": "fg3m"}


def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def groups_of(position: str) -> set[str]:
    token = str(position or "").upper()
    return {g for g in GROUPS if g in token}


def fantasy_points(row: dict) -> float:
    return _num(row.get("pts")) + 1.2 * _num(row.get("reb")) + 1.5 * _num(row.get("ast")) + 0.5 * _num(row.get("fg3m"))


class SeasonState:
    """Running team defense and player opportunity, updated one date at a time."""

    def __init__(self):
        self.drtg: dict[str, list[float]] = defaultdict(list)
        self.pace: dict[str, list[float]] = defaultdict(list)  # team possessions/48, for research context only
        self.fp_allowed: dict[tuple[str, str], list[float]] = defaultdict(list)        # (team, group) -> per game
        self.stat_allowed: dict[tuple[str, str, str], list[float]] = defaultdict(list)  # (team, group, stat)
        self.player: dict[str, list[dict]] = defaultdict(list)

    def update(self, rows: list[dict]) -> None:
        by_tg: dict[tuple[str, str], list[dict]] = defaultdict(list)
        for r in rows:
            if _num(r.get("min")) <= 0:
                continue
            by_tg[(str(r.get("team_id")), str(r.get("game_id")))].append(r)
            self.player[str(r.get("player_id"))].append(r)
        teams_in_game: dict[str, list[str]] = defaultdict(list)
        for team, gid in by_tg:
            teams_in_game[gid].append(team)
        for (team, gid), members in by_tg.items():
            d = team_game_rate(members, "defensive_rating")
            if d:
                self.drtg[team].append(d)
            pace = team_game_rate(members, "pace")
            if pace:
                self.pace[team].append(pace)
        for gid, teams in teams_in_game.items():
            if len(teams) != 2:
                continue
            for defense, offense in ((teams[0], teams[1]), (teams[1], teams[0])):
                players = by_tg[(offense, gid)]
                for g in GROUPS:
                    in_group = [p for p in players if g in groups_of(p.get("position"))]
                    self.fp_allowed[(defense, g)].append(sum(fantasy_points(p) for p in in_group))
                    for stat, field in _FIELD.items():
                        self.stat_allowed[(defense, g, stat)].append(sum(_num(p.get(field)) for p in in_group))

    # -- ranks -------------------------------------------------------------
    def _bottom(self, values: dict[str, list[float]]) -> dict[str, int]:
        """Rank 1 = worst defense (highest allowed). Only teams with enough games."""
        means = {t: sum(v) / len(v) for t, v in values.items() if len(v) >= MIN_TEAM_GAMES}
        order = sorted(means, key=lambda t: means[t], reverse=True)
        return {t: i + 1 for i, t in enumerate(order)}

    def defense_ranks(self) -> dict[str, int]:
        return self._bottom(self.drtg)

    def group_ranks(self, group: str) -> dict[str, int]:
        return self._bottom({t: v for (t, g), v in self.fp_allowed.items() if g == group})

    def stat_group_ranks(self, group: str, stat: str) -> dict[str, int]:
        return self._bottom({t: v for (t, g, s), v in self.stat_allowed.items() if g == group and s == stat})

    def team_pace(self, team_id: str) -> float | None:
        """Mean pace for a team with enough games; research display only (does not change probabilities)."""
        vals = self.pace.get(str(team_id)) or []
        if len(vals) < MIN_TEAM_GAMES:
            return None
        return sum(vals) / len(vals)

    def averages(self, pid: str) -> dict | None:
        rows = self.player.get(pid) or []
        recent = rows[-10:]
        if len(recent) < 5:
            return None
        n = len(recent)
        mean = lambda key: sum(_num(r.get(key)) for r in recent) / n
        usage = [ _num(r.get("usage_percentage")) for r in recent if _num(r.get("usage_percentage")) > 0]
        return {
            "games": n,
            "minutes": mean("min"),
            "usage": (sum(usage) / len(usage)) if usage else 0.0,
            "fga": mean("fga"),
            "fg3a": mean("fg3a"),
            "passes": mean("passes"),
            "ast": mean("ast"),
            "rebound_chances": mean("rebound_chances_total"),
            "position": recent[-1].get("position") or "",
        }


def opportunity_ok(stat: str, avg: dict) -> bool:
    if avg is None or avg["minutes"] < 26:
        return False
    if stat == "points":
        usage = avg["usage"] / 100.0 if avg["usage"] > 1.5 else avg["usage"]
        return usage >= 0.20 and avg["fga"] >= 12
    if stat == "threes":
        return avg["fg3a"] >= 5
    if stat == "assists":
        return avg["passes"] >= 40 or avg["ast"] >= 5
    if stat == "rebounds":
        return avg["rebound_chances"] >= 12
    return False


def screen(state: SeasonState, pid: str, opponent: str, stat: str) -> dict:
    """Workflow steps 1-3 for one player, stat and opponent, from the state as it stands."""
    avg = state.averages(pid)
    d_rank = state.defense_ranks().get(opponent)
    groups = groups_of((avg or {}).get("position", ""))
    g_ranks = [state.group_ranks(g).get(opponent) for g in groups]
    g_ranks = [r for r in g_ranks if r is not None]
    s_ranks = [state.stat_group_ranks(g, stat).get(opponent) for g in groups]
    s_ranks = [r for r in s_ranks if r is not None]
    step1 = d_rank is not None and d_rank <= BOTTOM_N
    step2 = bool(g_ranks) and min(g_ranks) <= BOTTOM_N
    step3 = opportunity_ok(stat, avg)
    return {
        "defense_rank": d_rank,
        "position_groups": "/".join(sorted(groups)),
        "position_fp_rank": min(g_ranks) if g_ranks else None,
        "position_stat_rank": min(s_ranks) if s_ranks else None,
        "step1_bottom10_defense": step1,
        "step2_bottom10_vs_position": step2,
        "step3_opportunity": step3,
        "passes_screen": step1 and step2 and step3,
        "averages": avg,
    }


def screen_lines(logs: list[dict], lines: list[dict], season: str) -> None:
    """Annotate saved sportsbook lines (dicts with game_date, player_id, prop_type, team ids) in place."""
    rows = sorted((r for r in logs if r.get("season") == season and r.get("game_date")), key=lambda r: r["game_date"])
    by_date: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_date[r["game_date"]].append(r)
    opponent_of = {(str(r.get("player_id")), str(r.get("game_date"))): str(r.get("opponent_team_id") or "") for r in rows}
    wanted: dict[str, list[dict]] = defaultdict(list)
    for line in lines:
        wanted[line["game_date"]].append(line)
    state = SeasonState()
    cache: dict = {}
    for day in sorted(set(by_date) | set(wanted)):
        for line in wanted.get(day, []):
            pid = str(line["player_id"])
            stat = str(line["prop_type"]).lower()
            opp = opponent_of.get((pid, day), "")
            key = (pid, opp, stat, day)
            if key not in cache:
                cache[key] = screen(state, pid, opp, stat) if opp else None
            line["screen"] = cache[key]
        state.update(by_date.get(day, []))


# ---------------------------------------------------------------------------
# Live slate
# ---------------------------------------------------------------------------

FADE_MIN_EDGE = 0.03


def tag(s: dict, side: str, candidate: float | None, implied: float, outside_range: bool) -> dict:
    """
    Screen result stored with each logged prop, for live grading.

    fade_pick: an UNDER where the opponent is bottom-10 on defense and bottom-10
    vs the player's group, and the candidate likes the under by FADE_MIN_EDGE
    or more inside its tested price range (the best fixed variant in the
    Jan-Feb fade test; break-even there, so it is tracked, not trusted).
    screened_over: an OVER passing all three screens (the original thesis).
    """
    weak = s["step1_bottom10_defense"] and s["step2_bottom10_vs_position"]
    return {
        "step1": s["step1_bottom10_defense"], "step2": s["step2_bottom10_vs_position"], "step3": s["step3_opportunity"],
        "defense_rank": s["defense_rank"], "position_fp_rank": s["position_fp_rank"],
        "fade_pick": bool(
            side == "under" and weak and candidate is not None and not outside_range
            and candidate - implied >= FADE_MIN_EDGE
        ),
        "screened_over": bool(side == "over" and s["passes_screen"]),
    }


def _profit(american: int) -> float:
    a = float(american)
    return a / 100.0 if a >= 100 else 100.0 / abs(a)


def find_for_slate(props: list, slate: date, season: str | None = None, logs: list[dict] | None = None,
                   min_steps: int = 3) -> list[dict]:
    """
    Run the workflow on tonight's priced props. Returns one row per prop that
    passes at least ``min_steps`` of steps 1-3, with steps 4-5 filled in.
    """
    from domain.constants import NBA_SEASON
    from engine.candidate import live

    season = season or NBA_SEASON
    logs = logs if logs is not None else live.season_logs(slate, season)
    current = sorted((r for r in logs if r.get("season") == season and r.get("game_date", "") < slate.isoformat()),
                     key=lambda r: r["game_date"])
    state = SeasonState()
    by_date: dict[str, list[dict]] = defaultdict(list)
    for r in current:
        by_date[r["game_date"]].append(r)
    for day in sorted(by_date):
        state.update(by_date[day])
    teams = live._team_ids(logs)

    out = []
    cache: dict = {}
    for prop in props:
        stat = getattr(prop.prop_type, "value", str(prop.prop_type))
        if stat not in STATS:
            continue
        opp = teams.get(str(prop.opponent_abbr).upper())
        if not opp:
            continue
        key = (str(prop.player_id), opp, stat)
        if key not in cache:
            cache[key] = screen(state, str(prop.player_id), opp, stat)
        s = cache[key]
        steps = sum((s["step1_bottom10_defense"], s["step2_bottom10_vs_position"], s["step3_opportunity"]))
        p = getattr(prop, "candidate_probability", None)
        implied = float(prop.implied_probability)
        prop.matchup_screen = tag(s, getattr(prop.side, "value", str(prop.side)), p, implied,
                                  bool(getattr(prop, "candidate_outside_range", False)))
        # Research context for the line page (pace / defense rank / recent minutes). Not a pick signal.
        avg = s["averages"] or {}
        pace = state.team_pace(opp)
        prop.why_context = {
            "defense_rank": s["defense_rank"],
            "defense_stat_rank": s["position_stat_rank"],
            "recent_minutes": None if not avg else round(float(avg["minutes"]), 1),
            "opponent_pace": None if pace is None else round(float(pace), 1),
        }
        if steps < min_steps:
            continue
        out.append({
            "player": prop.player_name, "team": prop.team_abbr, "opponent": prop.opponent_abbr,
            "prop": f"{stat} {getattr(prop.side, 'value', prop.side)} {prop.line:g}",
            "stat": stat, "side": getattr(prop.side, "value", str(prop.side)),
            "steps_passed": steps,
            "defense_rank": s["defense_rank"], "position": s["position_groups"],
            "position_fp_rank": s["position_fp_rank"], "position_stat_rank": s["position_stat_rank"],
            "minutes": avg.get("minutes"), "usage": avg.get("usage"), "fga": avg.get("fga"),
            "fg3a": avg.get("fg3a"), "passes": avg.get("passes"), "rebound_chances": avg.get("rebound_chances"),
            "candidate_probability": p, "candidate_projection": getattr(prop, "candidate_projection", None),
            "odds": prop.sportsbook_odds, "book": getattr(prop, "best_book_key", "") or str(getattr(prop, "best_book", "")),
            "break_even": implied,
            "edge": None if p is None else p - implied,
            "expected_roi": None if p is None else p * _profit(prop.sportsbook_odds) - (1 - p),
            "outside_tested_range": bool(getattr(prop, "candidate_outside_range", False)),
        })
    out.sort(key=lambda r: (r["edge"] is None, -(r["edge"] or 0)))
    return out
