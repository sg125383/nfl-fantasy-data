"""Walk-forward log of the RB regression's predictions, and residual plots.

For each season S in the range, the model is trained only on 2018..S-1 and then
predicts every RB game in S, so every logged prediction is out-of-sample (what the
model would have said before the game). Residual = actual PPR - predicted PPR.

Outputs (reports/):
  rb_regression_log_<a>_<b>.csv          one row per RB game
  rb_regression_season_log_<a>_<b>.csv   one row per player-season
  rb_regression_summary_<a>_<b>.csv      accuracy by season
  rb_residuals_<a>_<b>.png               four residual plots

Usage:
    python scripts/rb_residuals.py --start 2022 --end 2026
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import polars as pl  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import start_sit_model as m  # noqa: E402

BLUE, INK, MUTED, GRID, RED = "#257de0", "#191919", "#666666", "#e6e6e6", "#ec4647"


def walk_forward(start: int, end: int) -> pl.DataFrame:
    g = m.position_games("RB")
    data = m.training_frame(g, m.team_games())
    logs = []
    for s in range(start, end + 1):
        train, test = data.filter(pl.col("season") < s), data.filter(pl.col("season") == s)
        model = m.Model(train)
        logs.append(test.with_columns(
            pred=pl.Series(model.predict(test)).round(2),
            baseline=m.fill_features(test, model.medians)["f_ppr"].round(2),
        ))
    return (
        pl.concat(logs, how="diagonal_relaxed")
        .with_columns(resid=(pl.col("ppr") - pl.col("pred")).round(2))
        .select(
            "season", "week", "game_id", "player_id", pl.col("player_display_name").alias("player"),
            "team", "opp", pl.col("ppr").alias("actual"), "pred", "resid", "baseline",
            pl.col("f_carry_share").round(3).alias("carry_share_form"),
            pl.col("f_xfp").round(2).alias("xfp_form"), pl.col("d_ppr").round(2).alias("opp_rb_ppr_allowed"),
            "carries", "targets", "explosive",
        )
        .sort("season", "week", "player")
    )


def style(ax, title, xlabel, ylabel):
    ax.set_title(title, loc="left", fontsize=12, fontweight="bold", color=INK, pad=10)
    ax.set_xlabel(xlabel, color=MUTED, fontsize=10)
    ax.set_ylabel(ylabel, color=MUTED, fontsize=10)
    ax.tick_params(colors=MUTED, labelsize=9, length=0)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for sp in ax.spines.values():
        sp.set_visible(False)
    ax.spines["bottom"].set_visible(True)
    ax.spines["bottom"].set_color("#bbbbbb")


def plot(log: pl.DataFrame, season_log: pl.DataFrame, summary: pl.DataFrame, out: Path, start: int, end: int) -> None:
    pred, resid = log["pred"].to_numpy(), log["resid"].to_numpy()
    fig, axes = plt.subplots(2, 2, figsize=(14, 10), dpi=150)
    fig.patch.set_facecolor("white")

    # 1. Residuals vs predicted: density + binned mean (is the model biased at any level?)
    ax = axes[0, 0]
    ax.hexbin(pred, resid, gridsize=45, cmap="Blues", mincnt=1, bins="log", linewidths=0)
    bins = np.arange(0, np.ceil(pred.max()) + 2, 2)
    idx = np.digitize(pred, bins)
    cen = [(bins[i - 1] + 1, resid[idx == i].mean()) for i in range(1, len(bins)) if (idx == i).sum() >= 30]
    ax.plot(*zip(*cen), color=INK, linewidth=2, marker="o", markersize=4, label="Average residual")
    ax.axhline(0, color=MUTED, linewidth=1, linestyle="--")
    ax.legend(frameon=False, fontsize=9, loc="upper right")
    style(ax, "Residuals vs. predicted points", "Predicted PPR points", "Actual − predicted")

    # 2. Distribution of residuals
    ax = axes[0, 1]
    ax.hist(resid, bins=np.arange(-25, 40, 1), color=BLUE, edgecolor="white", linewidth=0.5)
    sd = resid.std()
    for q, lab, ha in [(np.percentile(resid, 10), "10th pct", "right"), (np.percentile(resid, 90), "90th pct", "left")]:
        ax.axvline(q, color=MUTED, linewidth=1, linestyle="--")
        pad = " " if ha == "left" else ""
        ax.text(q, ax.get_ylim()[1] * 0.97, f"{pad}{lab} {q:+.1f} ", color=MUTED, fontsize=8, va="top", ha=ha)
    ax.axvline(0, color=INK, linewidth=1.2)
    ax.text(0.98, 0.6, f"Mean {resid.mean():+.2f}\nMedian {np.median(resid):+.2f}\nStd dev {sd:.1f}\nSkew {((resid - resid.mean())**3).mean() / sd**3:+.2f}",
            transform=ax.transAxes, ha="right", va="top", fontsize=9, color=INK)
    style(ax, "Residuals are right-skewed: big games are the misses", "Actual − predicted PPR points", "RB games")

    # 3. Accuracy by season, out-of-sample
    ax = axes[1, 0]
    seasons = summary["season"].to_list()
    data = [log.filter(pl.col("season") == s)["resid"].to_numpy() for s in seasons]
    bp = ax.boxplot(data, tick_labels=[str(s) for s in seasons], widths=0.5, showfliers=False,
                    patch_artist=True, medianprops=dict(color=INK, linewidth=2),
                    whiskerprops=dict(color=MUTED), capprops=dict(color=MUTED))
    for b in bp["boxes"]:
        b.set(facecolor="#cfe2f8", edgecolor=BLUE, linewidth=1.2)
    ax.axhline(0, color=MUTED, linewidth=1, linestyle="--")
    lo, hi = ax.get_ylim()
    ax.set_ylim(lo, hi + 5)
    for i, r in enumerate(summary.rows(named=True), start=1):
        ax.text(i, hi + 4.5, f"MAE {r['mae']:.2f}\nn={r['games']:,}", ha="center", va="top", fontsize=8, color=INK)
    style(ax, "Residuals by season, each predicted from prior years only",
          "Season (2026 = weeks 1–12) · box = middle 50%, whiskers = 1.5 × IQR", "Actual − predicted PPR points")

    # 4. Player-season: who the model missed on over a whole season
    ax = axes[1, 1]
    ps = season_log.filter(pl.col("games") >= 6)
    ax.scatter(ps["pred_ppg"], ps["resid_ppg"], s=14, color=BLUE, alpha=0.45, linewidths=0)
    ax.axhline(0, color=MUTED, linewidth=1, linestyle="--")
    lab = pl.concat([ps.sort("resid_ppg").head(2), ps.sort("resid_ppg", descending=True).head(3)])
    xmax = ps["pred_ppg"].max()
    for r in lab.rows(named=True):
        right = r["pred_ppg"] > xmax * 0.75
        ax.annotate(f"{r['player']} {r['season']}", (r["pred_ppg"], r["resid_ppg"]), xytext=(-6, -9) if right else (6, 0),
                    textcoords="offset points", fontsize=8, color=INK, va="center", ha="right" if right else "left")
    style(ax, "Player-seasons: average miss per game (6+ games)", "Predicted PPR points per game",
          "Avg actual − predicted per game")

    fig.suptitle(f"RB regression residuals, {start}–{end} (out-of-sample, {log.height:,} games)",
                 x=0.01, ha="left", fontsize=15, fontweight="bold", color=INK)
    fig.tight_layout(rect=(0, 0, 1, 0.96), h_pad=3, w_pad=3)
    fig.savefig(out, facecolor="white")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--start", type=int, default=2022)
    ap.add_argument("--end", type=int, default=2026)
    args = ap.parse_args()
    tag = f"{args.start}_{args.end}"
    rep = m.REPORTS
    rep.mkdir(exist_ok=True)

    log = walk_forward(args.start, args.end)
    season_log = (
        log.group_by("season", "player_id", "player")
        .agg(team=pl.col("team").last(), games=pl.len(),
             actual_total=pl.col("actual").sum().round(1), pred_total=pl.col("pred").sum().round(1),
             actual_ppg=pl.col("actual").mean().round(2), pred_ppg=pl.col("pred").mean().round(2),
             mae=pl.col("resid").abs().mean().round(2))
        .with_columns(resid_total=(pl.col("actual_total") - pl.col("pred_total")).round(1),
                      resid_ppg=(pl.col("actual_ppg") - pl.col("pred_ppg")).round(2))
        .sort("season", "resid_total", descending=[False, True])
    )
    summary = (
        log.group_by("season").agg(
            games=pl.len(),
            mae=(pl.col("resid").abs().mean()).round(3),
            rmse=(pl.col("resid").pow(2).mean().sqrt()).round(3),
            bias=pl.col("resid").mean().round(3),
            r2=(1 - pl.col("resid").pow(2).sum() / (pl.col("actual") - pl.col("actual").mean()).pow(2).sum()).round(3),
            baseline_mae=(pl.col("actual") - pl.col("baseline")).abs().mean().round(3),
            pct_within_5=(pl.col("resid").abs() <= 5).mean().round(3),
        ).sort("season")
    )
    log.write_csv(rep / f"rb_regression_log_{tag}.csv")
    season_log.write_csv(rep / f"rb_regression_season_log_{tag}.csv")
    summary.write_csv(rep / f"rb_regression_summary_{tag}.csv")
    plot(log, season_log, summary, rep / f"rb_residuals_{tag}.png", args.start, args.end)

    pl.Config.set_tbl_hide_dataframe_shape(True); pl.Config.set_tbl_width_chars(200); pl.Config.set_tbl_cols(12)
    print(summary)
    ps = season_log.filter(pl.col("games") >= 6)
    print("\nBiggest season-long overperformers (actual - predicted, per game):")
    print(ps.sort("resid_ppg", descending=True).head(8).select("season", "player", "team", "games", "pred_ppg", "actual_ppg", "resid_ppg"))
    print("\nBiggest underperformers:")
    print(ps.sort("resid_ppg").head(8).select("season", "player", "team", "games", "pred_ppg", "actual_ppg", "resid_ppg"))
    r = log["resid"].to_numpy(); p = log["pred"].to_numpy()
    print(f"\nAll games: mean resid {r.mean():+.2f}, median {np.median(r):+.2f}, skew {((r-r.mean())**3).mean()/r.std()**3:+.2f}")
    for lo, hi in [(0, 5), (5, 10), (10, 15), (15, 20), (20, 40)]:
        k = (p >= lo) & (p < hi)
        print(f"  predicted {lo:>2}-{hi:<2}: n={k.sum():5d}  mean resid {r[k].mean():+.2f}  MAE {np.abs(r[k]).mean():.2f}")


if __name__ == "__main__":
    main()
