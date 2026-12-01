"""What separates RB breakout games from the rest?

Breakout game (2022+, out-of-sample walk-forward predictions, as in rb_residuals.py):
  actual PPR >= 15  AND  standardized residual in the top 10%,
  where standardized residual = (actual - predicted) / typical miss at that projection level
  (so a star's normal good game and a backup's 9-point game don't count).

Part 1, pre-game signals: for each metric known before kickoff, the breakout rate in its
top vs bottom fifth of games (lift), plus a multivariable logistic regression so each
signal's effect is measured holding the others fixed. Includes context the projection model
doesn't use: Vegas implied team total and spread, lead RB teammate missing, carry-share
momentum and rest days.

Part 2, in-game anatomy: what actually happens in breakout games vs. the rest.

Usage:  python scripts/rb_breakout_analysis.py --start 2022 --end 2026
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
import statsmodels.api as sm  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import start_sit_model as m  # noqa: E402

BLUE, INK, MUTED, GRID = "#257de0", "#191919", "#666666", "#e6e6e6"
LEAD_SHARE = 0.40  # a "lead back" has >= 40% recent carry share

EXTRA = {
    "implied_total": "Vegas implied team total",
    "fav_by": "Team favored by (spread)",
    "lead_out": "Lead RB teammate missing",
    "share_momentum": "Last game carry share minus form",
    "rest": "Days of rest",
}


def context(g: pl.DataFrame) -> pl.DataFrame:
    """Per player-game context the projection model doesn't use."""
    sch = pl.read_parquet(m.RAW / "schedules.parquet").filter(pl.col("game_type") == "REG")
    vegas = pl.concat([
        sch.select("game_id", m.fix("home_team").alias("team"),
                   pl.col("spread_line").alias("fav_by"), "total_line", pl.col("home_rest").alias("rest")),
        sch.select("game_id", m.fix("away_team").alias("team"),
                   (-pl.col("spread_line")).alias("fav_by"), "total_line", pl.col("away_rest").alias("rest")),
    ]).with_columns(implied_total=(pl.col("total_line") + pl.col("fav_by")) / 2).drop("total_line")

    # Lead RB missing: a teammate with >= 40% carry-share form after the team's previous game
    # who doesn't appear in this game.
    post = m.add_player_form(g, shift=False).select("player_id", "team", "game_id", "season", "week", "f_carry_share")
    tgames = (g.select("team", "season", "week", "game_id").unique()
              .sort("team", "season", "week")
              .with_columns(prev_game=pl.col("game_id").shift(1).over("team", "season")))
    leads_prev = (post.filter(pl.col("f_carry_share") >= LEAD_SHARE)
                  .select("team", pl.col("game_id").alias("prev_game"), pl.col("player_id").alias("lead_id")))
    present = g.select("team", "game_id", pl.col("player_id").alias("lead_id"))
    missing = (tgames.join(leads_prev, on=["team", "prev_game"])
               .join(present, on=["team", "game_id", "lead_id"], how="anti")
               .group_by("team", "game_id").agg(missing_leads=pl.col("lead_id")))
    return vegas, missing


def build(start: int, end: int) -> pl.DataFrame:
    g = m.position_games("RB")
    stats = pl.read_parquet(m.RAW / "player_stats_week.parquet").select(
        "player_id", "game_id", (pl.col("rushing_tds") + pl.col("receiving_tds")).alias("tds"))
    data = m.training_frame(g, m.team_games())
    # recent volume form (pre-game), used to describe in-game jumps
    form = g.sort("player_id", "season", "week").with_columns(
        carries_form=m.ewm(pl.col("carries"), m.HL_PLAYER, "player_id", True),
        targets_form=m.ewm(pl.col("targets"), m.HL_PLAYER, "player_id", True),
        snap_form=m.ewm(pl.col("snap"), m.HL_PLAYER, "player_id", True),
        prev_share=pl.col("carry_share").shift(1).over("player_id"),
    ).select("player_id", "game_id", "carries_form", "targets_form", "snap_form", "prev_share")

    preds = []
    for s in range(start, end + 1):
        model = m.Model(data.filter(pl.col("season") < s))
        test = data.filter(pl.col("season") == s)
        preds.append(test.with_columns(pred=pl.Series(model.predict(test))))
    d = pl.concat(preds, how="diagonal_relaxed")

    vegas, missing = context(g)
    d = (d.join(vegas, on=["game_id", "team"], how="left")
         .join(missing, on=["team", "game_id"], how="left")
         .join(form, on=["player_id", "game_id"], how="left")
         .join(stats, on=["player_id", "game_id"], how="left")
         .with_columns(
             lead_out=pl.col("missing_leads").list.len().fill_null(0).gt(0).cast(pl.Int8),
             share_momentum=pl.col("prev_share") - pl.col("f_carry_share"),
             resid=pl.col("ppr") - pl.col("pred"),
             tds=pl.col("tds").fill_null(0),
         ))
    # standardize residual by the typical miss at that projection level
    d = d.with_columns(pbin=(pl.col("pred") / 2.5).floor().clip(0, 8))
    d = d.with_columns(z=pl.col("resid") / pl.col("resid").abs().mean().over("pbin"))
    z90 = d["z"].quantile(0.9)
    return d.with_columns(breakout=((pl.col("z") >= z90) & (pl.col("ppr") >= 15)).cast(pl.Int8))


def pregame(d: pl.DataFrame) -> pl.DataFrame:
    feats = {**{k: v for k, v in m.FEATURES.items()}, **EXTRA}
    base = d["breakout"].mean()
    rows = []
    for c, label in feats.items():
        x = d.select(c, "breakout").drop_nulls().with_columns(pl.col(c).cast(pl.Float64)).filter(pl.col(c).is_finite())
        if c in ("home", "lead_out"):
            hi = x.filter(pl.col(c) == 1)["breakout"].mean(); lo = x.filter(pl.col(c) == 0)["breakout"].mean()
            n_hi = x.filter(pl.col(c) == 1).height
        else:
            q20, q80 = x[c].quantile(0.2), x[c].quantile(0.8)
            hi = x.filter(pl.col(c) >= q80)["breakout"].mean(); lo = x.filter(pl.col(c) <= q20)["breakout"].mean()
            n_hi = x.filter(pl.col(c) >= q80).height
        rows.append({"metric": label, "key": c, "rate_high": hi, "rate_low": lo, "lift": hi / base, "n_high": n_hi})
    return pl.DataFrame(rows).sort("lift", descending=True), base


def logit(d: pl.DataFrame) -> pl.DataFrame:
    keys = ["f_xfp", "f_carry_share", "f_target_share", "f_snap", "f_ypc", "f_yac", "f_expl", "f_xtd",
            "d_ppr", "implied_total", "fav_by", "lead_out", "share_momentum", "home"]
    x = d.select(*keys, "breakout").drop_nulls()
    X = x.select(keys).to_numpy().astype(float)
    mu, sd = X.mean(0), X.std(0)
    Xs = (X - mu) / sd
    res = sm.Logit(x["breakout"].to_numpy(), sm.add_constant(Xs)).fit(disp=0, cov_type="HC1")
    labels = {**m.FEATURES, **EXTRA}
    return pl.DataFrame({
        "metric": [labels[k] for k in keys],
        "odds_ratio_per_1sd": np.round(np.exp(res.params[1:]), 2),
        "p_value": np.round(res.pvalues[1:], 4),
    }).sort("odds_ratio_per_1sd", descending=True)


def ingame(d: pl.DataFrame) -> pl.DataFrame:
    return d.group_by("breakout").agg(
        games=pl.len(),
        ppr=pl.col("ppr").mean().round(1),
        pred=pl.col("pred").mean().round(1),
        tds=pl.col("tds").mean().round(2),
        pct_with_td=(pl.col("tds") >= 1).mean().round(2),
        pct_2plus_td=(pl.col("tds") >= 2).mean().round(2),
        pts_from_tds=(6 * pl.col("tds")).mean().round(1),
        explosive=pl.col("explosive").mean().round(2),
        pct_2plus_explosive=(pl.col("explosive") >= 2).mean().round(2),
        carries_vs_form=(pl.col("carries") - pl.col("carries_form")).mean().round(1),
        targets_vs_form=(pl.col("targets") - pl.col("targets_form")).mean().round(1),
        snap_vs_form=(pl.col("snap") - pl.col("snap_form")).mean().round(3),
        xfp_vs_form=(pl.col("xfp") - pl.col("f_xfp")).mean().round(1),
        ypc=(pl.col("rushing_yards").sum() / pl.col("carries").sum()).round(2),
    ).sort("breakout", descending=True)


def chart(pre: pl.DataFrame, base: float, out: Path, n_break: int, n: int) -> None:
    p = pre.sort("lift")
    fig, ax = plt.subplots(figsize=(10, 8), dpi=150)
    y = np.arange(p.height)
    ax.hlines(y, p["rate_low"] * 100, p["rate_high"] * 100, color="#bbbbbb", linewidth=2)
    ax.scatter(p["rate_low"] * 100, y, s=40, color="white", edgecolor=MUTED, linewidth=1.5, zorder=3, label="Bottom fifth (or No)")
    ax.scatter(p["rate_high"] * 100, y, s=48, color=BLUE, zorder=3, label="Top fifth (or Yes)")
    ax.axvline(base * 100, color=MUTED, linestyle="--", linewidth=1)
    ax.text(base * 100, p.height - 0.3, f" all games {base*100:.1f}%", color=MUTED, fontsize=9, va="bottom")
    ax.set_yticks(y, p["metric"].to_list(), fontsize=10, color=INK)
    ax.set_xlabel("Breakout rate (% of games)", color=MUTED)
    ax.tick_params(colors=MUTED, length=0)
    ax.grid(axis="x", color=GRID); ax.set_axisbelow(True)
    for s in ax.spines.values():
        s.set_visible(False)
    ax.legend(frameon=False, loc="lower right", fontsize=9)
    fig.suptitle("What comes before an RB breakout game", x=0.02, ha="left", fontsize=14, fontweight="bold", color=INK)
    fig.text(0.02, 0.935, f"Breakout rate when each pre-game metric is in its top vs. bottom fifth. "
             f"{n_break:,} breakouts in {n:,} games, 2022–2026.", ha="left", fontsize=10, color=MUTED)
    fig.tight_layout(rect=(0, 0, 1, 0.92))
    fig.savefig(out, facecolor="white")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--start", type=int, default=2022)
    ap.add_argument("--end", type=int, default=2026)
    a = ap.parse_args()
    d = build(a.start, a.end)
    pre, base = pregame(d)
    lg = logit(d)
    ig = ingame(d)
    tag = f"{a.start}_{a.end}"
    pre.write_csv(m.REPORTS / f"rb_breakout_pregame_{tag}.csv")
    ig.write_csv(m.REPORTS / f"rb_breakout_ingame_{tag}.csv")
    chart(pre, base, m.REPORTS / f"rb_breakout_signals_{tag}.png", int(d["breakout"].sum()), d.height)

    pl.Config.set_tbl_hide_dataframe_shape(True); pl.Config.set_tbl_width_chars(220); pl.Config.set_tbl_cols(20); pl.Config.set_tbl_rows(30)
    print(f"{int(d['breakout'].sum())} breakout games of {d.height} ({base*100:.1f}%)\n")
    print("Pre-game: breakout rate in top vs bottom fifth"); print(pre.with_columns(pl.col("rate_high", "rate_low", "lift").round(3)))
    print("\nLogistic regression (odds ratio per +1 std dev, all at once):"); print(lg)
    print("\nIn-game (1 = breakout):"); print(ig)
    lo = d.filter(pl.col("lead_out") == 1)
    print(f"\nLead RB teammate missing: {lo.height} games, breakout rate {lo['breakout'].mean()*100:.1f}% "
          f"vs {d.filter(pl.col('lead_out') == 0)['breakout'].mean()*100:.1f}%; avg resid {lo['resid'].mean():+.2f}")


if __name__ == "__main__":
    main()
