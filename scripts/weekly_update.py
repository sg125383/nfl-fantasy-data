"""Weekly refresh: download the latest data, apply injury news, rerun every model and
rebuild reports/lineup_calendar.html (Lineup, Waiver targets and Trusted backups tabs).

Reads config/league.json (roster, lineup slots, settings). Run it after injury reports:
    python scripts/weekly_update.py            # full refresh
    python scripts/weekly_update.py --no-download   # reuse data already on disk

Injury rules for the upcoming week (only when that week's report is out):
  Out / Doubtful        -> no projection that week
  Injured reserve       -> no projection for the rest of the season
  Questionable          -> projected as normal, flagged
  RB1 of one of your backups ruled out -> that backup is projected as the fill-in
                           (Backup Trust Score PPR, if higher than his normal projection)
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

import polars as pl

sys.path.insert(0, str(Path(__file__).resolve().parent))
import start_sit_model as m  # noqa: E402
from optimize_lineup import optimize  # noqa: E402
from waiver_targets import usage_trend, waiver_pool  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
RAW, PROC, REPORTS = ROOT / "data" / "raw", ROOT / "data" / "processed", ROOT / "reports"
TEMPLATE = REPORTS / "templates" / "lineup_calendar.template.html"
OUT_STATUSES = {"Out", "Doubtful"}
SEASON_DATA = ["player_stats_week", "player_stats_season_reg", "snap_counts", "ff_opportunity_weekly",
               "pfr_adv_rush_week", "pfr_adv_rec_week", "rosters", "rosters_weekly", "injuries",
               "schedules", "team_stats_week"]


def run(script: str, *args: str) -> None:
    subprocess.run([sys.executable, str(ROOT / "scripts" / script), *args], check=True)


def refresh(season: int) -> None:
    s = str(season)
    run("download_data.py", "--start", s, "--end", s, "--only", *SEASON_DATA)
    pbp_start = s if (RAW / "pbp.parquet").exists() else str(m.START)  # history back to 2007
    run("download_data.py", "--start", pbp_start, "--end", s, "--only", "pbp")
    run("download_data.py", "--only", "players", "ff_playerids", "ff_rankings_week")


def week_label(days: list[dt.date]) -> str:
    a, b = min(days), max(days)
    if a == b:
        return f"{a:%b} {a.day}"
    return f"{a:%b} {a.day}–{b.day}" if a.month == b.month else f"{a:%b} {a.day}–{b:%b} {b.day}"


def now_label() -> str:
    try:
        from zoneinfo import ZoneInfo
        t = dt.datetime.now(ZoneInfo("America/Chicago"))
        return f"{t:%a %b} {t.day}, {t.hour % 12 or 12}:{t:%M}{'am' if t.hour < 12 else 'pm'} CT"
    except Exception:  # no tz database available
        t = dt.datetime.now(dt.timezone.utc)
        return f"{t:%a %b} {t.day}, {t:%H:%M} UTC"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-download", action="store_true")
    args = ap.parse_args()
    cfg = json.loads((ROOT / "config" / "league.json").read_text())
    S = cfg["season"]

    if not args.no_download:
        refresh(S)
    run("build_fantasy_tables.py")
    run("backup_trust.py")

    # ---- which week is next
    sch = pl.read_parquet(RAW / "schedules.parquet").filter(pl.col("season") == S, pl.col("game_type") == "REG")
    unplayed = sch.filter(pl.col("home_score").is_null())
    if unplayed.is_empty():
        print(f"{S} regular season is over; nothing to update.")
        return
    week = int(unplayed["week"].min())
    weeks = sorted(sch.filter(pl.col("week") >= week)["week"].unique().to_list())
    week_rows = [[w, week_label([dt.date.fromisoformat(d) for d in sch.filter(pl.col("week") == w)["gameday"].to_list()])]
                 for w in weeks]
    played_games = set(sch.filter(pl.col("week") == week, pl.col("home_score").is_not_null())["game_id"].to_list())
    stats = pl.read_parquet(RAW / "player_stats_week.parquet").filter(pl.col("season") == S)
    stats_through = int(stats["week"].max())
    actual = {(r["player_id"], r["week"]): r["fantasy_points_ppr"]
              for r in stats.filter(pl.col("week") == week).select("player_id", "week", "fantasy_points_ppr").rows(named=True)}
    game_of = {}
    for r in sch.filter(pl.col("week") == week).rows(named=True):
        for t in (r["home_team"], r["away_team"]):
            game_of[m.TEAM_FIX.get(t, t)] = r["game_id"]

    # ---- injury report for the upcoming week (or the latest one, without applying it)
    inj_all = pl.read_parquet(RAW / "injuries.parquet").filter(pl.col("season") == S)
    inj_week = week if (inj_all["week"] == week).any() else int(inj_all.filter(pl.col("week") <= week)["week"].max())
    inj = (inj_all.filter(pl.col("week") == inj_week)
           .select(pl.col("gsis_id").alias("player_id"), "report_status", "report_primary_injury", "practice_status")
           .unique("player_id"))
    inj_map = {r["player_id"]: r for r in inj.rows(named=True)}
    rw = pl.read_parquet(RAW / "rosters_weekly.parquet").filter(pl.col("season") == S)
    rw = rw.filter(pl.col("week") == rw["week"].max()).select(pl.col("gsis_id").alias("player_id"), "status").unique("player_id")
    nfl_status = dict(rw.rows())
    current_report = inj_week == week

    def status_of(pid: str) -> tuple[str | None, str | None]:
        """-> (effect, text). effect in {'ir', 'out', 'q', None}"""
        if nfl_status.get(pid) == "RES":
            return "ir", "Injured reserve"
        i = inj_map.get(pid)
        if not i or not i["report_status"]:
            return None, None
        txt = f"{i['report_status']} ({i['report_primary_injury'] or 'injury'})"
        if not current_report:
            return None, f"Week {inj_week}: {txt}"
        if i["report_status"] in OUT_STATUSES:
            return "out", txt
        if i["report_status"] == "Questionable":
            return "q", txt
        return None, txt

    # ---- projections: your roster + waiver pool, one model per position
    roster = cfg["roster"]
    all_names = [n for v in roster.values() for n in v]
    pool = waiver_pool(cfg["waiver_max_rostered_pct"], all_names)
    tg = m.team_games()
    # Vacated carries for the RB model: a team's RB1 ruled out this week (or on IR for every week)
    bt0 = pl.read_parquet(PROC / "backup_trust.parquet").filter(pl.col("season") == S)
    vacated = {}
    for team, rb1_id, share in bt0.select("team", "rb1_id", "rb1_share").unique().rows():
        e1, _ = status_of(rb1_id)
        if e1 == "out":
            vacated[(team, week)] = share or 0.0
        elif e1 == "ir":
            vacated.update({(team, w): share or 0.0 for w in weeks})
    if vacated:
        print("RB1s out -> vacated carry share:", {k: round(v, 2) for k, v in vacated.items()})
    proj_all, mae, roster_ids, waiver_info, universe_info = [], {}, {}, [], []
    for pos in ["RB", "WR", "TE"]:
        g = m.position_games(pos)
        latest = (g.sort("season", "week").group_by("player_display_name", maintain_order=True)
                  .agg(pl.col("player_id").last()))
        ids = dict(latest.rows())
        missing = [n for n in roster.get(pos, []) if n not in ids]
        if missing:
            raise SystemExit(f"Roster names not found as {pos}s: {missing}. Check spelling in config/league.json.")
        mine = [ids[n] for n in roster.get(pos, [])]
        roster_ids.update({ids[n]: pos for n in roster.get(pos, [])})
        trend = usage_trend(g, S)
        cand = (pool.filter(pl.col("pos") == pos).join(trend, on="player_id")
                .filter(pl.col("last_week") >= week - 3, ~pl.col("player_id").is_in(mine)))
        waiver_info.append(cand.with_columns(pos=pl.lit(pos)))
        # app universe: everyone at this position who played in the last 4 weeks, plus your roster
        active = trend.filter(pl.col("last_week") >= week - 4)["player_id"].to_list()
        uni = list(dict.fromkeys(mine + cand["player_id"].to_list() + active))
        proj, mae[pos] = m.fit_and_project(pos, uni, S, week, g, tg, vacated if pos == "RB" else None)
        proj_all.append(proj.with_columns(pos=pl.lit(pos)))
        recs = (g.sort("player_id", "season", "week")
                .with_columns(r=m.ewm(pl.col("receptions"), m.HL_PLAYER, "player_id", False))
                .group_by("player_id").agg(rec_pg=pl.col("r").last()))
        universe_info.append(trend.filter(pl.col("player_id").is_in(uni)).join(recs, on="player_id", how="left")
                             .with_columns(pos=pl.lit(pos)).select("player_id", "pos", "rec_pg", "xfp_last3", "xfp_rise"))
    proj = pl.concat(proj_all, how="diagonal_relaxed")
    waiver_info = pl.concat(waiver_info, how="diagonal_relaxed")

    # ---- backup trust: fill-ins and the trusted-backup list
    bt = pl.read_parquet(PROC / "backup_trust.parquet").filter(pl.col("season") == S)

    def cells(pid: str, effect: str | None, fill: dict | None) -> list:
        out = []
        for r in proj.filter(pl.col("player_id") == pid).sort("week").rows(named=True):
            if r["opp"] == "BYE":
                out.append(None)
                continue
            first = r["week"] == week
            if effect == "ir" or (effect == "out" and first):
                out.append({"kind": "out", "tag": "IR" if effect == "ir" else "Ruled out"})
                continue
            pts, tag = float(r["proj"]), None
            if fill and (fill["all_weeks"] or first) and fill["ppr"] > pts:
                last = [w for w in fill["rb1"].split(" ") if w not in ("Jr.", "Sr.", "II", "III", "IV")][-1]
                pts, tag = fill["ppr"], f"Fill-in for {last}"
            if effect == "q" and first:
                tag = "Questionable"
            gid = game_of.get(r["team"])
            played = first and gid in played_games
            out.append({"kind": "game", "opp": r["opp"], "home": int(r["home"]), "date": r["gameday"],
                        "pts": round(pts, 1), "tag": tag, "played": played,
                        "actual": actual.get((pid, week)) if played else None})
        return out

    def fill_for(pid: str, pos: str) -> tuple[dict | None, str | None]:
        """If this RB's team RB1 is ruled out / on IR, project him as the fill-in."""
        b = bt.filter(pl.col("player_id") == pid)
        if pos != "RB" or not b.height:
            return None, None
        b = b.row(0, named=True)
        e1, t1 = status_of(b["rb1_id"])
        if e1 not in ("out", "ir"):
            return None, None
        return ({"ppr": round(b["bts_ppr"], 1), "rb1": b["rb1"], "all_weeks": e1 == "ir"},
                f"{b['rb1']} {t1.lower() if t1 else 'out'}: projected as the fill-in "
                f"(about {b['bts_carries']:.0f} carries, {b['bts_ppr']:.1f} PPR)")

    players = []
    for pos in ["RB", "WR", "TE"]:
        for name in roster.get(pos, []):
            pid = proj.filter(pl.col("player") == name)["player_id"]
            if not len(pid):
                continue
            pid = pid[0]
            effect, text = status_of(pid)
            fill, fill_text = fill_for(pid, pos)
            team = proj.filter(pl.col("player_id") == pid)["team"][0]
            note = {"ir": "Injured reserve", "out": text, "q": text}.get(effect) if effect else None
            players.append({"id": pid, "player": name, "pos": pos, "team": team, "note": note, "status_text": text,
                            "fill_in": fill_text, "weeks": cells(pid, effect, fill)})

    waivers = []
    for r in waiver_info.rows(named=True):
        effect, text = status_of(r["player_id"])
        if effect == "ir":
            continue
        w = cells(r["player_id"], effect, None)
        if max((c["pts"] for c in w if c and c["kind"] == "game"), default=0) < 7:
            continue
        name = proj.filter(pl.col("player_id") == r["player_id"])["player"][0]
        team = proj.filter(pl.col("player_id") == r["player_id"])["team"][0]
        waivers.append({"player": name, "pos": r["pos"], "team": team, "owned": round(r["owned"], 1),
                        "xfp_last3": round(r["xfp_last3"] or 0, 1), "xfp_rise": r["xfp_rise"], "injury": text, "weeks": w})

    ids_fp = (pl.read_parquet(RAW / "ff_playerids.parquet")
              .select(pl.col("fantasypros_id").cast(pl.Utf8), pl.col("gsis_id").alias("player_id")).drop_nulls().unique("fantasypros_id"))
    rk = pl.read_parquet(RAW / "ff_rankings_week.parquet")
    ros = dict(rk.select(pl.col("fantasypros_id").cast(pl.Utf8), "player_owned_avg").join(ids_fp, on="fantasypros_id")
               .unique("player_id").select("player_id", "player_owned_avg").rows())

    # ---- expert consensus (FantasyPros weekly PPR rankings + projected points) for the upcoming week.
    # The snapshot can lag (e.g. early in the week it still holds last week's rankings), so check which
    # week its game kickoffs belong to and only use it if that's the upcoming week.
    ko = rk.filter(pl.col("pos").is_in(["RB", "WR", "TE"]))["player_game_kickoff_ts"].drop_nulls()
    snap_week = None
    if len(ko):
        kday = dt.datetime.fromtimestamp(float(ko.median()), dt.timezone.utc).date()
        for w_, lo_, hi_ in sch.group_by("week").agg(lo=pl.col("gameday").min(), hi=pl.col("gameday").max()).rows():
            if dt.date.fromisoformat(lo_) <= kday <= dt.date.fromisoformat(hi_) + dt.timedelta(days=1):
                snap_week = int(w_)
    experts_ok = snap_week == week
    if not experts_ok:
        print(f"Expert rankings are for week {snap_week}, not week {week}; Experts tab will wait for the next refresh")
    exr = (rk.filter(pl.col("pos").is_in(["RB", "WR", "TE"]), pl.lit(experts_ok))
           .select(pl.col("fantasypros_id").cast(pl.Utf8), "pos_rank", "ecr", "best", "worst", "start_sit_grade",
                   "r2p_pts", "tag").join(ids_fp, on="fantasypros_id").unique("player_id"))
    ex_map = {r["player_id"]: {"rank": r["pos_rank"], "ecr": round(r["ecr"], 1), "best": r["best"], "worst": r["worst"],
                               "proj": r["r2p_pts"], "grade": r["start_sit_grade"], "tag": r["tag"]}
              for r in exr.rows(named=True)}
    for p in players:
        p["ex"] = ex_map.get(p["id"])
    cur = (proj.filter(pl.col("week") == week, pl.col("opp") != "BYE")
           .select("player_id", "player", "team", "opp", "home", "pos", "proj").unique("player_id"))
    dis = []
    for r in cur.rows(named=True):
        e = ex_map.get(r["player_id"])
        if not e or e["proj"] is None or status_of(r["player_id"])[0] in ("out", "ir"):
            continue
        rank_n = int("".join(ch for ch in (e["rank"] or "") if ch.isdigit()) or 999)
        if rank_n > (24 if r["pos"] == "TE" else 48) and r["proj"] < 10:
            continue  # only fantasy-relevant players
        dis.append({"player": r["player"], "pos": r["pos"], "team": r["team"], "opp": r["opp"], "home": int(r["home"]),
                    "rank": e["rank"], "ours": round(float(r["proj"]), 1), "theirs": e["proj"],
                    "gap": round(float(r["proj"]) - e["proj"], 1)})
    dis.sort(key=lambda x: x["gap"])
    experts = {"available": experts_ok, "snapshot_week": snap_week, "date": rk["scrape_date"][0], "week": week,
               "model_higher": dis[::-1][:8], "experts_higher": dis[:8]}
    backups = []
    for r in (bt.filter(pl.col("backup_rank") == 2, pl.col("bts_index") > cfg["backup_trust_min_index"])
              .sort("bts_index", descending=True).rows(named=True)):
        effect, text = status_of(r["player_id"])
        st = nfl_status.get(r["player_id"])
        active = st == "ACT" and effect not in ("out", "ir")
        label = "Active" if active else ("Injured reserve" if st == "RES" else (text or f"Not active ({st})"))
        backups.append({"player": r["player"], "team": r["team"], "rb1": r["rb1"], "idx": round(r["bts_index"], 1),
                        "car": round(r["bts_carries"], 1), "ppr": round(r["bts_ppr"], 1),
                        "now": round((r["share_with"] or 0) * r["rush_att_pg"], 1),
                        "bcs": round(r["backup_carry_share"] or 0, 3),
                        "ros": None if ros.get(r["player_id"]) is None else round(ros[r["player_id"]], 1),
                        "active": active, "status": label})

    slots = {k: v for k, v in cfg["slots"].items() if k != "FLEX"}
    data = {
        "meta": {"season": S, "week": week, "updated": now_label(), "injury_week": inj_week, "stats_through": stats_through,
                 "roster_pct_date": rk["scrape_date"][0], "playoffs": cfg["playoff_weeks"], "slots": slots,
                 "flex": cfg["slots"].get("FLEX", 0), "flex_positions": cfg["flex_positions"], "scoring": cfg["scoring"],
                 "waiver_max": cfg["waiver_max_rostered_pct"], "bk_min": cfg["backup_trust_min_index"],
                 "mae": {k: round(v, 2) for k, v in mae.items() if v == v}},
        "weeks": week_rows, "players": players, "waivers": waivers, "backups": backups, "experts": experts,
    }
    blob = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
    html = TEMPLATE.read_text(encoding="utf-8")
    assert "/*DATA*/{}" in html
    (REPORTS / "lineup_calendar.html").write_text(html.replace("/*DATA*/{}", blob), encoding="utf-8", newline="\n")
    (REPORTS / "lineup_data_latest.json").write_text(json.dumps(data, indent=1), encoding="utf-8")

    # ---- customizable app dataset: every recently active RB/WR/TE + all trusted backups
    def compact(c):  # keep players.json small
        if c is None:
            return None
        if c["kind"] == "out":
            return ["out", c["tag"]]
        return [c["opp"], c["home"], c["date"], c["pts"], c["tag"], int(c["played"]), c["actual"]]

    uni = pl.concat(universe_info, how="diagonal_relaxed").unique("player_id")
    names = dict(proj.select("player_id", "player").unique("player_id").rows())
    teams = dict(proj.select("player_id", "team").unique("player_id").rows())
    app_players = []
    for r in uni.rows(named=True):
        pid, pos = r["player_id"], r["pos"]
        effect, text = status_of(pid)
        fill, fill_text = fill_for(pid, pos)
        w = cells(pid, effect, fill)
        if not w:
            continue
        app_players.append({"id": pid, "n": names[pid], "p": pos, "t": teams[pid],
                            "o": None if ros.get(pid) is None else round(ros[pid], 1),
                            "r": round(r["rec_pg"] or 0, 2), "x3": round(r["xfp_last3"] or 0, 1),
                            "xr": r["xfp_rise"], "s": text, "f": fill_text, "ir": effect == "ir",
                            "w": [compact(c) for c in w],
                            "ex": (lambda e: [e["rank"], e["ecr"], e["best"], e["worst"], e["proj"], e["grade"], e["tag"]]
                                   if e else None)(ex_map.get(pid))})
    app_backups = []
    for r in (bt.filter(pl.col("bts_index") >= 50, pl.col("games_with_rb1") >= 2)
              .sort("bts_index", descending=True).rows(named=True)):
        effect, text = status_of(r["player_id"])
        st = nfl_status.get(r["player_id"])
        active = st == "ACT" and effect not in ("out", "ir")
        app_backups.append({"id": r["player_id"], "n": r["player"], "t": r["team"], "rb1": r["rb1"], "rb1_id": r["rb1_id"],
                            "rank": r["backup_rank"], "idx": round(r["bts_index"], 1), "car": round(r["bts_carries"], 1),
                            "ppr": round(r["bts_ppr"], 1), "now": round((r["share_with"] or 0) * r["rush_att_pg"], 1),
                            "bcs": round(r["backup_carry_share"] or 0, 3),
                            "o": None if ros.get(r["player_id"]) is None else round(ros[r["player_id"]], 1),
                            "active": active,
                            "status": "Active" if active else ("Injured reserve" if st == "RES" else (text or f"Not active ({st})"))})
    app = {"meta": {**data["meta"], "weeks": week_rows}, "players": app_players, "backups": app_backups,
           "experts": experts}
    (REPORTS / "app").mkdir(exist_ok=True)
    (REPORTS / "app" / "players.json").write_text(json.dumps(app, separators=(",", ":")), encoding="utf-8")
    print(f"wrote reports/app/players.json ({len(app_players)} players, {len(app_backups)} backups)")

    # ---- console summary (also the basis for the commit message)
    cur = pl.DataFrame([{"player": p["player"], "pos": p["pos"], "week": week,
                         "proj": (p["weeks"][0] or {}).get("pts")} for p in players])
    lineup = optimize(cur, cfg["slots"])
    print(f"\nWeek {week} ({week_rows[0][1]}), injury report week {inj_week}{'' if current_report else ' (current report not out yet)'}")
    for slot, name, pts in lineup:
        print(f"  {slot:<5}{name:<22}{pts:5.1f}")
    for p in players:
        if p["status_text"] or p["fill_in"]:
            print(f"  ! {p['player']}: {p['fill_in'] or p['status_text']}")
    avail = [b for b in backups if b["active"] and b["ros"] is not None and b["ros"] < cfg["waiver_max_rostered_pct"]
             and b["player"] not in all_names]
    print(f"Waiver pool {len(waivers)} players; trusted backups {sum(b['active'] for b in backups)} active, "
          f"{len(avail)} likely on waivers: {', '.join(b['player'] for b in avail)}")
    print("wrote reports/lineup_calendar.html")


if __name__ == "__main__":
    main()
