"""Train the RB model only on similar RB seasons, drawing from the full 2007+ history.

Walk-forward on 2023-2026 (each season predicted from earlier seasons only), production RB
features, OLS. Compared with the production setup (train on 2018+).

1. Similar players: k-means on each RB-game's usage profile at that time (carry share, target
   share, expected points, scrimmage yards, recent PPR; inputs that exist in every era),
   fitted on the training history. Each group gets its own model, trained only on that group's
   rows from 2007 on (optionally weighting recent seasons more).
2. Similar league seasons: describe each season's RB environment (top-back carry share, RB share
   of targets, team rush attempts, workhorse rate); train on the N past seasons whose profile is
   closest to the previous season's.

Usage:  python scripts/rb_similarity_experiments.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import polars as pl
from sklearn.cluster import KMeans

sys.path.insert(0, str(Path(__file__).resolve().parent))
import start_sit_model as m  # noqa: E402
from rb_model_experiments import pairwise_by_week  # noqa: E402

TEST = [2023, 2024, 2025, 2026]
PROFILE = ["f_carry_share", "f_target_share", "f_xfp", "f_ypg", "f_ppr"]


def wols(train: pl.DataFrame, test: pl.DataFrame, feats: list[str], decay: float = 1.0) -> np.ndarray:
    """Weighted OLS; drops inputs with no variation in this training slice."""
    med = {c: (train[c].cast(pl.Float64).fill_nan(None).median() or 0.0) for c in feats}
    X = lambda df: df.select([pl.col(c).cast(pl.Float64).fill_nan(None).fill_null(med[c]) for c in feats]).to_numpy()  # noqa: E731
    Xtr, Xte, y = X(train), X(test), train["ppr"].to_numpy()
    keep = Xtr.std(0) > 1e-9
    Xtr, Xte = Xtr[:, keep], Xte[:, keep]
    mu, sd = Xtr.mean(0), Xtr.std(0)
    A = np.column_stack([np.ones(len(Xtr)), (Xtr - mu) / sd])
    sw = np.sqrt(decay ** (train["season"].max() - train["season"].to_numpy()))
    beta, *_ = np.linalg.lstsq(A * sw[:, None], y * sw, rcond=None)
    return np.column_stack([np.ones(len(Xte)), (Xte - mu) / sd]) @ beta


def similar_players(train, test, feats, k, decay=1.0):
    med = {c: (train[c].cast(pl.Float64).fill_nan(None).median() or 0.0) for c in PROFILE}
    P = lambda df: df.select([pl.col(c).cast(pl.Float64).fill_nan(None).fill_null(med[c]) for c in PROFILE]).to_numpy()  # noqa: E731
    Ptr, Pte = P(train), P(test)
    mu, sd = Ptr.mean(0), Ptr.std(0)
    km = KMeans(n_clusters=k, n_init=10, random_state=0).fit((Ptr - mu) / sd)
    ltr, lte = km.labels_, km.predict((Pte - mu) / sd)
    pred = np.empty(test.height)
    for c in range(k):
        tr, te = np.where(ltr == c)[0], np.where(lte == c)[0]
        if len(te):
            pred[te] = wols(train[tr], test[te], feats, decay)
    return pred


def league_profiles(d: pl.DataFrame) -> pl.DataFrame:
    top = d.group_by("season", "team", "game_id").agg(top_share=pl.col("carry_share").max())
    return (d.group_by("season").agg(rb_tgt=pl.col("target_share").mean(),
                                     workhorse=(pl.col("carry_share") >= 0.6).mean())
            .join(top.group_by("season").agg(top_share=pl.col("top_share").mean()), on="season")
            .join(pl.read_parquet(m.RAW / "team_stats_week.parquet").filter(pl.col("season_type") == "REG")
                  .group_by("season").agg(rush_att=pl.col("carries").mean()), on="season")
            .sort("season"))


def main() -> None:
    m.START = 2007
    g = m.position_games("RB")
    d = m.training_frame(g, m.team_games(), "RB")
    feats = m.features_for("RB")
    prof = league_profiles(d)
    cols = ["top_share", "rb_tgt", "workhorse", "rush_att"]
    P = prof.select(cols).to_numpy()
    Pz = (P - P.mean(0)) / P.std(0)
    seasons = prof["season"].to_list()

    rows = []
    for S in TEST:
        test = d.filter(pl.col("season") == S)
        hist = d.filter(pl.col("season") < S)
        y = test["ppr"].to_numpy()
        preds = {"Production: train 2018+": wols(hist.filter(pl.col("season") >= 2018), test, feats)}
        for k in (4, 8, 12):
            preds[f"Similar players, {k} groups, 2007+"] = similar_players(hist, test, feats, k)
            preds[f"Similar players, {k} groups, 2007+, recent weighted 0.85"] = similar_players(hist, test, feats, k, 0.85)
        ref = seasons.index(S - 1)
        dist = {s: float(np.linalg.norm(Pz[i] - Pz[ref])) for i, s in enumerate(seasons) if s < S}
        for n in (5, 8):
            pick = sorted(dist, key=dist.get)[:n]
            preds[f"Similar league seasons, closest {n}"] = wols(hist.filter(pl.col("season").is_in(pick)), test, feats)
            if S == TEST[-1]:
                print(f"closest {n} seasons to {S - 1}: {sorted(pick)}")
        for name, p in preds.items():
            rows.append({"variant": name, "season": S, "mae": float(np.abs(y - p).mean()),
                         "pairwise": pairwise_by_week(test, p)})
    r = pl.DataFrame(rows)
    r.write_csv(m.REPORTS / "rb_similarity_experiments.csv")
    pl.Config.set_tbl_hide_dataframe_shape(True); pl.Config.set_tbl_width_chars(200); pl.Config.set_tbl_rows(30)
    print(r.group_by("variant").agg(pl.col("mae").mean().round(4), pl.col("pairwise").mean().round(4)).sort("mae"))
    print(r.pivot(on="season", index="variant", values="mae").with_columns(pl.exclude("variant").round(3)))


if __name__ == "__main__":
    main()
