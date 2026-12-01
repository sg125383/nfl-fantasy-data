"""Build a dataframe of every backup-RB game, with fantasy production and context.

Definitions
  Entering lead back: the team's RB with the most carries over its previous 3 games that
    season (known before kickoff). Week 1 has no prior games, so that game's carry leader is used.
  Backup: any other RB who recorded a stat for the team in that game.
  backup_rank: 2 = the team's No. 2 back entering the game, 3 = No. 3, ... (by prior-3-game carries)
  lead_out: the entering lead back didn't play this game.
  took_over: the backup had the most RB carries for his team in this game.

Output: data/processed/backup_rb_games.parquet and .csv (regular season and playoffs).
Explosive plays and yards after contact start in 2018; they're null before that.

Usage:  python scripts/build_backup_rb.py
"""
from __future__ import annotations

from pathlib import Path

import polars as pl

ROOT = Path(__file__).resolve().parents[1]
RAW, OUT = ROOT / "data" / "raw", ROOT / "data" / "processed"
TEAM_FIX = {"OAK": "LV", "SD": "LAC", "STL": "LA"}
WINDOW = 3


def rb_games() -> pl.DataFrame:
    s = pl.read_parquet(RAW / "player_stats_week.parquet").filter(pl.col("position") == "RB")
    ids = (pl.read_parquet(RAW / "players.parquet")
           .select(pl.col("gsis_id").alias("player_id"), pl.col("pfr_id").alias("pfr_player_id"))
           .drop_nulls().unique("pfr_player_id"))
    snaps = (pl.read_parquet(RAW / "snap_counts.parquet").join(ids, on="pfr_player_id")
             .select("player_id", "game_id", pl.col("offense_pct").alias("snap_share")).unique(["player_id", "game_id"]))
    yac = (pl.read_parquet(RAW / "pfr_adv_rush_week.parquet").join(ids, on="pfr_player_id")
           .select("player_id", "game_id", pl.col("rushing_yards_after_contact").alias("yards_after_contact"))
           .unique(["player_id", "game_id"]))
    opp = (pl.read_parquet(RAW / "ff_opportunity_weekly.parquet")
           .select("player_id", "game_id", pl.col("total_fantasy_points_exp").alias("expected_ppr"),
                   (pl.col("rush_touchdown_exp").fill_null(0) + pl.col("rec_touchdown_exp").fill_null(0)).alias("expected_tds"),
                   pl.col("rush_attempt_team").alias("team_rush_att"))
           .unique(["player_id", "game_id"]))
    pts = (pl.read_parquet(OUT / "fantasy_weekly.parquet")
           .select("player_id", "game_id", "pts_std", "pts_half", "pts_ppr"))

    # explosive plays (single play worth > 3 PPR points) from play-by-play, 2018+
    pbp = pl.scan_parquet(RAW / "pbp.parquet").filter(pl.col("two_point_attempt").fill_null(0) == 0)
    rush = pbp.filter(pl.col("play_type") == "run", pl.col("rusher_player_id").is_not_null()).select(
        "game_id", pl.col("rusher_player_id").alias("player_id"),
        (0.1 * pl.col("yards_gained").fill_null(0) + 6 * pl.col("rush_touchdown").fill_null(0)).alias("p"))
    rec = pbp.filter(pl.col("complete_pass") == 1, pl.col("receiver_player_id").is_not_null()).select(
        "game_id", pl.col("receiver_player_id").alias("player_id"),
        (1 + 0.1 * pl.col("yards_gained").fill_null(0) + 6 * pl.col("pass_touchdown").fill_null(0)).alias("p"))
    expl = (pl.concat([rush, rec]).group_by("game_id", "player_id")
            .agg(explosive_plays=(pl.col("p") > 3).sum()).collect())
    pbp_seasons = pl.scan_parquet(RAW / "pbp.parquet").select(pl.col("season").min()).collect().item()

    return (
        s.select("player_id", pl.col("player_display_name").alias("player"), "season", "week", "season_type", "game_id",
                 pl.col("team").replace(TEAM_FIX), pl.col("opponent_team").replace(TEAM_FIX).alias("opp"),
                 "carries", "rushing_yards", "rushing_tds", "targets", "receptions", "receiving_yards", "receiving_tds",
                 "target_share", pl.col("rushing_fumbles_lost").fill_null(0) + pl.col("receiving_fumbles_lost").fill_null(0))
        .rename({"rushing_fumbles_lost": "fumbles_lost"})
        .join(pts, on=["player_id", "game_id"], how="left")
        .join(snaps, on=["player_id", "game_id"], how="left")
        .join(yac, on=["player_id", "game_id"], how="left")
        .join(opp, on=["player_id", "game_id"], how="left")
        .join(expl, on=["player_id", "game_id"], how="left")
        .with_columns(
            pl.when(pl.col("season") >= pbp_seasons).then(pl.col("explosive_plays").fill_null(0)),
            (pl.col("carries") / pl.col("team_rush_att")).round(3).alias("carry_share"),
            (pl.col("rushing_yards") + pl.col("receiving_yards")).alias("scrimmage_yards"),
            (pl.col("carries") + pl.col("receptions")).alias("touches"),
        )
    )


def assign_roles(g: pl.DataFrame, keep_lead: bool = False) -> pl.DataFrame:
    """Label each RB game with its team's entering lead back; drops the lead's own rows unless keep_lead."""
    # number each team's games within a season
    tg = (g.select("team", "season", "week", "game_id").unique()
          .sort("team", "season", "week")
          .with_columns(k=pl.int_range(pl.len()).over("team", "season")))
    # previous-WINDOW-game carries for every RB, keyed to the current game
    prior = (tg.join(tg.select("team", "season", pl.col("k").alias("pk"), pl.col("game_id").alias("prior_game")),
                     on=["team", "season"])
             .filter((pl.col("pk") < pl.col("k")) & (pl.col("pk") >= pl.col("k") - WINDOW))
             .join(g.select("team", pl.col("game_id").alias("prior_game"), "player_id", "player", "carries"),
                   on=["team", "prior_game"])
             .group_by("team", "game_id", "player_id", "player").agg(prior_carries=pl.col("carries").sum()))
    lead_prior = (prior.sort(["prior_carries", "player_id"], descending=[True, False])
                  .group_by("team", "game_id", maintain_order=True).agg(lead_id=pl.col("player_id").first(), lead_rb=pl.col("player").first()))
    # week-1 style fallback: in-game carry leader
    lead_game = (g.sort(["carries", "player_id"], descending=[True, False]).group_by("team", "game_id", maintain_order=True)
                 .agg(g_lead_id=pl.col("player_id").first(), g_lead_rb=pl.col("player").first()))
    leads = (tg.join(lead_prior, on=["team", "game_id"], how="left")
             .join(lead_game, on=["team", "game_id"], how="left")
             .with_columns(lead_from_prior_games=pl.col("lead_id").is_not_null(),
                           lead_id=pl.coalesce("lead_id", "g_lead_id"), lead_rb=pl.coalesce("lead_rb", "g_lead_rb"))
             .select("team", "game_id", "lead_id", "lead_rb", "lead_from_prior_games"))
    present = g.select("team", "game_id", pl.col("player_id").alias("lead_id")).with_columns(lead_played=pl.lit(True))
    leads = (leads.join(present, on=["team", "game_id", "lead_id"], how="left")
             .with_columns(lead_out=pl.col("lead_played").is_null()).drop("lead_played"))

    max_car = g.group_by("team", "game_id").agg(team_rb_max_carries=pl.col("carries").max(),
                                                 team_rb_count=pl.len())
    d = (g.join(leads, on=["team", "game_id"], how="left")
         .join(prior.select("team", "game_id", "player_id", "prior_carries"), on=["team", "game_id", "player_id"], how="left")
         .join(max_car, on=["team", "game_id"], how="left")
         .with_columns(pl.col("prior_carries").fill_null(0), is_lead=pl.col("player_id") == pl.col("lead_id")))
    if not keep_lead:
        d = d.filter(~pl.col("is_lead"))
    return d.with_columns(
        backup_rank=pl.when(pl.col("is_lead")).then(1).otherwise(
            pl.col("prior_carries").rank("ordinal", descending=True).over("team", "game_id", "is_lead") + 1),
        took_over=(pl.col("carries") == pl.col("team_rb_max_carries")) & (pl.col("carries") > 0),
    )


def main() -> None:
    g = rb_games()
    d = assign_roles(g)
    d = d.select(
        "season", "week", "season_type", "game_id", "team", "opp", "player_id", "player",
        "backup_rank", "lead_rb", "lead_out", "took_over", "lead_from_prior_games", "prior_carries",
        "pts_ppr", "pts_half", "pts_std", "expected_ppr", "expected_tds",
        "carries", "carry_share", "rushing_yards", "rushing_tds", "yards_after_contact",
        "targets", "target_share", "receptions", "receiving_yards", "receiving_tds",
        "scrimmage_yards", "touches", "explosive_plays", "fumbles_lost", "snap_share", "team_rb_count",
    ).sort("season", "week", "team", "backup_rank")
    d.write_parquet(OUT / "backup_rb_games.parquet")
    d.write_csv(OUT / "backup_rb_games.csv")

    pl.Config.set_tbl_hide_dataframe_shape(True); pl.Config.set_tbl_width_chars(220); pl.Config.set_tbl_cols(14); pl.Config.set_tbl_rows(20)
    print(f"backup_rb_games: {d.height:,} rows x {d.width} cols, seasons {d['season'].min()}-{d['season'].max()}\n")
    reg = d.filter(pl.col("season_type") == "REG")
    print("By role (regular season):")
    print(reg.group_by(pl.col("backup_rank").clip(upper_bound=3).alias("rank (3 = 3+)"), "lead_out").agg(
        games=pl.len(), ppr_pg=pl.col("pts_ppr").mean().round(1), carries=pl.col("carries").mean().round(1),
        snap=pl.col("snap_share").mean().round(2), pct_10plus=(pl.col("pts_ppr") >= 10).mean().round(2),
        pct_15plus=(pl.col("pts_ppr") >= 15).mean().round(2), took_over=pl.col("took_over").mean().round(2),
    ).sort("rank (3 = 3+)", "lead_out"))
    print("\nBy season (RB2, lead playing vs. out):")
    print(reg.filter(pl.col("backup_rank") == 2).group_by("season").agg(
        games=pl.len(),
        ppr_lead_playing=pl.col("pts_ppr").filter(~pl.col("lead_out")).mean().round(1),
        ppr_lead_out=pl.col("pts_ppr").filter(pl.col("lead_out")).mean().round(1),
        lead_out_games=pl.col("lead_out").sum(),
    ).sort("season"))
    print("\nBest backup games, 2026:")
    print(reg.filter(pl.col("season") == 2026).sort("pts_ppr", descending=True).head(10).select(
        "week", "player", "team", "opp", "lead_rb", "lead_out", "pts_ppr", "carries", "targets", "snap_share"))


if __name__ == "__main__":
    main()
