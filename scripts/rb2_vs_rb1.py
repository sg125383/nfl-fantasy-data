"""How often do RB2s post 15+ PPR games compared with what the RB1 would be expected to?

Roles come from build_backup_rb.py (RB1 = team's carry leader over its previous 3 games).

1. Rates by role: share of games with 15+ PPR points for the RB1 (playing), the RB2 with the
   RB1 playing, and the RB2 when the RB1 is out.
2. Matched lead-out comparison: in every game where the RB1 sat, compare the RB2's actual
   15+ outcome with the RB1's expected chance, i.e. that RB1's own 15+ rate in his other games
   as lead back that season (needs >= 3 such games). Summed over games, that gives
   "expected RB1 15+ games" vs "actual RB2 15+ games".

Usage:  python scripts/rb2_vs_rb1.py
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
from build_backup_rb import assign_roles, rb_games  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
REPORTS = ROOT / "reports"
BLUE, GREY, INK, MUTED, GRID = "#257de0", "#9fb8d8", "#191919", "#666666", "#e6e6e6"
THRESH = 15


def main() -> None:
    d = (assign_roles(rb_games(), keep_lead=True)
         .filter(pl.col("season_type") == "REG")
         .with_columns(hit=(pl.col("pts_ppr") >= THRESH).cast(pl.Int8)))
    rb1 = d.filter(pl.col("is_lead"))
    rb2 = d.filter(pl.col("backup_rank") == 2)

    # 1. Rates by role
    roles = pl.DataFrame([
        {"role": "RB1 (playing)", "games": rb1.height, "pct_15plus": rb1["hit"].mean(), "ppr_pg": rb1["pts_ppr"].mean()},
        {"role": "RB2, RB1 playing", **dict(zip(["games", "pct_15plus", "ppr_pg"],
            [(x := rb2.filter(~pl.col("lead_out"))).height, x["hit"].mean(), x["pts_ppr"].mean()]))},
        {"role": "RB2, RB1 out", **dict(zip(["games", "pct_15plus", "ppr_pg"],
            [(x := rb2.filter(pl.col("lead_out"))).height, x["hit"].mean(), x["pts_ppr"].mean()]))},
    ])

    # 2. Matched: each lead-out game vs. the missing RB1's own season 15+ rate
    rb1_season = rb1.group_by("player_id", "season").agg(
        rb1_games=pl.len(), rb1_rate=pl.col("hit").mean(), rb1_ppg=pl.col("pts_ppr").mean())
    out = (rb2.filter(pl.col("lead_out"))
           .join(rb1_season.rename({"player_id": "lead_id"}), on=["lead_id", "season"], how="inner")
           .filter(pl.col("rb1_games") >= 3))
    exp_rb1, act_rb2 = out["rb1_rate"].sum(), out["hit"].sum()

    by_season = (out.group_by("season").agg(
        lead_out_games=pl.len(),
        expected_rb1_15plus=pl.col("rb1_rate").sum().round(1),
        actual_rb2_15plus=pl.col("hit").sum(),
        rb1_expected_ppg=pl.col("rb1_ppg").mean().round(1),
        rb2_actual_ppg=pl.col("pts_ppr").mean().round(1),
    ).with_columns(rb2_share_of_rb1=(pl.col("actual_rb2_15plus") / pl.col("expected_rb1_15plus")).round(2))
     .sort("season"))

    # by how good the missing RB1 was
    tiers = (out.with_columns(tier=pl.when(pl.col("rb1_ppg") >= 18).then(pl.lit("Elite RB1 (18+ ppg)"))
                              .when(pl.col("rb1_ppg") >= 13).then(pl.lit("Solid RB1 (13-18 ppg)"))
                              .otherwise(pl.lit("Weak RB1 (<13 ppg)")))
             .group_by("tier").agg(
                 games=pl.len(), rb1_expected_rate=pl.col("rb1_rate").mean().round(3),
                 rb2_actual_rate=pl.col("hit").mean().round(3),
                 rb1_expected_ppg=pl.col("rb1_ppg").mean().round(1), rb2_actual_ppg=pl.col("pts_ppr").mean().round(1))
             .with_columns(rb2_share_of_rb1=(pl.col("rb2_actual_rate") / pl.col("rb1_expected_rate")).round(2))
             .sort("rb1_expected_ppg", descending=True))

    # did the RB2 take most of the work, or was it split?
    split = (out.with_columns(took=pl.when(pl.col("took_over")).then(pl.lit("RB2 led team in carries"))
                              .otherwise(pl.lit("Work split / RB3 led")))
             .group_by("took").agg(games=pl.len(), rb1_expected_rate=pl.col("rb1_rate").mean().round(3),
                                    rb2_actual_rate=pl.col("hit").mean().round(3), rb2_ppg=pl.col("pts_ppr").mean().round(1))
             .sort("took"))

    REPORTS.mkdir(exist_ok=True)
    by_season.write_csv(REPORTS / "rb2_vs_rb1_by_season.csv")
    tiers.write_csv(REPORTS / "rb2_vs_rb1_by_rb1_tier.csv")
    out.select("season", "week", "team", "opp", "player", "lead_rb", "pts_ppr", "hit", "rb1_ppg", "rb1_rate",
               "carries", "targets", "snap_share", "took_over").sort("season", "week") \
       .write_csv(REPORTS / "rb2_vs_rb1_lead_out_games.csv")

    # Chart: 15+ rate by role, plus matched expected-vs-actual
    fig, (a1, a2) = plt.subplots(1, 2, figsize=(13, 5.2), dpi=150, gridspec_kw={"width_ratios": [1.1, 1]})
    labels = roles["role"].to_list(); vals = (roles["pct_15plus"] * 100).to_list()
    bars = a1.barh(labels[::-1], vals[::-1], color=[BLUE, GREY, GREY][::-1], height=0.55)
    for b, v, n in zip(bars, vals[::-1], roles["games"].to_list()[::-1]):
        a1.text(v + 0.8, b.get_y() + b.get_height() / 2, f"{v:.0f}%  ({n:,} games)", va="center", fontsize=9, color=INK)
    a1.set_xlim(0, max(vals) * 1.45)
    a1.set_title(f"Share of games with {THRESH}+ PPR points", loc="left", fontsize=12, fontweight="bold", color=INK)
    t = tiers.sort("rb1_expected_ppg")
    y = np.arange(t.height)
    a2.barh(y + 0.18, t["rb1_expected_rate"] * 100, height=0.34, color=BLUE, label="RB1 expected (his own rate)")
    a2.barh(y - 0.18, t["rb2_actual_rate"] * 100, height=0.34, color=GREY, label="RB2 actual, filling in")
    for i, r in enumerate(t.rows(named=True)):
        a2.text(r["rb1_expected_rate"] * 100 + 0.8, i + 0.18, f"{r['rb1_expected_rate']*100:.0f}%", va="center", fontsize=9, color=INK)
        a2.text(r["rb2_actual_rate"] * 100 + 0.8, i - 0.18, f"{r['rb2_actual_rate']*100:.0f}%  ({r['games']} games)", va="center", fontsize=9, color=INK)
    a2.set_yticks(y, t["tier"].to_list())
    a2.set_xlim(0, t["rb1_expected_rate"].max() * 100 * 1.35)
    a2.legend(frameon=False, fontsize=9, loc="upper left", bbox_to_anchor=(0, -0.13), ncol=2)
    a2.set_title("When the RB1 sits: RB2's 15+ rate vs. the RB1's", loc="left", fontsize=12, fontweight="bold", color=INK)
    for ax in (a1, a2):
        ax.tick_params(colors=MUTED, length=0, labelsize=10)
        ax.grid(axis="x", color=GRID); ax.set_axisbelow(True)
        for s in ax.spines.values():
            s.set_visible(False)
        ax.set_xlabel(f"% of games with {THRESH}+ PPR points", color=MUTED, fontsize=9)
    fig.suptitle("RB2 breakout games vs. what the RB1 would be expected to produce, 2012–2026 regular season",
                 x=0.01, ha="left", fontsize=14, fontweight="bold", color=INK)
    fig.tight_layout(rect=(0, 0, 1, 0.93), w_pad=4)
    fig.savefig(REPORTS / "rb2_vs_rb1_15plus.png", facecolor="white")

    pl.Config.set_tbl_hide_dataframe_shape(True); pl.Config.set_tbl_width_chars(200); pl.Config.set_tbl_rows(20)
    print(roles.with_columns(pl.col("pct_15plus").round(3), pl.col("ppr_pg").round(1)))
    print(f"\nMatched lead-out games: {out.height}.  Expected RB1 15+ games {exp_rb1:.0f}  vs  actual RB2 15+ games {act_rb2}"
          f"  ({act_rb2 / exp_rb1:.0%} of the RB1's)")
    print(f"PPG: RB1 expected {out['rb1_ppg'].mean():.1f} vs RB2 actual {out['pts_ppr'].mean():.1f}")
    print("\nBy RB1 tier:"); print(tiers)
    print("\nBy workload:"); print(split)
    print("\nBy season:"); print(by_season)


if __name__ == "__main__":
    main()
