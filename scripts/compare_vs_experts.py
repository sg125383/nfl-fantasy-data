"""Our projection model vs. FantasyPros expert consensus rankings (ECR), 2026 weeks 1-12.

FantasyPros' weekly PPR positional ECR (scraped by nflverse every Friday, before Sunday's
games) is the consensus of dozens of analysts, ESPN's among them. ESPN's own historical
projections aren't available, so this is the closest fair test we can run.

Our side: the per-position regression trained ONLY on 2018-2025 (frozen before the season),
predicting each 2026 game from pre-game information. That's stricter than the live model,
which also learns from 2026 as the season goes.

Compared on the same players in the same games (players both sources rated who then played;
Thursday games played before the Friday snapshot are dropped). Metrics, per week and position:
  pairwise  share of player pairs put in the right order (the start/sit decision)
  spearman  rank correlation with actual PPR points
  topN_hit  share of each source's top N (24 RB/WR, 12 TE) who finished top N
A 50/50 blend (average of the two rank orders) is scored too.

Usage:  python scripts/download_data.py --only ff_rankings_weekly   (or the inline fetch below)
        python scripts/compare_vs_experts.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import polars as pl  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import start_sit_model as m  # noqa: E402

SEASON = 2026
FP_FILE = m.RAW / "ff_rankings_weekly_2026.parquet"
TOPN = {"RB": 24, "WR": 24, "TE": 12}
BLUE, GREY, INK, MUTED, GRIDC, ORANGE = "#257de0", "#9a9a9a", "#191919", "#666666", "#e6e6e6", "#f47230"


def expert_ranks() -> pl.DataFrame:
    if not FP_FILE.exists():
        import nflreadpy as nfl
        a = nfl.load_ff_rankings("all")
        (a.filter(pl.col("page_type").is_in(["weekly-rb", "weekly-wr", "weekly-te"]),
                  pl.col("scrape_date") >= f"{SEASON}-09-01").write_parquet(FP_FILE))
    fp = pl.read_parquet(FP_FILE)
    ids = (pl.read_parquet(m.RAW / "ff_playerids.parquet")
           .select(pl.col("fantasypros_id").cast(pl.Utf8).alias("id"), pl.col("gsis_id").alias("player_id"))
           .drop_nulls().unique("id"))
    sch = pl.read_parquet(m.RAW / "schedules.parquet").filter(pl.col("season") == SEASON, pl.col("game_type") == "REG")
    win = sch.group_by("week").agg(lo=pl.col("gameday").min(), hi=pl.col("gameday").max())
    fp = fp.join(ids, on="id")
    # scrape (Friday) falls inside that week's Thursday-Monday window
    fp = fp.join(win, how="cross").filter(pl.col("scrape_date") >= pl.col("lo"), pl.col("scrape_date") <= pl.col("hi"))
    return fp.select("player_id", "week", "scrape_date", pl.col("pos"), "ecr").unique(["player_id", "week"])


def our_predictions(pos: str) -> pl.DataFrame:
    g = m.position_games(pos)
    data = m.training_frame(g, m.team_games(), pos)
    model = m.Model(data.filter(pl.col("season") < SEASON, pl.col("season") >= m.TRAIN_START), m.features_for(pos))
    test = data.filter(pl.col("season") == SEASON)
    return test.select("player_id", "week", "game_id", pl.col("player_display_name").alias("player"),
                       pl.col("ppr").alias("actual")).with_columns(pred=pl.Series(model.predict(test)), pos=pl.lit(pos))


def pairwise(score: np.ndarray, actual: np.ndarray) -> float:
    ds = score[:, None] - score[None, :]
    da = actual[:, None] - actual[None, :]
    mask = np.triu(np.ones_like(ds, dtype=bool), 1) & (da != 0) & (ds != 0)
    return float(((np.sign(ds) == np.sign(da)) & mask).sum() / mask.sum())


def spearman(a: np.ndarray, b: np.ndarray) -> float:
    ra, rb = pl.Series(a).rank().to_numpy(), pl.Series(b).rank().to_numpy()
    return float(np.corrcoef(ra, rb)[0, 1])


def top_hit(score: np.ndarray, actual: np.ndarray, n: int) -> float:
    n = min(n, len(score) // 2)
    top_s = set(np.argsort(-score)[:n])
    top_a = set(np.argsort(-actual)[:n])
    return len(top_s & top_a) / n


def main() -> None:
    fp = expert_ranks()
    sch = pl.read_parquet(m.RAW / "schedules.parquet").filter(pl.col("season") == SEASON).select("game_id", "gameday")
    rows = []
    for pos in ["RB", "WR", "TE"]:
        ours = our_predictions(pos).join(sch, on="game_id")
        both = (ours.join(fp.filter(pl.col("pos") == pos).drop("pos"), on=["player_id", "week"])
                .filter(pl.col("gameday") > pl.col("scrape_date")))  # games after the Friday snapshot
        for wk in sorted(both["week"].unique()):
            b = both.filter(pl.col("week") == wk)
            if b.height < 20:
                continue
            act, pred, ecr = b["actual"].to_numpy(), b["pred"].to_numpy(), -b["ecr"].to_numpy()
            blend = -(pl.Series(-pred).rank().to_numpy() + pl.Series(-ecr).rank().to_numpy())
            for src, s in [("Our model", pred), ("Experts (ECR)", ecr), ("50/50 blend", blend)]:
                rows.append({"pos": pos, "week": wk, "source": src, "players": b.height,
                             "pairwise": pairwise(s, act), "spearman": spearman(s, act),
                             "topN_hit": top_hit(s, act, TOPN[pos])})
    r = pl.DataFrame(rows)
    m.REPORTS.mkdir(exist_ok=True)
    r.write_csv(m.REPORTS / f"model_vs_experts_{SEASON}.csv")

    summ = (r.group_by("pos", "source").agg(weeks=pl.len(), players_per_week=pl.col("players").mean().round(0),
                                            pairwise=pl.col("pairwise").mean().round(3), spearman=pl.col("spearman").mean().round(3),
                                            topN_hit=pl.col("topN_hit").mean().round(3))
            .sort("pos", "source"))
    allpos = (r.group_by("source").agg(pairwise=pl.col("pairwise").mean().round(3), spearman=pl.col("spearman").mean().round(3),
                                       topN_hit=pl.col("topN_hit").mean().round(3)).sort("pairwise", descending=True))
    # head to head: weeks where each source had the better pairwise accuracy
    wide = r.pivot(on="source", index=["pos", "week"], values="pairwise")
    wins = wide.with_columns(model_better=(pl.col("Our model") > pl.col("Experts (ECR)")))
    diff = (wide["Our model"] - wide["Experts (ECR)"]).to_numpy()
    rng = np.random.default_rng(0)
    boots = [rng.choice(diff, len(diff)).mean() for _ in range(5000)]
    lo, hi = np.percentile(boots, [2.5, 97.5])

    pl.Config.set_tbl_hide_dataframe_shape(True); pl.Config.set_tbl_width_chars(200); pl.Config.set_tbl_rows(30)
    print("By position (averages over weeks):"); print(summ)
    print("\nAll positions:"); print(allpos)
    print(f"\nWeek-position cells where our model ordered players better: {int(wins['model_better'].sum())} of {wins.height}")
    print(f"Model minus experts, pairwise accuracy: {diff.mean()*100:+.2f} pts (95% CI {lo*100:+.2f} to {hi*100:+.2f})")
    chart(summ, m.REPORTS / f"model_vs_experts_{SEASON}.png", wins, diff, lo, hi)


def chart(summ: pl.DataFrame, out: Path, wins, diff, lo, hi) -> None:
    fig, axes = plt.subplots(1, 3, figsize=(14, 4.6), dpi=150, sharey=False)
    colors = {"Our model": BLUE, "Experts (ECR)": GREY, "50/50 blend": ORANGE}
    for ax, (metric, label) in zip(axes, [("pairwise", "Pairs ordered correctly"), ("spearman", "Rank correlation with actual"),
                                          ("topN_hit", "Top-24 hit rate (TE: top 12)")]):
        x = np.arange(3)
        for k, src in enumerate(["Our model", "Experts (ECR)", "50/50 blend"]):
            v = [summ.filter(pl.col("pos") == p, pl.col("source") == src)[metric][0] for p in ["RB", "WR", "TE"]]
            ax.bar(x + (k - 1) * 0.26, v, width=0.24, color=colors[src], label=src)
            for xi, vi in zip(x, v):
                ax.text(xi + (k - 1) * 0.26, vi + 0.005, f"{vi:.2f}", ha="center", fontsize=7.5, color=INK)
        ax.set_xticks(x, ["RB", "WR", "TE"])
        lo_y = min(summ[metric].min() - 0.08, 0.5 if metric == "pairwise" else 0)
        ax.set_ylim(lo_y, summ[metric].max() + 0.06)
        ax.set_title(label, loc="left", fontsize=11, fontweight="bold", color=INK)
        ax.tick_params(colors=MUTED, length=0)
        ax.grid(axis="y", color=GRIDC); ax.set_axisbelow(True)
        for s in ax.spines.values():
            s.set_visible(False)
    axes[0].legend(frameon=False, fontsize=9, loc="upper left", bbox_to_anchor=(0, -0.08), ncol=3)
    fig.suptitle(f"Our model vs. FantasyPros expert consensus, {SEASON} weeks 1–12 (same players, same games)",
                 x=0.01, ha="left", fontsize=14, fontweight="bold", color=INK)
    fig.text(0.01, 0.905, f"Our model ordered players better in {int(wins['model_better'].sum())} of {wins.height} week-position "
             f"cells; average difference {diff.mean()*100:+.1f} points of pairwise accuracy (95% CI {lo*100:+.1f} to {hi*100:+.1f}).",
             fontsize=10, color=MUTED, ha="left")
    fig.tight_layout(rect=(0, 0.02, 1, 0.88))
    fig.savefig(out, facecolor="white")


if __name__ == "__main__":
    main()
