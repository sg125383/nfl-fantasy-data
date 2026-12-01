"""Build fantasy-ready tables from data/raw/ into data/processed/.

Outputs (parquet + csv):
  fantasy_weekly   one row per player-game (QB/RB/WR/TE/K), REG + POST, with
                   standard / half-PPR / PPR points, snap share and expected points
  fantasy_season   one row per player-season (regular season only), totals,
                   points-per-game, positional finish, and next-season PPG
                   (the usual target variable when training a projection model)

Edit SCORING below to match your league.
"""
from __future__ import annotations

from pathlib import Path

import polars as pl

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"
OUT = ROOT / "data" / "processed"

POSITIONS = ["QB", "RB", "WR", "TE", "K"]

# Points per unit. Reception value is applied per format below.
SCORING = {
    "passing_yards": 0.04,
    "passing_tds": 4,
    "passing_interceptions": -2,
    "passing_2pt_conversions": 2,
    "rushing_yards": 0.1,
    "rushing_tds": 6,
    "rushing_2pt_conversions": 2,
    "receiving_yards": 0.1,
    "receiving_tds": 6,
    "receiving_2pt_conversions": 2,
    "special_teams_tds": 6,
    "fumble_recovery_tds": 6,
    "rushing_fumbles_lost": -2,
    "receiving_fumbles_lost": -2,
    "sack_fumbles_lost": -2,
    # Kickers
    "fg_made_0_19": 3,
    "fg_made_20_29": 3,
    "fg_made_30_39": 3,
    "fg_made_40_49": 4,
    "fg_made_50_59": 5,
    "fg_made_60_": 5,
    "fg_missed": -1,
    "pat_made": 1,
    "pat_missed": -1,
}
RECEPTION_VALUE = {"std": 0.0, "half": 0.5, "ppr": 1.0}

STAT_COLS = [
    "completions", "attempts", "passing_yards", "passing_tds", "passing_interceptions",
    "sacks_suffered", "passing_air_yards", "passing_epa", "carries", "rushing_yards",
    "rushing_tds", "rushing_epa", "receptions", "targets", "receiving_yards", "receiving_tds",
    "receiving_air_yards", "receiving_yards_after_catch", "receiving_epa",
    "fg_made", "fg_att", "pat_made", "pat_att",
]


def base_points() -> pl.Expr:
    return pl.sum_horizontal([pl.col(c).fill_null(0) * w for c, w in SCORING.items()])


def build_weekly() -> pl.DataFrame:
    stats = pl.read_parquet(RAW / "player_stats_week.parquet").filter(pl.col("position").is_in(POSITIONS))
    base = base_points()
    stats = stats.with_columns(
        [(base + pl.col("receptions").fill_null(0) * v).round(2).alias(f"pts_{k}") for k, v in RECEPTION_VALUE.items()]
    )

    # Snap counts are keyed by PFR id -> map to gsis id via the players table
    ids = (
        pl.read_parquet(RAW / "players.parquet")
        .select(pl.col("gsis_id").alias("player_id"), pl.col("pfr_id").alias("pfr_player_id"))
        .drop_nulls()
        .unique("pfr_player_id")
    )
    snaps = (
        pl.read_parquet(RAW / "snap_counts.parquet")
        .join(ids, on="pfr_player_id", how="inner")
        .select("player_id", "game_id", "offense_snaps", "offense_pct")
        .unique(["player_id", "game_id"])
    )

    opp = (
        pl.read_parquet(RAW / "ff_opportunity_weekly.parquet")
        .select(
            "player_id", "game_id",
            pl.col("total_fantasy_points_exp").alias("exp_pts_ppr"),
            pl.col("total_fantasy_points_diff").alias("pts_over_exp_ppr"),
            pl.col("rec_attempt_team").alias("team_targets"),
            pl.col("rush_attempt_team").alias("team_carries"),
        )
        .unique(["player_id", "game_id"])
    )

    return (
        stats.join(snaps, on=["player_id", "game_id"], how="left")
        .join(opp, on=["player_id", "game_id"], how="left")
        .with_columns(
            (pl.col("carries") / pl.col("team_carries")).round(3).alias("carry_share"),
        )
        .select(
            "season", "week", "season_type", "game_id", "player_id", "player_display_name",
            "position", "team", "opponent_team",
            "pts_std", "pts_half", "pts_ppr", "exp_pts_ppr", "pts_over_exp_ppr",
            "offense_snaps", "offense_pct", "target_share", "air_yards_share", "wopr", "carry_share",
            *STAT_COLS,
        )
        .sort("season", "week", "position", "pts_ppr", descending=[False, False, False, True])
    )


def build_season(weekly: pl.DataFrame) -> pl.DataFrame:
    reg = weekly.filter(pl.col("season_type") == "REG")
    season = (
        reg.group_by("season", "player_id")
        .agg(
            pl.col("player_display_name").last(),
            pl.col("position").last(),
            pl.col("team").last(),
            pl.len().alias("games"),
            *[pl.col(c).sum() for c in ["pts_std", "pts_half", "pts_ppr", "exp_pts_ppr", *STAT_COLS]],
            pl.col("offense_pct").mean().round(3).alias("avg_offense_pct"),
            pl.col("target_share").mean().round(3).alias("avg_target_share"),
            pl.col("carry_share").mean().round(3).alias("avg_carry_share"),
        )
        .with_columns(
            [(pl.col(f"pts_{k}") / pl.col("games")).round(2).alias(f"ppg_{k}") for k in RECEPTION_VALUE]
        )
        .with_columns(
            pl.col("pts_ppr").rank("ordinal", descending=True).over("season", "position").alias("pos_rank_ppr"),
            pl.col("pts_half").rank("ordinal", descending=True).over("season", "position").alias("pos_rank_half"),
        )
        .sort("player_id", "season")
    )
    # Next-season targets: only when the following season immediately follows
    nxt = season.select(
        "player_id",
        (pl.col("season") - 1).alias("season"),
        pl.col("ppg_ppr").alias("next_ppg_ppr"),
        pl.col("ppg_half").alias("next_ppg_half"),
        pl.col("games").alias("next_games"),
    )
    return (
        season.join(nxt, on=["player_id", "season"], how="left")
        .sort("season", "position", "pos_rank_ppr")
    )


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    weekly = build_weekly()
    season = build_season(weekly)
    for name, df in [("fantasy_weekly", weekly), ("fantasy_season", season)]:
        df.write_parquet(OUT / f"{name}.parquet")
        df.write_csv(OUT / f"{name}.csv")
        print(f"{name}: {df.height:,} rows x {df.width} cols")


if __name__ == "__main__":
    main()
