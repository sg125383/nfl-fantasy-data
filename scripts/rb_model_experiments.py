"""Experiments to improve the RB projection model, scored walk-forward.

Each test season S is predicted by models trained only on seasons before S, so every score is
out-of-sample. Metrics: MAE and RMSE in PPR points, and pairwise accuracy (share of same-week
RB pairs put in the right order, i.e. the start/sit decision).

Feature sets
  base     the current model's 18 features (start_sit_model.FEATURES)
  extra    + vacated carry share (RBs from the team's last game who are missing now), last-game
           carry share / snaps / target share / PPR, short-memory form (half-life 1.5 games),
           Vegas implied team total and spread, games played this season
Models
  OLS (current approach), gradient-boosted trees (HistGradientBoostingRegressor), and their average.

Usage:  python scripts/rb_model_experiments.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import polars as pl
from sklearn.cluster import KMeans
from sklearn.ensemble import HistGradientBoostingRegressor, RandomForestRegressor

sys.path.insert(0, str(Path(__file__).resolve().parent))
import start_sit_model as m  # noqa: E402

TEST_SEASONS = [2023, 2024, 2025, 2026]
BASE = list(m.FEATURES)
EXTRA = ["vacated", "vac_x_backup", "prev_share", "prev_snap", "prev_tgt", "prev_ppr",
         "s2_share", "s2_snap", "s2_xfp", "implied_total", "fav_by", "season_games"]


def rb_extras(g: pl.DataFrame) -> pl.DataFrame:
    """Pre-game features beyond the current model, one row per (player_id, game_id)."""
    g = g.sort("player_id", "season", "week")
    post = m.add_player_form(g, shift=False).select("player_id", "team", "game_id", post_share="f_carry_share")
    tgm = (g.select("team", "season", "week", "game_id").unique().sort("team", "season", "week")
           .with_columns(prev_game=pl.col("game_id").shift(1).over("team", "season")))
    prev_rbs = post.select("team", pl.col("game_id").alias("prev_game"), pl.col("player_id").alias("rb"), "post_share")
    present = g.select("team", "game_id", pl.col("player_id").alias("rb"))
    vac = (tgm.join(prev_rbs, on=["team", "prev_game"]).join(present, on=["team", "game_id", "rb"], how="anti")
           .group_by("team", "game_id").agg(vacated=pl.col("post_share").fill_null(0).sum()))
    sh = lambda c: pl.col(c).shift(1).over("player_id")  # noqa: E731
    mom = g.with_columns(
        prev_share=sh("carry_share"), prev_snap=sh("snap"), prev_tgt=sh("target_share"), prev_ppr=sh("ppr"),
        s2_share=m.ewm(pl.col("carry_share"), 1.5, "player_id", True),
        s2_snap=m.ewm(pl.col("snap"), 1.5, "player_id", True),
        s2_xfp=m.ewm(pl.col("xfp"), 1.5, "player_id", True),
        season_games=pl.int_range(pl.len()).over("player_id", "season"),
    ).select("player_id", "game_id", "team", "prev_share", "prev_snap", "prev_tgt", "prev_ppr",
             "s2_share", "s2_snap", "s2_xfp", "season_games")
    sch = pl.read_parquet(m.RAW / "schedules.parquet").filter(pl.col("game_type") == "REG")
    vegas = pl.concat([
        sch.select("game_id", m.fix("home_team").alias("team"), pl.col("spread_line").alias("fav_by"), "total_line"),
        sch.select("game_id", m.fix("away_team").alias("team"), (-pl.col("spread_line")).alias("fav_by"), "total_line"),
    ]).with_columns(implied_total=(pl.col("total_line") + pl.col("fav_by")) / 2).drop("total_line")
    return (mom.join(vac, on=["team", "game_id"], how="left").join(vegas, on=["team", "game_id"], how="left")
            .with_columns(pl.col("vacated").fill_null(0)).drop("team"))


def matrix(df: pl.DataFrame, cols: list[str], med: dict) -> np.ndarray:
    return df.select([pl.col(c).cast(pl.Float64).fill_nan(None).fill_null(med[c]) for c in cols]).to_numpy()


def pairwise_by_week(df: pl.DataFrame, pred: np.ndarray) -> float:
    d = df.select("season", "week", "ppr").with_columns(p=pl.Series(pred))
    accs = []
    for (_, _), w in d.group_by(["season", "week"]):
        a, s = w["ppr"].to_numpy(), w["p"].to_numpy()
        da, ds = a[:, None] - a[None, :], s[:, None] - s[None, :]
        mask = np.triu(np.ones_like(da, dtype=bool), 1) & (da != 0)
        if mask.sum():
            accs.append(((np.sign(da) == np.sign(ds)) & mask).sum() / mask.sum())
    return float(np.mean(accs))


def fit_predict(train: pl.DataFrame, test: pl.DataFrame, cols: list[str], kind: str) -> np.ndarray:
    med = {c: train[c].cast(pl.Float64).fill_nan(None).median() for c in cols}
    med = {c: (0.0 if v is None else v) for c, v in med.items()}
    Xtr, Xte, y = matrix(train, cols, med), matrix(test, cols, med), train["ppr"].to_numpy()
    if kind == "ols":
        mu, sd = Xtr.mean(0), Xtr.std(0)
        sd[sd == 0] = 1
        A = np.column_stack([np.ones(len(Xtr)), (Xtr - mu) / sd])
        beta, *_ = np.linalg.lstsq(A, y, rcond=None)
        return np.column_stack([np.ones(len(Xte)), (Xte - mu) / sd]) @ beta
    if kind == "rf":
        rf = RandomForestRegressor(n_estimators=300, min_samples_leaf=30, max_features=0.5, n_jobs=-1, random_state=0)
        rf.fit(Xtr, y)
        return rf.predict(Xte)
    gbm = HistGradientBoostingRegressor(max_iter=500, learning_rate=0.04, max_leaf_nodes=31,
                                        min_samples_leaf=60, l2_regularization=1.0, random_state=0)
    gbm.fit(Xtr, y)
    return gbm.predict(Xte)


ROLE = ["f_carry_share", "f_target_share", "f_snap", "f_xfp", "f_ypg"]  # usage profile used to cluster RBs


def kmeans_variants(train: pl.DataFrame, test: pl.DataFrame, cols: list[str], k: int) -> dict[str, np.ndarray]:
    """K-means RB roles fitted on the training seasons only, then (a) role as one-hot features in OLS,
    (b) a separate OLS per role."""
    med = {c: (train[c].cast(pl.Float64).fill_nan(None).median() or 0.0) for c in set(cols) | set(ROLE)}
    Rtr, Rte = matrix(train, ROLE, med), matrix(test, ROLE, med)
    mu, sd = Rtr.mean(0), Rtr.std(0)
    km = KMeans(n_clusters=k, n_init=10, random_state=0).fit((Rtr - mu) / sd)
    ctr, cte = km.labels_, km.predict((Rte - mu) / sd)
    Xtr, Xte, y = matrix(train, cols, med), matrix(test, cols, med), train["ppr"].to_numpy()
    xm, xs = Xtr.mean(0), Xtr.std(0)
    xs[xs == 0] = 1
    Ztr, Zte = (Xtr - xm) / xs, (Xte - xm) / xs
    oh = lambda c: np.eye(k)[c][:, 1:]  # noqa: E731
    A = np.column_stack([np.ones(len(Ztr)), Ztr, oh(ctr)])
    beta, *_ = np.linalg.lstsq(A, y, rcond=None)
    p_onehot = np.column_stack([np.ones(len(Zte)), Zte, oh(cte)]) @ beta
    p_per = np.empty(len(Zte))
    for c in range(k):
        tr, te = ctr == c, cte == c
        b, *_ = np.linalg.lstsq(np.column_stack([np.ones(tr.sum()), Ztr[tr]]), y[tr], rcond=None)
        p_per[te] = np.column_stack([np.ones(te.sum()), Zte[te]]) @ b
    return {f"K-means k={k}: role as feature": p_onehot, f"K-means k={k}: separate OLS per role": p_per}


def main() -> None:
    g = m.position_games("RB")
    d = m.training_frame(g, m.team_games()).join(rb_extras(g), on=["player_id", "game_id"], how="left")
    d = d.with_columns(vac_x_backup=pl.col("vacated") * (1 - pl.col("f_carry_share").fill_null(0)).clip(0, 1))
    variants = {
        "current: OLS, base features": ("ols", BASE),
        "OLS + new features": ("ols", BASE + EXTRA),
        "Trees, base features": ("gbm", BASE),
        "Trees + new features": ("gbm", BASE + EXTRA),
        "Random forest + new features": ("rf", BASE + EXTRA),
    }
    rows = []
    for S in TEST_SEASONS:
        train, test = d.filter(pl.col("season") < S), d.filter(pl.col("season") == S)
        y = test["ppr"].to_numpy()
        preds = {name: fit_predict(train, test, cols, kind) for name, (kind, cols) in variants.items()}
        preds["Blend: OLS+new & Trees+new"] = (preds["OLS + new features"] + preds["Trees + new features"]) / 2
        for k in (4, 6):
            preds.update(kmeans_variants(train, test, BASE + EXTRA, k))
        preds["Recent form only (baseline)"] = m.fill_features(test, {c: 0 for c in m.FEATURES})["f_ppr"].to_numpy()
        for name, p in preds.items():
            rows.append({"season": S, "variant": name, "games": test.height, "mae": np.abs(y - p).mean(),
                         "rmse": np.sqrt(((y - p) ** 2).mean()), "pairwise": pairwise_by_week(test, p)})
    r = pl.DataFrame(rows)
    r.write_csv(m.REPORTS / "rb_model_experiments.csv")
    pl.Config.set_tbl_hide_dataframe_shape(True); pl.Config.set_tbl_width_chars(200); pl.Config.set_tbl_rows(40)
    print(r.group_by("variant").agg(pl.col("mae").mean().round(3), pl.col("rmse").mean().round(3),
                                    pl.col("pairwise").mean().round(4)).sort("mae"))
    print(r.pivot(on="season", index="variant", values="mae").with_columns(pl.exclude("variant").round(3)))
    print(r.pivot(on="season", index="variant", values="pairwise").with_columns(pl.exclude("variant").round(4)))


if __name__ == "__main__":
    main()
