"""How much history should the RB model learn from? Walk-forward test on 2023-2026.

All variants use the production RB feature set (start_sit_model.features_for("RB")) and OLS.
Each test season S is predicted by a model trained on seasons [start, S-1] only.

Variants: training start year (2018 / 2012 / 2007), recency weighting (each older season
counts `decay` times as much as the next), and flags marking inputs that didn't exist yet
(snap counts before 2012, yards after contact before 2018), which otherwise get filled with medians.

Usage:  python scripts/rb_window_experiments.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import polars as pl

sys.path.insert(0, str(Path(__file__).resolve().parent))
import start_sit_model as m  # noqa: E402
from rb_model_experiments import pairwise_by_week  # noqa: E402

TEST = [2023, 2024, 2025, 2026]


def fit_predict(train, test, feats, decay=1.0, flags=False):
    med = {c: (train[c].cast(pl.Float64).fill_nan(None).median() or 0.0) for c in feats}
    def X(df):
        cols = [pl.col(c).cast(pl.Float64).fill_nan(None).fill_null(med[c]) for c in feats]
        if flags:
            cols += [pl.col("f_snap").is_null().cast(pl.Float64).alias("snap_missing"),
                     pl.col("f_yac").is_null().cast(pl.Float64).alias("yac_missing")]
        return df.select(cols).to_numpy()
    Xtr, Xte, y = X(train), X(test), train["ppr"].to_numpy()
    mu, sd = Xtr.mean(0), Xtr.std(0)
    sd[sd == 0] = 1
    A = np.column_stack([np.ones(len(Xtr)), (Xtr - mu) / sd])
    w = decay ** (train["season"].max() - train["season"].to_numpy())
    sw = np.sqrt(w)[:, None]
    beta, *_ = np.linalg.lstsq(A * sw, y * sw[:, 0], rcond=None)
    return np.column_stack([np.ones(len(Xte)), (Xte - mu) / sd]) @ beta


def main() -> None:
    m.START = 2007
    g = m.position_games("RB")
    d = m.training_frame(g, m.team_games(), "RB")
    feats = m.features_for("RB")
    variants = {
        "2018+ (current)": dict(start=2018),
        "2012+": dict(start=2012),
        "2007+": dict(start=2007),
        "2007+, missing-data flags": dict(start=2007, flags=True),
        "2007+, recency weight 0.9": dict(start=2007, decay=0.9),
        "2007+, recency weight 0.8": dict(start=2007, decay=0.8),
        "2007+, flags + weight 0.9": dict(start=2007, flags=True, decay=0.9),
        "2012+, recency weight 0.9": dict(start=2012, decay=0.9),
    }
    rows = []
    for S in TEST:
        test = d.filter(pl.col("season") == S)
        y = test["ppr"].to_numpy()
        for name, v in variants.items():
            train = d.filter(pl.col("season") < S, pl.col("season") >= v["start"])
            p = fit_predict(train, test, feats, v.get("decay", 1.0), v.get("flags", False))
            rows.append({"variant": name, "season": S, "train_rows": train.height, "mae": np.abs(y - p).mean(),
                         "pairwise": pairwise_by_week(test, p)})
    r = pl.DataFrame(rows)
    r.write_csv(m.REPORTS / "rb_window_experiments.csv")
    pl.Config.set_tbl_hide_dataframe_shape(True); pl.Config.set_tbl_width_chars(200); pl.Config.set_tbl_rows(30)
    print(r.group_by("variant").agg(pl.col("train_rows").mean().round(0), pl.col("mae").mean().round(4),
                                    pl.col("pairwise").mean().round(4)).sort("mae"))
    print(r.pivot(on="season", index="variant", values="mae").with_columns(pl.exclude("variant").round(3)))


if __name__ == "__main__":
    main()
