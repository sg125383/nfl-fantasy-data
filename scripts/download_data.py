"""Download NFL player data from nflverse into data/raw/ as parquet files.

Usage:
    python scripts/download_data.py                  # default: last 15 seasons
    python scripts/download_data.py --start 2010 --end 2025
    python scripts/download_data.py --pbp            # also fetch play-by-play (large)
    python scripts/download_data.py --only player_stats_week snap_counts
"""
from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path

import nflreadpy as nfl
import polars as pl

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"


def current_season() -> int:
    """NFL season year: the season starting in September belongs to that year."""
    today = dt.date.today()
    return today.year if today.month >= 9 else today.year - 1


# name -> (loader, kwargs, first season the source has data for)
# Season-less datasets use first season None.
DATASETS: dict[str, tuple] = {
    # Core box-score stats (also contain nflverse's standard + PPR fantasy points)
    "player_stats_week": (nfl.load_player_stats, {"summary_level": "week"}, 1999),
    "player_stats_season_reg": (nfl.load_player_stats, {"summary_level": "reg"}, 1999),
    # Usage / opportunity
    "snap_counts": (nfl.load_snap_counts, {}, 2012),
    "ff_opportunity_weekly": (nfl.load_ff_opportunity, {"stat_type": "weekly"}, 2006),
    "nextgen_passing": (nfl.load_nextgen_stats, {"stat_type": "passing"}, 2016),
    "nextgen_rushing": (nfl.load_nextgen_stats, {"stat_type": "rushing"}, 2016),
    "nextgen_receiving": (nfl.load_nextgen_stats, {"stat_type": "receiving"}, 2016),
    "pfr_adv_pass_week": (nfl.load_pfr_advstats, {"stat_type": "pass", "summary_level": "week"}, 2018),
    "pfr_adv_rush_week": (nfl.load_pfr_advstats, {"stat_type": "rush", "summary_level": "week"}, 2018),
    "pfr_adv_rec_week": (nfl.load_pfr_advstats, {"stat_type": "rec", "summary_level": "week"}, 2018),
    # Context
    "rosters": (nfl.load_rosters, {}, 1999),
    "rosters_weekly": (nfl.load_rosters_weekly, {}, 2002),
    "depth_charts": (nfl.load_depth_charts, {}, 2001),
    "injuries": (nfl.load_injuries, {}, 2009),
    "schedules": (nfl.load_schedules, {}, 1999),
    "team_stats_week": (nfl.load_team_stats, {"summary_level": "week"}, 1999),
    # Season-less reference tables
    "players": (nfl.load_players, {}, None),
    "ff_playerids": (nfl.load_ff_playerids, {}, None),  # maps ESPN/Yahoo/Sleeper/etc IDs
    # FantasyPros current-week rankings, incl. ESPN/Yahoo roster % (player_owned_avg)
    "ff_rankings_week": (nfl.load_ff_rankings, {"type": "week"}, None),
    "draft_picks": (nfl.load_draft_picks, {}, None),
    "combine": (nfl.load_combine, {}, None),
    "teams": (nfl.load_teams, {}, None),
}
PBP = ("pbp", (nfl.load_pbp, {}, 1999))


def fetch(name: str, loader, kwargs: dict, first: int | None, seasons: list[int]) -> None:
    out = RAW / f"{name}.parquet"
    try:
        if first is None:
            df = loader(**kwargs)
        else:
            valid = [s for s in seasons if s >= first]
            if not valid:
                print(f"  skip {name}: no data before {first}")
                return
            # Load season by season so one missing season (e.g. the in-progress one)
            # doesn't sink the whole dataset.
            frames = []
            for s in valid:
                try:
                    frames.append(loader(s, **kwargs))
                except Exception as e:  # noqa: BLE001
                    print(f"  warn {name} {s}: {type(e).__name__}: {str(e)[:120]}")
            if not frames:
                print(f"  FAIL {name}: no seasons loaded")
                return
            df = pl.concat(frames, how="diagonal_relaxed")
            # Incremental update: keep seasons already on disk that weren't re-downloaded,
            # so `--start 2026` refreshes 2026 without discarding 2012-2025.
            if out.exists() and "season" in df.columns:
                old = pl.read_parquet(out)
                if "season" in old.columns:
                    loaded = df.get_column("season").cast(pl.Int64).unique().to_list()
                    old = old.filter(~pl.col("season").cast(pl.Int64).is_in(loaded))
                    df = pl.concat([old, df], how="diagonal_relaxed")
        df.write_parquet(out)
        print(f"  ok   {name:<26} {df.height:>9,} rows  {out.stat().st_size / 1e6:6.1f} MB")
    except Exception as e:  # noqa: BLE001
        print(f"  FAIL {name}: {type(e).__name__}: {str(e)[:200]}")


def main() -> int:
    cur = current_season()
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--start", type=int, default=cur - 14, help=f"first season (default {cur - 14})")
    p.add_argument("--end", type=int, default=cur, help=f"last season (default {cur})")
    p.add_argument("--pbp", action="store_true", help="also download play-by-play (~hundreds of MB)")
    p.add_argument("--only", nargs="+", help="only these dataset names")
    args = p.parse_args()

    seasons = list(range(args.start, args.end + 1))
    RAW.mkdir(parents=True, exist_ok=True)
    datasets = dict(DATASETS)
    if args.pbp:
        datasets[PBP[0]] = PBP[1]
    if args.only:
        unknown = set(args.only) - set(datasets) - {PBP[0]}
        if unknown:
            p.error(f"unknown datasets: {sorted(unknown)}; choose from {sorted(datasets)}")
        if PBP[0] in args.only:
            datasets[PBP[0]] = PBP[1]
        datasets = {k: v for k, v in datasets.items() if k in args.only}

    print(f"Seasons {seasons[0]}-{seasons[-1]} -> {RAW}")
    for name, (loader, kwargs, first) in datasets.items():
        fetch(name, loader, kwargs, first, seasons)
    return 0


if __name__ == "__main__":
    sys.exit(main())
