// Runs inside the Sideline page. window.__run(weeks) -> summary of mismatches.
window.__run = async (weeks, seasontype = 2) => {
  const API = 'https://site.api.espn.com/apis/site/v2/sports/football/nfl/';
  const T = window.SidelineTest, J = u => fetch(u).then(r => r.json());
  const out = {players:0, exact:0, within1:0, within3:0, big:[], crashes:[], odd:[], plays:0, built:0, byType:{}};
  const num = v => { const n = parseFloat(v); return isNaN(n) ? 0 : n; };
  for (const wk of weeks) {
    const sb = await J(API + `scoreboard?seasontype=${seasontype}&week=${wk}`);
    for (const ev of sb.events.filter(e => e.status.type.state === 'post')) {
      const s = await J(API + 'summary?event=' + ev.id);
      const plays = [], seen = new Set();
      for (const d of [...(s.drives?.previous || []), ...(s.drives?.current ? [s.drives.current] : [])]) for (const pl of d.plays || []) if (!seen.has(pl.id)) { seen.add(pl.id); plays.push(pl); }
      // box score points
      const box = {};
      for (const tm of s.boxscore?.players || []) for (const cat of tm.statistics || []) {
        const L = cat.labels || [];
        for (const a of cat.athletes || []) {
          const id = a.athlete.id, st = a.stats || [], g = k => num(st[L.indexOf(k)]);
          const b = box[id] ||= {name:a.athlete.displayName, first:a.athlete.firstName || a.athlete.displayName.split(' ')[0], last:a.athlete.lastName || a.athlete.displayName.split(' ').slice(1).join(' '), team:tm.team.id, pts:0, parts:{}};
          if (!b.first || !b.last) { const nm = a.athlete.displayName.split(' '); b.first = nm[0]; b.last = nm.slice(1).join(' '); }
          let v = 0;
          if (cat.name === 'passing') v = g('YDS') * .04 + g('TD') * 4 - g('INT') * 2;
          else if (cat.name === 'rushing') v = g('YDS') * .1 + g('TD') * 6;
          else if (cat.name === 'receiving') v = g('REC') + g('YDS') * .1 + g('TD') * 6;
          else if (cat.name === 'fumbles') v = -2 * g('LOST');
          else if (cat.name === 'kicking') { const fg = String(st[L.indexOf('FG')] || '0/0').split('/')[0], xp = String(st[L.indexOf('XP')] || '0/0').split('/')[0]; v = num(fg) * 3 + num(xp); }
          else continue;
          b.pts += v; b.parts[cat.name] = Math.round(v * 10) / 10;
        }
      }
      const lastKey = b => b.team + '|' + b.last.replace(/\s+(jr\.?|sr\.?|ii|iii|iv|v)$/i, '').toLowerCase(), cnt = {};
      for (const b of Object.values(box)) cnt[lastKey(b)] = (cnt[lastKey(b)] || 0) + 1;
      for (const [id, b] of Object.entries(box)) {
        const p = {name:b.name, first:b.first, last:b.last, loose:cnt[lastKey(b)] === 1 && Object.keys(b.parts).length > 0};
        let est = 0; const hits = [];
        for (const pl of plays) { if (pl.start?.team?.id && pl.start.team.id !== b.team && !/\b(?:punts|kicks) -?\d+ yards?\b/i.test(pl.text || '')) continue; const v = T.fantasy(pl, p, 1); if (v) { est += v; hits.push([v, pl.text]); } }
        est = Math.round(est * 10) / 10; const act = Math.round(b.pts * 10) / 10, d = Math.round((est - act) * 10) / 10;
        out.players++; if (d === 0) out.exact++; if (Math.abs(d) <= 1) out.within1++; if (Math.abs(d) <= 3) out.within3++;
        if (Math.abs(d) > 1) out.big.push({wk, game:ev.shortName, name:b.name, est, act, d, parts:b.parts});
      }
      // animation build over every play
      for (const pl of plays) {
        out.plays++;
        const ty = pl.type?.text || '?';
        out.byType[ty] = (out.byType[ty] || 0) + 1;
        if (!/^(Rush|Rushing Touchdown|Pass Reception|Passing Touchdown|Sack|Pass Interception Return|Interception Return Touchdown|Punt|Kickoff|Field Goal Good|Field Goal Missed|Fumble Recovery \(Own\)|Fumble Recovery \(Opponent\))$/.test(ty) || pl.start?.yardLine == null) continue;
        try {
          const r = T.Field.test(s, pl); out.built++;
          const pts = [...r.O, ...r.Dd].flatMap(p => p.kf.map(k => [k[1], k[2]])).concat([r.endXY]);
          if (pts.some(([x, y]) => !isFinite(x) || !isFinite(y))) out.odd.push({wk, ty, text:pl.text, why:'NaN'});
        } catch (e) { out.crashes.push({wk, ty, text:pl.text, err:e.message}); }
      }
    }
  }
  out.big.sort((a, b) => Math.abs(b.d) - Math.abs(a.d));
  return out;
};
