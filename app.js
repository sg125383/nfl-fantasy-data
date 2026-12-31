// Sideline: a live NFL feed of only the players and teams you follow.
//
// How a refresh flows through this file:
//   refresh()    fetches ESPN's scoreboard, then the play-by-play of each game that matters
//   buildItems() turns those plays into feed items and adds up fantasy points
//   render()     draws the game strip, the feed and the starters card
//   Field        draws and animates one play (or a replay) on the SVG field
//
// Everything runs in the browser. Follows and settings live in localStorage under "sl.*".
{
const API = 'https://site.api.espn.com/apis/site/v2/sports/football/nfl/';
const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const safeUrl = u => /^https:\/\//.test(u || '') ? u : '';
// Team logo that swaps to ESPN's dark-background version in the dark theme.
const logoImg = (cls, url) => { const u = safeUrl(url), d = u.replace('/nfl/500/', '/nfl/500-dark/'); return `<picture>${d !== u ? `<source media="(prefers-color-scheme:dark)" srcset="${esc(d)}">` : ''}<img class="${cls}" alt="" src="${esc(u)}"></picture>`; };
// A player's picture, or a plain silhouette when ESPN has none or it fails to load.
const NO_FACE = 'data:image/svg+xml,' + encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48"><g fill="#8b968f"><circle cx="24" cy="18" r="9"/><path d="M6 48c0-11 8-18 18-18s18 7 18 18z"/></g></svg>');
const faceUrl = p => safeUrl(p?.face) || NO_FACE;
addEventListener('error', e => { const i = e.target; if (i.tagName === 'IMG' && i.matches('.av:not(.team),.face:not(.def)') && i.src !== NO_FACE) i.src = NO_FACE; }, true);
// Only touch the page when the content changed, so the 3-second refresh doesn't stutter a moving play.
const put = (id, html) => { const e = $(id); if (e._html !== html) { e._html = html; e.innerHTML = html; } };
const load = (k, d) => { try { const v = JSON.parse(localStorage.getItem(k)); return v ?? d; } catch { return d; } };
const save = (k, v) => { try { localStorage.setItem(k, JSON.stringify(v)); } catch {} };
const getJSON = async url => { const r = await fetch(url, {cache:'no-store'}); if (!r.ok) throw new Error(r.status + ' from ESPN'); return r.json(); };

const S = {
  teams: load('sl.teams', []),       // [{id,abbr,name,logo}]
  players: load('sl.players', []),   // [{id,name,first,last,teamId,teamAbbr,pos,face}]
  starters: load('sl.starters', []), // [{id,slot,proj}] your fantasy lineup, from the Lineup Planner or starred here
  defs: load('sl.defs', []),         // [{id,abbr,name,logo}] fantasy defenses (D/ST): points only, never in the play-by-play
  startWk: load('sl.startWk', null), // week number the imported lineup is for
  league: load('sl.league', null),  // {id,team,season} linked ESPN fantasy team
  synced: load('sl.synced', {players:[], defs:[]}), // follows that came from that team, so dropped players can be removed
  match: load('sl.league', null) ? load('sl.match', null) : null, // this week's fantasy matchup, from readLeague()
  matchErr: '',
  allEvents: [], nflWeek: null, // every game this week, followed or not
  fmt: load('sl.fmt', '1'),          // points per catch: '1' PPR, '0.5' half, '0' standard
  view: load('sl.view', 'mine'),     // 'mine' = your follows, 'prime' = every play of the night games
  filter: 'all',
  game: null,       // selected game id or null
  week: null,       // {type,week} or null for current
  events: [],
  summaries: {},    // id -> summary
  seen: new Set(),  // play ids already drawn, so only new ones flash
  first: true,      // first draw: nothing flashes
  limit: 150,       // plays shown before "Show more"
};
$('fmt').value = S.fmt;

// ---------- team + roster index for search ----------
const TEAM_IDS = [...Array(30)].map((_, i) => String(i + 1)).concat(['33', '34']);
let teamList = [], squadIdx = [], rosterIdx = null,   // squadIdx: practice squads, only to look up players called up for a game
    rosterLoading = null;
// ESPN's /teams list blocks browser requests, but each team's roster is open, so one pass builds both lists.
async function loadIndex() {
  if (rosterIdx) return;
  if (rosterLoading) return rosterLoading;
  rosterLoading = (async () => {
    const cached = load('sl.index', null);
    if (cached && cached.v === 3 && Date.now() - cached.t < 12 * 3600e3 && cached.teams?.length) { teamList = cached.teams; squadIdx = cached.squad || []; rosterIdx = cached.list; return; }
    const teams = [], out = [], squad = [];
    await Promise.all(TEAM_IDS.map(async id => {
      try {
        const j = await getJSON(API + 'teams/' + id + '/roster');
        const t = {id:j.team.id, abbr:j.team.abbreviation, name:j.team.displayName, logo:j.team.logo || ''};
        teams.push(t);
        for (const g of j.athletes || []) {
          for (const a of g.items || []) (g.position === 'practiceSquad' ? squad : out).push({id:a.id, name:a.displayName, first:a.firstName || '', last:a.lastName || '', pos:a.position?.abbreviation || '', teamId:t.id, teamAbbr:t.abbr, face:a.headshot?.href || '', num:a.jersey || ''});
        }
      } catch {}
    }));
    if (!teams.length) { rosterLoading = null; throw new Error('team rosters did not load'); }
    teams.sort((a, b) => a.name.localeCompare(b.name));
    teamList = teams; squadIdx = squad; rosterIdx = out;
    if (teams.length === 32) save('sl.index', {v:3, t:Date.now(), teams, list:out, squad});
  })();
  return rosterLoading;
}
const POS_RANK = {QB:0,RB:1,WR:2,TE:3,PK:4,K:4};

async function search(q) {
  q = q.trim().toLowerCase();
  const ul = $('results');
  if (q.length < 2) { ul.innerHTML = ''; $('qhint').hidden = false; return; }
  $('qhint').hidden = true;
  if (!rosterIdx) ul.innerHTML = '<li class="hint">Loading every NFL roster (first search only)…</li>';
  await loadIndex();
  if ($('q').value.trim().toLowerCase() !== q) return;
  const teams = teamList.filter(t => (t.name + ' ' + t.abbr).toLowerCase().includes(q)).slice(0, 4);
  const ppl = rosterIdx.filter(p => p.name.toLowerCase().includes(q))
    .sort((a, b) => (POS_RANK[a.pos] ?? 9) - (POS_RANK[b.pos] ?? 9)).slice(0, 12);
  ul.innerHTML = teams.map(rowTeam).join('') + ppl.map(rowPlayer).join('') + (teams.length + ppl.length ? '' : '<li class="hint">No match.</li>');
}
const rowTeam = t => `<li><button data-add-team="${esc(t.id)}">${logoImg('logo', t.logo)}<span><b>${esc(t.name)}</b><br><small class="hint">Team · every play</small></span></button></li><li><button data-add-def="${esc(t.id)}">${logoImg('logo', t.logo)}<span><b>${esc(t.abbr)} D/ST</b><br><small class="hint">Fantasy defense · points only, not in the plays</small></span></button></li>`;
const rowPlayer = p => `<li><button data-add-player="${esc(p.id)}"><img class="face" alt="" src="${esc(faceUrl(p))}"><span><b>${esc(p.name)}</b><br><small class="hint">${esc(p.pos)} · ${esc(p.teamAbbr)}</small></span></button></li>`;

let qTimer;
$('q').addEventListener('input', e => { clearTimeout(qTimer); qTimer = setTimeout(() => search(e.target.value).catch(e => { $('results').innerHTML = '<li class="hint">Search failed: ' + esc(e.message) + '. Try again.</li>'; }), 200); });
$('results').addEventListener('click', async e => {
  const b = e.target.closest('button'); if (!b) return;
  if (b.dataset.addTeam) {
    const t = teamList.find(x => x.id === b.dataset.addTeam);
    if (t && !S.teams.some(x => x.id === t.id)) S.teams.push(t);
  } else if (b.dataset.addDef) {
    const t = teamList.find(x => x.id === b.dataset.addDef);
    if (t && !S.defs.some(x => x.id === t.id)) S.defs.push(t);
  } else if (b.dataset.addPlayer) {
    const p = rosterIdx.find(x => x.id === b.dataset.addPlayer);
    if (p && !S.players.some(x => x.id === p.id)) S.players.push(p);
  }
  persist(); $('q').value = ''; $('results').innerHTML = ''; $('qhint').hidden = false;
  refresh(true);
});
function persist() { save('sl.defs', S.defs); save('sl.teams', S.teams); save('sl.players', S.players); S.starters = S.starters.filter(x => S.players.some(p => p.id === x.id)); save('sl.starters', S.starters); save('sl.startWk', S.startWk); }
$('sheet').addEventListener('click', e => {
  const st = e.target.closest('[data-star]');
  if (st) { const id = st.dataset.star; S.starters = S.starters.some(x => x.id === id) ? S.starters.filter(x => x.id !== id) : [...S.starters, {id, slot:'', proj:null}]; persist(); render(); return; }
  const b = e.target.closest('[data-rm]'); if (!b) return;
  const [kind, id] = b.dataset.rm.split(':');
  S[kind] = S[kind].filter(x => x.id !== id); persist(); render();
  refresh(true);
});

// ---------- name matching + fantasy points ----------
// Play text names players like "J.Jefferson", with no ids, so points come from reading the sentence.
// nameRe() matches the short form, fullRe() the full name, and fantasy() scores one play for one player.
const SUFFIX = /\s+(jr\.?|sr\.?|ii|iii|iv|v)$/i;
const reEsc = s => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
function nameRe(p) {
  const last = (p.last || p.name.split(' ').slice(1).join(' ')).replace(SUFFIX, '').trim();
  // ESPN writes "B.Robinson", or "Bi.Robinson" / "Br.Robinson" when two share a team:
  // the letters before the dot must start the player's first name.
  const fl = ((p.first || p.name).match(/[A-Za-z']+/) || [''])[0];
  let pre = '';
  for (let i = fl.length - 1; i >= 1; i--) pre = `(?:${reEsc(fl[i])}${pre})?`;
  // Nicknames ("Bam" Knight is Z.Knight): if nobody else on his team has his last name, any initial will do.
  const ini = (p.loose ?? looseFor(p)) ? "[A-Z][A-Za-z']*" : reEsc(fl[0] || '') + pre;
  return `(?<![A-Za-z])${ini}\\.\\s?${reEsc(last)}(?![A-Za-z])`;
}
let looseMap = null, looseSrc = null;
function looseFor(p) {
  if (!p.teamId || !rosterIdx) return false;
  if (looseSrc !== rosterIdx) {
    looseSrc = rosterIdx; looseMap = {};
    for (const r of rosterIdx) { const k = r.teamId + '|' + (r.last || '').replace(SUFFIX, '').toLowerCase(); looseMap[k] = (looseMap[k] || 0) + 1; }
  }
  return looseMap[p.teamId + '|' + (p.last || p.name.split(' ').slice(1).join(' ')).replace(SUFFIX, '').toLowerCase()] === 1;
}
// Full name as ESPN writes it in scoring summaries ("Kevin Coleman Jr. 3 Yd pass from Malik Willis").
function fullRe(p) {
  const nm = (p.name || '').replace(SUFFIX, '').trim();
  return `(?<![A-Za-z])${reEsc(nm).replace(/\s+/g, '\\s+')}(?:\\s+(?:Jr|Sr|II|III|IV|V)\\.?)?(?![A-Za-z])`;
}
const KICK = /\b(?:punts|kicks) -?\d+ yards?\b/i;
const SUMMARY = /\d+ Yds? (?:pass from|run|rush|field goal|to )|Pass Complete for \d+ Yds/i;
const FULL = "[A-Z][A-Za-z.'\\-]*(?:\\s+[A-Z][A-Za-z.'\\-]*){1,3}";
const NAME_TOK = /(?<![A-Za-z])[A-Z][A-Za-z']*\.\s?[A-Z][A-Za-z'\-]+(?:\s(?:Jr|Sr|II|III|IV)\.?)?/g;
// "A.Wylie reported in as eligible." (or "M.Mbow and A.Stinnie reported ...") opens some plays; those linemen didn't touch the ball.
const ELIGIBLE = new RegExp(`(?:${NAME_TOK.source}(?:,? and|,)?\\s+)+reported in as eligible\\.\\s*`, 'g');
const dropEligible = s => s.replace(ELIGIBLE, '');
// Every player name in a play's text, as {tok, fake}: the text itself and a stand-in player for fantasy().
function playTokens(pl) {
  const raw = dropEligible(pl.text || '');
  if (SUMMARY.test(raw)) {
    const t = raw.replace(/\([^)]*\)/g, ' ');
    const re = new RegExp(`(${FULL})(?=\\s+(?:\\d+ Yd|Pass Complete)|\\s*$)|(?:pass from|Yds to)\\s+(${FULL}?)(?=\\s|$)`, 'g');
    const names = [];
    for (const m of t.matchAll(re)) { const nm = (m[1] || m[2] || '').trim(); if (nm) names.push(nm); }
    const k = raw.match(new RegExp(`\\((${FULL})\\s+Kick\\)`)); if (k) names.push(k[1]);
    return names.map(nm => ({tok:nm, fake:{name:nm, first:nm.split(/\s+/)[0], last:nm.split(/\s+/).slice(1).join(' ')}}));
  }
  const t = raw.replace(/\([^)]*\)/g, ' ').replace(/PENALTY on [^.]*\./gi, ' ');
  return (t.match(NAME_TOK) || []).map(tok => ({tok, fake:{name:tok, first:tok.replace(/\..*$/, ''), last:tok.replace(/^[^.]*\.\s?/, '')}}));
}
const tokIs = (p, tok) => new RegExp('^(?:' + nameRe(p) + '|' + fullRe(p) + ')$', 'i').test(tok);
// Fantasy points for everyone named on the offense side of a play, followed or not.
function playPoints(pl, ppr) {
  const out = [], seen = new Set(), off = pl.start?.team?.id;
  for (const {tok, fake} of playTokens(pl)) {
    if (seen.has(tok)) continue; seen.add(tok);
    const v = fantasy(pl, fake, ppr); if (!v) continue;
    const mine = S.players.find(p => (p.teamId === off || KICK.test(pl.text || '')) && tokIs(p, tok));
    out.push({tok, name:mine ? mine.name : fake.last, v, mine:!!mine, id:mine?.id});
  }
  return out;
}
// The roster entry behind a name in the play text, such as "J.Jefferson".
const tokCache = {};
function rosterFind(tok, teamId) {
  if (!rosterIdx || !tok) return null;
  const k = teamId + '|' + tok; if (k in tokCache) return tokCache[k];
  const is = p => p.teamId === teamId && tokIs(p, tok);
  return tokCache[k] = rosterIdx.find(is) || squadIdx.find(is) || null;
}
// Whose picture goes on a play: whoever earned the most points on it, else the first player named.
function leadPlayer(pl, teamId, points) {
  const toks = [...points].sort((a, b) => Math.abs(b.v) - Math.abs(a.v)).map(x => x.tok).concat(playTokens(pl).map(x => x.tok));
  for (const tok of toks) { const p = rosterFind(tok, teamId); if (p) return p; }
  return null;
}
const ptsChips = list => list.map(x => `<span class="${x.mine ? 'mine' : ''}">${esc(x.name)} <b>${x.v > 0 ? '+' : ''}${esc(x.v.toFixed(1))}</b></span>`).join('');
// Some plays come as scoring-summary text with full names instead of play-by-play.
function summaryPoints(play, t, p, ppr) {
  const F = fullRe(p), body = t.replace(/\([^)]*\)/g, ' ');
  const xp = new RegExp('\\(' + F + '\\s+Kick\\)', 'i').test(t) ? 1 : 0;
  let m, pts = 0;
  const td = play.scoringPlay === false ? 0 : 1;
  if ((m = body.match(new RegExp(F + '\\s+(\\d+) Yds? pass from', 'i')))) pts = ppr + m[1] * 0.1 + 6;
  else if ((m = body.match(new RegExp('(\\d+) Yds? pass from\\s+' + F, 'i')))) pts = m[1] * 0.04 + 4;
  else if ((m = body.match(new RegExp(F + '\\s+(\\d+) Yds? (?:run|rush)', 'i')))) pts = m[1] * 0.1 + 6 * td;
  else if (new RegExp(F + '\\s+\\d+ Yds? field goal', 'i').test(body) && !/no good|missed|blocked/i.test(body)) pts = 3;
  else if ((m = body.match(new RegExp(F + '\\s+Pass Complete for (-?\\d+) Yds', 'i')))) pts = m[1] * 0.04;
  else if ((m = body.match(new RegExp('Pass Complete for (-?\\d+) Yds to\\s+' + F, 'i')))) pts = ppr + m[1] * 0.1;
  if (/Pass Complete/i.test(body) && new RegExp(F + '\\s+Fumble\\b', 'i').test(body) && /opponent/i.test(play.type?.text || '')) pts -= 2;
  return Math.round((pts + xp) * 10) / 10;
}
// An offensive spot foul (holding, illegal block) behind the end of a run or catch keeps
// only the yards gained up to the foul. Returns those yards, or null when no such foul.
const GB_CODE = x => ({ARZ:'ARI', BLT:'BAL', CLV:'CLE', HST:'HOU', LA:'LAR', SL:'LAR', SD:'LAC', OAK:'LV', JAC:'JAX', WAS:'WSH'})[x] || x;
function footYards(play, t) {
  const m = t.match(/PENALTY on ([A-Z]{2,3})-[^,]*,\s*([^,]+),\s*\d+ yards?,\s*enforced at ([A-Z]{2,3} )?(\d+)/i);
  if (!m || /no play/i.test(t) || /defensive|roughing the passer|neutral zone|offside|encroach|illegal contact/i.test(m[2])) return null;
  // Play text uses old gamebook codes (ARZ, BLT, CLV, HST) where the spot text uses ARI, BAL, CLE, HOU.
  const AB = GB_CODE;
  const st = play.start || {}, ytez = st.yardsToEndzone, ps = (st.possessionText || '').match(/^([A-Z]{2,3})\s+(\d+)/);
  if (ytez == null) return null;
  const startPos = 100 - ytez;
  let offSide = null, defSide = null;
  if (ps) { if (+ps[2] === startPos) offSide = ps[1]; else defSide = ps[1]; }
  else if (startPos !== 50) return null;
  if (!offSide && !defSide) return null;
  if (offSide) offSide = AB(offSide); if (defSide) defSide = AB(defSide);
  const side = AB((m[3] || '').trim()), n = +m[4], who = AB(m[1]);
  const pos = !side ? 50 : side === offSide ? n : side === defSide ? 100 - n : offSide ? 100 - n : n;
  if (who === defSide || (offSide && who !== offSide)) return null;
  return pos - startPos;
}
// Points one player earned on one play. The rules are listed in the README.
function fantasy(play, p, ppr) {
  const type = play.type?.text || '';
  let t = dropEligible(play.text || '');
  // A replay reversal restates the play that counts after "REVERSED."
  const rev = t.search(/REVERSED\.\s*/i);
  if (rev >= 0) t = t.slice(rev).replace(/^REVERSED\.\s*/i, '');
  if (/\bno play\b/i.test(t) || /two-point|conversion/i.test(type)) return 0;
  // A two-point try after a touchdown is its own scoring play; ignore its text here.
  t = t.replace(/\(?\s*TWO-POINT CONVERSION ATTEMPT[\s\S]*$/i, '');
  if (SUMMARY.test(t)) return summaryPoints(play, t, p, ppr);
  const N = nameRe(p);
  // Punts and kickoffs: return yards don't score, but a returner's lost fumble does.
  if (KICK.test(t)) {
    const kept = play.start?.team?.id && play.end?.team?.id === play.start.team.id;
    const tt = t.replace(/\([^)]*\)/g, '');
    return kept && (new RegExp(N + '[^.]*\\.\\s*FUMBLES\\b[^.]*recovered by', 'i').test(tt) || new RegExp(N + '\\s+MUFFS\\b[^.]*recovered by', 'i').test(tt)) ? -2 : 0;
  }
  // A touchdown counts for the offense only if the defense did not take the ball first.
  const td = /touchdown/i.test(t) && !/touchdown nullified/i.test(t) && !/(intercepted|recovered) by[^]*touchdown/i.test(t);
  const foot = footYards(play, t);
  const changed = play.start?.team?.id && play.end?.team?.id && play.start.team.id !== play.end.team.id;
  const lost = /fumbles[^.]*touchback/i.test(t) || /fumbles/i.test(t) && /recovered by/i.test(t) &&
    (/opponent|return touchdown/i.test(type) || (changed && !/punt|kickoff|interception|field goal/i.test(type) && !/intercepted/i.test(t)));
  const yds = from => { const m = from.match(/for (-?\d+) yards?|for (no gain)/i); const v = m ? (m[2] ? 0 : +m[1]) : 0; return foot != null && foot < v ? foot : v; };
  const lead = '(?:^|\\.\\s+)\\s*(?:\\([^)]*\\)\\s*)*';
  let pts = 0, m, touched = false;
  // After the defense takes the ball, names belong to returners, not to the offense.
  const cut = t.search(lost || changed ? /(recovered|intercepted) by/i : /intercepted by/i), o = cut >= 0 ? t.slice(0, cut) : t;
  if ((m = t.match(new RegExp(lead + N + '\\s+pass\\b(.*)', 'i')))) {
    const rest = m[1];
    if (/intercepted/i.test(rest)) pts -= 2;
    else if (!/incomplete/i.test(rest)) {
      // The passer is credited with the whole gain, laterals included.
      const legs = /\blateral to\b/i.test(rest) ? [...rest.matchAll(/for (-?\d+) yards?/gi)].reduce((a, l) => a + +l[1], 0) : yds(rest);
      pts += legs * 0.04; if (td) pts += 4;
    }
    if (/fumbles/i.test(t.slice(0, t.search(/ to |incomplete|intercepted/i) + 1 || t.length))) touched = true;
  } else if ((m = o.match(new RegExp('pass\\s+(?!incomplete)[^.]*?\\bto\\s+' + N + '(.*)', 'i')))) {
    // After a lateral the receiver keeps only his own yards and the touchdown goes with the ball.
    const lat = m[1].search(/\blateral to\b/i), mine = lat >= 0 ? m[1].slice(0, lat) : m[1];
    pts += ppr + yds(mine) * 0.1; if (td && lat < 0) pts += 6; touched = lat < 0;
  } else if ((m = o.match(new RegExp('lateral to\\s+' + N + '(.*)', 'i')))) {
    const lat = m[1].search(/\blateral to\b/i), mine = lat >= 0 ? m[1].slice(0, lat) : m[1];
    pts += yds(mine) * 0.1; if (td && lat < 0) pts += 6; touched = lat < 0;
  } else if ((m = o.match(new RegExp(lead + N + '(?!\\s+(?:pass|punts|kicks|sacked|\\d+ yard field goal|extra point))(.*)', 'i'))) && /rush|fumble|touchdown/i.test(type)) {
    // A runner who fumbles, picks it up and keeps going gets both legs.
    const legs = [...o.matchAll(new RegExp(N + '\\s+(?:scrambles\\s+)?(?:to|up|left|right)\\b[^.]*?for (-?\\d+) yards?', 'gi'))];
    const lat = m[1].search(/\blateral to\b/i), mine = lat >= 0 ? m[1].slice(0, lat) : m[1];
    pts += (legs.length > 1 && /and recovers/i.test(o) ? legs.reduce((a, l) => a + +l[1], 0) : yds(mine)) * 0.1; if (td && lat < 0) pts += 6; touched = lat < 0;
  }
  if (new RegExp(N + '\\s+\\d+ yard field goal is good', 'i').test(t)) pts += 3;
  if (new RegExp(N + '\\s+extra point is good', 'i').test(t)) pts += 1;
  if (lost && (touched || new RegExp(N + '\\s+(?:fumbles|sacked)', 'i').test(t))) pts -= 2;
  return Math.round(pts * 10) / 10;
}

// ---------- data ----------
// Polls every 3 seconds while a followed game is live and every 2 minutes otherwise.
async function loadWeekMenu(sb) {
  const sel = $('week'); if (sel.options.length) return;
  const cal = sb.leagues?.[0]?.calendar || [];
  const opts = ['<option value="">Live / this week</option>'];
  for (const c of cal) if (c.value === '2' || c.value === '3')
    for (const e of c.entries || []) opts.push(`<option value="${esc(c.value + ':' + e.value)}">${esc(e.label)}</option>`);
  sel.innerHTML = opts.join('');
}
$('week').addEventListener('change', e => {
  const v = e.target.value; S.week = v ? {type:v.split(':')[0], week:v.split(':')[1]} : null;
  S.game = null; S.summaries = {}; S.first = true; S.seen.clear(); refresh(true);
});
$('fmt').addEventListener('change', e => { S.fmt = e.target.value; save('sl.fmt', S.fmt); render(); });
$('filters').addEventListener('click', e => {
  const b = e.target.closest('button'); if (!b) return;
  S.filter = b.dataset.f; for (const x of $('filters').children) x.setAttribute('aria-pressed', x === b); S.limit = 150; render();
});
$('games').addEventListener('click', e => {
  const b = e.target.closest('button'); if (!b) return;
  S.game = S.game === b.dataset.g ? null : b.dataset.g; S.limit = 150; render();
});
$('more').addEventListener('click', () => { S.limit += 150; render(); });

// Primetime = the national-TV games: night kickoffs (7 PM Eastern or later), plus any game that has its
// time slot to itself (Saturday and holiday afternoon games, international morning games).
const ET_HOUR = new Intl.DateTimeFormat('en-US', {timeZone:'America/New_York', hour:'numeric', hourCycle:'h23'});
const isPrime = (ev, all) => {
  const h = +ET_HOUR.format(new Date(ev.date)); if (h >= 19 || h < 4) return true;
  const t = Date.parse(ev.date);
  return !(all || []).some(o => o !== ev && Math.abs(Date.parse(o.date) - t) < 90 * 60e3);
};
const primeView = () => S.view === 'prime';
const followedTeamIds = () => new Set([...S.teams.map(t => t.id), ...S.players.map(p => p.teamId), ...S.defs.map(t => t.id)]);
let busy = false, timer;
async function refresh(force) {
  if (busy && !force) return; busy = true;
  try {
    const url = API + 'scoreboard' + (S.week ? `?seasontype=${S.week.type}&week=${S.week.week}` : '');
    const sb = await getJSON(url);
    loadWeekMenu(sb);
    S.allEvents = sb.events || []; S.nflWeek = sb.week?.number ?? null;
    const ids = followedTeamIds();
    S.events = (sb.events || []).filter(S.view === 'prime' ? ev => isPrime(ev, sb.events) : ev => ev.competitions[0].competitors.some(c => ids.has(c.team.id)));
    await Promise.all(S.events.map(async ev => {
      const state = ev.status.type.state, have = S.summaries[ev.id];
      if (state === 'pre') return;
      if (have && have._final) return;
      // The scoreboard names each live game's latest play; only pull the big play-by-play when that changes (or every 15s to be safe).
      const last = ev.competitions[0].situation?.lastPlay?.id;
      if (have && state === 'in' && last && have._last === last && Date.now() - have._at < 15e3) return;
      const s = await getJSON(API + 'summary?event=' + ev.id);
      s._final = state === 'post'; s._last = ev.competitions[0].situation?.lastPlay?.id; s._at = Date.now(); S.summaries[ev.id] = s;
    }));
    $('err').hidden = true;
    S.loaded = true;
  } catch (e) { showErr(e); }
  busy = false;
  render();
  pollLeague();
  clearTimeout(timer);
  const live = S.events.some(ev => ev.status.type.state === 'in');
  timer = setTimeout(refresh, live ? 3e3 : S.league && S.allEvents.some(ev => ev.status.type.state === 'in') ? 10e3 : 120e3);
}
function showErr(e) { $('err').textContent = 'Could not reach the live feed: ' + (e.message || e) + '. Retrying.'; $('err').hidden = false; }

// ---------- build feed items ----------
const NOISE = /timeout|end period|end of|two-minute|end quarter/i;
function buildItems() {
  const favTeam = new Set(S.teams.map(t => t.id));
  const ppr = +S.fmt, items = [], totals = {};
  for (const ev of S.events) {
    const s = S.summaries[ev.id]; if (!s) continue;
    const comp = s.header.competitions[0];
    const home = comp.competitors.find(c => c.homeAway === 'home'), away = comp.competitors.find(c => c.homeAway === 'away');
    const teamById = Object.fromEntries(comp.competitors.map(c => [c.team.id, c.team]));
    const gameTeamIds = comp.competitors.map(c => c.team.id);
    const teamFollowed = primeView() || gameTeamIds.some(id => favTeam.has(id));
    const ppl = S.players.filter(p => gameTeamIds.includes(p.teamId)).map(p => ({p, re:new RegExp('(?:' + nameRe(p) + '|' + fullRe(p) + ')', 'i')}));
    const drives = [...(s.drives?.previous || []), ...(s.drives?.current ? [s.drives.current] : [])];
    const seen = new Set();
    for (const d of drives) for (const pl of d.plays || []) {
      if (seen.has(pl.id)) continue; seen.add(pl.id);
      const txt = pl.text || '';
      const hits = ppl.filter(x => x.re.test(txt));
      if (!teamFollowed && !hits.length) continue;
      if (NOISE.test(pl.type?.text || '') && !hits.length) continue;
      if (/^Pass Incompletion$/.test(pl.type?.text || '') || /\bpass incomplete\b/i.test(txt.replace(/\(?\s*TWO-POINT CONVERSION ATTEMPT[\s\S]*$/i, ''))) continue;
      const offId = pl.start?.team?.id || d.team?.id;
      // Only the team with the ball scores; a same-named defender gets nothing.
      const pts = hits.map(x => ({p:x.p, v:x.p.teamId === offId || KICK.test(txt) ? fantasy(pl, x.p, ppr) : 0}));
      for (const x of pts) totals[x.p.id] = Math.round(((totals[x.p.id] || 0) + x.v) * 10) / 10;
      items.push({ev:ev.id, pl, hits, pts, home, away, off:teamById[offId] || d.team, t:Date.parse(pl.wallclock || pl.modified || 0) || 0, seq:+pl.sequenceNumber || 0});
    }
  }
  items.sort((a, b) => b.t - a.t || b.seq - a.seq);
  return {items, totals};
}
const isScore = pl => pl.scoringPlay;

// ---------- render ----------
const WHAT = {'Pass Reception':'Catch','Rush':'Run','Pass Incompletion':'Incomplete','Sack':'Sack','Pass Interception Return':'Interception','Interception Return Touchdown':'Pick six','Field Goal Good':'Field goal','Field Goal Missed':'Missed FG','Blocked Field Goal':'Blocked FG','Punt':'Punt','Kickoff':'Kickoff','Penalty':'Penalty','Fumble Recovery (Opponent)':'Fumble lost','Fumble Recovery (Own)':'Fumble','Passing Touchdown':'Touchdown','Rushing Touchdown':'Touchdown','Fumble Return Touchdown':'Touchdown','Punt Return Touchdown':'Touchdown','Kickoff Return Touchdown (Offense)':'Touchdown','Safety':'Safety'};
function headline(pl) {
  const t = pl.type?.text || '', y = pl.statYardage || 0;
  let w = WHAT[t] || t || 'Play';
  if (/touchdown/i.test(t)) return {w:'Touchdown', td:true};
  if (/^(Catch|Run)$/.test(w) && y) w = `${y} yd ${w.toLowerCase()}`;
  else if (w === 'Sack' && y) w = `Sack, ${y} yds`;
  return {w, td:pl.scoringPlay};
}
function ago(ms) {
  if (!ms) return '';
  const s = Math.max(0, (Date.now() - ms) / 1000);
  if (s < 60) return 'now';
  if (s < 3600) return Math.floor(s / 60) + 'm';
  if (s < 86400) return Math.floor(s / 3600) + 'h';
  return new Date(ms).toLocaleDateString([], {month:'short', day:'numeric'});
}
function render() {
  const {items, totals} = buildItems();
  const rm = (kind, id, name) => `<button aria-label="Unfollow ${esc(name)}" title="Unfollow" data-rm="${kind}:${esc(id)}">×</button>`;
  put('favTeams', S.teams.map(t => `<li>${logoImg('logo', t.logo)}<span class="who"><b>${esc(t.name)}</b><small>Every play of their games</small></span>${rm('teams', t.id, t.name)}</li>`).join('') || '<li class="hint">None yet.</li>');
  const dst = defTotals();
  put('favDefs', S.defs.map(t => `<li>${logoImg('logo', t.logo)}<span class="who"><b>${esc(t.abbr)} D/ST</b><small>Points only, not in the plays</small></span>${dst[t.id] ? `<span class="pts">${esc(dst[t.id].pts.toFixed(1))}</span>` : ''}${rm('defs', t.id, t.name + ' defense')}</li>`).join('') || '<li class="hint">None yet. Search for a team and pick its D/ST.</li>');
  put('favPlayers', S.players.map(p => { const on = S.starters.some(x => x.id === p.id); return `<li><img class="face" alt="" src="${esc(faceUrl(p))}"><span class="who"><b>${esc(p.name)}</b><small>${esc([p.pos, p.teamAbbr].filter(Boolean).join(', '))}</small></span>${p.id in totals ? `<span class="pts">${esc(totals[p.id].toFixed(1))}</span>` : ''}<button class="star" aria-pressed="${on}" aria-label="Starter: ${esc(p.name)}" title="${on ? 'In my starters' : 'Add to my starters'}" data-star="${esc(p.id)}">${on ? '★' : '☆'}</button>${rm('players', p.id, p.name)}</li>`; }).join('') || '<li class="hint">None yet.</li>');
  $('team').hidden = primeView();
  for (const b of $('views').children) b.dataset.v === S.view ? b.setAttribute('aria-current', 'page') : b.removeAttribute('aria-current');
  const pf = $('filters').querySelector('[data-f=players]'); pf.hidden = !S.players.length;
  if (pf.hidden && S.filter === 'players') { S.filter = 'all'; for (const x of $('filters').children) x.setAttribute('aria-pressed', x.dataset.f === 'all'); }
  if (!Field.live()) renderTeam(totals);
  const nf = S.players.length + S.teams.length + S.defs.length;
  renderLeague();
  $('open').textContent = nf ? `Following ${nf}` : 'Follow';

  const live = S.events.some(ev => ev.status.type.state === 'in');
  $('live').className = live ? 'on' : '';
  $('live').lastElementChild.textContent = live ? 'Live' : !S.loaded ? 'Loading' : primeView() ? 'No live games' : nf ? 'None of yours live' : '';

  put('games', S.events.map(ev => {
    const c = ev.competitions[0], h = c.competitors.find(x => x.homeAway === 'home'), a = c.competitors.find(x => x.homeAway === 'away');
    const st = ev.status.type.state;
    const when = st === 'pre' ? new Date(ev.date).toLocaleString([], {weekday:'short', hour:'numeric', minute:'2-digit'}) : ev.status.type.shortDetail;
    // Ball icon next to whoever has it in a live game.
    const pos = st === 'in' ? c.situation?.possession : null, ball = t => pos && t.id === pos ? '<i class="ball" role="img" aria-label="has the ball"></i>' : '';
    const row = (t, o) => `<div class="row${st === 'post' && +t.score < +o.score ? ' lost' : ''}">${logoImg('', t.team.logo)}<span>${esc(t.team.abbreviation)}</span>${ball(t.team)}<span>${st === 'pre' ? '' : esc(t.score)}</span></div>`;
    return `<button class="game" data-g="${esc(ev.id)}" aria-pressed="${S.game === ev.id}">${row(a, h)}${row(h, a)}<div class="st ${st === 'in' ? 'in' : ''}">${esc(when)}</div></button>`;
  }).join(''));
  $('scores').hidden = !S.events.length;

  let list = items.filter(i => !S.game || i.ev === S.game);
  if (S.filter === 'players') list = list.filter(i => i.hits.length);
  if (S.filter === 'score') list = list.filter(i => isScore(i.pl));
  const shown = list.slice(0, S.limit);
  $('more').hidden = list.length <= S.limit;

  Field.update();
  if (primeView() && !S.events.length && S.loaded) { put('feed', '<li class="empty"><h3>No Primetime games this week</h3><p>Night games and games with their own time slot show up here.</p></li>'); return; }
  if (!primeView() && !S.teams.length && !S.players.length) { put('feed', '<li class="empty"><h3>Only the plays you care about</h3><p>Follow your fantasy players and teams. Their plays show up here live, with fantasy points, and are drawn on the field.</p><div><button data-open>Pick who to follow</button><button data-prime>See Primetime games</button></div></li>'); return; }
  if (!shown.length && !S.loaded) { put('feed', '<li class="skel" aria-hidden="true"></li>'.repeat(4)); return; }
  if (!shown.length) {
    const next = S.events.filter(ev => ev.status.type.state === 'pre').sort((a, b) => Date.parse(a.date) - Date.parse(b.date))[0];
    put('feed', `<li class="empty"><p>${next ? 'No plays yet. Next up: ' + esc(next.shortName) + ', ' + esc(new Date(next.date).toLocaleString([], {weekday:'long', hour:'numeric', minute:'2-digit'})) + '.' : S.filter === 'score' ? 'No scores yet.' : 'No plays by your players and teams this week.'}</p></li>`);
    return;
  }
  put('feed', shown.map(i => {
    const pl = i.pl, fresh = !S.first && !S.seen.has(pl.id);
    const star = i.pts.slice().sort((a, b) => Math.abs(b.v) - Math.abs(a.v))[0];
    const pp = playPoints(pl, +S.fmt), lead = star ? star.p : leadPlayer(pl, i.off?.id, pp);
    const who = lead ? lead.name : (i.off?.displayName || i.off?.abbreviation || '');
    const pic = lead ? `<img class="av" alt="" src="${esc(faceUrl(lead))}">` : logoImg('av team', i.off?.logo || i.off?.logos?.[0]?.href);
    let txt = esc((pl.text || '').replace(/^\s*(\([^)]*\)\s*)+/, ''));
    for (const h of i.hits) txt = txt.replace(new RegExp(('(?:' + nameRe(h.p) + '|' + fullRe(h.p) + ')').replace(/'/g, '(?:\'|&#39;)'), 'gi'), m => `<mark>${m}</mark>`);
    const hl = headline(pl);
    const fk = i.ev + ':' + pl.id;
    const watch = Field.ok(pl) ? `<button class="watch" data-watch="${esc(fk)}" aria-pressed="${Field.pinned() === fk}">Watch</button>` : '';
    const pts = pp.length ? `<span class="pp" aria-label="Fantasy points">${ptsChips(pp)}</span>` : '';
    return `<li class="play${fresh ? ' new' : ''}">${pic}<div><div class="hd"><span class="what${hl.td ? ' td' : ''}">${esc(hl.w)}</span><b>${esc(who)}</b><time>${esc(ago(i.t))}</time></div><p class="txt">${txt}</p><div class="when">Q${esc(pl.period?.number)} ${esc(pl.clock?.displayValue || '')}, ${esc(i.away.team.abbreviation)} ${esc(pl.awayScore ?? '')}–${esc(pl.homeScore ?? '')} ${esc(i.home.team.abbreviation)}</div>${pts || watch ? `<div class="ft">${pts}${watch}</div>` : ''}</div></li>`;
  }).join(''));
  for (const i of items) S.seen.add(i.pl.id);
  S.first = false;
}
$('open').addEventListener('click', () => { try { $('sheet').showModal(); } catch { $('sheet').setAttribute('open', ''); } });
$('close').addEventListener('click', () => $('sheet').close());
$('sheet').addEventListener('click', e => { if (e.target === $('sheet')) $('sheet').close(); });
$('feed').addEventListener('click', e => {
  if (e.target.closest('[data-open]')) $('open').click();
  if (e.target.closest('[data-prime]')) setView('prime');
  const w = e.target.closest('[data-watch]');
  if (w) { Field.pin(w.dataset.watch); for (const b of $('feed').querySelectorAll('[data-watch]')) b.setAttribute('aria-pressed', b === w); }
});
addEventListener('claude:export', e => e.detail?.setRows?.('#feed', buildItems().items.map(i => ({Game: i.away.team.abbreviation + ' @ ' + i.home.team.abbreviation, Quarter: 'Q' + (i.pl.period?.number ?? ''), Clock: i.pl.clock?.displayValue || '', Play: i.pl.text || ''}))));
// ---------- field view: a top-down drawing of each pass or run ----------
// Coordinates are yards: x runs 0-120 (end zones included) and y 0-53.3. Time runs 0-1 within a play.
// Each circle has keyframes (kf) of [time, x, y]; build() then stretches each phase of the play to a
// realistic number of seconds (retime). ESPN gives the start, end, catch spot, direction and names;
// the rest of the formation is placed to look normal, not tracked.
const Field = (() => {
  const SVGNS = 'http://www.w3.org/2000/svg', CY = 26.65, D = 6000, SNAP = 0.12;
  const svg = $('fsvg');
  const reduce = matchMedia('(prefers-reduced-motion: reduce)');
  const F = {pin:null, key:null, raf:0, scene:null, start:0, indexAsked:false};
  const NAME = "[A-Z][A-Za-z']*\\.\\s?[A-Z][A-Za-z'\\-]+(?:\\s(?:Jr|Sr|II|III|IV)\\.?)?";
  const PURSUE = [0, 0, 0, 0, 0.62, 0.8, 0.68, 0.55, 0.74, 0.86, 0.6];
  const TYPES = /^(Rush|Rushing Touchdown|Pass Reception|Passing Touchdown)$/;   // incompletions are left out on purpose
  const playText = pl => { let t = dropEligible(pl.text || ''); const r = t.search(/REVERSED\.\s*/i); if (r >= 0) t = t.slice(r).replace(/^REVERSED\.\s*/i, ''); return t; };
  // Offense only: passes and runs by a team you follow (or the team of a player you follow).
  const mine = pl => {
    const off = pl.start?.team?.id, t = playText(pl);
    return S.teams.some(x => x.id === off) || S.players.some(p => p.teamId === off && new RegExp('(?:' + nameRe(p) + '|' + fullRe(p) + ')', 'i').test(t));
  };
  // Games of a team you follow show everything: both offenses, sacks, interceptions and kicks.
  const FULL = /^(Rush|Rushing Touchdown|Pass Reception|Passing Touchdown|Sack|Pass Interception Return|Interception Return Touchdown|Punt|Kickoff|Field Goal Good|Field Goal Missed|Fumble Recovery \(Own\)|Fumble Recovery \(Opponent\)|Sack Opp Fumble Recovery)$/;
  const teamsOf = pl => [pl.start?.team?.id, ...(pl.teamParticipants || []).map(x => x.id)].filter(Boolean);
  const favGame = pl => primeView() || teamsOf(pl).some(id => S.teams.some(t => t.id === id));   // primetime tab: every game gets the full treatment
  const ok = pl => pl.start?.yardLine != null && !/\bno play\b|\bkneels\b/i.test(playText(pl)) && (favGame(pl) ? FULL.test(pl.type?.text || '') : /^(Field Goal Good|Field Goal Missed)$/.test(pl.type?.text || '') ? mine(pl) : TYPES.test(pl.type?.text || '') && mine(pl));   // your kicker's field goals count too
  const keyOf = (ev, pl) => ev + ':' + pl.id;

  function playsOf(ev) {
    const s = S.summaries[ev.id]; if (!s) return [];
    const out = [], seen = new Set();
    for (const d of [...(s.drives?.previous || []), ...(s.drives?.current ? [s.drives.current] : [])])
      for (const pl of d.plays || []) { if (seen.has(pl.id)) continue; seen.add(pl.id); if (ok(pl)) out.push(pl); }
    return out;
  }
  function target() {
    const evs = S.events.filter(ev => !S.game || ev.id === S.game);
    if (F.pin) {
      const [e, id] = F.pin.split(':'), ev = evs.find(x => x.id === e);
      const pl = ev && playsOf(ev).find(p => p.id === id);
      if (pl) return {ev:e, pl};
      F.pin = null;
    }
    let best = null;
    for (const ev of evs) {
      const ps = playsOf(ev), pl = ps[ps.length - 1]; if (!pl) continue;
      const t = Date.parse(pl.wallclock || pl.modified || 0) || 0;
      if (!best || t > best.t) best = {ev:ev.id, pl, t};
    }
    return best;
  }

  // ---------- geometry helpers ----------
  const clampX = x => Math.max(0.8, Math.min(119.2, x)), clampY = y => Math.max(1.4, Math.min(51.9, y));
  const lerp = (a, b, k) => [a[0] + (b[0] - a[0]) * k, a[1] + (b[1] - a[1]) * k];
  // Where a circle is at time t. The curve passes through every keyframe without stopping or
  // overshooting (monotone cubic), so players flow from one part of a play into the next.
  function slope(kf, i, k) {
    if (i <= 0 || i >= kf.length - 1) return 0;
    const h0 = kf[i][0] - kf[i - 1][0], h1 = kf[i + 1][0] - kf[i][0]; if (h0 <= 0 || h1 <= 0) return 0;
    const d0 = (kf[i][k] - kf[i - 1][k]) / h0, d1 = (kf[i + 1][k] - kf[i][k]) / h1; if (d0 * d1 <= 0) return 0;
    const w0 = 2 * h1 + h0, w1 = h1 + 2 * h0; return (w0 + w1) / (w0 / d0 + w1 / d1);
  }
  function at(kf, t) {
    if (t <= kf[0][0]) return [kf[0][1], kf[0][2]];
    for (let i = 1; i < kf.length; i++) if (t <= kf[i][0]) {
      const a = kf[i - 1], b = kf[i], h = (b[0] - a[0]) || 1, u = (t - a[0]) / h, u2 = u * u, u3 = u2 * u;
      return [1, 2].map(k => (2 * u3 - 3 * u2 + 1) * a[k] + (u3 - 2 * u2 + u) * h * slope(kf, i - 1, k) + (3 * u2 - 2 * u3) * b[k] + (u3 - u2) * h * slope(kf, i, k));
    }
    const l = kf[kf.length - 1]; return [l[1], l[2]];
  }
  // The ball rides beside its carrier, so the jersey number stays readable.
  const hand = (p, t) => { const [x, y] = at(p.kf, t); return [x + 0.85, y + 0.6]; };
  const dist = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1]);
  const runTime = d => Math.max(0.7, d / (d > 20 ? 8 : 6.5));   // seconds to cover d yards at NFL speeds
  // phases = [[end of phase as a 0-1 build time, seconds it lasts], ...]. Rewrites every time in the
  // play to match, joins the ball's path to whoever holds it, and returns the length in milliseconds.
  function retime(phases, players, ball, trails) {
    const total = phases.reduce((a, x) => a + x[1], 0);
    const map = t => { let t0 = 0, s0 = 0; for (const [t1, sec] of phases) { if (t <= t1) return (s0 + sec * (t - t0) / ((t1 - t0) || 1)) / total; t0 = t1; s0 += sec; } return 1; };
    for (const p of players) for (const k of p.kf) k[0] = map(k[0]);
    for (const x of [...ball, ...trails]) { x.t0 = map(x.t0); x.t1 = map(x.t1); }
    ball.forEach((b, i) => {
      if (!b.fly) return;
      const prev = ball[i - 1], next = ball[i + 1];
      b.fly = [prev?.follow ? hand(prev.follow, b.t0) : prev?.fly ? prev.fly[1] : prev?.hold || b.fly[0], next?.follow ? hand(next.follow, b.t1) : b.fly[1]];
    });
    return total * 1000;
  }
  const lastName = tok => /^[^.\s]*\./.test(tok || '') ? tok.replace(/^[^.\s]*\.\s?/, '') : (tok || '').split(/\s+/).slice(1).join(' ');   // "J.Smith" or "John Smith"
  const followed = (tok, teamId) => tok && S.players.some(p => p.teamId === teamId && tokIs(p, tok));

  // ---------- build one play as moving circles ----------
  function build(evId, pl, sum) {
    const s = sum || S.summaries[evId], comp = s.header.competitions[0];
    const offId = pl.start.team.id;
    const offC = comp.competitors.find(c => c.team.id === offId), defC = comp.competitors.find(c => c.team.id !== offId);
    const home = comp.competitors.find(c => c.homeAway === 'home'), away = comp.competitors.find(c => c.homeAway === 'away');
    // ESPN yard lines run from the home goal line (0) to the away goal line (100). The offense always
    // drives left to right here, so flip the away team's plays end over end (it keeps left and right intact).
    const realDir = offC.homeAway === 'home' ? 1 : -1, dir = 1;
    const yl = realDir > 0 ? +pl.start.yardLine : 100 - +pl.start.yardLine, losX = 10 + yl;
    const raw = playText(pl), t = raw.replace(/^\s*(\([^)]*\)\s*)*/, '').replace(new RegExp('^Direct snap to ' + NAME + '\\.\\s*'), '');
    const full = SUMMARY.test(t) ? playTokens(pl).map(x => x.tok) : [];   // scoring summaries use full names: scorer first, then passer
    const type = pl.type.text, td = /touchdown/i.test(type) || /TOUCHDOWN/.test(t) && !/(intercepted|recovered) by/i.test(t);
    // The first "for N yards" is the play itself; statYardage can mix in penalties and fumble returns.
    const yardsIn = str => { const m = (str || '').match(/for (-?\d+) yards?|for (no gain)/i); return m ? (m[2] ? 0 : +m[1]) : null; };
    const endGain = ((pl.end?.yardLine ?? +pl.start.yardLine) - +pl.start.yardLine) * realDir;
    const told = /\blateral\b|and recovers/i.test(t) ? null : yardsIn(t.split(/FUMBLES|PENALTY/)[0]);
    const gain = /\(Aborted\)/i.test(t) ? endGain : told ?? (typeof pl.statYardage === 'number' ? pl.statYardage : endGain);
    const P = (d, lat) => [clampX(losX + dir * d), clampY(CY - dir * lat)];   // depth past the line, lateral to the offense's left
    const ob = /\b(ran|pushed|stepped) ob\b/i.test(t);
    const shotgun = /shotgun/i.test(raw);
    const mk = (side, xy, i) => ({side, i, x0:xy[0], y0:xy[1], kf:[[0, xy[0], xy[1]], [SNAP, xy[0], xy[1]]]});
    const O = [[-1,-4],[-1,-2],[-1,0],[-1,2],[-1,4], shotgun ? [-5,0] : [-1.6,0], shotgun ? [-5,-2] : [-7,0], [-1.2,-6.5], [-1,18], [-1,-17], [-1.5,-11]].map((d, i) => mk('o', P(...d), i));
    const Dd = [[1,5],[1,1.8],[1,-1.8],[1,-5],[5,5],[5,0],[5,-5],[6.5,18],[6.5,-17],[12,8],[12,-8]].map((d, i) => mk('d', P(...d), i));
    const go = (p, ...pts) => { for (const [tt, xy] of pts) p.kf.push([tt, xy[0], xy[1]]); };
    const pos = (p, tt) => at(p.kf, tt);
    const tag = (p, tok, teamId) => { if (!tok) return; const r = rosterFind(tok, teamId); p.key = true; p.label = lastName(tok); p.num = r?.num || ''; p.hl = followed(tok, teamId); };
    const ball = [], trails = [];
    let carrier, endXY, result = '';
    const QB = O[5], RB = O[6];
    const fav = favGame(pl);
    const rel = abs => realDir > 0 ? abs : 100 - abs;                 // ESPN yard line -> this drawing's frame
    const spotOf = str => { const m = str && str.match(/(?:([A-Z]{2,3})\s+)?(-?\d{1,2})\b/); if (!m) return null; const n = +m[2]; if (!m[1] || n === 50) return 50; return GB_CODE(m[1]) === GB_CODE(home.team.abbreviation) ? n : 100 - n; };
    const SPOT = '((?:[A-Z]{2,3} )?-?\\d{1,2})';
    const endRel = pl.end?.yardLine != null ? rel(+pl.end.yardLine) : yl + gain;
    let noTackle = false, phases = [];
    ball.push({t0:0, t1:SNAP, hold:P(0, 0)});

    if (/^(Punt|Kickoff)$/.test(type)) {
      // Kicks: the kicking team goes left to right; the returner brings it back right to left.
      const kick = /^Kickoff/.test(type), dist = +((t.match(/(?:kicks|punts)(?: onside)? (-?\d+) yards?/i) || [])[1] || 50);
      const kicker = (t.match(new RegExp('^(' + NAME + ')\\s+(?:kicks|punts)')) || [])[1];
      const ret = (t.match(new RegExp('\\.\\s+(' + NAME + ')\\s+(?:to|pushed|ran|for|MUFFS|\\(didn)')) || t.match(new RegExp('fair catch by (' + NAME + ')')) || [])[1];
      const K = O[5]; K.kf = []; const kStart = kick ? P(-6, 0) : P(-14, 0); K.kf.push([0, ...kStart], [SNAP, ...kStart]);
      const land = P(dist, 0), R = Dd[9];
      const back = /touchback|fair catch|out of bounds|downed by/i.test(t);
      R.kf = [[0, ...land], [0.55, ...land]];
      // Return yards come from the text: the end spot can include a penalty.
      const retYds = yardsIn((t.match(/\b(?:kicks|punts)[^.]*?\d+ yards?(.*)$/i) || [])[1]);
      endXY = back || /MUFFS.*recovered by/i.test(t) ? land : [td ? 7.5 : clampX(retYds != null ? losX + dist - retYds : 10 + endRel), ob ? 51.9 : CY + 3];
      // Since 2024 the coverage team lines up at the 40 across from the blockers, and nobody moves until the ball comes down.
      const modern = kick && yl === 35 && !/onside/i.test(t);
      phases = kick ? [[SNAP, .5], [.22, .8], [.55, Math.max(1.2, dist / 16)], [1, back ? 1 : runTime(Math.hypot(land[0] - endXY[0], land[1] - endXY[1]))]]
        : [[SNAP, .5], [.16, .75], [.22, 1], [.55, Math.max(1.5, dist / 11.5)], [1, back ? .8 : runTime(Math.hypot(land[0] - endXY[0], land[1] - endXY[1]))]];
      go(K, [kick ? 0.22 : 0.16, kick ? P(-0.6, 0) : P(-14, 0)], ...(kick ? [] : [[0.22, P(-11.5, 0)]]), [1, kick ? P(18, 2) : P(-6, 0)]);
      go(R, [1, endXY]);
      tag(K, kicker, offId); if (ret) tag(R, ret, defC.team.id);
      if (kick) ball.push({t0:SNAP, t1:0.22, hold:P(0, 0)});   // on the tee
      else ball.push({t0:SNAP, t1:0.16, fly:[P(0,0), pos(K, 0.16)], h:0.6}, {t0:0.16, t1:0.22, follow:K});
      ball.push({t0:0.22, t1:0.55, fly:[pos(K, 0.22), land], h:12});
      ball.push({t0:0.55, t1:1, follow:R});
      trails.push({ball:true, t0:0.22, t1:0.55, kind:'pass'});
      if (!back) trails.push({p:R, t0:0.55, t1:1, kind:'run'});
      carrier = back ? null : R; noTackle = true;
      // Coverage team fans out across the field and runs downfield; the return team sets up, then blocks toward the returner.
      O.forEach((p, k) => { if (p === K) return; const lat = -22 + k * 4.4, st = modern ? P(25, lat) : kick ? P(-1, lat) : P(k < 6 ? 0 : -1, k < 6 ? (k - 2.5) * 2 : lat * 0.8);
        p.kf = [[0, ...st], [SNAP, ...st], modern ? [0.55, ...st] : [0.55, ...P(dist - 12, lat * 0.6)], [1, ...lerp(P(dist - 12, lat * 0.6), endXY, 0.6)]]; });
      Dd.forEach((p, k) => { if (p === R) return; const lat = -20 + k * 4, st = modern ? (k === 10 ? P(dist - 4, 9) : P(30 + (k % 2) * 4, lat + 2)) : kick ? P(dist - 18 - (k % 3) * 6, lat) : P(k < 6 ? 1 : dist - 15, k < 6 ? (k - 2.5) * 2 : lat * 0.7);
        p.kf = [[0, ...st], [SNAP, ...st], modern ? [0.55, ...st] : [0.55, ...P(dist - 14, lat * 0.5)], [1, ...lerp(P(dist - 14, lat * 0.5), endXY, 0.4)]]; });
      result = kick ? (!back ? 'Return' : /touchback/i.test(t) ? 'Touchback' : /fair catch/i.test(t) ? 'Fair catch' : 'Out of bounds') : back ? 'Punt' : 'Punt return';
      if (td) result = 'Touchdown';
    } else if (/^Field Goal/.test(type)) {
      const kicker = (t.match(new RegExp('^(' + NAME + ')\\s+\\d+ yard field goal')) || [])[1], good = /Good/.test(type);
      const K = O[5]; const hold = P(-7, 0); K.kf = [[0, ...P(-10, 0)], [SNAP, ...P(-10, 0)], [0.25, ...P(-7.6, 0.4)], [1, ...P(-6.5, 0.4)]];
      // Misses go where the text says: wide left or right, off an upright, or short.
      const miss = /left/i.test(t) ? -1 : /right/i.test(t) ? 1 : 0, short = /\bshort\b/i.test(t);
      const post = [good || !short ? 120 : 114, CY + (good ? 0 : miss * (/upright/i.test(t) ? 3.08 : 5))];
      phases = [[SNAP, .5], [.25, 1.25], [.85, Math.max(.9, dist(hold, post) / 24)], [1, .6]];
      tag(K, kicker, offId);
      ball.push({t0:SNAP, t1:0.25, fly:[P(0,0), hold], h:0.3});
      ball.push({t0:0.25, t1:0.85, fly:[hold, post], h:10});
      ball.push({t0:0.85, t1:1, hold:post});
      trails.push({ball:true, t0:0.25, t1:0.85, kind:'pass'});
      endXY = post; carrier = null; noTackle = true; result = good ? 'Field goal good' : 'No good';
      O.forEach((p, k) => { if (p === K || k > 9) return; p.kf = [[0, ...P(-0.8, (k - 4.5) * 1.5)], [SNAP, ...P(-0.8, (k - 4.5) * 1.5)], [1, ...P(-1.6, (k - 4.5) * 1.5)]]; });
      Dd.forEach((p, k) => { const st = P(1, (k - 5) * 1.4); p.kf = [[0, ...st], [SNAP, ...st], [0.4, ...P(-0.3, (k - 5) * 1.2)], [1, ...P(-1, (k - 5) * 1.2)]]; });
    } else if (/^Sack/.test(type) || /^Fumble/.test(type) && /\bsacked\b/i.test(t)) {
      const qbTok = (t.match(new RegExp('(' + NAME + ')\\s+sacked')) || [])[1];
      endXY = P(gain, ob ? 27 : 0);
      const drop = P(-Math.max(shotgun ? 5 : 1.6, Math.min(7.5, -gain)), 0);   // never drops deeper than where he went down, unless he started there
      go(QB, [0.35, drop], [1, endXY]);
      phases = [[SNAP, .5], [.35, 1.7], [1, Math.max(1, dist(drop, endXY) / 5)]];
      tag(QB, qbTok, offId);
      ball.push({t0:SNAP, t1:SNAP + .05, fly:[P(0,0), pos(QB, SNAP + .05)], h:0.3});
      ball.push({t0:SNAP + .05, t1:1, follow:QB});
      carrier = QB; result = `Sack, ${gain} yds`;
      Dd.forEach((p, k) => go(p, [1, lerp([p.x0, p.y0], endXY, k < 4 ? 0.8 : 0.3)]));
    } else if (/Interception/.test(type)) {
      const m = t.match(/pass (?:(short|deep)\s+)?(?:(left|middle|right)\b)?/i) || [];
      const deep = /deep/i.test(m[1] || ''), side = (m[2] || 'middle').toLowerCase();
      const lat = side === 'left' ? 12 : side === 'right' ? -12 : 0;
      const passer = (t.match(new RegExp('^(' + NAME + ')\\s+pass', 'i')) || [])[1];
      const picker = (t.match(new RegExp('INTERCEPTED by (' + NAME + ')', 'i')) || [])[1];
      const after = t.split(/INTERCEPTED by/i)[1] || '', retYds = yardsIn(after.split('PENALTY')[0]);
      const ispot = spotOf((after.match(new RegExp(' at ' + SPOT)) || [])[1]);
      const catchXY = ispot != null ? [clampX(10 + rel(ispot)), clampY(CY - lat)] : P(deep ? 20 : 8, lat);
      const D1 = Dd[lat >= 0 ? 7 : 8]; D1.kf = [[0, ...lerp(catchXY, P(1, lat), 0.3)], [SNAP, ...lerp(catchXY, P(1, lat), 0.3)]];
      endXY = [/touchdown/i.test(type) ? 7.5 : clampX(ispot != null && retYds != null ? catchXY[0] - retYds : 10 + endRel), ob ? (catchXY[1] < CY ? 1.4 : 51.9) : clampY(catchXY[1] * 0.7 + CY * 0.3)];
      phases = [[SNAP, .5], [.4, 2.3], [.62, Math.max(.4, dist(P(-7, 0), catchXY) / 20)], [1, runTime(dist(catchXY, endXY))]];
      go(QB, [0.32, P(-7, 0)]);
      go(D1, [0.62, catchXY], [1, endXY]);
      tag(QB, passer, offId); tag(D1, picker, defC.team.id);
      ball.push({t0:SNAP, t1:SNAP + .05, fly:[P(0,0), pos(QB, SNAP + .05)], h:0.3});
      ball.push({t0:SNAP + .05, t1:0.4, follow:QB});
      ball.push({t0:0.4, t1:0.62, fly:[pos(QB, 0.4), catchXY], h:6});
      ball.push({t0:0.62, t1:1, follow:D1});
      trails.push({ball:true, t0:0.4, t1:0.62, kind:'pass'}); trails.push({p:D1, t0:0.62, t1:1, kind:'run'});
      carrier = D1; noTackle = true; result = /touchdown/i.test(type) ? 'Pick six' : 'Interception';
    } else if (/^Pass/.test(type) || /pass/i.test(type) && !/rush/i.test(type) || /^Fumble/.test(type) && new RegExp('^' + NAME + '\\s+pass\\b').test(t)) {
      const m = t.match(/pass (?:(short|deep)\s+)?(?:(left|middle|right)\b)?/i) || [];
      const deep = /deep/i.test(m[1] || ''), side = (m[2] || 'middle').toLowerCase();
      const inc = /incompletion/i.test(type) || /incomplete/i.test(t);
      const passer = full[1] || (t.match(new RegExp('^(' + NAME + ')\\s+pass', 'i')) || [])[1];
      const rec = full[0] || (t.match(new RegExp('(?:to|for)\\s+(' + NAME + ')')) || [])[1];
      const rPos = rosterFind(rec, offId)?.pos || '';
      // ESPN's yards after the catch pin down exactly how far downfield the ball was caught.
      const yac = !inc && typeof pl.yardsAfterCatch === 'number' ? pl.yardsAfterCatch : null;
      let lat = side === 'left' ? (deep ? 15 : 11) : side === 'right' ? (deep ? -15 : -11) : (deep ? 3 : 0);
      let ri = rPos === 'RB' || rPos === 'FB' ? 6 : rPos === 'TE' ? 7 : side === 'left' ? 8 : side === 'right' ? (deep ? 9 : 10) : (deep ? 10 : 7);
      const R = O[ri];
      const cd = inc ? (deep ? 22 : 7) : yac != null ? gain - yac + (td && yac <= 0 ? 2.5 : 0) : deep ? (gain <= 18 ? gain : Math.max(18, gain * 0.7)) : (gain <= 6 ? gain : Math.max(5, gain * 0.35));
      const after = Math.max(0, gain - cd);   // run after the catch
      if (ob) lat = Math.sign(lat || 1) * Math.max(Math.abs(lat), 24 - after * 0.8);   // caught near the sideline he went out on
      const catchXY = P(cd, lat);
      const tThrow = 0.4, tCatch = deep ? 0.68 : 0.58;
      go(QB, [0.32, P(shotgun ? -7 : -7.5, 0)], [1, P(shotgun ? -6.5 : -7, 0)]);
      if (ri !== 6) go(RB, [0.4, P(-4, RB === R ? 0 : -3)], [1, P(-2.5, -4)]);
      for (const k of [0,1,2,3,4]) go(O[k], [0.32, [O[k].x0 - dir * 1.4, O[k].y0]]);
      for (const k of [7,8,9,10]) if (k !== ri) { const lt = (CY - O[k].y0) * dir; go(O[k], [0.6, P(10, lt * 0.85)], [1, P(12, lt * 0.8)]); }
      const endD = inc ? cd + 1 : gain + (td ? 2.5 : 0);
      endXY = P(endD, ob ? Math.sign(lat || 1) * 27 : lat * (inc ? 1.05 : 1 - 0.35 * Math.min(1, after / 12)));
      const tFlight = Math.max(.35, dist(P(-7, 0), catchXY) / 21), tRoute = Math.max((deep ? 2.7 : cd < 1 ? 1.4 : 2.1) + tFlight, dist([R.x0, R.y0], catchXY) / 7.5);
      phases = [[SNAP, .5], [tThrow, tRoute - tFlight], [tCatch, tFlight], [1, inc ? .8 : Math.max(.6, runTime(dist(catchXY, endXY)))]];
      go(R, [tCatch, catchXY], [1, endXY]);
      tag(QB, passer, offId); tag(R, rec, offId); QB.key = true;
      if (!fav) {
        if (!QB.hl) QB.label = '';   // the passer's name shows only when he's one of yours
        if (QB.hl && !R.hl) R.label = '';   // your QB's throw to someone else: no receiver name
      }
      ball.push({t0:SNAP, t1:SNAP + .05, fly:[P(0,0), pos(QB, SNAP + .05)], h:0.3});
      ball.push({t0:SNAP + .05, t1:tThrow, follow:QB});
      ball.push({t0:tThrow, t1:tCatch, fly:[pos(QB, tThrow), catchXY], h:Math.min(9, 2 + Math.hypot(catchXY[0] - pos(QB, tThrow)[0], catchXY[1] - pos(QB, tThrow)[1]) * 0.18)});
      if (inc) { const land = P(cd + 3, lat * 1.1); ball.push({t0:tCatch, t1:tCatch + .1, fly:[catchXY, land], h:1}); ball.push({t0:tCatch + .1, t1:1, hold:land}); }
      else ball.push({t0:tCatch, t1:1, follow:R});
      trails.push({p:R, t0:SNAP, t1:tCatch, kind:'route'});
      trails.push({ball:true, t0:tThrow, t1:tCatch, kind:'pass'});
      if (!inc) trails.push({p:R, t0:tCatch, t1:1, kind:'run'});
      carrier = inc ? null : R;
      result = inc ? 'Incomplete' : td ? 'Touchdown' : `${gain > 0 ? '+' : ''}${gain} yds`;
      // Defense: rush the passer, then close on the ball.
      Dd.forEach((p, k) => {
        if (k < 4) go(p, [0.38, lerp([p.x0, p.y0], pos(QB, .38), 0.55)], [1, lerp([p.x0, p.y0], endXY, 0.3)]);
        else go(p, [tCatch, lerp([p.x0, p.y0], catchXY, k > 6 ? 0.55 : 0.4)], [1, lerp([p.x0, p.y0], endXY, PURSUE[k])]);
      });
    } else {
      const m = t.match(/(left|right)\s+(end|tackle|guard)|up the middle/i);
      const scr = /scrambles/i.test(t);
      const side = m?.[1]?.toLowerCase(), gap = m?.[2]?.toLowerCase();
      const hole = (side === 'right' ? -1 : 1) * (gap === 'end' ? 9 : gap === 'tackle' ? 4.5 : gap === 'guard' ? 2 : 0);
      const rusher = full[0] || (t.match(new RegExp('^(' + NAME + ')')) || [])[1];
      const rPos = rosterFind(rusher, offId)?.pos || '';
      const ri = scr || rPos === 'QB' ? 5 : rPos === 'WR' ? 8 : 6;
      const R = O[ri];
      endXY = P(gain + (td ? 2.5 : 0), ob ? Math.sign(hole || 1) * 27 : hole * 1.3);
      for (const k of [0,1,2,3,4]) go(O[k], [0.4, [O[k].x0 + dir * 1.5, O[k].y0]], [1, [O[k].x0 + dir * 2.2, O[k].y0]]);
      for (const k of [7,8,9,10]) if (k !== ri) go(O[k], [0.6, [O[k].x0 + dir * 4, O[k].y0]], [1, [O[k].x0 + dir * 5, O[k].y0]]);
      let tH = 0.28;
      // Through the hole, unless he was stopped behind the line.
      const from = ri === 5 ? P(shotgun ? -5 : -1.6, 0) : P(-4.5, hole * 0.3), thru = gain >= 1 ? P(0.5, hole) : lerp(from, endXY, 0.55);
      if (ri === 5) { go(R, [scr ? 0.32 : 0.3, P(scr ? -6 : -1, scr ? hole * 0.5 : hole * 0.5)], [0.48, thru], [1, endXY]); tH = SNAP + .05; }
      else {
        if (ri === 8) go(R, [0.28, P(-3, 3)]);
        else go(R, [0.28, P(shotgun ? -4.5 : -5, hole * 0.3)]);
        go(R, [0.45, thru], [1, endXY]);
        go(QB, [0.28, ri === 8 ? P(-3.3, 2.6) : P(shotgun ? -5 : -4.5, hole * 0.25)], [1, P(-5.5, -hole * 0.3)]);
      }
      tag(R, rusher, offId);
      phases = ri === 5 ? [[SNAP, .5], [.3, scr ? 2.2 : .5], [.48, scr ? 1.1 : .6], [1, runTime(dist(thru, endXY))]] : [[SNAP, .5], [.28, ri === 8 ? 2 : .75], [.45, .8], [1, runTime(dist(thru, endXY))]];
      ball.push({t0:SNAP, t1:SNAP + .05, fly:[P(0,0), pos(QB, SNAP + .05)], h:0.3});
      if (ri !== 5) { ball.push({t0:SNAP + .05, t1:tH, follow:QB}); }
      ball.push({t0:tH, t1:1, follow:R});
      trails.push({p:R, t0:tH, t1:1, kind:'run'});
      carrier = R;
      result = td ? 'Touchdown' : `${gain > 0 ? '+' : ''}${gain} yds`;
      Dd.forEach((p, k) => go(p, [0.4, lerp([p.x0, p.y0], P(0.5, hole), k < 4 ? 0.4 : 0.25)], [1, lerp([p.x0, p.y0], endXY, k < 4 ? 0.35 + k * 0.06 : PURSUE[k])]));
    }
    // The tackler named in the play text closes onto the ball carrier.
    if (carrier && !td && !noTackle) {
      const tk = (t.match(new RegExp('\\((' + NAME + ')')) || [])[1];
      let best = null, bd = 1e9;
      for (const p of Dd) { const e = p.kf[p.kf.length - 1], dd = Math.hypot(e[1] - endXY[0], e[2] - endXY[1]); if (dd < bd) { bd = dd; best = p; } }
      if (best) { best.real = true; best.kf = [...best.kf.slice(0, 2), best.kf[best.kf.length - 1]];   // straight to the ball, using the whole play to get there
        best.kf[best.kf.length - 1] = [1, clampX(endXY[0] + dir * 1.1), clampY(endXY[1] + 0.4)]; if (tk && fav) tag(best, tk, defC.team.id); }   // tacklers appear in your favorite team's games
    }
    // A fumble adds a second act: the ball comes loose, someone recovers it and may run with it.
    const fm = carrier && t.match(new RegExp('(?:FUMBLES|MUFFS).*?recovered by ([A-Z]{2,3})-(' + NAME + ')(?: at ' + SPOT + ')?', 'i'));
    if (fm && (!noTackle || /^(Punt|Kickoff)$/.test(type))) {
      const own = GB_CODE(fm[1].toUpperCase()) === GB_CODE(offC.team.abbreviation), c = 0.7, tail = t.slice(fm.index + fm[0].length).split('PENALTY')[0];
      const spotRel = spotOf(fm[3]), looseXY = [clampX(spotRel != null ? 10 + rel(spotRel) : endXY[0]), clampY(endXY[1] + 2)];
      const to = spotOf((tail.match(new RegExp('(?:to|ob at) ' + SPOT)) || [])[1]);
      const retXY = to != null && yardsIn(tail) != null ? [clampX(10 + rel(to)), clampY(looseXY[1] * 0.8 + CY * 0.2)] : looseXY;
      for (const p of [...O, ...Dd]) for (const k of p.kf) k[0] *= c;
      for (const x of [...ball, ...trails]) { x.t0 *= c; x.t1 *= c; }
      phases = phases.map(([a, sec]) => [a * c, sec]);
      const endOf = p => p.kf[p.kf.length - 1].slice(1), pool = (own ? O : Dd).filter(p => p !== carrier && !p.key);
      const rec = pool.reduce((a, p) => dist(endOf(p), looseXY) < dist(endOf(a), looseXY) ? p : a);
      const gap = dist(endOf(rec), looseXY), gone = dist(looseXY, retXY);
      for (const p of [...O, ...Dd]) if (p !== rec) go(p, [1, lerp(endOf(p), retXY, p === carrier ? 0.1 : 0.45)]);
      rec.real = true;
      go(rec, [0.85, looseXY], [1, retXY]);
      tag(rec, fm[2], own ? offId : defC.team.id);
      ball.push({t0:c, t1:0.85, fly:[endXY, looseXY], h:0.8}, {t0:0.85, t1:1, follow:rec});
      if (gone > 0.5) trails.push({p:rec, t0:0.85, t1:1, kind:'run'});
      phases.push([0.85, Math.max(.7, gap / 7)], [1, gone > 0.5 ? runTime(gone) : .5]);
      endXY = retXY; result = own ? 'Fumble, kept' : 'Fumble lost';
    }
    // Whoever has the ball is always drawn, even when the text doesn't give a name we can read.
    if (carrier) carrier.key = true; else if (/^Field Goal/.test(type)) O[5].key = true;
    const ms = retime(phases, [...O, ...Dd], ball, trails);
    // Nobody outruns a real player: supporting players who can't get there in time fall short instead.
    for (const p of [...O, ...Dd]) if (!p.key && !p.real) for (let i = 1; i < p.kf.length; i++) {
      const a = p.kf[i - 1], b = p.kf[i], far = dist(a.slice(1), b.slice(1)), max = 6.5 * (b[0] - a[0]) * ms / 1000;
      if (far > max) [b[1], b[2]] = lerp(a.slice(1), b.slice(1), max / far);
    }
    // Favorite-team games draw all 22: give the unnamed circles real jersey numbers from each roster, by position.
    if (fav && rosterIdx) {
      const G = {OL:['OT','G','C','OL','T'], QB:['QB'], RB:['RB','FB'], TE:['TE'], WR:['WR'], DL:['DE','DT','NT','DL'], LB:['LB','OLB','ILB','MLB'], CB:['CB'], S:['S','FS','SS']};
      const fill = (team, list, slots) => {
        const used = new Set(list.filter(p => p.num).map(p => p.num)), pool = rosterIdx.filter(r => r.teamId === team && r.num);
        list.forEach((p, k) => {
          if (p.num) return;
          const want = G[slots[k]] || [], r = pool.find(r => want.includes(r.pos) && !used.has(r.num)) || pool.find(r => !used.has(r.num));
          if (r) { p.num = r.num; used.add(r.num); }
        });
      };
      fill(offId, O, ['OL','OL','OL','OL','OL','QB','RB','TE','WR','WR','WR']);
      fill(defC.team.id, Dd, ['DL','DL','DL','DL','LB','LB','LB','CB','CB','S','S']);
    }
    const fdD = pl.start.down > 0 ? Math.min(pl.start.distance || 0, (dir > 0 ? 100 - yl : yl)) : 0;
    return {ms, pl, evId, dir, realDir, fav, losX, fdX: fdD ? losX + dir * fdD : null, O, Dd, ball, trails, endXY, result, td,
      ...teamColors(offC.team, defC.team),
      offTeam:offC.team, defTeam:defC.team,
      home, away, homeColor:'#' + (home.team.color || '333'), awayColor:'#' + (away.team.color || '333')};
  }
  const rgb = c => { c = c.replace('#', ''); if (c.length === 3) c = [...c].map(x => x + x).join(''); return [0, 2, 4].map(i => parseInt(c.slice(i, i + 2), 16) || 0); };
  const lum = c => { const [r, g, b] = rgb(c); return (0.299 * r + 0.587 * g + 0.114 * b) / 255; };
  const near = (a, b) => { const x = rgb(a), y = rgb(b); return Math.hypot(x[0] - y[0], x[1] - y[1], x[2] - y[2]) < 90; };
  const FIELD_GREEN = '#2f7d3a';
  function teamColors(o, d) {
    const hex = v => /^[0-9a-f]{6}$/i.test(v || '') ? '#' + v : null;
    let oc = hex(o.color) || '#333333', dc = hex(d.color) || '#dddddd';
    if (near(oc, FIELD_GREEN) && hex(o.alternateColor)) oc = hex(o.alternateColor);
    if ((near(dc, oc) || near(dc, FIELD_GREEN)) && hex(d.alternateColor)) dc = hex(d.alternateColor);
    if (near(dc, oc)) dc = lum(oc) > 0.5 ? '#111111' : '#ffffff';
    return {offColor:oc, defColor:dc, offInk:lum(oc) > 0.6 ? '#111' : '#fff', defInk:lum(dc) > 0.6 ? '#111' : '#fff'};
  }
  function ballAt(sc, t) {
    for (const ph of sc.ball) if (t <= ph.t1) {
      const u = Math.max(0, Math.min(1, (t - ph.t0) / ((ph.t1 - ph.t0) || 1)));
      if (ph.hold) return [...ph.hold, 0];
      if (ph.follow) return [...hand(ph.follow, t), 0];
      const xy = lerp(ph.fly[0], ph.fly[1], u); return [xy[0], xy[1], ph.h * Math.sin(Math.PI * u)];
    }
    const l = sc.ball[sc.ball.length - 1];
    if (l.hold) return [...l.hold, 0];
    if (l.follow) return [...hand(l.follow, 1), 0];
    return [...l.fly[1], 0];
  }

  // ---------- drawing ----------
  const el = (tag, attrs, parent, text) => { const e = document.createElementNS(SVGNS, tag); for (const k in attrs) e.setAttribute(k, attrs[k]); if (text != null) e.textContent = text; if (parent) parent.appendChild(e); return e; };
  const safeColor = c => /^#[0-9a-f]{3,6}$/i.test(c) ? c : '#555';
  // The field is drawn lengthwise in yards, then turned upright so the offense always moves up the screen.
  const WIDE = matchMedia('(min-width:1000px)');
  const VERTICAL = false;   // sideways, like TV; set to true for an upright field
  const turn = dir => !VERTICAL ? {t:'', a:0} : dir > 0 ? {t:'translate(0 120) rotate(-90)', a:90} : {t:'translate(53.3 0) rotate(90)', a:-90};
  function drawField(sc) {
    let root;
    if (sc.multi) { root = F.root; sc.a = 0; sc.vx = 0; sc.vw = 120; }   // live-day replay: add this play on top of the shared field
    else {
    svg.textContent = '';
    const T = turn(sc.dir); sc.a = T.a;
    root = F.root = el('g', {transform:T.t}, svg);
    // Zoom to the part of the field where the play happened, like a TV overhead shot.
    const xs = [sc.losX - sc.dir * 9, sc.losX + sc.dir * 4, sc.endXY[0] + sc.dir * 4, ...(sc.fdX != null ? [sc.fdX] : [])];
    const lo = Math.min(...xs) - 6, hi = Math.max(...xs) + 6, W = VERTICAL ? Math.min(120, Math.max(50, hi - lo)) : 120;   // horizontal: always the whole field, so the end zones stay put
    sc.vx = Math.max(0, Math.min(120 - W, (lo + hi) / 2 - W / 2)); sc.vw = W;
    svg.setAttribute('viewBox', VERTICAL ? `0 ${(sc.dir > 0 ? 120 - sc.vx - W : sc.vx).toFixed(2)} 53.3 ${W.toFixed(2)}` : `${(sc.vx - 3).toFixed(2)} 0 ${(W + 6).toFixed(2)} 53.3`);
    const up = (x, y) => `rotate(${sc.a} ${x} ${y})`;
    for (let i = 0; i < 20; i++) el('rect', {x:10 + i * 5, y:0, width:5, height:53.3, fill:i % 2 ? '#2b7535' : '#2f7d3a'}, root);
    const ez = (x, c, abbr, rot) => { el('rect', {x, y:0, width:10, height:53.3, fill:safeColor(c)}, root); el('text', {x:x + 5, y:CY, fill:'#fff', 'font-size':4.2, 'font-weight':800, 'text-anchor':'middle', 'dominant-baseline':'central', 'letter-spacing':.6, transform:VERTICAL ? up(x + 5, CY) : `rotate(${rot} ${x + 5} ${CY})`, opacity:.9}, root, abbr); };
    if (primeView() && sc.offTeam) {
      // Primetime tab only: team end zones. The offense always drives left to right, so the left end zone
      // is the one it defends (its own) and the right one belongs to the defense; they swap on a change of possession.
      const logo = t => safeUrl(t.logos?.[0]?.href || t.logo || teamList.find(x => x.id === t.id)?.logo || '');
      const tz = (x, t, rot) => {
        el('rect', {x, y:0, width:10, height:53.3, fill:safeColor('#' + (t.color || '1f5a27'))}, root);
        const src = logo(t), cx = x + 5;
        if (src) { const im = el('image', {href:src, x:cx - 4.2, y:CY - 4.2, width:8.4, height:8.4, transform:`rotate(${rot} ${cx} ${CY})`, preserveAspectRatio:'xMidYMid meet'}, root); im.setAttribute('opacity', .95); }
        for (const y of [CY - 15, CY + 15]) el('text', {x:cx, y, fill:'#fff', 'font-size':3.2, 'font-weight':800, 'text-anchor':'middle', 'dominant-baseline':'central', 'letter-spacing':.5, transform:`rotate(${rot} ${cx} ${y})`, opacity:.9}, root, t.abbreviation || '');
      };
      tz(0, sc.offTeam, -90); tz(110, sc.defTeam, 90);
    } else for (const x of [0, 110]) el('rect', {x, y:0, width:10, height:53.3, fill:'#1f5a27'}, root);   // plain green end zones
    uprights(root);
    const g = el('g', {stroke:'#fff', 'stroke-opacity':.6, 'stroke-width':.18}, root);
    for (let yd = 0; yd <= 100; yd += 5) el('line', {x1:10 + yd, y1:0, x2:10 + yd, y2:53.3, 'stroke-width':yd % 100 === 0 ? .35 : .18}, g);
    for (let yd = 1; yd < 100; yd++) if (yd % 5) for (const y of [0.4, 23.2, 29.4, 52.2]) el('line', {x1:10 + yd, y1:y, x2:10 + yd, y2:y + .7}, g);
    for (let yd = 10; yd < 100; yd += 10) { const n = yd > 50 ? 100 - yd : yd; for (const y of [5, 48.3]) el('text', {x:10 + yd, y, fill:'#fff', 'fill-opacity':.55, 'font-size':2.6, 'font-weight':700, 'text-anchor':'middle', 'dominant-baseline':'central', transform:up(10 + yd, y)}, root, n); }
    }
    const L = sc.layer = el('g', {}, root);
    el('line', {x1:sc.losX, y1:sc.multi ? 4 : 0, x2:sc.losX, y2:sc.multi ? 49.3 : 53.3, stroke:'#4c8dff', 'stroke-width':.45, 'stroke-opacity':sc.multi ? .7 : 1}, L);
    if (sc.fdX != null && !sc.multi) el('line', {x1:sc.fdX, y1:0, x2:sc.fdX, y2:53.3, stroke:'#ffd23f', 'stroke-width':.45}, L);
    sc.gTrail = el('g', {fill:'none', 'stroke-linecap':'round', 'stroke-linejoin':'round'}, L);
    sc.trailEls = sc.trails.map(tr => el('path', tr.kind === 'pass' ? {stroke:'#fff', 'stroke-width':.35, 'stroke-dasharray':'.9 .7'} : tr.kind === 'route' ? {stroke:'#fff', 'stroke-opacity':.45, 'stroke-width':.3} : {stroke:'#ffd23f', 'stroke-width':.55}, sc.gTrail));
    const gp = el('g', {}, L);
    // Only the players who touch the ball: the QB and his target on a pass, the runner on a run.
    sc.dots = [...sc.O, ...sc.Dd].filter(p => p.key || sc.fav).sort((a, b) => !!a.key - !!b.key).map(p => {   // favorite team: all 22 players
      const isO = p.side === 'o', c = safeColor(isO ? sc.offColor : sc.defColor);
      const outer = el('g', {}, gp), gg = el('g', {transform:`rotate(${sc.a})`}, outer);
      if (p.hl) el('circle', {r:1.75, fill:'none', stroke:'#e8251a', 'stroke-width':.45}, gg);
      el('circle', {r:1.15, fill:c, stroke:isO ? '#fff' : '#111', 'stroke-opacity':isO ? 1 : .55, 'stroke-width':.22}, gg);
      if (p.num) el('text', {'font-size':1.25, 'font-weight':800, fill:isO ? sc.offInk : sc.defInk, 'text-anchor':'middle', 'dominant-baseline':'central'}, gg, p.num);
      if (p.label) {
        const w = p.label.length * 0.95 + 1.2;
        const lg = el('g', {transform:`translate(0 ${isO ? -2.9 : 2.9})`}, gg);
        el('rect', {x:-w / 2, y:-1.05, width:w, height:2.1, rx:.5, fill:p.hl ? '#e8251a' : 'rgba(10,12,16,.82)'}, lg);
        el('text', {'font-size':1.45, 'font-weight':700, fill:'#fff', 'text-anchor':'middle', 'dominant-baseline':'central'}, lg, p.label);
      }
      return {p, g:outer};
    });
    sc.shadow = el('ellipse', {rx:.55, ry:.35, fill:'#000', 'fill-opacity':.35}, L);
    sc.ballEl = el('ellipse', {rx:.62, ry:.4, fill:'#7a4318', stroke:'#fff', 'stroke-width':.12}, L);
    sc.res = el('g', {opacity:0}, L);
  }
  // A ball in the air is drawn a little higher up the screen than its shadow.
  const lift = (sc, z) => VERTICAL ? [sc.dir * z * 0.55, 0] : [0, -z * 0.55];
  function frame(sc, t) {
    for (const d of sc.dots) { const [x, y] = at(d.p.kf, t); d.g.setAttribute('transform', `translate(${x.toFixed(2)} ${y.toFixed(2)})`); }
    const [bx, by, bz] = ballAt(sc, t);
    sc.shadow.setAttribute('cx', bx); sc.shadow.setAttribute('cy', by);
    const [lx, ly] = lift(sc, bz); sc.ballEl.setAttribute('cx', bx + lx); sc.ballEl.setAttribute('cy', by + ly);
    const s = 1 + bz * 0.06; sc.ballEl.setAttribute('rx', .62 * s); sc.ballEl.setAttribute('ry', .4 * s);
    sc.trails.forEach((tr, i) => {
      if (t <= tr.t0) { sc.trailEls[i].setAttribute('d', ''); return; }
      const t1 = Math.min(t, tr.t1), pts = [];
      for (let k = 0; k <= 40; k++) {
        const tt = tr.t0 + (t1 - tr.t0) * k / 40;
        if (tr.ball) { const b = ballAt(sc, tt); const [lx, ly] = lift(sc, b[2]); pts.push([b[0] + lx, b[1] + ly]); } else pts.push(at(tr.p.kf, tt));
      }
      sc.trailEls[i].setAttribute('d', 'M' + pts.map(p => p[0].toFixed(2) + ' ' + p[1].toFixed(2)).join('L'));
    });
    if (t >= 1 && !sc.res.firstChild) {
      const [x, y] = sc.endXY, w = sc.result.length * 0.72 + 1.4;
      // On screen: above the ball carrier, unless that runs off the top of the view.
      let pg;
      if (VERTICAL) {
        const edge = sc.dir > 0 ? sc.vx + sc.vw : sc.vx, off = Math.abs(edge - x) > 9 ? -6.2 : 5.2;
        const sxc = Math.max(w / 2 + 1, Math.min(52.3 - w / 2, sc.dir > 0 ? y : 53.3 - y)), yy = sc.dir > 0 ? sxc : 53.3 - sxc;
        pg = el('g', {transform:`translate(${x} ${yy}) rotate(${sc.a}) translate(0 ${off})`}, sc.res);
      } else {
        const cx = Math.max(sc.vx + w / 2 + 1, Math.min(sc.vx + sc.vw - w / 2 - 1, x)), cy = y > 7 ? y - 5.1 : y + 3.6;
        pg = el('g', {transform:`translate(${cx} ${cy})`}, sc.res);
      }
      el('rect', {x:-w / 2, y:-.9, width:w, height:1.8, rx:.5, fill:sc.td ? '#e8251a' : '#0e1013', 'fill-opacity':.85}, pg);
      el('text', {x:0, y:0, 'font-size':1.1, 'font-weight':800, fill:'#fff', 'text-anchor':'middle', 'dominant-baseline':'central', 'letter-spacing':.1}, pg, sc.result.toUpperCase());
      sc.res.setAttribute('opacity', 1);
    }
  }
  function play(animate) {
    cancelAnimationFrame(F.raf);
    const sc = F.scene; if (!sc) return;
    if (!animate || reduce.matches) { frame(sc, 1); return; }
    F.start = performance.now();
    const step = now => { const t = Math.min(1, (now - F.start) / sc.ms); frame(sc, t); if (t < 1) F.raf = requestAnimationFrame(step); else if (F.rp) queueNext(900); };
    F.raf = requestAnimationFrame(step);
  }
  // ---------- replay a whole game, every pass and run by both offenses, in order ----------
  // Scroll so the field sits just under the sticky header.
  function toField() { if (WIDE.matches) return; const top = $('field').getBoundingClientRect().top + scrollY - document.querySelector('header').offsetHeight - 8; scrollTo({top:Math.max(0, top), behavior:reduce.matches ? 'auto' : 'smooth'}); }
  function queueNext(ms) { clearTimeout(F.rp.timer); F.rp.timer = setTimeout(nextReplay, ms); }
  function nextReplay() {
    const rp = F.rp; if (!rp) return;
    clearTimeout(rp.timer);
    if (rp.i + 1 >= rp.items.length) { stopReplay(); return; }
    rp.i++;
    const it = rp.items[rp.i];
    for (const x of playPoints(it.pl, +S.fmt)) if (x.mine) rp.mine = Math.round((rp.mine + x.v) * 10) / 10;
    show(it, true);
    if (reduce.matches) queueNext(2500);
  }
  async function startReplay(evId) {
    stopReplay(true); stopLive(true);
    $('fsit').innerHTML = '<b>Loading the game…</b>';
    let sum = S.summaries[evId];
    try { if (!sum) sum = await getJSON(API + 'summary?event=' + evId); } catch (e) { $('fsit').innerHTML = '<b>Could not load that game.</b>' + esc(e.message); return; }
    const plays = [], seen = new Set();
    for (const d of [...(sum.drives?.previous || []), ...(sum.drives?.current ? [sum.drives.current] : [])])
      for (const pl of d.plays || []) { if (seen.has(pl.id)) continue; seen.add(pl.id); if (FULL.test(pl.type?.text || '') && pl.start?.yardLine != null && pl.start?.team?.id && !/\bno play\b|\bkneels\b/i.test(playText(pl))) plays.push(pl); }
    if (!plays.length) { $('fsit').innerHTML = '<b>No passes or runs in that game yet.</b>'; return; }
    F.rp = {items:plays.map(pl => ({ev:evId, pl, sum})), i:-1, timer:0, mine:0, label:''};
    if (!rosterIdx) { try { await loadIndex(); } catch {} }
    toField();
    nextReplay();
  }
  // Replay one day of football (say last Sunday): only your teams' and players' passes and runs, across all their games, in the order they happened.
  async function startDay(ymd) {
    stopReplay(true);
    $('fsit').innerHTML = '<b>Loading that day\'s games…</b>';
    try {
      const sb = await getJSON(API + 'scoreboard?dates=' + ymd);
      const ids = followedTeamIds();
      const evs = (sb.events || []).filter(ev => ev.status.type.state !== 'pre' && ev.competitions[0].competitors.some(c => ids.has(c.team.id)));
      if (!evs.length) { $('fsit').innerHTML = '<b>None of your teams or players played that day.</b>'; return; }
      const items = [];
      await Promise.all(evs.map(async ev => {
        const sum = await getJSON(API + 'summary?event=' + ev.id), seen = new Set();
        for (const d of [...(sum.drives?.previous || []), ...(sum.drives?.current ? [sum.drives.current] : [])])
          for (const pl of d.plays || []) { if (seen.has(pl.id)) continue; seen.add(pl.id); if (ok(pl)) items.push({ev:ev.id, pl, sum, t:Date.parse(pl.wallclock || 0) || 0}); }
      }));
      items.sort((a, b) => a.t - b.t || (+a.pl.sequenceNumber || 0) - (+b.pl.sequenceNumber || 0));
      const timed = items.filter(x => x.t);
      if (!timed.length) { $('fsit').innerHTML = '<b>No passes or runs by your players that day.</b>'; return; }
      const day = new Date(+ymd.slice(0, 4), +ymd.slice(4, 6) - 1, +ymd.slice(6, 8)).toLocaleDateString([], {weekday:'short', month:'short', day:'numeric'});
      if (!rosterIdx) { try { await loadIndex(); } catch {} }
      startLive(timed, day + ', ' + evs.length + ' game' + (evs.length === 1 ? '' : 's'));
    } catch (e) { $('fsit').innerHTML = '<b>Could not load that day.</b>' + esc(e.message); }
  }
  // ---------- live-day replay: plays start at their real kickoff-to-whistle times (sped up), several games can overlap on one field ----------
  const SPEEDS = [1, 5, 10, 30, 60];
  // Goal posts seen from above: a yellow crossbar on each end line.
  function uprights(root) {
    // Crossbar over the back line of each end zone; the post that holds it stands just outside the field.
    root.insertBefore(el('rect', {x:-3, y:0, width:126, height:53.3, fill:'#163d1c'}), root.firstChild);
    for (const x of [0, 120]) {
      const out = x ? 2.2 : -2.2;
      el('line', {x1:x, y1:CY, x2:x + out, y2:CY, stroke:'#ffd23f', 'stroke-width':.45}, root);
      el('circle', {cx:x + out, cy:CY, r:.45, fill:'#ffd23f'}, root);
      el('line', {x1:x, y1:CY - 3.08, x2:x, y2:CY + 3.08, stroke:'#ffd23f', 'stroke-width':.55, 'stroke-linecap':'round'}, root);
    }
  }
  function bgShared() {
    svg.textContent = ''; svg.setAttribute('viewBox', '-3 0 126 53.3');
    const root = F.root = el('g', {}, svg);
    for (let i = 0; i < 20; i++) el('rect', {x:10 + i * 5, y:0, width:5, height:53.3, fill:i % 2 ? '#2b7535' : '#2f7d3a'}, root);
    for (const x of [0, 110]) el('rect', {x, y:0, width:10, height:53.3, fill:'#1f5a27'}, root);
    uprights(root);
    const g = el('g', {stroke:'#fff', 'stroke-opacity':.6, 'stroke-width':.18}, root);
    for (let yd = 0; yd <= 100; yd += 5) el('line', {x1:10 + yd, y1:0, x2:10 + yd, y2:53.3, 'stroke-width':yd % 100 === 0 ? .35 : .18}, g);
    for (let yd = 1; yd < 100; yd++) if (yd % 5) for (const y of [0.4, 23.2, 29.4, 52.2]) el('line', {x1:10 + yd, y1:y, x2:10 + yd, y2:y + .7}, g);
    for (let yd = 10; yd < 100; yd += 10) for (const y of [5, 48.3]) el('text', {x:10 + yd, y, fill:'#fff', 'fill-opacity':.55, 'font-size':2.6, 'font-weight':700, 'text-anchor':'middle', 'dominant-baseline':'central'}, root, yd > 50 ? 100 - yd : yd);
  }
  function startLive(items, label) {
    stopReplay(true); stopLive(true); cancelAnimationFrame(F.raf);
    F.multi = {items, idx:0, speed:10, simStart:items[0].t - 3000, realStart:performance.now(), scenes:[], mine:0, tot:{}, n:0, label, last:null, hdrAt:0};
    F.scene = null; bgShared(); buttons(); toField(); renderTeam({}, label);
    const tf = t => new Date(t).toLocaleTimeString([], {hour:'numeric', minute:'2-digit'});
    F.multi.t0 = items[0].t - 3000; F.multi.t1 = items[items.length - 1].t + 5000;
    $('fseek0').textContent = tf(F.multi.t0); $('fseek1').textContent = tf(F.multi.t1); $('fseek').value = 0;
    F.raf = requestAnimationFrame(tick);
  }
  function liveHeader(simT) {
    const M = F.multi, clock = new Date(simT).toLocaleTimeString([], {hour:'numeric', minute:'2-digit', second:'2-digit'});
    let last = '';
    if (M.last) {
      const pl = M.last.pl, c = M.last.sum.header.competitions[0], off = c.competitors.find(x => x.team.id === pl.start.team.id)?.team.abbreviation || '';
      const pp = playPoints(pl, +S.fmt);
      last = `<br>Latest: ${esc(off)} ${esc(headline(pl).w)}, Q${esc(pl.period?.number)} ${esc(pl.clock?.displayValue || '')}` + (pp.length ? `<span class="pp fpts">${ptsChips(pp)}</span>` : '');
    }
    $('fsit').innerHTML = `<b>${esc(M.label)} · ${esc(clock)}</b>${esc(M.n)} of ${esc(M.items.length)} plays${S.players.length ? ' · your players ' + esc(M.mine.toFixed(1)) + ' pts' : ''}${last}`;
  }
  function tick(now) {
    const M = F.multi; if (!M) return;
    const simT = M.simStart + (now - M.realStart) * M.speed;
    let fresh = false;
    while (M.idx < M.items.length && M.items[M.idx].t <= simT) {
      const it = M.items[M.idx++]; M.n++;
      for (const x of playPoints(it.pl, +S.fmt)) if (x.mine) { M.mine = Math.round((M.mine + x.v) * 10) / 10; M.tot[x.id] = Math.round(((M.tot[x.id] || 0) + x.v) * 10) / 10; }
      fresh = true; M.last = it;
      // Already over with a newer play also done (background tab, or after a slide): just count it.
      const later = M.idx < M.items.length && M.items[M.idx].t <= simT;
      if (simT - it.t > D * M.speed && later) continue;
      let sc; try { sc = build(it.ev, it.pl, it.sum); } catch { continue; }
      sc.multi = true; drawField(sc); sc.t0 = now - (simT - it.t) / M.speed;
      // A play stays on the field until the next one starts.
      for (const o of M.scenes) if (o.next == null) o.next = sc.t0;
      M.scenes.push(sc);
    }
    M.scenes = M.scenes.filter(sc => {
      const age = now - sc.t0; frame(sc, Math.min(1, age / sc.ms));
      if (sc.next == null) return true;
      const fadeFrom = Math.max(sc.t0 + sc.ms, sc.next);
      if (now > fadeFrom + 600) { sc.layer.remove(); return false; }
      if (now > fadeFrom) sc.layer.setAttribute('opacity', Math.max(0, 1 - (now - fadeFrom) / 600));
      return true;
    });
    if (fresh) renderTeam(M.tot, M.label);
    if (fresh || now - M.hdrAt > 500) { M.hdrAt = now; liveHeader(simT); if (!M.dragging) $('fseek').value = Math.round((simT - M.t0) / (M.t1 - M.t0) * 1000); }
    // At the end, keep the clock parked on the last play so the slider still works.
    if (M.idx >= M.items.length && simT > M.t1 + D * M.speed) { M.simStart = M.t1; M.realStart = now; }
    F.raf = requestAnimationFrame(tick);
  }
  // Slide along the day: jump the replay clock, then recount everything up to that moment.
  function seek(frac) {
    const M = F.multi; if (!M) return;
    for (const sc of M.scenes) sc.layer.remove();
    Object.assign(M, {scenes:[], idx:0, n:0, mine:0, tot:{}, last:null, simStart:M.t0 + frac * (M.t1 - M.t0), realStart:performance.now()});
    renderTeam({}, M.label);
  }
  $('fseek').addEventListener('input', e => { if (F.multi) { F.multi.dragging = true; seek(e.target.value / 1000); } });
  $('fseek').addEventListener('change', () => { if (F.multi) F.multi.dragging = false; });
  function setSpeed() {
    const M = F.multi; if (!M) return;
    const now = performance.now(), simT = M.simStart + (now - M.realStart) * M.speed;
    M.speed = SPEEDS[(SPEEDS.indexOf(M.speed) + 1) % SPEEDS.length]; M.simStart = simT; M.realStart = now; buttons();
  }
  function stopLive(quiet) {
    if (!F.multi) return;
    cancelAnimationFrame(F.raf); F.multi = null;
    if (!quiet) { F.key = null; update(); }
  }
  function stopReplay(quiet) {
    if (!F.rp) return;
    clearTimeout(F.rp.timer); F.rp = null;
    if (!quiet) { F.key = null; update(); }
  }
  function replayable() {
    const ev = S.events.find(e => e.id === S.game) || S.events.filter(e => e.status.type.state !== 'pre').sort((a, b) => Date.parse(b.date) - Date.parse(a.date))[0];
    return ev && ev.status.type.state !== 'pre' ? ev : null;
  }
  function buttons() {
    $('fseekbox').hidden = !F.multi;
    $('fnext').hidden = !F.rp && !F.multi;
    $('fnext').textContent = F.multi ? F.multi.speed + '× speed' : 'Next';
    $('freplay').hidden = !F.scene || !!F.rp || !!F.multi;
    $('fgame').hidden = !!F.rp || !!F.multi || !replayable();
    $('flive').hidden = !F.pin && !F.rp && !F.multi;
    $('flive').textContent = F.rp || F.multi ? 'Stop' : 'Back to live';
  }
  const spot = (sc, yl) => yl === 50 ? '50' : yl < 50 ? sc.home.team.abbreviation + ' ' + yl : sc.away.team.abbreviation + ' ' + (100 - yl);
  function show(tg, animate) {
    try { F.scene = build(tg.ev, tg.pl, tg.sum); } catch (e) { F.scene = null; empty('This play could not be drawn.'); return; }
    const sc = F.scene, pl = tg.pl, st = pl.start;
    drawField(sc);
    const off = st.team.id === sc.home.team.id ? sc.home.team : sc.away.team;
    const dn = st.down > 0 ? `${['', '1st', '2nd', '3rd', '4th'][st.down]} & ${st.distance >= (sc.realDir > 0 ? 100 - st.yardLine : st.yardLine) ? 'Goal' : st.distance} at ` : '';
    const hl = headline(pl);
    const prog = F.rp ? ` · play ${F.rp.i + 1} of ${F.rp.items.length}${F.rp.label ? ' · ' + F.rp.label : ''}${S.players.length ? ' · your players ' + F.rp.mine.toFixed(1) + ' pts so far' : ''}` : '';
    $('fsit').innerHTML = `<b class="${sc.td ? 'td' : ''}">${esc(off.abbreviation)} ${esc(hl.w)}</b>${esc(dn + spot(sc, +st.yardLine))} · Q${esc(pl.period?.number)} ${esc(pl.clock?.displayValue || '')}${esc(prog)}` + ((pp => pp.length ? `<span class="pp fpts">${ptsChips(pp)}</span>` : '')(playPoints(pl, +S.fmt)));
    svg.setAttribute('aria-label', 'Field view: ' + (pl.text || ''));
    buttons();
    play(animate);
  }
  // With nothing to draw yet, keep an empty field on screen and say what's next.
  function empty(msg) {
    cancelAnimationFrame(F.raf);
    svg.textContent = ''; svg.setAttribute('viewBox', VERTICAL ? '0 35 53.3 50' : '-3 0 126 53.3');
    const T = turn(1), root = el('g', {transform:T.t}, svg), up = (x, y) => `rotate(${T.a} ${x} ${y})`;
    for (let i = 0; i < 20; i++) el('rect', {x:10 + i * 5, y:0, width:5, height:53.3, fill:i % 2 ? '#2b7535' : '#2f7d3a'}, root);
    for (const x of [0, 110]) el('rect', {x, y:0, width:10, height:53.3, fill:'#1f5a27'}, root);
    uprights(root);
    const g = el('g', {stroke:'#fff', 'stroke-opacity':.5, 'stroke-width':.18}, root);
    for (let yd = 0; yd <= 100; yd += 5) el('line', {x1:10 + yd, y1:0, x2:10 + yd, y2:53.3}, g);
    for (let yd = 10; yd < 100; yd += 10) for (const y of [5, 48.3]) el('text', {x:10 + yd, y, fill:'#fff', 'fill-opacity':.5, 'font-size':2.6, 'font-weight':700, 'text-anchor':'middle', 'dominant-baseline':'central', transform:up(10 + yd, y)}, root, yd > 50 ? 100 - yd : yd);
    const fs = VERTICAL ? Math.min(2.1, 46 / (msg.length * 0.56)) : 2.3, w = msg.length * fs * 0.56 + 4;
    const pg = el('g', {transform:`translate(60 ${CY}) rotate(${T.a})`}, root);
    el('rect', {x:-w / 2, y:-2.4, width:w, height:4.8, rx:1.2, fill:'rgba(10,12,16,.82)'}, pg);
    el('text', {x:0, y:0, 'font-size':fs, 'font-weight':700, fill:'#fff', 'text-anchor':'middle', 'dominant-baseline':'central'}, pg, msg);
    svg.setAttribute('aria-label', 'Field view: ' + msg);
    buttons();
  }
  function emptyMsg() {
    if (!S.loaded) return ['Loading plays…', 'Field view'];
    if (primeView() && !S.events.length) return ['No night games this week', 'Primetime'];
    if (!primeView() && !S.teams.length && !S.players.length) return ['Follow players to see their plays here', 'Field view'];
    const next = S.events.filter(ev => ev.status.type.state === 'pre').sort((a, b) => Date.parse(a.date) - Date.parse(b.date))[0];
    if (S.events.some(ev => ev.status.type.state === 'in')) return [primeView() ? 'Waiting for the next play' : 'Waiting for your players\' next pass or run', 'Live'];
    if (next) return ['Next up: ' + next.shortName + ', ' + new Date(next.date).toLocaleString([], {weekday:'short', hour:'numeric', minute:'2-digit'}), 'No plays yet'];
    return ['No passes or runs by your players this week', 'Field view'];
  }
  function update() {
    if (F.rp || F.multi) return;
    const tg = target();
    if (!tg) {
      const [msg, head] = emptyMsg(), k = 'empty:' + msg;
      if (F.key !== k) { F.key = k; F.scene = null; empty(msg); $('fsit').innerHTML = `<b>${esc(head)}</b>Plays draw here as they happen.`; }
      return;
    }
    if (!rosterIdx && !F.indexAsked) { F.indexAsked = true; loadIndex().then(() => { if (F.scene) show({ev:F.scene.evId, pl:F.scene.pl}, false); render(); }).catch(() => {}); }
    const k = keyOf(tg.ev, tg.pl);
    buttons();
    if (k === F.key) return;
    F.key = k;
    show(tg, true);
  }
  $('freplay').addEventListener('click', () => { if (F.scene) play(true); });
  $('fgame').addEventListener('click', () => { const ev = replayable(); if (ev) startReplay(ev.id); });
  $('fnext').addEventListener('click', () => { if (F.multi) { setSpeed(); return; } cancelAnimationFrame(F.raf); nextReplay(); });
  $('flive').addEventListener('click', () => { if (F.multi) { stopLive(); return; } if (F.rp) { stopReplay(); return; } F.pin = null; F.key = null; update(); for (const b of $('feed').querySelectorAll('[data-watch]')) b.setAttribute('aria-pressed', 'false'); });
  return {
    ok, update,
    reset: () => { stopReplay(true); stopLive(true); F.pin = null; F.key = null; },
    pinned: () => F.pin,
    replay: startReplay,
    replayDay: startDay,
    live: () => !!F.multi,
    // Test hook: build one play's animation without drawing it, to check for crashes and odd positions.
    test(sum, pl) { const sc = build(sum.header.id, pl, sum); return {O:sc.O, Dd:sc.Dd, endXY:sc.endXY, ball:sc.ball.length, result:sc.result, ms:sc.ms, scene:sc, ballAt:t => ballAt(sc, t), pos:(p, t) => at(p.kf, t)}; },
    okPlay: pl => ok(pl),
    pin(k) { stopReplay(true); stopLive(true); F.pin = k; F.key = null; update(); toField(); },
  };
})();
// ---------- my starters: a running total like a fantasy matchup screen ----------
const SLOT_ORDER = {QB:0, RB:1, WR:2, TE:3, FLEX:4, K:5, PK:5};
function gameFor(teamId) { return S.events.find(ev => ev.competitions[0].competitors.some(c => c.team.id === teamId)); }
function renderTeam(totals, replay) {
  const st = S.starters.map(x => ({...x, p:S.players.find(p => p.id === x.id)})).filter(x => x.p)
    .sort((a, b) => (SLOT_ORDER[a.slot || a.p.pos] ?? 9) - (SLOT_ORDER[b.slot || b.p.pos] ?? 9));
  const box = $('team');
  if (!replay && S.league && !S.week && S.match) { renderMatch(); return; }
  const leagueNote = !replay && S.league && !S.week && S.matchErr ? `<p class="hint">${esc(S.matchErr)}</p>` : '';
  const dst = replay ? {} : defTotals();
  if (!st.length && !(S.defs.length && !replay)) {
    box.hidden = primeView() || !S.players.length;
    put('team', `<div class="thead"><h2>My starters</h2></div><p class="hint">Open Following to link your ESPN fantasy team, or tap the star next to a player to add up your lineup here.</p>${leagueNote}`);
    return;
  }
  let tot = 0, proj = 0, hasProj = false, left = 0;
  const rows = st.map(x => {
    const v = totals[x.id] || 0; tot += v;
    if (x.proj != null) { proj += x.proj; hasProj = true; }
    const ev = replay ? null : gameFor(x.p.teamId), state = replay ? '' : ev?.status.type.state;
    const when = replay ? '' : !ev ? (S.loaded ? 'Bye or no game' : '') : state === 'pre' ? new Date(ev.date).toLocaleString([], {weekday:'short', hour:'numeric', minute:'2-digit'}) : state === 'in' ? ev.status.type.shortDetail : 'Final';
    if (!replay && (!ev || state !== 'post')) left++;
    const opp = ev ? ev.competitions[0].competitors.find(c => c.team.id !== x.p.teamId)?.team.abbreviation : '';
    return `<li class="${state === 'in' ? 'live' : ''}"><span class="slot">${esc(x.slot || x.p.pos)}</span><img class="face" alt="" src="${esc(faceUrl(x.p))}"><span class="nm">${esc(x.p.name)}<small>${esc(x.p.teamAbbr)}${opp ? ' vs ' + esc(opp) : ''}${when ? ' · ' + esc(when) : ''}</small></span>${x.proj != null ? `<span class="proj">${esc(x.proj.toFixed(1))}</span>` : '<span class="proj"></span>'}<b class="pt">${esc(v.toFixed(1))}</b></li>`;
  }).join('') + (replay ? '' : S.defs.map(d => {
    const r = dst[d.id], v = r ? r.pts : 0; tot += v;
    const ev = gameFor(d.id), state = ev?.status.type.state;
    const when = !ev ? (S.loaded ? 'Bye or no game' : '') : state === 'pre' ? new Date(ev.date).toLocaleString([], {weekday:'short', hour:'numeric', minute:'2-digit'}) : state === 'in' ? ev.status.type.shortDetail : 'Final';
    if (!ev || state !== 'post') left++;
    const opp = ev ? ev.competitions[0].competitors.find(c => c.team.id !== d.id)?.team.abbreviation : '';
    const line = r ? [r.sack && r.sack + ' sk', r.int && r.int + ' int', r.fr && r.fr + ' fr', r.td && r.td + ' TD', r.sf && r.sf + ' sfty', r.blk && r.blk + ' blk', r.pa + ' PA', r.ya != null && r.ya + ' YA'].filter(Boolean).join(', ') : '';
    return `<li class="${state === 'in' ? 'live' : ''}"><span class="slot">D/ST</span>${logoImg('face def', d.logo)}<span class="nm">${esc(d.abbr)} D/ST<small>${opp ? 'vs ' + esc(opp) : ''}${when ? ' · ' + esc(when) : ''}${line ? ' · ' + esc(line) : ''}</small></span><span class="proj"></span><b class="pt">${esc(v.toFixed(1))}</b></li>`;
  }).join(''));
  const fmtName = {'1':'PPR', '0.5':'half PPR', '0':'standard'}[S.fmt];
  put('team', `<div class="thead"><div><h2>My starters${S.startWk ? ', week ' + esc(S.startWk) : ''}</h2><span class="hint">${replay ? 'Points as they happened' : left ? esc(left) + ' still to play' : 'All games final'}${hasProj ? ', projected ' + esc(proj.toFixed(1)) : ''}</span></div><span class="ttot">${esc(tot.toFixed(1))}</span></div>
    <ol class="tlist"><li class="cols" aria-hidden="true"><span></span><span></span><span></span><span class="proj">${hasProj ? 'Proj' : ''}</span><span class="pt">Points</span></li>${rows}</ol>
    <p class="hint">Estimated from the play-by-play with ${esc(fmtName)} scoring.</p>${leagueNote}`);
}
// ---------- fantasy matchup from a linked ESPN league ----------
// The league and team ids are typed or linked in by the reader and stay in this browser. ESPN answers this page
// directly for leagues that are viewable by the public. For a private league, a bookmark clicked on ESPN's own site
// opens Sideline and hands over the same data (see bridgeCode), so the ESPN sign-in never leaves ESPN's page.
const LEAGUE_API = 'https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/';
const SLOTS = {0:'QB', 1:'TQB', 2:'RB', 3:'FLEX', 4:'WR', 5:'FLEX', 6:'TE', 7:'OP', 16:'D/ST', 17:'K', 23:'FLEX'};
const SLOT_SORT = [0, 1, 2, 4, 6, 3, 5, 23, 7, 16, 17];
const BENCH = new Set([20, 21]);
const POS = {1:'QB', 2:'RB', 3:'WR', 4:'TE', 5:'K', 16:'D/ST'};
let leagueMeta = null, leagueAt = 0, leagueBusy = null, syncKey = '';

const ESPN_ORIGIN = 'https://fantasy.espn.com';
const LEAGUE_ASK = {
  meta: {views:['mTeam', 'mSettings', 'mStatus']},
  live: {views:['mMatchupScore', 'mLiveScoring'], filter:{schedule:{filterCurrentMatchupPeriod:{value:true}}}},
};
const askUrl = kind => `${LEAGUE_API}${S.league.season}/segments/0/leagues/${S.league.id}?` + LEAGUE_ASK[kind].views.map(v => 'view=' + v).join('&');
const askHeaders = kind => LEAGUE_ASK[kind].filter ? {'x-fantasy-filter':JSON.stringify(LEAGUE_ASK[kind].filter)} : {};
// Asks the ESPN tab that opened this one. Null if there is none, or it has moved on and stopped answering.
let bridgeId = 0;
function askBridge(kind) {
  const src = window.opener;
  if (!src || src.closed) return Promise.resolve(null);
  return new Promise(done => {
    const n = ++bridgeId;
    const end = v => { removeEventListener('message', hear); clearTimeout(t); done(v); };
    const hear = e => { if (e.origin === ESPN_ORIGIN && e.source === src && e.data?.sideline === n) end(e.data); };
    const t = setTimeout(end, 8e3, null);
    addEventListener('message', hear);
    src.postMessage({sidelineAsk:kind, league:S.league.id, n}, ESPN_ORIGIN);
  });
}
async function leagueJSON(kind) {
  const b = await askBridge(kind);
  S.bridged = !!b;
  let status, data;
  if (b) ({status, data} = b);
  else { const res = await fetch(askUrl(kind), {credentials:'include', cache:'no-store', headers:askHeaders(kind)}); status = res.status; if (res.ok) data = await res.json(); }
  if (status === 401 || status === 403) throw new Error(b ? 'signin' : 'private');
  if (!data) throw new Error(status === 404 ? 'missing' : String(status));
  return data;
}
// The bookmark: runs on fantasy.espn.com, opens Sideline and answers its two questions about this one league.
function bridgeCode() {
  const L = S.league, asks = Object.fromEntries(Object.keys(LEAGUE_ASK).map(k => [k, [askUrl(k), askHeaders(k)]]));
  const page = `${ESPN_ORIGIN}/football/team?leagueId=${L.id}&teamId=${L.team}&seasonId=${L.season}`;
  const code = `(()=>{const o=${JSON.stringify(location.origin)},a=${JSON.stringify(asks)};if(location.origin!==${JSON.stringify(ESPN_ORIGIN)}){location.href=${JSON.stringify(page)};return}if(!window.sidelineOn){window.sidelineOn=1;addEventListener('message',async e=>{const d=e.data||{},q=a[d.sidelineAsk];if(e.origin!==o||!q||d.league!==${JSON.stringify(L.id)})return;let m={sideline:d.n,status:0};try{const r=await fetch(q[0],{credentials:'include',cache:'no-store',headers:q[1]});m.status=r.status;if(r.ok)m.data=await r.json()}catch{}e.source.postMessage(m,o)})}window.open(${JSON.stringify(location.origin + location.pathname)},'sideline')})()`;
  return 'javascript:' + encodeURIComponent(code);
}
const LEAGUE_ERR = {
  private: 'Your ESPN league is private, so its scores come through your ESPN tab. Open ESPN on a computer and click your Sideline bookmark. To set up the bookmark, open Following.',
  signin: 'ESPN says you\'re signed out. Sign in on ESPN, then click your Sideline bookmark again.',
  missing: 'ESPN has no league with that number this season.',
  team: 'That team isn\'t in this league. Paste the address of your own team page.',
  bye: 'Your fantasy team has no matchup this week.',
};
// Share of the game still to play for one NFL team: 1 before kickoff, 0 when final or on a bye.
function gameLeft(teamId, week) {
  if (S.nflWeek != null && week !== S.nflWeek) return week > S.nflWeek ? 1 : 0;
  const ev = S.allEvents.find(e => e.competitions[0].competitors.some(c => c.team.id === String(teamId)));
  if (!ev) return 0;
  const st = ev.status;
  if (st.type.state !== 'in') return st.type.state === 'pre' ? 1 : 0;
  if (st.period > 4) return .05;
  return Math.min(1, Math.max(0, ((4 - st.period) * 900 + (st.clock || 0)) / 3600));
}
function readSide(side, week) {
  const rows = (side.rosterForCurrentScoringPeriod?.entries || []).map(e => {
    const p = e.playerPoolEntry.player, st = src => p.stats?.find(x => x.statSourceId === src && x.scoringPeriodId === week)?.appliedTotal;
    return {id:String(p.id), name:p.fullName, team:String(p.proTeamId), pos:POS[p.defaultPositionId] || '', slotId:e.lineupSlotId, slot:SLOTS[e.lineupSlotId] || '', proj:st(1) ?? 0, ceil:p.stats?.find(x => x.statSourceId === 1 && x.scoringPeriodId === week)?.appliedTotalCeiling ?? null, out:p.injuryStatus === 'OUT', pts:e.playerPoolEntry.appliedStatTotal ?? st(0) ?? 0};
  });
  const rank = x => { const i = SLOT_SORT.indexOf(x.slotId); return i < 0 ? 99 : i; };
  const starters = rows.filter(x => !BENCH.has(x.slotId)).sort((a, b) => rank(a) - rank(b));
  return {team:side.teamId, weekScore:side.pointsByScoringPeriod?.[week] ?? null, score:side.totalPointsLive ?? side.totalPoints ?? 0, projLive:side.totalProjectedPointsLive ?? side.totalProjectedPoints ?? null, starters, roster:rows};
}
async function readLeague() {
  if (!S.league) return;
  if (!leagueMeta) {
    const j = await leagueJSON('meta');
    if (!j.teams?.some(t => t.id === S.league.team)) throw new Error('team');
    const catchPts = j.settings.scoringSettings.scoringItems.find(x => x.statId === 53)?.points ?? 0;
    leagueMeta = {names:Object.fromEntries(j.teams.map(t => [t.id, (t.name || t.abbrev || 'Team ' + t.id).trim()])), periods:j.settings.scheduleSettings.matchupPeriods || {}, at:Date.now()};
    if (S.league.fresh) { delete S.league.fresh; save('sl.league', S.league); S.fmt = ['1', '0.5', '0'].find(f => +f === catchPts) || S.fmt; $('fmt').value = S.fmt; save('sl.fmt', S.fmt); }
  }
  const j = await leagueJSON('live');
  const m = j.schedule?.find(x => x.home?.teamId === S.league.team || x.away?.teamId === S.league.team);
  if (!m?.home || !m.away) throw new Error('bye');
  const week = j.scoringPeriodId, home = readSide(m.home, week), away = readSide(m.away, week);
  const [me, opp] = home.team === S.league.team ? [home, away] : [away, home];
  me.name = leagueMeta.names[me.team]; opp.name = leagueMeta.names[opp.team];
  S.match = {week, me, opp, at:Date.now(), weeks:(leagueMeta.periods[m.matchupPeriodId] || [week]).length};
  save('sl.match', S.match);
  await syncRoster(me, week);
}
// Win chance, worked out the way ESPN's FantasyCast page does: a bell curve around the difference in projected
// totals, as wide as the gap between each side's ceiling and projection for the players who still have time left.
function winChance(M) {
  const side = t => {
    let rest = 0, gap = 0, left = 0;
    for (const x of t.starters) {
      const f = gameLeft(x.team, M.week); if (!f) continue;
      left++; if (x.out) continue;
      rest += x.proj * f; gap += ((x.ceil || x.proj * 1.5) - x.proj) * f;
    }
    return {final:t.projLive ?? t.score + rest, gap, left};
  };
  const a = side(M.me), b = side(M.opp), sd = Math.sqrt((a.gap ** 2 + b.gap ** 2) / 2);
  let p;
  if (!sd) p = a.final === b.final ? .5 : a.final > b.final ? 1 : 0;
  else {
    const z = (a.final - b.final) / sd, t = 1 / (1 + .2316419 * Math.abs(z));
    const tail = Math.exp(-z * z / 2) / Math.sqrt(2 * Math.PI) * t * (.31938153 + t * (-.356563782 + t * (1.781477937 + t * (-1.821255978 + t * 1.330274429))));
    p = z > 0 ? 1 - tail : tail;
  }
  const done = !a.left && !b.left;
  return {p:done ? p : Math.min(.99, Math.max(.01, p)), done, me:a, opp:b};
}
// Follow the ESPN roster and copy its starting lineup. Players dropped in ESPN stop being followed; other follows stay.
async function syncRoster(me, week) {
  const key = JSON.stringify([week, me.roster.map(x => [x.id, x.slotId])]);
  if (key === syncKey) return;
  await loadIndex();
  const isDef = x => x.pos === 'D/ST';
  const find = x => rosterIdx.find(p => p.id === x.id) || squadIdx.find(p => p.id === x.id) || {id:x.id, name:x.name, first:x.name.split(' ')[0], last:x.name.split(' ').slice(1).join(' '), pos:x.pos, teamId:x.team, teamAbbr:teamList.find(t => t.id === x.team)?.abbr || '', face:'', num:''};
  const players = me.roster.filter(x => !isDef(x)).map(find), defs = me.starters.filter(isDef).map(x => teamList.find(t => t.id === x.team)).filter(Boolean);
  const merge = (cur, now, old) => [...cur.filter(x => !old.includes(x.id) && !now.some(y => y.id === x.id)), ...now];
  S.players = merge(S.players, players, S.synced.players);
  S.defs = merge(S.defs, defs, S.synced.defs);
  S.synced = {players:players.map(x => x.id), defs:defs.map(x => x.id)}; save('sl.synced', S.synced);
  S.starters = me.starters.filter(x => !isDef(x)).map(x => ({id:x.id, slot:x.slot, proj:x.proj}));
  S.startWk = String(week);
  persist(); syncKey = key;
  setTimeout(() => refresh(true));   // pull the games of any newly followed player
}
const leagueWait = live => !window.opener && Object.values(LEAGUE_ERR).includes(S.matchErr) ? 290e3 : live || S.matchErr ? 9e3 : 290e3;
// Called after each scoreboard check; asks ESPN for the matchup every 10 seconds during games, every 5 minutes otherwise.
function pollLeague(force) {
  if (!S.league || leagueBusy) return leagueBusy;
  const live = S.allEvents.some(e => e.status.type.state === 'in');
  if (!force && Date.now() - leagueAt < leagueWait(live)) return;
  leagueAt = Date.now();
  const L = S.league;
  leagueBusy = readLeague().then(() => { S.matchErr = ''; }, e => {
    if (L !== S.league) return;
    if (LEAGUE_ERR[e.message]) { if (!['private', 'signin'].includes(e.message)) S.match = null; S.matchErr = LEAGUE_ERR[e.message]; }
    else S.matchErr = 'Could not reach your ESPN league. Retrying.';
  }).then(() => { leagueBusy = null; if (L !== S.league) { leagueAt = 0; if (S.league) return pollLeague(true); } render(); });
  return leagueBusy;
}
const score = v => v.toFixed(Math.abs(v * 10 - Math.round(v * 10)) < 1e-6 ? 1 : 2);
function matchRows(side, week) {
  return side.starters.map(x => {
    const ev = week === S.nflWeek ? S.allEvents.find(e => e.competitions[0].competitors.some(c => c.team.id === x.team)) : null, state = ev?.status.type.state;
    const cs = ev?.competitions[0].competitors || [], mine = cs.find(c => c.team.id === x.team), other = cs.find(c => c.team.id !== x.team);
    const when = !ev ? 'No game this week' : state === 'pre' ? new Date(ev.date).toLocaleString([], {weekday:'short', hour:'numeric', minute:'2-digit'}) : state === 'in' ? ev.status.type.shortDetail : 'Final';
    const pic = x.pos === 'D/ST' ? logoImg('face def', mine?.team.logo) : `<img class="face" alt="" src="https://a.espncdn.com/i/headshots/nfl/players/full/${esc(encodeURIComponent(x.id))}.png">`;
    return `<li class="${state === 'in' ? 'live' : ''}"><span class="slot">${esc(x.slot)}</span>${pic}<span class="nm">${esc(x.name)}<small>${esc(mine?.team.abbreviation || '')}${other ? ' vs ' + esc(other.team.abbreviation) + ' · ' : ''}${esc(when)}</small></span><span class="proj">${esc(x.proj.toFixed(1))}</span><b class="pt">${esc(score(x.pts))}</b></li>`;
  }).join('');
}
function renderMatch() {
  const M = S.match;
  const w = winChance(M), pct = Math.round(w.p * 100);
  const result = M.me.score === M.opp.score ? 'Tied' : M.me.score > M.opp.score ? 'You won' : 'You lost';
  const cols = '<li class="cols" aria-hidden="true"><span></span><span></span><span></span><span class="proj">Proj</span><span class="pt">Points</span></li>';
  const side = (t, x, cls) => `<div class="mside ${cls}"><b class="mname">${esc(t.name)}</b><span class="ttot">${esc(score(t.score))}</span><span class="hint">${x.left ? `Projected ${esc(x.final.toFixed(1))}, ${x.left} left` : 'All players done'}${M.weeks > 1 && t.weekScore != null ? `<br>${esc(score(t.weekScore))} this week` : ''}</span></div>`;
  put('team', `<h2>Fantasy matchup, week ${esc(M.week)}</h2>
    <div class="mscore">${side(M.me, w.me, '')}${side(M.opp, w.opp, 'opp')}</div>
    <div class="mprob"><div class="mbar" role="img" aria-label="Win chance ${pct}%"><i style="width:${pct}%"></i></div><p><b>${w.done ? result : pct + '% chance to win'}</b>${w.done ? '' : `<span>${100 - pct}%</span>`}</p></div>
    ${S.matchErr ? `<p class="hint mstale">Last updated ${esc(new Date(M.at).toLocaleString([], {weekday:'short', hour:'numeric', minute:'2-digit'}))}. ${esc(S.matchErr)}</p>` : ''}
    <ol class="tlist">${cols}${matchRows(M.me, M.week)}</ol>
    <details id="oppd"${S.oppOpen ? ' open' : ''}><summary>${esc(M.opp.name)}'s starters</summary><ol class="tlist">${cols}${matchRows(M.opp, M.week)}</ol></details>
    <p class="hint">Scores and projections come from ESPN. The win chance follows the method on ESPN's FantasyCast page.${M.weeks > 1 ? ' This matchup lasts ' + esc(M.weeks) + ' weeks.' : ''}</p>`);
}
$('team').addEventListener('toggle', e => { if (e.target.id === 'oppd') S.oppOpen = e.target.open; }, true);
$('team').addEventListener('error', e => { if (e.target.matches?.('img.face') && e.target.src !== NO_FACE) e.target.src = NO_FACE; }, true);
function renderLeague() {
  const M = S.match;
  put('leaguebox', S.league
    ? `<p>${M && !S.matchErr ? `Linked to <b>${esc(M.me.name)}</b>. Your roster and starters update from ESPN.` : esc(S.matchErr || 'Connecting to ESPN.')}</p>${S.bridged || S.matchErr === LEAGUE_ERR.private || S.matchErr === LEAGUE_ERR.signin ? `<p class="hint">On a computer, drag this button to your bookmarks bar. Then open your league on ESPN and click the bookmark. Scores stay live while that ESPN tab stays open.</p><a class="bm" href="${esc(bridgeCode())}" data-bm>Sideline live</a> ` : ''}<button type="button" data-unlink>Unlink</button>`
    : `<p class="hint">Shows your matchup and keeps your roster and starters up to date. Open your team on ESPN and copy its address.</p><div class="lgo"><input id="lgurl" type="url" inputmode="url" autocomplete="off" placeholder="https://fantasy.espn.com/football/team?leagueId=..." aria-label="ESPN team address"><button type="button" data-link>Link</button></div><p class="hint" id="lgmsg" role="status"></p>`);
}
function linkLeague(text) {
  const id = text.match(/leagueId=(\d+)/i), team = text.match(/teamId=(\d+)/i), yr = text.match(/seasonId=(\d{4})/i);
  if (!id || !team) return false;
  const now = new Date();
  S.league = {id:id[1], team:+team[1], season:yr ? +yr[1] : now.getFullYear() - (now.getMonth() < 6 ? 1 : 0), fresh:true};
  save('sl.league', S.league); save('sl.match', null); S.match = null; S.matchErr = ''; leagueMeta = null; syncKey = '';
  pollLeague(true); render();
  return true;
}
$('leaguebox').addEventListener('click', e => {
  if (e.target.closest('[data-bm]')) e.preventDefault();
  if (e.target.closest('[data-link]') && !linkLeague($('lgurl').value)) $('lgmsg').textContent = 'That address has no league and team number. Open your own team page on ESPN and copy its full address.';
  if (e.target.closest('[data-unlink]')) { S.league = null; S.match = null; S.matchErr = ''; leagueMeta = null; syncKey = ''; S.synced = {players:[], defs:[]}; save('sl.league', null); save('sl.match', null); save('sl.synced', S.synced); render(); }
});
// ---------- fantasy defense (D/ST), ESPN standard scoring ----------
// Sack 1, interception 2, fumble recovery 2, defensive or return TD 6, safety 2, blocked kick 2,
// plus points-allowed and yards-allowed tiers. Counted from the play-by-play; never shown in the feed.
const PA_TIERS = [[0, 5], [6, 4], [13, 3], [17, 1], [27, 0], [34, -1], [45, -3], [Infinity, -5]];
const YA_TIERS = [[99, 5], [199, 3], [299, 2], [349, 0], [399, -1], [449, -3], [499, -5], [549, -6], [Infinity, -7]];
const tier = (T, v) => T.find(([max]) => v <= max)[1];
function dstPoints(sum, tid) {
  const comp = sum?.header?.competitions?.[0]; if (!comp) return null;
  const me = comp.competitors.find(c => c.team.id === tid), opp = comp.competitors.find(c => c.team.id !== tid); if (!me || !opp) return null;
  const c = {sack:0, int:0, fr:0, td:0, sf:0, blk:0};
  const seen = new Set(); let prev = {[me.homeAway]:0, [opp.homeAway]:0};
  for (const d of [...(sum.drives?.previous || []), ...(sum.drives?.current ? [sum.drives.current] : [])]) for (const pl of d.plays || []) {
    if (seen.has(pl.id)) continue; seen.add(pl.id);
    const ty = pl.type?.text || '', off = pl.start?.team?.id;
    let t = pl.text || ''; const r = t.search(/REVERSED\.\s*/i); if (r >= 0) t = t.slice(r);
    t = t.replace(/\(?\s*TWO-POINT CONVERSION ATTEMPT[\s\S]*$/i, '');
    const now = {home:+(pl.homeScore ?? prev.home), away:+(pl.awayScore ?? prev.away)};
    const mine = now[me.homeAway] - prev[me.homeAway]; prev = now;
    if (/\bno play\b/i.test(t)) continue;
    if (off && off !== tid) {
      if (/\bsacked\b/i.test(t)) c.sack++;
      if (/INTERCEPTED by/.test(t)) c.int++;
      if (/blocked (punt|field goal)/i.test(ty)) c.blk++;
    }
    // ESPN writes "RECOVERED by" in capitals only when the ball changes hands (offense, punts and kickoffs alike).
    // Only fumbles and muffs count (not onside kicks or blocked kicks), and on a normal snap only if the defense got it.
    if (/FUMBLES|MUFFS/i.test(t) && (KICK.test(t) || off !== tid))
      for (const m of t.matchAll(/RECOVERED by ([A-Z]{2,3})-/g)) if (GB_CODE(m[1]) === GB_CODE(me.team.abbreviation)) c.fr++;
    if (off && off !== tid && !KICK.test(t) && /FUMBLES[^.]*Touchback/i.test(t)) c.fr++;   // fumbled out of our end zone
    if (mine >= 6 && /return touchdown|interception return|fumble return|recovery.*touchdown|blocked.*touchdown/i.test(ty)) c.td++;
    if (mine === 2 && /safety/i.test(ty)) c.sf++;
  }
  const pa = +opp.score || 0;
  const ystat = (sum.boxscore?.teams || []).find(x => x.team.id === opp.team.id)?.statistics?.find(s => s.name === 'totalYards');
  const ya = ystat ? +ystat.displayValue || 0 : null;
  const pts = c.sack + 2 * c.int + 2 * c.fr + 6 * c.td + 2 * c.sf + 2 * c.blk + tier(PA_TIERS, pa) + (ya == null ? 0 : tier(YA_TIERS, ya));
  return {pts, pa, ya, ...c};
}
function defTotals() {
  const out = {};
  for (const t of S.defs) { const ev = gameFor(t.id); const sum = ev && ev.status.type.state !== 'pre' ? S.summaries[ev.id] : null; if (sum) { const r = dstPoints(sum, t.id); if (r) out[t.id] = r; } }
  return out;
}
// Hooks for checking point estimates against box scores (used for testing, harmless otherwise).
window.SidelineTest = {winChance, dstPoints, fantasy, nameRe, playPoints, Field, loadIndex, getIdx: () => rosterIdx};
// ---------- import a roster (from the Lineup Planner link, or pasted) ----------
// The link formats (#import=, #league?, #replay=, #replayday=, #primetime) are described in the README.
const TEAM_ALIAS = {LA:'LAR', WAS:'WSH', JAC:'JAX', LV:'LV', OAK:'LV', SD:'LAC', STL:'LAR'};
const normName = s => s.toLowerCase().normalize('NFD').replace(/[\u0300-\u036f]/g, '').replace(/[.'’]/g, '').replace(/\b(jr|sr|ii|iii|iv|v)\b/g, '').replace(/[^a-z]+/g, ' ').trim();
function parseList(text) {
  return text.split(/[\n;]+/).map(s => s.trim()).filter(Boolean).map(s => {
    let m = s.match(/^(.*?)\s*[|(,]\s*([A-Za-z]{2,3})\)?\s*$/);
    return m ? {name:m[1], team:m[2].toUpperCase()} : {name:s, team:''};
  });
}
const FANTASY = new Set(['QB','RB','WR','TE','PK','K','FB']);
function matchOne(it) {
  const n = normName(it.name), team = TEAM_ALIAS[it.team] || it.team;
  let c = rosterIdx.filter(p => normName(p.name) === n);
  if (c.length > 1 && team) c = c.filter(p => p.teamAbbr === team).length ? c.filter(p => p.teamAbbr === team) : c;
  if (c.length > 1) c = c.filter(p => FANTASY.has(p.pos)).length ? c.filter(p => FANTASY.has(p.pos)) : c;
  return c[0];
}
async function importPlayers(list, starters, wk) {
  await loadIndex();
  const added = [], missed = [];
  if (starters) {
    // Starters ride along with the roster: Name|TEAM|SLOT|PROJ
    S.starters = [];
    for (const it of starters) {
      const p = matchOne(it); if (!p) continue;
      if (!S.players.some(x => x.id === p.id)) S.players.push(p);
      S.starters.push({id:p.id, slot:it.slot || '', proj:Number.isFinite(it.proj) ? it.proj : null});
    }
    S.startWk = wk || null;
  }
  for (const it of list) {
    const p = matchOne(it);
    if (!p) { missed.push(it.name); continue; }
    if (!S.players.some(x => x.id === p.id)) S.players.push(p);
    added.push(p.name);
  }
  persist();
  const msg = $('impmsg');
  msg.textContent = `Following ${added.length} player${added.length === 1 ? '' : 's'} from your list.` + (missed.length ? ` Couldn't find: ${missed.join(', ')}. Add them with search.` : '');
  msg.hidden = false;
  refresh(true);
}
$('impgo').addEventListener('click', () => {
  const list = parseList($('implist').value);
  if (!list.length) return;
  importPlayers(list).then(() => { $('implist').value = ''; $('imp').open = false; }).catch(e => { $('impmsg').textContent = 'Import failed: ' + e.message; $('impmsg').hidden = false; });
});
function setView(v) {
  if (v !== 'mine' && v !== 'prime') return;
  if (v !== S.view) { S.view = v; save('sl.view', v); S.game = null; S.events = []; S.first = true; S.seen.clear(); S.limit = 150; S.loaded = false; Field.reset(); }
  render(); refresh(true);
}
$('views').addEventListener('click', e => { const b = e.target.closest('[data-v]'); if (b) setView(b.dataset.v); });
function importFromHash() {
  if (/^#(primetime|prime)$/.test(location.hash)) { setView('prime'); return; }
  const rp = location.hash.match(/^#replay=(\d+)/);
  if (rp) { Field.replay(rp[1]); return; }
  const rd = location.hash.match(/^#replayday=(\d{8}|last-sunday)/);
  if (rd) {
    let ymd = rd[1];
    if (ymd === 'last-sunday') { const d = new Date(); d.setDate(d.getDate() - (d.getDay() || 7)); ymd = '' + d.getFullYear() + String(d.getMonth() + 1).padStart(2, '0') + String(d.getDate()).padStart(2, '0'); }
    Field.replayDay(ymd); return;
  }
  if (/^#league\?/.test(location.hash)) { const h = location.hash; try { history.replaceState(null, '', location.pathname + location.search); } catch {} linkLeague(h); return; }
  const m = location.hash.match(/^#import=([^&]*)(?:&fmt=([\d.]+))?/);
  if (!m) return;
  const sm = location.hash.match(/&start=([^&]*)/), wm = location.hash.match(/&wk=(\d+)/);
  let starters = null;
  if (sm) { try { starters = decodeURIComponent(sm[1]).split(';').filter(Boolean).map(s => { const [name, team, slot, proj] = s.split('|'); return {name, team:(team || '').toUpperCase(), slot:(slot || '').toUpperCase().slice(0, 4), proj:proj === undefined || proj === '' ? NaN : +proj}; }); } catch {} }
  try { history.replaceState(null, '', location.pathname + location.search); } catch {}
  if (m[2] && ['1', '0.5', '0'].includes(m[2])) { S.fmt = m[2]; $('fmt').value = m[2]; save('sl.fmt', S.fmt); }
  let text = '';
  try { text = decodeURIComponent(m[1]); } catch { return; }
  importPlayers(parseList(text), starters, wm ? wm[1] : null).catch(e => { $('impmsg').textContent = 'Import failed: ' + e.message; $('impmsg').hidden = false; });
}
// Keep the pinned field just under the site bar and the scoreboard, whatever height they have.
const setHH = () => document.documentElement.style.setProperty('--hh', document.querySelector('header').offsetHeight + $('scores').offsetHeight + 'px');
const hhWatch = new ResizeObserver(setHH); hhWatch.observe(document.querySelector('header')); hhWatch.observe($('scores')); setHH();
document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(true); });
addEventListener('hashchange', importFromHash);
render();
refresh(true);
importFromHash();
}
