"""Backup Trust Score: how much a team trusts its backup RB, scaled by its running offense.

For every team-season (regular season, to date):
  RB1 = the team's carry leader among RBs. Every other RB is a backup.

  trust_ratio     backup's carry share in games alongside the RB1, divided by the RB1's own
                  carry share. 1.0 = an even committee; 0.1 = mop-up work.
  gl_trust_ratio  the same ratio for carries inside the opponent's 10 (goal-line trust, 2018+).
  team running offense: rush attempts / game, rushing yards / game, rushing EPA / carry,
                  each also as an index vs. that season's league average (1.00 = average).

  backup_carry_share  the backup's share of all backup-RB carries in games with the RB1
                  (pecking order: 1.0 = the only backup getting work).
  inherited_share expected carry share if the RB1 sits. Fitted on every backup in historical
                  games where the lead back was out (2012+):
                  share ~ a + b1 * prior backup_carry_share + b2 * prior trust_ratio,
                  blended with the backup's own games without the RB1 when he has any.
                  (trust_ratio alone barely predicts it, r = 0.26; backup_carry_share r = 0.56.)
  bts_carries     Backup Trust Score = inherited_share * team rush attempts / game,
                  i.e. expected carries per game if the RB1 is out.
  bts_index       bts_carries / league-average RB1 carries per game * 100
                  (100 = would get a typical RB1 workload).
  bts_ppr         expected PPR points per game if the RB1 is out, from the historical
                  fill-in relationship between carries and points.

Outputs: data/processed/backup_trust.parquet/.csv (all team-seasons 2012+),
         reports/backup_trust_<season>.csv and .png (current season ranking).

Usage:  python scripts/backup_trust.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import polars as pl  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_backup_rb import TEAM_FIX, assign_roles, rb_games  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
RAW, OUT, REPORTS = ROOT / "data" / "raw", ROOT / "data" / "processed", ROOT / "reports"
BLUE, GREY, INK, MUTED, GRID = "#257de0", "#9fb8d8", "#191919", "#666666", "#e6e6e6"
BLEND_K = 2  # prior weight (in games) on the fitted inherited share
MY_TEAMS = {"KC": "Emmett Johnson / Walker", "CIN": "Chase Brown", "LV": "Ashton Jeanty",
            "MIA": "Ollie Gordon II", "GB": "Josh Jacobs", "SEA": "Jadarian Price"}


def team_offense() -> pl.DataFrame:
    t = (pl.read_parquet(RAW / "team_stats_week.parquet").filter(pl.col("season_type") == "REG")
         .with_columns(pl.col("team").replace(TEAM_FIX)))
    s = t.group_by("team", "season").agg(
        team_games=pl.len(), rush_att_pg=pl.col("carries").mean(), rush_yds_pg=pl.col("rushing_yards").mean(),
        rush_epa_per_carry=pl.col("rushing_epa").sum() / pl.col("carries").sum())
    return s.with_columns(
        rush_att_index=pl.col("rush_att_pg") / pl.col("rush_att_pg").mean().over("season"),
        rush_yds_index=pl.col("rush_yds_pg") / pl.col("rush_yds_pg").mean().over("season"),
        rush_epa_vs_avg=pl.col("rush_epa_per_carry") - pl.col("rush_epa_per_carry").mean().over("season"),
    )


def goal_line() -> pl.DataFrame:
    p = (pl.scan_parquet(RAW / "pbp.parquet")
         .filter(pl.col("season_type") == "REG", pl.col("play_type") == "run", pl.col("yardline_100") <= 10,
                 pl.col("rusher_player_id").is_not_null())
         .with_columns(pl.col("posteam").replace(TEAM_FIX).alias("team")))
    pl_ = p.group_by("game_id", "team", pl.col("rusher_player_id").alias("player_id")).agg(gl_carries=pl.len())
    tm = p.group_by("game_id", "team").agg(team_gl_rushes=pl.len())
    return pl_.collect(), tm.collect()


def fit_inheritance(d: pl.DataFrame) -> tuple[np.ndarray, np.ndarray, pl.DataFrame]:
    """On historical games where the lead back sat, how much of the work did each backup get,
    given (a) his prior share of the team's backup carries and (b) his prior trust ratio?
    'Prior' = earlier games that season where the same lead back played (needs >= 2)."""
    lead = d.filter(pl.col("is_lead")).select("team", "season", "week", "lead_id", lead_share=pl.col("carry_share"))
    withl = (d.filter(~pl.col("is_lead"), ~pl.col("lead_out"))
             .select("team", "season", "week", "game_id", "player_id", "lead_id", "carry_share", "carries")
             .join(lead, on=["team", "season", "week", "lead_id"])
             .with_columns(bk_total=pl.col("carries").sum().over("game_id", "team")))
    outg = d.filter(pl.col("lead_out"), ~pl.col("is_lead")).select(
        "team", "season", pl.col("week").alias("cw"), "game_id", "player_id", "lead_id",
        "carry_share", "carries", "pts_ppr", "took_over")
    mine = (outg.join(withl.rename({"game_id": "pg", "carry_share": "ps", "carries": "pc"}),
                      on=["team", "season", "player_id", "lead_id"])
            .filter(pl.col("week") < pl.col("cw")))
    team_tot = (outg.select("team", "season", "cw", "game_id", "lead_id").unique()
                .join(withl.select("team", "season", "week", "lead_id", "bk_total", pg="game_id").unique(),
                      on=["team", "season", "lead_id"])
                .filter(pl.col("week") < pl.col("cw")).group_by("game_id").agg(tot_bk=pl.col("bk_total").sum()))
    v = (mine.group_by("game_id", "player_id", "carry_share", "carries", "pts_ppr", "took_over")
         .agg(n=pl.len(), prior_share=pl.col("ps").mean(), prior_lead=pl.col("lead_share").mean(), prior_car=pl.col("pc").sum())
         .join(team_tot, on="game_id").filter(pl.col("n") >= 2)
         .with_columns(trust=pl.col("prior_share") / pl.col("prior_lead"), bcs=pl.col("prior_car") / pl.col("tot_bk"))
         .drop_nulls(["trust", "bcs", "carry_share"])
         .filter(pl.col("trust").is_finite(), pl.col("bcs").is_finite()))
    X = np.column_stack([np.ones(v.height), v["bcs"].to_numpy(), v["trust"].clip(0, 2).to_numpy()])
    share_fit, *_ = np.linalg.lstsq(X, v["carry_share"].to_numpy(), rcond=None)
    ppr_fit = np.polyfit(v["carries"].to_numpy().astype(float), v["pts_ppr"].to_numpy(), 1)
    return share_fit, ppr_fit, v.with_columns(fitted=pl.Series(X @ share_fit))


def main() -> None:
    d = assign_roles(rb_games(), keep_lead=True).filter(pl.col("season_type") == "REG")
    gl_player, gl_team = goal_line()
    d = (d.join(gl_player, on=["game_id", "team", "player_id"], how="left")
         .join(gl_team, on=["game_id", "team"], how="left")
         # pbp starts in 2018; a team with no goal-line rushes in a game gives no share (null)
         .with_columns(gl_share=pl.when(pl.col("season") >= 2018)
                       .then(pl.col("gl_carries").fill_null(0) / pl.col("team_gl_rushes"))))

    share_fit, ppr_fit, val = fit_inheritance(d)

    # Season-level roles: RB1 = team-season carry leader
    tot = d.group_by("team", "season", "player_id", "player").agg(season_carries=pl.col("carries").sum(), games=pl.len())
    rb1 = (tot.sort(["season_carries", "player_id"], descending=[True, False])
           .group_by("team", "season", maintain_order=True).agg(rb1_id=pl.col("player_id").first(), rb1=pl.col("player").first()))
    d = d.join(rb1, on=["team", "season"])
    rb1_games = d.filter(pl.col("player_id") == pl.col("rb1_id")).select(
        "team", "season", "game_id", rb1_share=pl.col("carry_share"), rb1_gl_share=pl.col("gl_share"),
        rb1_carries=pl.col("carries"))
    rb1_stats = rb1_games.group_by("team", "season").agg(
        rb1_games=pl.len(), rb1_share=pl.col("rb1_share").mean(), rb1_carries_pg=pl.col("rb1_carries").mean(),
        rb1_gl_share=pl.col("rb1_gl_share").mean())
    backs = (d.filter(pl.col("player_id") != pl.col("rb1_id"))
             .join(rb1_games.select("team", "season", "game_id", pl.lit(True).alias("with_rb1")),
                   on=["team", "season", "game_id"], how="left")
             .with_columns(pl.col("with_rb1").fill_null(False)))
    tot_bk = backs.filter(pl.col("with_rb1")).group_by("team", "season").agg(team_backup_carries=pl.col("carries").sum())
    b = backs.group_by("team", "season", "player_id", "player", "rb1", "rb1_id").agg(
        games=pl.len(),
        carries_with=pl.col("carries").filter(pl.col("with_rb1")).sum(),
        games_with_rb1=pl.col("with_rb1").sum(),
        games_without_rb1=(~pl.col("with_rb1")).sum(),
        carries_pg=pl.col("carries").mean(),
        share_with=pl.col("carry_share").filter(pl.col("with_rb1")).mean(),
        gl_share_with=pl.col("gl_share").filter(pl.col("with_rb1")).mean(),
        share_without=pl.col("carry_share").filter(~pl.col("with_rb1")).mean(),
        carries_without=pl.col("carries").filter(~pl.col("with_rb1")).mean(),
        ppr_without=pl.col("pts_ppr").filter(~pl.col("with_rb1")).mean(),
        ppr_pg=pl.col("pts_ppr").mean(),
    )
    lg_rb1 = rb1_stats.group_by("season").agg(lg_rb1_carries=pl.col("rb1_carries_pg").mean())
    a, c_bcs, c_trust = share_fit
    b = (b.join(rb1_stats, on=["team", "season"]).join(team_offense(), on=["team", "season"]).join(lg_rb1, on="season")
         .join(tot_bk, on=["team", "season"], how="left")
         .with_columns(trust_ratio=pl.col("share_with") / pl.col("rb1_share"),
                       gl_trust_ratio=pl.col("gl_share_with") / pl.col("rb1_gl_share"),
                       backup_carry_share=pl.col("carries_with") / pl.col("team_backup_carries"))
         .with_columns(fitted_share=(a + c_bcs * pl.col("backup_carry_share").fill_null(0)
                                     + c_trust * pl.col("trust_ratio").fill_null(0).clip(0, 2)).clip(0.05, 0.85))
         .with_columns(inherited_share=pl.when(pl.col("games_without_rb1") > 0)
                       .then((pl.col("games_without_rb1") * pl.col("share_without").fill_null(pl.col("fitted_share"))
                              + BLEND_K * pl.col("fitted_share")) / (pl.col("games_without_rb1") + BLEND_K))
                       .otherwise(pl.col("fitted_share")))
         .with_columns(bts_carries=pl.col("inherited_share") * pl.col("rush_att_pg"))
         .with_columns(bts_index=pl.col("bts_carries") / pl.col("lg_rb1_carries") * 100,
                       bts_ppr=ppr_fit[1] + ppr_fit[0] * pl.col("bts_carries"))
         .with_columns(backup_rank=pl.col("bts_carries").rank("ordinal", descending=True).over("team", "season") + 1))
    cols = ["season", "team", "player", "player_id", "rb1", "rb1_id", "backup_rank", "games", "games_with_rb1", "games_without_rb1",
            "rb1_share", "share_with", "trust_ratio", "gl_trust_ratio", "backup_carry_share", "share_without", "inherited_share",
            "rush_att_pg", "rush_att_index", "rush_yds_pg", "rush_yds_index", "rush_epa_per_carry", "rush_epa_vs_avg",
            "bts_carries", "bts_index", "bts_ppr", "carries_pg", "ppr_pg", "carries_without", "ppr_without"]
    b = b.select(cols).with_columns(pl.col(pl.Float64).round(3)).sort("season", "team", "backup_rank")
    b.write_parquet(OUT / "backup_trust.parquet")
    b.write_csv(OUT / "backup_trust.csv")

    season = b["season"].max()
    cur = (b.filter(pl.col("season") == season, pl.col("games_with_rb1") >= 3)
           .sort("bts_carries", descending=True)
           .group_by("team", maintain_order=True).head(1)  # each team's most-trusted backup
           .sort("bts_carries", descending=True))
    cur.write_csv(REPORTS / f"backup_trust_{season}.csv")
    chart(cur, season, REPORTS / f"backup_trust_{season}.png")

    # validation: does prior trust predict the actual fill-in workload?
    r_fit = np.corrcoef(val["fitted"], val["carry_share"])[0, 1]
    pl.Config.set_tbl_hide_dataframe_shape(True); pl.Config.set_tbl_width_chars(230); pl.Config.set_tbl_cols(16); pl.Config.set_tbl_rows(40)
    print(f"Inheritance fit on {val.height} backups in historical games where the lead back sat (2012+):")
    print(f"  fill-in carry share = {a:.3f} + {c_bcs:.3f} x backup_carry_share + {c_trust:.3f} x trust_ratio   (r = {r_fit:.2f})")
    for k in ["bcs", "trust"]:
        print(f"  corr({k}, fill-in share) = {np.corrcoef(val[k], val['carry_share'])[0, 1]:.2f}")
    print(f"  fill-in PPR = {ppr_fit[1]:.2f} + {ppr_fit[0]:.3f} x carries")
    vt = val.with_columns(bts=pl.col("fitted")).with_columns(
        tier=pl.when(pl.col("bts") < 0.25).then(pl.lit("a <25%")).when(pl.col("bts") < 0.35).then(pl.lit("b 25-35%"))
        .when(pl.col("bts") < 0.45).then(pl.lit("c 35-45%")).otherwise(pl.lit("d 45%+")))
    print("Fitted inherited share vs. what actually happened:")
    print(vt.group_by("tier").agg(n=pl.len(), fitted=pl.col("fitted").mean().round(3), actual=pl.col("carry_share").mean().round(3),
                                  carries=pl.col("carries").mean().round(1), ppr=pl.col("pts_ppr").mean().round(1),
                                  took_over=pl.col("took_over").mean().round(2)).sort("tier"))
    print(f"\n{season}: most-trusted backup on each team (3+ games alongside the RB1)")
    print(cur.select("team", "player", "rb1", "trust_ratio", "backup_carry_share", "gl_trust_ratio", "inherited_share", "rush_att_pg",
                     "rush_epa_vs_avg", "bts_carries", "bts_index", "bts_ppr", "games_without_rb1"))
    print("\nYour teams:")
    print(b.filter(pl.col("season") == season, pl.col("team").is_in(list(MY_TEAMS))).select(
        "team", "player", "rb1", "backup_rank", "games_with_rb1", "trust_ratio", "backup_carry_share", "inherited_share",
        "rush_att_index", "bts_carries", "bts_index", "bts_ppr", "games_without_rb1", "ppr_without").sort("team", "backup_rank"))


def chart(cur: pl.DataFrame, season: int, out: Path) -> None:
    c = cur.sort("bts_carries")
    fig, ax = plt.subplots(figsize=(11, 11), dpi=150)
    y = np.arange(c.height)
    now = (c["share_with"] * c["rush_att_pg"]).to_numpy()
    ax.hlines(y, now, c["bts_carries"], color="#cccccc", linewidth=2)
    ax.scatter(now, y, s=36, color="white", edgecolor=MUTED, linewidth=1.4, zorder=3, label="Carries now, alongside the RB1")
    ax.scatter(c["bts_carries"], y, s=48, color=BLUE, zorder=3, label="Expected carries if the RB1 sits (Backup Trust Score)")
    for i, r in enumerate(c.rows(named=True)):
        ax.text(max(r["bts_carries"], now[i]) + 0.4, i, f"{r['bts_index']:.0f}", va="center", fontsize=8, color=MUTED)
    ax.set_yticks(y, [f"{r['player']}  ({r['team']}, behind {r['rb1'].split(' ')[-1] if not r['rb1'].endswith(('Jr.', 'II', 'III')) else r['rb1'].split(' ')[-2]})"
                      for r in c.rows(named=True)], fontsize=9, color=INK)
    ax.tick_params(colors=MUTED, length=0)
    ax.grid(axis="x", color=GRID); ax.set_axisbelow(True)
    for s in ax.spines.values():
        s.set_visible(False)
    ax.set_xlabel("Carries per game (grey number = index, 100 = typical RB1 workload)", color=MUTED)
    ax.legend(frameon=False, loc="lower right", fontsize=9)
    fig.suptitle(f"Backup Trust Score, {season}: each team's most-trusted backup RB", x=0.01, ha="left",
                 fontsize=14, fontweight="bold", color=INK)
    fig.text(0.01, 0.945, "Expected carries if the RB1 sits: the backup's share of backup carries and his workload "
             "relative to the RB1, times how often the team runs.", fontsize=10, color=MUTED, ha="left")
    fig.tight_layout(rect=(0, 0, 1, 0.935))
    fig.savefig(out, facecolor="white")


if __name__ == "__main__":
    main()
