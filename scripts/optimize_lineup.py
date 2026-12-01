"""Pick the highest-projected legal lineup for each remaining week.

Reads the projection CSVs written by start_sit_model.py (rb_/wr_/te_projections_*.csv),
keeps only your roster, and fills the slots each week. Filling the fixed slots with the
best players at each position, then the FLEX with the best player left, is optimal
for this kind of lineup because every FLEX-eligible player is also eligible for a fixed slot.

Usage:
    python scripts/optimize_lineup.py --roster "Chase Brown" "Zay Flowers" ... \
        --slots RB=2 WR=2 TE=1 FLEX=1 --json reports/lineup_2026_wk13.json
"""
from __future__ import annotations

import argparse
import glob
import json
from pathlib import Path

import polars as pl

ROOT = Path(__file__).resolve().parents[1]
FLEX_OK = {"RB", "WR", "TE"}


def load(pattern: str, roster: list[str]) -> pl.DataFrame:
    frames = []
    for f in sorted(glob.glob(str(ROOT / pattern))):
        pos = Path(f).name.split("_")[0].upper()
        frames.append(pl.read_csv(f).with_columns(pos=pl.lit(pos)))
    df = pl.concat(frames, how="diagonal_relaxed").filter(pl.col("player").is_in(roster))
    df = df.unique(["player", "week"], keep="last")
    missing = set(roster) - set(df["player"])
    if missing:
        raise SystemExit(f"No projections for {sorted(missing)}; run start_sit_model.py for them first")
    return df.sort("player", "week")


def optimize(week: pl.DataFrame, slots: dict[str, int]) -> list[tuple[str, str, float]]:
    pool = week.filter(pl.col("proj").is_not_null()).sort("proj", descending=True).rows(named=True)
    used, lineup = set(), []
    for slot, n in slots.items():
        if slot == "FLEX":
            continue
        for p in [p for p in pool if p["pos"] == slot][:n]:
            used.add(p["player"]); lineup.append((slot, p["player"], p["proj"]))
    for _ in range(slots.get("FLEX", 0)):
        p = next((p for p in pool if p["pos"] in FLEX_OK and p["player"] not in used), None)
        if p:
            used.add(p["player"]); lineup.append(("FLEX", p["player"], p["proj"]))
    return lineup


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--roster", nargs="+", required=True)
    ap.add_argument("--slots", nargs="+", default=["RB=2", "WR=2", "TE=1", "FLEX=1"])
    ap.add_argument("--csv", default="reports/*_projections_2026_wk13*.csv")
    ap.add_argument("--json", help="also write players + weekly projections as JSON")
    args = ap.parse_args()
    slots = {k: int(v) for k, v in (s.split("=") for s in args.slots)}

    df = load(args.csv, args.roster)
    total = 0.0
    for wk in sorted(df["week"].unique()):
        w = df.filter(pl.col("week") == wk)
        lineup = optimize(w, slots)
        pts = sum(p for *_, p in lineup)
        total += pts
        starters = {n for _, n, _ in lineup}
        bench = w.filter(~pl.col("player").is_in(list(starters))).sort("proj", descending=True, nulls_last=True)
        print(f"\nWeek {wk}  (projected {pts:.1f})")
        for slot, name, p in lineup:
            print(f"  {slot:<5}{name:<22}{p:5.1f}")
        print("  bench: " + ", ".join(f"{r['player']} {'BYE' if r['proj'] is None else r['proj']}" for r in bench.rows(named=True)))
    print(f"\nRest-of-season projected total: {total:.1f}")

    if args.json:
        out = []
        for name in args.roster:
            r = df.filter(pl.col("player") == name).sort("week")
            out.append({
                "player": name, "pos": r["pos"][0], "team": r["team"][0],
                "weeks": [None if x["opp"] == "BYE" else [x["opp"], int(x["home"]), x["gameday"], x["proj"]]
                          for x in r.rows(named=True)],
            })
        Path(ROOT / args.json).write_text(json.dumps(out))
        print(f"wrote {args.json}")


if __name__ == "__main__":
    main()
