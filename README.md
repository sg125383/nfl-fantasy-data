# NFL Fantasy Data

NFL player data for the 2012–2026 seasons (the last 15), for building fantasy football projections.
All data comes from [nflverse](https://github.com/nflverse), which is free and open, via the `nflreadpy` package.

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
```

## Refresh the data

```powershell
python scripts/download_data.py          # re-download raw data (default: last 15 seasons)
python scripts/build_fantasy_tables.py   # rebuild the fantasy tables
```

Options: `--start 2010 --end 2026` changes the season range. `--only snap_counts injuries` downloads only the named datasets. `--pbp` adds play-by-play, which is large and is not committed to git.
During the season, run both scripts weekly to pick up new games.

## What's here

### `data/processed/`: start here
| File | Grain | Contents |
|---|---|---|
| `fantasy_weekly` | player × game (REG + POST) | Standard, half-PPR and PPR points; expected points; snap %; target, air-yards and carry share; WOPR; box-score stats. QB/RB/WR/TE/K only. |
| `fantasy_season` | player × season (REG only) | Season totals, points per game in each format, positional finish, and **`next_ppg_ppr` / `next_ppg_half` / `next_games`**, the following season's results, ready to use as training targets. |

| `backup_rb_games` | backup RB × game (REG + POST) | Every game by an RB who wasn't his team's lead back entering the game. The lead back is the team's RB with the most carries over its previous 3 games. Includes `backup_rank` (2 = RB2), `lead_out` (lead back didn't play), `took_over` (backup led the team's RBs in carries), fantasy points in all three scoring formats, expected points, usage and explosive plays. Built by `scripts/build_backup_rb.py`. |

| `backup_trust` | backup RB × team × season | The **Backup Trust Score**: expected carries (`bts_carries`), an index where 100 = a typical RB1 workload (`bts_index`), and expected PPR (`bts_ppr`) if the RB1 sits. Also includes the inputs: `trust_ratio`, `gl_trust_ratio`, `backup_carry_share`, and the team's rushing volume and efficiency indexes. Built by `scripts/backup_trust.py`. |

| `rb_predictions_2010_2026` | RB × game | The production RB model's out-of-sample prediction for every RB game since 2010, where each season was predicted only from earlier seasons. Includes actual points, predicted points and residual. Built by `scripts/rb_history_predictions.py`. |

Each table is provided as both `.parquet` and `.csv`. The CSV opens in Excel.

### `data/raw/`: the nflverse source tables
| Dataset | Seasons | Notes |
|---|---|---|
| `player_stats_week`, `player_stats_season_reg` | 2012– | Box scores for every position, including IDP and kickers |
| `snap_counts` | 2013– | Keyed by `pfr_player_id`; map it to `gsis_id` with `players` |
| `ff_opportunity_weekly` | 2012– | Expected fantasy points model: volume vs. efficiency |
| `nextgen_{passing,rushing,receiving}` | 2016– | NFL Next Gen Stats tracking metrics |
| `pfr_adv_{pass,rush,rec}_week` | 2018– | PFR advanced stats: drops, broken tackles, yards before/after contact |
| `rosters`, `rosters_weekly` | 2012– | Weekly rosters are missing 2018, because the upstream file doesn't parse; use `rosters` for that season |
| `depth_charts` | 2012–2024 | nflverse changed this feed's format in 2025 |
| `injuries` | 2012– | Weekly injury reports and practice participation |
| `schedules` | 2012– | Game results, Vegas lines, totals, weather and stadium |
| `team_stats_week` | 2012– | Team-level weekly stats, for team context such as pace and pass rate |
| `players` | all | Player bios plus ID crosswalk (gsis, pfr, espn, pff, …) |
| `ff_playerids` | all | Maps players to IDs on fantasy platforms (Sleeper, ESPN, Yahoo, MFL, …) |
| `draft_picks`, `combine`, `teams` | all | Rookie modeling inputs and team metadata |

The main join key is `player_id`, the NFL GSIS id such as `00-0034857`, together with `game_id` or `season`/`week`.

## Scoring

Scoring settings are in `SCORING` at the top of `scripts/build_fantasy_tables.py`. The defaults are:
4-point passing TDs, 0.04 points per passing yard, −2 per interception, 0.1 points per rushing or receiving yard, 6-point TDs, −2 per fumble lost and 2-point conversions worth 2. Kickers get 3/4/5 points by field-goal distance.
PPR points match nflverse's `fantasy_points_ppr` except where a player scored a fumble-recovery TD. Those TDs count here, as they do on most fantasy platforms.

## Example

```python
import polars as pl
s = pl.read_parquet("data/processed/fantasy_season.parquet")
# How well does this year's PPG predict next year's, by position?
print(s.filter(pl.col("games") >= 8, pl.col("next_games") >= 8)
        .group_by("position")
        .agg(pl.corr("ppg_ppr", "next_ppg_ppr").alias("r")))
```

## Start/sit model and lineup optimizer

```powershell
python scripts/download_data.py --start 2026 --end 2026   # refresh this season (keeps older seasons)
python scripts/download_data.py --start 2018 --only pbp   # play-by-play, used for explosive plays
python scripts/start_sit_model.py --position RB --players "Chuba Hubbard" "Kenneth Walker III" --from-week 14
python scripts/start_sit_model.py --position WR --players "Zay Flowers" "Rashee Rice"
python scripts/optimize_lineup.py --roster "Chase Brown" "Zay Flowers" "Tyler Warren" --slots RB=2 WR=2 TE=1 FLEX=1
```

`scripts/start_sit_model.py` uses a regression, fitted separately for RBs, WRs and TEs, to project each player's PPR points for every remaining week.
`scripts/optimize_lineup.py` then picks the highest-projected lineup each week for your roster's slots.
`scripts/waiver_targets.py` projects every RB, WR and TE rostered in under 50% of ESPN and Yahoo leagues (from FantasyPros) and reports, week by week, which ones would make your lineup and which have rising usage.
Refresh roster percentages first with `python scripts/download_data.py --only ff_rankings_week ff_playerids`.
It uses recent form, carry, target and snap share, yards per carry, yards per catch, yards after contact, yards per game, expected TDs and explosive plays. An explosive play is a single play worth more than 3 PPR points.
It also uses the opponent's defense against RBs, team scoring, home or away, and the player's history against that opponent.
Results are saved to `reports/`. The script's docstring describes how well the model performed on games it hadn't seen.
