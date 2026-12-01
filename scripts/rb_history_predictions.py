"""Apply the production RB model to every RB game of the last 20 years, out-of-sample.

Each season S (2010-2026) is predicted by the production RB model (features_for("RB"), OLS)
trained only on seasons before S: from max(2007, min(TRAIN_START, S-5)) to S-1. That is the
production rule (2018+) once enough 2018+ seasons exist, and up to the 5 prior seasons before that.
Player history is built from 2007, so 2007-2009 are warm-up only. Inputs that didn't exist yet
(snap counts before 2012, yards after contact before 2018) are dropped automatically by the model.

Outputs:
  data/processed/rb_predictions_2009_2026.parquet / .csv   one row per RB game
  reports/rb_predictions_by_season.csv                    accuracy by season

Usage:  python scripts/rb_history_predictions.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import polars as pl

sys.path.insert(0, str(Path(__file__).resolve().parent))
import start_sit_model as m  # noqa: E402
from rb_model_experiments import pairwise_by_week  # noqa: E402

FIRST = 2010  # 2007-2009 serve as history/training warm-up


def main() -> None:
    g = m.position_games("RB")
    d = m.training_frame(g, m.team_games(), "RB")
    feats = m.features_for("RB")
    last = int(d["season"].max())
    out, summary = [], []
    for S in range(FIRST, last + 1):
        lo = max(m.START, min(m.TRAIN_START, S - 5))
        train = d.filter(pl.col("season") < S, pl.col("season") >= lo)
        test = d.filter(pl.col("season") == S)
        model = m.Model(train, feats)
        p = model.predict(test)
        y = test["ppr"].to_numpy()
        base = m.fill_features(test, model.medians, feats)["f_ppr"].to_numpy()
        out.append(test.select(
            "season", "week", "game_id", "player_id", pl.col("player_display_name").alias("player"), "team", "opp",
            pl.col("ppr").alias("actual"), "carries", "targets",
            pl.col("f_carry_share").round(3).alias("carry_share_form"), pl.col("vacated").round(3),
        ).with_columns(pred=pl.Series(np.round(p, 2)), resid=pl.Series(np.round(y - p, 2)),
                       train_seasons=pl.lit(f"{lo}-{S - 1}")))
        summary.append({"season": S, "train_seasons": f"{lo}-{S - 1}", "games": test.height,
                        "mae": round(float(np.abs(y - p).mean()), 3),
                        "form_only_mae": round(float(np.abs(y - base).mean()), 3),
                        "pairwise": round(pairwise_by_week(test, p), 4),
                        "form_only_pairwise": round(pairwise_by_week(test, base), 4)})
    log = pl.concat(out)
    log.write_parquet(m.ROOT / "data" / "processed" / f"rb_predictions_{FIRST}_{last}.parquet")
    log.write_csv(m.ROOT / "data" / "processed" / f"rb_predictions_{FIRST}_{last}.csv")
    s = pl.DataFrame(summary)
    s.write_csv(m.REPORTS / "rb_predictions_by_season.csv")
    pl.Config.set_tbl_hide_dataframe_shape(True); pl.Config.set_tbl_rows(30); pl.Config.set_tbl_width_chars(200)
    print(s)
    print(f"\nAll {log.height:,} RB games {FIRST}-{last}: model MAE {np.abs(log['resid'].to_numpy()).mean():.3f}; "
          f"model beat recent form in {(s['mae'] < s['form_only_mae']).sum()} of {s.height} seasons")


if __name__ == "__main__":
    main()
