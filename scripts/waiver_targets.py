"""Find waiver-wire RB/WR/TE who are projected to beat one of your starters, week by week.

"On waivers" = rostered in fewer than --max-owned percent of ESPN/Yahoo leagues
(FantasyPros' player_owned_avg). Those public leagues are mostly 10-team, so a player under
50% is more likely than not to be available in a 10-team league.

Each waiver player is projected with the same per-position regression as start_sit_model.py.
For every remaining week the player is added to your roster and the lineup is re-optimized;
the gain in projected lineup points is how much that pickup would help that week.

"Rising" flags players whose expected fantasy points (opportunity) over their last 3 games
are well above their season average before that: a usage breakout, not just a lucky game.

Usage:
    python scripts/download_data.py --only ff_rankings_week ff_playerids   # refresh roster %
    python scripts/waiver_targets.py --roster "Chase Brown" ... --json reports/waivers_2026_wk13.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import polars as pl

sys.path.insert(0, str(Path(__file__).resolve().parent))
import start_sit_model as m  # noqa: E402
from optimize_lineup import load, optimize  # noqa: E402

ROOT = m.ROOT
RAW = m.RAW


def waiver_pool(max_owned: float, roster: list[str]) -> pl.DataFrame:
    r = pl.read_parquet(RAW / "ff_rankings_week.parquet").filter(pl.col("pos").is_in(["RB", "WR", "TE"]))
    ids = (
        pl.read_parquet(RAW / "ff_playerids.parquet")
        .select(pl.col("fantasypros_id").cast(pl.Utf8), pl.col("gsis_id").alias("player_id"))
        .drop_nulls().unique("fantasypros_id")
    )
    return (
        r.select(pl.col("fantasypros_id").cast(pl.Utf8), "player_name", "pos",
                 pl.col("player_owned_avg").alias("owned"), "scrape_date")
        .join(ids, on="fantasypros_id")
        .filter(pl.col("owned") < max_owned, ~pl.col("player_name").is_in(roster))
    )


def usage_trend(g: pl.DataFrame, season: int) -> pl.DataFrame:
    cur = g.filter(pl.col("season") == season).sort("player_id", "week")
    return cur.group_by("player_id").agg(
        last_week=pl.col("week").max(),
        games=pl.len(),
        xfp_last3=pl.col("xfp").tail(3).mean(),
        xfp_before=pl.col("xfp").head(pl.len() - 3).mean(),
        snap_last3=pl.col("snap").tail(3).mean(),
    ).with_columns(xfp_rise=(pl.col("xfp_last3") - pl.col("xfp_before")).round(1))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--roster", nargs="+", required=True)
    ap.add_argument("--max-owned", type=float, default=50.0)
    ap.add_argument("--season", type=int, default=2026)
    ap.add_argument("--from-week", type=int, default=13)
    ap.add_argument("--slots", nargs="+", default=["RB=2", "WR=2", "TE=1", "FLEX=1"])
    ap.add_argument("--csv", default="reports/*_projections_2026_wk13*.csv")
    ap.add_argument("--json")
    args = ap.parse_args()

    pool = waiver_pool(args.max_owned, args.roster)
    inj = (
        pl.read_parquet(RAW / "injuries.parquet")
        .filter(pl.col("season") == args.season, pl.col("week") == args.from_week - 1)
        .select(pl.col("gsis_id").alias("player_id"), "report_status", "report_primary_injury")
        .unique("player_id")
    )
    tg = m.team_games()
    out = []
    for pos in ["RB", "WR", "TE"]:
        g = m.position_games(pos)
        trend = usage_trend(g, args.season)
        cand = (
            pool.filter(pl.col("pos") == pos)
            .join(trend, on="player_id")
            # active this season and recently: played in one of the last 3 weeks
            .filter(pl.col("last_week") >= args.from_week - 3)
        )
        if cand.is_empty():
            continue
        data = m.training_frame(g, tg)
        model = m.Model(data.filter((pl.col("season") < args.season)
                                    | ((pl.col("season") == args.season) & (pl.col("week") < args.from_week))))
        proj = m.project(g, tg, model, cand["player_id"].to_list(), args.season, args.from_week)
        info = cand.join(inj, on="player_id", how="left")
        for pid in cand["player_id"]:
            p = proj.filter(pl.col("player_id") == pid).sort("week")
            i = info.filter(pl.col("player_id") == pid).row(0, named=True)
            weeks = [None if r["opp"] == "BYE" else [r["opp"], int(r["home"]), r["gameday"], r["proj"]]
                     for r in p.rows(named=True)]
            if max((w[3] for w in weeks if w), default=0) < 7:
                continue  # can't plausibly crack a lineup
            out.append({
                "player": p["player"][0], "pos": pos, "team": p["team"][0], "owned": round(i["owned"], 1),
                "xfp_last3": round(i["xfp_last3"] or 0, 1), "xfp_rise": i["xfp_rise"],
                "snap_last3": round(i["snap_last3"] or 0, 2),
                "injury": f"{i['report_status']} ({i['report_primary_injury']})" if i["report_status"] else None,
                "weeks": weeks,
            })

    # Console summary: who would improve your lineup each week, and by how much
    slots = {k: int(v) for k, v in (s.split("=") for s in args.slots)}
    mine = load(args.csv, args.roster)
    weeks = sorted(mine["week"].unique())
    print(f"Waiver pool: {len(out)} RB/WR/TE under {args.max_owned:.0f}% rostered "
          f"(roster % scraped {pool['scrape_date'][0]})")
    for wk in weeks:
        base_week = mine.filter(pl.col("week") == wk)
        base_lu = optimize(base_week, slots)
        base = sum(p for *_, p in base_lu)
        gains = []
        for c in out:
            w = c["weeks"][weeks.index(wk)]
            if not w:
                continue
            row = pl.DataFrame([{"player": c["player"], "pos": c["pos"], "week": wk, "proj": w[3]}])
            lu = optimize(pl.concat([base_week.select(row.columns), row], how="vertical_relaxed"), slots)
            gain = sum(p for *_, p in lu) - base
            if gain > 0:
                out_name = ({n for _, n, _ in base_lu} - {n for _, n, _ in lu}).pop()
                gains.append((gain, c, w, out_name))
        gains.sort(key=lambda x: -x[0])
        print(f"\nWeek {wk}: {len(gains)} pickups beat a starter")
        for gain, c, w, out_name in gains[:6]:
            flag = f"  rising +{c['xfp_rise']} xFP" if (c["xfp_rise"] or 0) >= 3 else ""
            inj_s = f"  [{c['injury']}]" if c["injury"] else ""
            print(f"  +{gain:4.1f}  {c['player']:<22}{c['pos']} {c['team']:<4}{'vs' if w[1] else '@ '}{w[0]:<4}"
                  f"{w[3]:5.1f}  {c['owned']:4.1f}% rostered  replaces {out_name}{flag}{inj_s}")

    if args.json:
        (ROOT / args.json).write_text(json.dumps(out))
        print(f"\nwrote {args.json} ({len(out)} players)")


if __name__ == "__main__":
    main()
