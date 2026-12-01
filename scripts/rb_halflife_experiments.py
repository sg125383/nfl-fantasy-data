"""Tune the form windows (exponential half-lives) of the RB model. Walk-forward 2023-2026,
training on 2018+ with player history from 2007 (the winning setup from rb_window_experiments.py).

HL_PLAYER: half-life, in games, of a player's recent-form averages (default 4).
HL_DEF:    half-life, in games, of a defense's recent averages (default 6).

Usage:  python scripts/rb_halflife_experiments.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import polars as pl

sys.path.insert(0, str(Path(__file__).resolve().parent))
import start_sit_model as m  # noqa: E402
from rb_model_experiments import pairwise_by_week  # noqa: E402
from rb_window_experiments import fit_predict  # noqa: E402

TEST = [2023, 2024, 2025, 2026]
GRID = [(3, 6), (4, 6), (6, 6), (8, 6), (4, 4), (4, 10)]


def main() -> None:
    m.START = 2007
    g = m.position_games("RB")
    tg = m.team_games()
    feats = m.features_for("RB")
    rows = []
    for hp, hd in GRID:
        m.HL_PLAYER, m.HL_DEF = hp, hd
        d = m.training_frame(g, tg, "RB")
        for S in TEST:
            train = d.filter(pl.col("season") < S, pl.col("season") >= 2018)
            test = d.filter(pl.col("season") == S)
            p = fit_predict(train, test, feats)
            y = test["ppr"].to_numpy()
            rows.append({"HL_PLAYER": hp, "HL_DEF": hd, "season": S, "mae": np.abs(y - p).mean(),
                         "pairwise": pairwise_by_week(test, p)})
        print(f"done HL_PLAYER={hp} HL_DEF={hd}", flush=True)
    r = pl.DataFrame(rows)
    r.write_csv(m.REPORTS / "rb_halflife_experiments.csv")
    pl.Config.set_tbl_hide_dataframe_shape(True)
    print(r.group_by("HL_PLAYER", "HL_DEF").agg(pl.col("mae").mean().round(4), pl.col("pairwise").mean().round(4)).sort("mae"))


if __name__ == "__main__":
    main()
