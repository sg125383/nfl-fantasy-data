"""Rest-of-season PPR start/sit model for running backs.

A linear regression (OLS) predicts a running back's PPR points in a game from what
was known *before* kickoff:

  Player form (exponentially weighted over recent games, half-life = 4 games)
    ppr points, expected fantasy points, carry share, target share, snap share,
    yards per carry, yards per catch, yards after contact per carry, scrimmage
    yards per game, expected TDs, explosive plays per game
  Matchup (opponent's recent defense vs. RBs, half-life = 6 games)
    RB PPR points allowed, RB explosive plays allowed, RB yards per carry allowed
  Game context
    own team's points scored, opponent's points allowed, home/away
  History vs. this opponent
    the player's past over/under-performance against this team, shrunk toward 0
    (n / (n + 3)) so one big game doesn't dominate

Explosive play = a single play worth more than 3 PPR points
(a 31+ yard run, a 21+ yard catch, or any touchdown), counted from play-by-play.

Trained on 2018+ regular-season games, tested out-of-sample on the current season,
then refit on everything to project the remaining schedule.

Finding (2026 wk 1-12 test, 951 RB games): the full model's error (MAE 4.57) is no better
than recent PPR form alone (4.55). Efficiency stats barely repeat week to week
(yards/carry r=0.04, explosive plays r=0.12) while volume does (expected points r=0.34),
so once volume is known, YPC / YAC / explosive plays add ~nothing. Matchup and home/away
add a small but statistically significant amount (about +/-1 point).

Usage:
    python scripts/start_sit_model.py                                   # RBs (default)
    python scripts/start_sit_model.py --players "Chuba Hubbard" "Kenneth Walker III" --from-week 14
    python scripts/start_sit_model.py --position WR --players "Zay Flowers" "Rashee Rice"
    python scripts/start_sit_model.py --position TE --players "Tyler Warren"

Each position gets its own regression, and the matchup features become that defense's
points / explosive plays allowed to that position.
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import polars as pl
import statsmodels.api as sm

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"
REPORTS = ROOT / "reports"

START = 2007        # player/defense history (form averages) is built from here
TRAIN_START = 2018  # models learn only from 2018+: training on 2007-2017 too tested worse
                    # (scripts/rb_window_experiments.py), but the longer history improves form inputs
HL_PLAYER = 4
HL_DEF = 6
HIST_SHRINK = 3
MIN_PRIOR_GAMES = 3
TEAM_FIX = {"OAK": "LV", "SD": "LAC", "STL": "LA"}

DEFAULT_PLAYERS = ["Chuba Hubbard", "Mike Washington Jr.", "Seth McGowan", "Kenneth Walker III"]

FEATURES = {
    "f_ppr": "PPR pts/game (recent)",
    "f_xfp": "Expected fantasy pts/game",
    "f_carry_share": "Carry share",
    "f_target_share": "Target share",
    "f_air_share": "Air yards share",
    "f_snap": "Snap share",
    "f_ypc": "Yards per carry",
    "f_ypr": "Yards per catch",
    "f_yac": "Yards after contact / carry",
    "f_ypg": "Scrimmage yards/game",
    "f_xtd": "Expected TDs/game",
    "f_expl": "Explosive plays/game",
    "d_ppr": "Opp PPR pts allowed to position/game",
    "d_expl": "Opp explosive plays allowed to position/game",
    "d_ypc": "Opp yards/carry allowed to position",
    "t_pts": "Own team points/game",
    "o_pa": "Opp points allowed/game",
    "home": "Home game",
    "f_hist": "History vs. this opponent",
}

# Extra RB features (adopted after scripts/rb_model_experiments.py: walk-forward 2023-2026
# MAE 4.46 -> 4.34, pairwise start/sit accuracy 76.5% -> 77.3%; k-means roles and tree models
# added nothing on top of these).
RB_EXTRA = {
    "vacated": "Vacated carry share (teammates missing)",
    "vac_x_backup": "Vacated share x backup role",
    "prev_share": "Last game carry share",
    "prev_snap": "Last game snap share",
    "prev_tgt": "Last game target share",
    "prev_ppr": "Last game PPR pts",
    "s2_share": "Carry share (short memory)",
    "s2_snap": "Snap share (short memory)",
    "s2_xfp": "Expected pts (short memory)",
    "implied_total": "Vegas implied team total",
    "fav_by": "Vegas spread (favored by)",
    "season_games": "Games played this season",
}
ALL_LABELS = {**FEATURES, **RB_EXTRA}


def features_for(pos: str) -> list[str]:
    return list(FEATURES) + (list(RB_EXTRA) if pos == "RB" else [])


def fix(col: str) -> pl.Expr:
    return pl.col(col).replace(TEAM_FIX)


def ewm(expr: pl.Expr, hl: float, by: str | list[str], shift: bool) -> pl.Expr:
    if shift:
        expr = expr.shift(1)
    return expr.ewm_mean(half_life=hl, ignore_nulls=True).over(by)


# ----------------------------------------------------------------------------- data
def explosive_plays() -> pl.DataFrame:
    pbp = pl.scan_parquet(RAW / "pbp.parquet").filter(
        pl.col("season") >= START,
        pl.col("season_type") == "REG",
        pl.col("two_point_attempt").fill_null(0) == 0,
    )
    base = ["game_id", "yards_gained", "fumble_lost", "fumbled_1_player_id"]
    rush = pbp.filter(pl.col("play_type") == "run", pl.col("rusher_player_id").is_not_null()).select(
        *base, pl.col("rusher_player_id").alias("player_id"),
        pl.col("rush_touchdown").alias("td"), pl.lit(0.0).alias("rec_pt"),
    )
    rec = pbp.filter(pl.col("complete_pass") == 1, pl.col("receiver_player_id").is_not_null()).select(
        *base, pl.col("receiver_player_id").alias("player_id"),
        pl.col("pass_touchdown").alias("td"), pl.lit(1.0).alias("rec_pt"),
    )
    own_fumble = (pl.col("fumble_lost").fill_null(0) == 1) & (pl.col("fumbled_1_player_id") == pl.col("player_id"))
    return (
        pl.concat([rush, rec])
        .with_columns(
            play_pts=pl.col("rec_pt") + 0.1 * pl.col("yards_gained").fill_null(0)
            + 6 * pl.col("td").fill_null(0) - 2 * own_fumble.cast(pl.Float64)
        )
        .group_by("game_id", "player_id")
        .agg(explosive=(pl.col("play_pts") > 3).sum(), touches_pbp=pl.len())
        .collect()
    )


def position_games(position: str = "RB") -> pl.DataFrame:
    s = pl.read_parquet(RAW / "player_stats_week.parquet").filter(
        pl.col("season") >= START, pl.col("season_type") == "REG", pl.col("position") == position
    ).select(
        "player_id", "player_display_name", "season", "week", "game_id",
        fix("team").alias("team"), fix("opponent_team").alias("opp"),
        "carries", "rushing_yards", "receptions", "targets", "receiving_yards",
        "target_share", "air_yards_share", pl.col("fantasy_points_ppr").alias("ppr"),
    )
    ids = (
        pl.read_parquet(RAW / "players.parquet")
        .select(pl.col("gsis_id").alias("player_id"), pl.col("pfr_id").alias("pfr_player_id"))
        .drop_nulls().unique("pfr_player_id")
    )
    snaps = (
        pl.read_parquet(RAW / "snap_counts.parquet").join(ids, on="pfr_player_id")
        .select("player_id", "game_id", pl.col("offense_pct").alias("snap"))
        .unique(["player_id", "game_id"])
    )
    yac = (
        pl.read_parquet(RAW / "pfr_adv_rush_week.parquet").join(ids, on="pfr_player_id")
        .select("player_id", "game_id",
                pl.col("rushing_yards_after_contact").alias("yac"),
                pl.when(pl.col("rushing_yards_after_contact").is_not_null())
                  .then(pl.col("carries")).alias("yac_carries"))
        .unique(["player_id", "game_id"])
    )
    opp = (
        pl.read_parquet(RAW / "ff_opportunity_weekly.parquet")
        .select("player_id", "game_id",
                (pl.col("rush_touchdown_exp").fill_null(0) + pl.col("rec_touchdown_exp").fill_null(0)).alias("xtd"),
                pl.col("total_fantasy_points_exp").alias("xfp"),
                pl.col("rush_attempt_team").alias("team_rush_att"))
        .unique(["player_id", "game_id"])
    )
    g = (
        s.join(snaps, on=["player_id", "game_id"], how="left")
        .join(yac, on=["player_id", "game_id"], how="left")
        .join(opp, on=["player_id", "game_id"], how="left")
        .join(explosive_plays(), on=["player_id", "game_id"], how="left")
        .with_columns(
            pl.col("explosive").fill_null(0),
            pl.col("target_share").fill_null(0),
            pl.col("air_yards_share").fill_null(0),
            (pl.col("carries") / pl.col("team_rush_att")).fill_nan(0).fill_null(0).alias("carry_share"),
            (pl.col("rushing_yards") + pl.col("receiving_yards")).alias("scrim_yds"),
            (pl.col("carries") + pl.col("receptions")).alias("touches"),
        )
        .sort("player_id", "season", "week")
    )
    return g


def add_player_form(g: pl.DataFrame, shift: bool) -> pl.DataFrame:
    by = "player_id"
    e = lambda c: ewm(pl.col(c), HL_PLAYER, by, shift)  # noqa: E731
    return g.with_columns(
        f_ppr=e("ppr"), f_xfp=e("xfp"), f_carry_share=e("carry_share"),
        f_target_share=e("target_share"), f_air_share=e("air_yards_share"), f_snap=e("snap"),
        f_ypc=e("rushing_yards") / e("carries"),
        f_ypr=e("receiving_yards") / e("receptions"),
        f_yac=e("yac") / e("yac_carries"),
        f_ypg=e("scrim_yds"), f_xtd=e("xtd"), f_expl=e("explosive"),
        n_prior=pl.int_range(pl.len()).over(by) + (0 if shift else 1),
    )


def defense_table(g: pl.DataFrame, shift: bool) -> pl.DataFrame:
    d = (
        g.group_by(pl.col("opp").alias("def_team"), "game_id", "season", "week")
        .agg(rb_ppr=pl.col("ppr").sum(), rb_expl=pl.col("explosive").sum(),
             rb_ryds=pl.col("rushing_yards").sum(), rb_car=pl.col("carries").sum())
        .sort("def_team", "season", "week")
    )
    e = lambda c: ewm(pl.col(c), HL_DEF, "def_team", shift)  # noqa: E731
    return d.with_columns(d_ppr=e("rb_ppr"), d_expl=e("rb_expl"), d_ypc=e("rb_ryds") / e("rb_car"))


def team_games() -> pl.DataFrame:
    sch = pl.read_parquet(RAW / "schedules.parquet").filter(pl.col("season") >= START, pl.col("game_type") == "REG")
    cols = ["game_id", "season", "week", "gameday"]
    home = sch.select(*cols, fix("home_team").alias("team"), fix("away_team").alias("opp"),
                      pl.col("home_score").alias("pf"), pl.col("away_score").alias("pa"), pl.lit(1).alias("home"))
    away = sch.select(*cols, fix("away_team").alias("team"), fix("home_team").alias("opp"),
                      pl.col("away_score").alias("pf"), pl.col("home_score").alias("pa"), pl.lit(0).alias("home"))
    return pl.concat([home, away]).sort("team", "season", "week")


def team_form(tg: pl.DataFrame, shift: bool) -> pl.DataFrame:
    played = tg.filter(pl.col("pf").is_not_null())
    return played.with_columns(
        t_pts=ewm(pl.col("pf"), HL_DEF, "team", shift),
        t_pa=ewm(pl.col("pa"), HL_DEF, "team", shift),
    )


def add_history(g: pl.DataFrame) -> pl.DataFrame:
    """Shrunk mean of the player's prior residuals (actual - recent form) vs. this opponent."""
    g = g.with_columns(resid=pl.col("ppr") - pl.col("f_ppr")).sort("player_id", "season", "week")
    has = pl.col("resid").is_not_null().cast(pl.Int32)
    return g.with_columns(
        h_n=has.cum_sum().shift(1, fill_value=0).over("player_id", "opp"),
        h_sum=pl.col("resid").fill_null(0).cum_sum().shift(1, fill_value=0).over("player_id", "opp"),
    ).with_columns(f_hist=pl.col("h_sum") / (pl.col("h_n") + HIST_SHRINK))


# ---------------------------------------------------------------------------- model
def vegas_table() -> pl.DataFrame:
    sch = pl.read_parquet(RAW / "schedules.parquet").filter(pl.col("game_type") == "REG")
    return pl.concat([
        sch.select("game_id", fix("home_team").alias("team"), pl.col("spread_line").alias("fav_by"), "total_line"),
        sch.select("game_id", fix("away_team").alias("team"), (-pl.col("spread_line")).alias("fav_by"), "total_line"),
    ]).with_columns(implied_total=(pl.col("total_line") + pl.col("fav_by")) / 2).drop("total_line")


def rb_extras(g: pl.DataFrame) -> pl.DataFrame:
    """Pre-game RB_EXTRA features, one row per (player_id, game_id)."""
    g = g.sort("player_id", "season", "week")
    post = add_player_form(g, shift=False).select("player_id", "team", "game_id", post_share="f_carry_share")
    tgm = (g.select("team", "season", "week", "game_id").unique().sort("team", "season", "week")
           .with_columns(prev_game=pl.col("game_id").shift(1).over("team", "season")))
    prev_rbs = post.select("team", pl.col("game_id").alias("prev_game"), pl.col("player_id").alias("rb"), "post_share")
    present = g.select("team", "game_id", pl.col("player_id").alias("rb"))
    vac = (tgm.join(prev_rbs, on=["team", "prev_game"]).join(present, on=["team", "game_id", "rb"], how="anti")
           .group_by("team", "game_id").agg(vacated=pl.col("post_share").fill_null(0).sum()))
    sh = lambda c: pl.col(c).shift(1).over("player_id")  # noqa: E731
    mom = g.with_columns(
        prev_share=sh("carry_share"), prev_snap=sh("snap"), prev_tgt=sh("target_share"), prev_ppr=sh("ppr"),
        s2_share=ewm(pl.col("carry_share"), 1.5, "player_id", True),
        s2_snap=ewm(pl.col("snap"), 1.5, "player_id", True),
        s2_xfp=ewm(pl.col("xfp"), 1.5, "player_id", True),
        season_games=pl.int_range(pl.len()).over("player_id", "season"),
    ).select("player_id", "game_id", "team", "prev_share", "prev_snap", "prev_tgt", "prev_ppr",
             "s2_share", "s2_snap", "s2_xfp", "season_games")
    return (mom.join(vac, on=["team", "game_id"], how="left").join(vegas_table(), on=["team", "game_id"], how="left")
            .with_columns(pl.col("vacated").fill_null(0)).drop("team"))


def training_frame(g: pl.DataFrame, tg: pl.DataFrame, pos: str | None = None) -> pl.DataFrame:
    pre = add_history(add_player_form(g, shift=True))
    dfn = defense_table(g, shift=True).select("def_team", "game_id", "d_ppr", "d_expl", "d_ypc")
    tf = team_form(tg, shift=True)
    own = tf.select("team", "game_id", "home", "t_pts")
    opp = tf.select(pl.col("team").alias("opp"), "game_id", pl.col("t_pa").alias("o_pa"))
    out = (
        pre.join(dfn, left_on=["opp", "game_id"], right_on=["def_team", "game_id"], how="left")
        .join(own, on=["team", "game_id"], how="left")
        .join(opp, on=["opp", "game_id"], how="left")
        .filter(pl.col("n_prior") >= MIN_PRIOR_GAMES)
    )
    if pos == "RB":
        out = out.join(rb_extras(g), on=["player_id", "game_id"], how="left").with_columns(
            vac_x_backup=pl.col("vacated") * (1 - pl.col("f_carry_share").fill_null(0)).clip(0, 1))
    return out


def fill_features(df: pl.DataFrame, medians: dict[str, float], feats: list[str] | None = None) -> pl.DataFrame:
    feats = list(FEATURES) if feats is None else feats
    return df.with_columns(
        [pl.col(c).cast(pl.Float64).fill_nan(None).fill_null(medians[c]) for c in feats]
    ).with_columns(
        pl.col("f_ypr").clip(0, 25), pl.col("f_ypc").clip(0, 10), pl.col("f_yac").clip(0, 8)
    )


class Model:
    def __init__(self, train: pl.DataFrame, feats: list[str] | None = None):
        self.feats = list(FEATURES) if feats is None else list(feats)
        self.medians = {c: train[c].cast(pl.Float64).fill_nan(None).median() for c in self.feats}
        self.medians = {c: (0.0 if v is None else v) for c, v in self.medians.items()}
        t = fill_features(train, self.medians, self.feats)
        X = t.select(self.feats).to_numpy()
        # Drop inputs with no variation in this training data (e.g. snap counts before 2012):
        # they carry no information and make the fit rank-deficient.
        self.keep = X.std(0) > 1e-9
        X = X[:, self.keep]
        self.mu, self.sd = X.mean(0), X.std(0)
        self.res = sm.OLS(t["ppr"].to_numpy(), sm.add_constant((X - self.mu) / self.sd)).fit(cov_type="HC1")
        self.resid = self.res.resid

    def predict(self, df: pl.DataFrame) -> np.ndarray:
        X = fill_features(df, self.medians, self.feats).select(self.feats).to_numpy()[:, self.keep]
        return self.res.predict(sm.add_constant((X - self.mu) / self.sd, has_constant="add"))

    def coef_table(self) -> pl.DataFrame:
        return pl.DataFrame({
            "feature": [ALL_LABELS[c] for c, k in zip(self.feats, self.keep) if k],
            "pts_per_1sd": np.round(self.res.params[1:], 2),
            "p_value": np.round(self.res.pvalues[1:], 4),
        }).sort(pl.col("pts_per_1sd").abs(), descending=True)


# ------------------------------------------------------------------------- project
def project(g, tg, model, player_ids, season, from_week, vacated: dict | None = None):
    """vacated: optional {(team, week): carry share of RBs ruled out} from the injury report (RB model)."""
    post = add_player_form(g, shift=False)
    state = post.group_by("player_id").agg(pl.all().sort_by("season", "week").last())
    rb = "vacated" in model.feats
    if rb:
        s2 = (g.sort("player_id", "season", "week").with_columns(
            s2_share=ewm(pl.col("carry_share"), 1.5, "player_id", False),
            s2_snap=ewm(pl.col("snap"), 1.5, "player_id", False),
            s2_xfp=ewm(pl.col("xfp"), 1.5, "player_id", False))
            .group_by("player_id").agg(pl.col("s2_share", "s2_snap", "s2_xfp").last(),
                                       season_games=(pl.col("season") == season).sum()))
        s2 = {r["player_id"]: r for r in s2.rows(named=True)}
        vg = {(r["game_id"], r["team"]): r for r in vegas_table().rows(named=True)}
    hist = add_history(add_player_form(g, shift=True)).filter(pl.col("resid").is_not_null()) \
        .group_by("player_id", "opp").agg(h_n=pl.len(), h_sum=pl.col("resid").sum(), h_avg_ppr=pl.col("ppr").mean())
    dstate = defense_table(g, shift=False).group_by("def_team").agg(pl.all().sort_by("season", "week").last())
    tstate = team_form(tg, shift=False).group_by("team").agg(pl.all().sort_by("season", "week").last())

    sched = tg.filter(pl.col("season") == season, pl.col("week") >= from_week)
    rows = []
    for pid in player_ids:
        st = state.filter(pl.col("player_id") == pid)
        team = st["team"][0]
        for wk in range(from_week, 19):
            m = sched.filter(pl.col("team") == team, pl.col("week") == wk)
            base = {"player_id": pid, "player": st["player_display_name"][0], "team": team, "week": wk}
            if m.is_empty():
                rows.append({**base, "opp": "BYE"})
                continue
            opp, home = m["opp"][0], m["home"][0]
            h = hist.filter(pl.col("player_id") == pid, pl.col("opp") == opp)
            hn = h["h_n"][0] if h.height else 0
            row = {**base, "opp": opp, "home": home, "gameday": m["gameday"][0],
                   **{c: st[c][0] for c in FEATURES if c.startswith("f_") and c != "f_hist"},
                   "f_hist": (h["h_sum"][0] / (hn + HIST_SHRINK)) if hn else 0.0,
                   "hist_games": hn, "hist_avg_ppr": h["h_avg_ppr"][0] if hn else None}
            d = dstate.filter(pl.col("def_team") == opp)
            row.update(d_ppr=d["d_ppr"][0], d_expl=d["d_expl"][0], d_ypc=d["d_ypc"][0])
            row["t_pts"] = tstate.filter(pl.col("team") == team)["t_pts"][0]
            row["o_pa"] = tstate.filter(pl.col("team") == opp)["t_pa"][0]
            if rb:
                vac = float((vacated or {}).get((team, wk), 0.0))
                fcs = st["f_carry_share"][0] or 0.0
                s = s2.get(pid, {})
                v = vg.get((m["game_id"][0], team), {})
                row.update(prev_share=st["carry_share"][0], prev_snap=st["snap"][0], prev_tgt=st["target_share"][0],
                           prev_ppr=st["ppr"][0], s2_share=s.get("s2_share"), s2_snap=s.get("s2_snap"),
                           s2_xfp=s.get("s2_xfp"), season_games=s.get("season_games", 0), vacated=vac,
                           vac_x_backup=vac * min(1.0, max(0.0, 1 - fcs)),
                           implied_total=v.get("implied_total"), fav_by=v.get("fav_by"))
            rows.append(row)
    proj = pl.DataFrame(rows, infer_schema_length=None)
    games = proj.filter(pl.col("opp") != "BYE")
    pred = model.predict(games)
    r = model.resid
    games = games.with_columns(
        proj=pl.Series(np.round(pred, 1)),
        low=pl.Series(np.round(pred + np.quantile(r, 0.2), 1)),
        high=pl.Series(np.round(pred + np.quantile(r, 0.8), 1)),
        p15=pl.Series([np.round((p + r >= 15).mean(), 2) for p in pred]),
    )
    return pl.concat([games, proj.filter(pl.col("opp") == "BYE")], how="diagonal_relaxed").sort("player", "week")


def fit_and_project(pos: str, player_ids: list[str], season: int, from_week: int,
                    g: pl.DataFrame | None = None, tg: pl.DataFrame | None = None,
                    vacated: dict | None = None) -> tuple[pl.DataFrame, float]:
    """Fit the position model on everything before `from_week` and project the remaining weeks.
    Returns (projections, out-of-sample MAE on this season's completed weeks)."""
    g = position_games(pos) if g is None else g
    tg = team_games() if tg is None else tg
    feats = features_for(pos)
    data = training_frame(g, tg, pos)
    done = (pl.col("season") == season) & (pl.col("week") < from_week)
    test = data.filter(done)
    mae = float("nan")
    if test.height:
        mv = Model(data.filter(pl.col("season") < season, pl.col("season") >= TRAIN_START), feats)
        mae = float(np.abs(test["ppr"].to_numpy() - mv.predict(test)).mean())
    model = Model(data.filter((pl.col("season") < season) | done, pl.col("season") >= TRAIN_START), feats)
    return project(g, tg, model, player_ids, season, from_week, vacated), mae


# ----------------------------------------------------------------------------- main
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--players", nargs="+", default=DEFAULT_PLAYERS)
    ap.add_argument("--position", default="RB", choices=["RB", "WR", "TE"])
    ap.add_argument("--suffix", default="", help="added to the output CSV name, e.g. _set2")
    ap.add_argument("--season", type=int, default=2026)
    ap.add_argument("--from-week", type=int, default=13)
    args = ap.parse_args()

    pos = args.position
    g = position_games(pos)
    tg = team_games()
    names = g.filter(pl.col("player_display_name").is_in(args.players)).select("player_id", "player_display_name").unique()
    missing = set(args.players) - set(names["player_display_name"])
    if missing:
        raise SystemExit(f"Not found as {pos}s since {START}: {sorted(missing)}")

    feats = features_for(pos)
    data = training_frame(g, tg, pos)
    test_mask = (pl.col("season") == args.season) & (pl.col("week") < args.from_week)
    train = data.filter(pl.col("season") < args.season, pl.col("season") >= TRAIN_START)
    test = data.filter(test_mask)

    # 1) Validate: train on past seasons, score the current season it hasn't seen
    m_val = Model(train, feats)
    pt = m_val.predict(test)
    y = test["ppr"].to_numpy()
    base = fill_features(test, m_val.medians, feats)["f_ppr"].to_numpy()
    mae, mae_b = np.abs(y - pt).mean(), np.abs(y - base).mean()
    r2 = 1 - ((y - pt) ** 2).sum() / ((y - y.mean()) ** 2).sum()

    # 2) Final model: refit on everything through the last completed week
    model = Model(data.filter((pl.col("season") < args.season) | test_mask, pl.col("season") >= TRAIN_START), feats)
    proj = project(g, tg, model, names["player_id"].to_list(), args.season, args.from_week)

    # Current-season profile in plain units
    cur = g.filter(pl.col("season") == args.season, pl.col("player_id").is_in(names["player_id"].to_list()))
    profile = cur.group_by("player_display_name", "team").agg(
        games=pl.len(),
        ppr_pg=pl.col("ppr").mean().round(1),
        carry_share=pl.col("carry_share").mean().round(3),
        tgt_share=pl.col("target_share").mean().round(3),
        air_share=pl.col("air_yards_share").mean().round(3),
        ypc=(pl.col("rushing_yards").sum() / pl.col("carries").sum()).round(2),
        yds_per_catch=(pl.col("receiving_yards").sum() / pl.col("receptions").sum()).round(1),
        yac_per_carry=(pl.col("yac").sum() / pl.col("yac_carries").sum()).round(2),
        scrim_ypg=pl.col("scrim_yds").mean().round(1),
        xtd_pg=pl.col("xtd").mean().round(2),
        explosive_pg=pl.col("explosive").mean().round(2),
        explosive_per_touch=(pl.col("explosive").sum() / pl.col("touches").sum()).round(3),
        snap_share=pl.col("snap").mean().round(3),
        xfp_pg=pl.col("xfp").mean().round(1),
    ).sort("ppr_pg", descending=True)

    weekly = proj.with_columns(
        cell=pl.when(pl.col("opp") == "BYE").then(pl.lit("BYE"))
        .otherwise(pl.format("{} {}{}", pl.col("proj"), pl.when(pl.col("home") == 1).then(pl.lit("vs ")).otherwise(pl.lit("@")), pl.col("opp")))
    ).pivot(on="week", index="player", values="cell")
    ros = proj.group_by("player").agg(
        ros_total=pl.col("proj").sum().round(1),
        games_left=pl.col("proj").is_not_null().sum(),
        proj_ppg=pl.col("proj").mean().round(1),
        playoffs_wk15_17=pl.col("proj").filter(pl.col("week").is_between(15, 17)).sum().round(1),
    ).sort("ros_total", descending=True)

    REPORTS.mkdir(exist_ok=True)
    tag = f"{args.season}_wk{args.from_week}"
    proj.drop([c for c in proj.columns if c.startswith(("f_", "d_")) or c in ("player_id",)]).write_csv(REPORTS / f"{pos.lower()}_projections_{tag}{args.suffix}.csv")

    pl.Config.set_tbl_rows(60); pl.Config.set_tbl_cols(30); pl.Config.set_tbl_width_chars(240)
    pl.Config.set_tbl_hide_dataframe_shape(True)
    print(f"Validation on {args.season} wk1-{args.from_week - 1} ({test.height} {pos} games, model trained {START}-{args.season - 1}):")
    print(f"  model MAE {mae:.2f}  |  recent-form-only MAE {mae_b:.2f}  |  R^2 {r2:.3f}\n")
    print("What drives the prediction (PPR pts per +1 std dev, holding the others fixed):")
    print(model.coef_table(), "\n")
    print("2026 profile:"); print(profile, "\n")
    print("Weekly projections (PPR):"); print(weekly, "\n")
    print("Rest of season:"); print(ros, "\n")
    print("Matchup detail:")
    print(proj.filter(pl.col("opp") != "BYE").select(
        "player", "week", "opp", "proj", "low", "high", "p15",
        pl.col("d_ppr").round(1).alias("opp_ppr_allowed"), pl.col("d_expl").round(2).alias("opp_expl_allowed"),
        "hist_games", pl.col("hist_avg_ppr").round(1), pl.col("f_hist").round(2).alias("hist_adj")))


if __name__ == "__main__":
    main()
