#!/usr/bin/env python3
"""xG since last goal: a daily NHL tracker that emails subscribers.
Standard library only.

Every season is counted on its own. When a new season starts, everyone's count
starts again at zero, and nothing carries over from the season before.

  python xg_drought.py            normal run: emails subscribers about NEW approaching/reached players
  python xg_drought.py --test     sends one sample email to SMTP_USER only, changes nothing else
  DRY_RUN=1 python xg_drought.py  prints the emails instead of sending them, changes nothing
"""
import bisect, csv, html, io, json, os, re, smtplib, sys, urllib.error, urllib.request, zipfile
from datetime import date, datetime, timezone
from email.message import EmailMessage
from pathlib import Path


def current_season_start():
    t = date.today()
    return t.year if t.month >= 10 else t.year - 1


TARGET = float(os.getenv("TARGET_XG") or 5)       # xG since last goal that counts as "reached"
WATCH_XG = float(os.getenv("WATCH_XG") or 3.75)   # "getting close" starts here
SEASON_ENV = os.getenv("SEASON")                  # optional: force one season, e.g. 2025 for 2025-26
SEASON = int(SEASON_ENV) if SEASON_ENV else current_season_start()
URL = os.getenv("XG_URL_TEMPLATE") or "https://peter-tanner.com/moneypuck/downloads/shots_{year}.zip"
OUT = Path(__file__).with_name("xg_output")
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
SUBS_URL = os.getenv("SUBSCRIBERS_CSV_URL", "")
FORM_URL = os.getenv("FORM_URL", "")
DASHBOARD_URL = os.getenv("DASHBOARD_URL", "")
DRY_RUN = os.getenv("DRY_RUN") == "1"
NEEDED = {"game_id", "shooterPlayerId", "shooterName", "teamCode", "xGoal"}


def season_label(year):
    return f"{year}-{str(year + 1)[2:]}"


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "xg-tracker"})
    return urllib.request.urlopen(req, timeout=180).read()


def read_shots(year):
    path = OUT / f"shots_{year}.zip"
    path.write_bytes(fetch(URL.format(year=year)))
    with zipfile.ZipFile(path) as z:
        name = next(n for n in z.namelist() if n.lower().endswith(".csv"))
        with z.open(name) as f:
            reader = csv.DictReader(io.TextIOWrapper(f, encoding="utf-8"))
            missing = NEEDED - set(reader.fieldnames or [])
            if missing:
                raise SystemExit(f"The MoneyPuck file for {year} is missing columns: {', '.join(sorted(missing))}")
            yield from reader


def load_season(year):
    """Reads ONE season. MoneyPuck's game ids are short numbers that repeat from season to season,
    so a shot's season comes from the file's own `season` column. Anything from another season
    is thrown away, even if it is sitting in the same file."""
    by, team_games = {}, {}
    for r in read_shots(year):
        sv = (r.get("season") or "").strip()
        if sv.isdigit() and int(sv) != year:
            continue
        gid = int(float(r["game_id"]))
        team = r["teamCode"]
        for t in (team, r.get("homeTeamCode"), r.get("awayTeamCode")):
            if t:
                team_games.setdefault(t, set()).add(gid)   # every game this team has played so far
        if not r.get("shooterName") or not r.get("shooterPlayerId"):
            continue
        p = by.setdefault(r["shooterPlayerId"], {"name": r["shooterName"], "shots": []})
        goal = r.get("event") == "GOAL" or float(r.get("goal") or 0) == 1
        p["shots"].append((gid, int(float(r.get("period") or 0)), float(r.get("time") or 0),
                           int(float(r.get("shotID") or 0)), float(r["xGoal"] or 0), goal, team))
    return by, team_games


def get_season(year):
    """Returns the season's data, or None if the file is not published yet or has no shots."""
    try:
        data = load_season(year)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise SystemExit(f"Could not download the {year} shot data: {e}")
    except urllib.error.URLError as e:
        raise SystemExit(f"Could not download the {year} shot data: {e}")
    return data if data[0] else None


def compute():
    year = SEASON
    data = get_season(year)
    if data is None and not SEASON_ENV:   # early October: the new season's file is not out yet
        print(f"Note: no shots for {season_label(year)} yet. Showing {season_label(year - 1)} until they appear.")
        year -= 1
        data = get_season(year)
    if data is None:
        raise SystemExit(f"No shots were found for the {season_label(year)} season in the MoneyPuck file, "
                         "so nothing was changed. If this keeps happening, tell Claude.")
    by, team_games = data

    games_by_team = {t: sorted(g) for t, g in team_games.items()}
    rows = []
    for pid, p in by.items():
        p["shots"].sort()  # game, period, clock
        xg = goal_game = 0            # goal_game 0 means: no goal yet this season
        seen = False
        hit_game = hit_team = None    # where the count first reached the target
        for g, _per, _t, _s, x, goal, team in p["shots"]:
            if goal:
                xg = 0
                goal_game, seen = g, True
                hit_game = hit_team = None
                continue
            xg += x
            if hit_game is None and round(xg, 2) >= TARGET:
                hit_game, hit_team = g, team
        team = p["shots"][-1][6]
        mine = games_by_team[team]
        games = len(mine) - bisect.bisect_right(mine, goal_game)   # team games since the last goal
        to_target = 0
        if hit_game is not None:                                    # team games it took to reach the target
            theirs = games_by_team[hit_team]
            to_target = max(1, bisect.bisect_right(theirs, hit_game) - bisect.bisect_right(theirs, goal_game))
        rows.append(dict(id=pid, name=p["name"], team=team, xg=round(xg, 2), games=games,
                         to_target=to_target, seen_goal=seen))
    return rows, year


def status(x):
    return "reached" if x >= TARGET else "approaching" if x >= WATCH_XG else ""


def mark_new(rows, prev):
    for r in rows:
        r["status"] = status(r["xg"])
        r["new"] = bool(prev is not None and r["status"] and r["status"] != status(prev.get(r["id"], 0)))


def plural(n, word):
    return f"{n} {word}" + ("" if n == 1 else "s")


def describe(r):
    note = "" if r["seen_goal"] else " (no goal yet this season)"
    if r["status"] == "reached":
        return (f" - {r['name']} ({r['team']}): {r['xg']:.2f} xG. Took {plural(r['to_target'], 'game')} to reach "
                f"{TARGET:g}; {plural(r['games'], 'game')} since the last goal{note}")
    return f" - {r['name']} ({r['team']}): {r['xg']:.2f} xG in {plural(r['games'], 'game')} so far{note}"


def build_email(rows, season, test=False):
    hit = sorted((r for r in rows if r["new"] and r["status"] == "reached"), key=lambda r: (r["to_target"], -r["xg"]))
    near = [r for r in rows if r["new"] and r["status"] == "approaching"]
    current = sorted((r for r in rows if r["status"]), key=lambda r: -r["xg"])
    floor = f"{WATCH_XG:g}"
    out = ["This is a test email. Nothing below is a real new alert.", ""] if test else []
    out += [f"{season_label(season)} season. Counts start over every season.", ""]
    if hit:
        out += [f"Reached {TARGET:g} xG since their last goal (fastest build first):"] + [describe(r) for r in hit] + [""]
    if near:
        out += [f"Getting close ({floor}+ xG since their last goal):"] + [describe(r) for r in near] + [""]
    out += [f"Everyone currently at {floor}+ xG since their last goal:"]
    out += [describe(r) for r in current] or [" - nobody right now"]
    out += ["", "xG data: MoneyPuck.com"]
    if DASHBOARD_URL:
        out += [f"See every player's current status: {DASHBOARD_URL}"]
    if FORM_URL:
        out += [f"To unsubscribe, use this form and choose Unsubscribe: {FORM_URL}"]
    subject = f"NHL xG alert: {len(hit)} reached, {len(near)} getting close"
    return ("[TEST] " + subject if test else subject), "\n".join(out)


def load_subscribers():
    if not SUBS_URL:
        return []
    try:
        text = fetch(SUBS_URL).decode("utf-8-sig")
    except Exception as e:
        raise SystemExit(f"Could not read the subscriber list ({type(e).__name__}). Check SUBSCRIBERS_CSV_URL.")
    table = list(csv.reader(io.StringIO(text)))
    if not table:
        return []
    header = [h.strip().lower() for h in table[0]]
    email_col = next((i for i, h in enumerate(header) if "email" in h), 1)
    action_col = next((i for i, h in enumerate(header) if "subscribe" in h), email_col + 1)
    active = set()
    for row in table[1:]:  # oldest first, so the latest choice wins
        if len(row) <= max(email_col, action_col):
            continue
        email = row[email_col].strip().lower()
        if "@" not in email:
            continue
        if row[action_col].strip().lower().startswith("unsub"):
            active.discard(email)
        else:
            active.add(email)
    return sorted(active)


def send_all(recipients, subject, body):
    if DRY_RUN:
        print(f"[dry run] would email {len(recipients)} people:\nSubject: {subject}\n\n{body}")
        return len(recipients)
    try:
        server = smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60)
        server.login(SMTP_USER, SMTP_PASSWORD)
    except Exception as e:
        raise SystemExit(f"Could not log in to Gmail: {e}. Check SMTP_USER and SMTP_PASSWORD "
                         "(it must be the 16-character App Password, not your normal password).")
    sent = 0
    with server:
        for to in recipients:
            msg = EmailMessage()
            msg["From"], msg["To"], msg["Subject"] = SMTP_USER, to, subject
            if FORM_URL:
                msg["List-Unsubscribe"] = f"<{FORM_URL}>"
            msg.set_content(body)
            try:
                server.send_message(msg)
                sent += 1
            except Exception as e:
                print(f"Could not send one email ({type(e).__name__}).")
    return sent


PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark">
<title>xG since last goal</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Jost:wght@200;300;400;500&family=Michroma&display=swap">
<style>
:root{--bg:#0e0a07;--bone:#eadfce;--mute:#a3917d;--line:#35271d;--track:#2b1f16;--hot:#ff7a2f;--glow:rgba(255,122,47,.45);--ice:#7cc3cf;--dust:#9a7650;--edge:#5a4332;--watch:__WATCHPCT__;color-scheme:dark}
*{box-sizing:border-box}
[hidden]{display:none!important}
html{background:var(--bg)}
body{margin:0;min-height:100vh;color:var(--bone);font:400 17px/1.55 "Jost","Helvetica Neue",Arial,sans-serif;
  background:radial-gradient(90% 55% at 50% -8%,rgba(214,98,32,.55) 0%,rgba(120,50,18,.35) 35%,rgba(14,10,7,0) 72%),linear-gradient(180deg,#1b110a 0%,var(--bg) 62%);background-attachment:fixed}
body::before{content:"";position:fixed;inset:0;pointer-events:none;opacity:.07;
  background-image:url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='160' height='160'><filter id='n'><feTurbulence type='fractalNoise' baseFrequency='.9' numOctaves='2' stitchTiles='stitch'/></filter><rect width='100%' height='100%' filter='url(%23n)'/></svg>")}
main{position:relative;max-width:980px;margin:0 auto;padding:56px 20px 64px}
h1{font:400 clamp(1.1rem,3.4vw,1.65rem)/1.25 "Michroma","Eurostile","Arial Black",sans-serif;letter-spacing:.14em;text-transform:uppercase;margin:0 0 8px}
.upd{margin:0;color:var(--mute);font-size:.95rem}
.hero{margin:52px 0 30px}
.hero .k{color:var(--mute);margin:0 0 6px}
#topname{font:200 clamp(2.5rem,9vw,5.4rem)/1.02 "Jost","Helvetica Neue",Arial,sans-serif;margin:0;letter-spacing:-.01em}
#topline{font-size:1.15rem;color:var(--hot);margin:12px 0 34px}
.scale{position:relative;height:72px}
.strip{position:absolute;left:0;right:0;top:0;height:46px;border-bottom:1px solid var(--edge)}
.tick{position:absolute;bottom:0;width:2px;height:14px;background:var(--mute);opacity:.32}
.tick.near{height:24px;background:var(--ice);opacity:.95}
.tick.hit{height:32px;background:var(--hot);opacity:1;box-shadow:0 0 10px var(--glow)}
.tick.lead{height:46px;width:3px;background:var(--bone);opacity:1;box-shadow:0 0 12px var(--glow)}
.mark{position:absolute;top:0;bottom:-8px;width:0;border-left:1px dashed var(--dust)}
.lab{position:absolute;top:52px;transform:translateX(-50%);font-size:.85rem;color:var(--mute);white-space:nowrap}
#sum{font-weight:500;margin:6px 0 2px}
#fast{margin:0 0 6px;color:var(--mute)}
#sub{margin:6px 0 0;color:var(--mute)}
a{color:var(--ice)}
.controls{display:flex;flex-wrap:wrap;gap:22px;margin:34px 0 10px}
label.f{display:flex;flex-direction:column;font-size:.85rem;color:var(--mute);gap:4px}
input,select{font:inherit;color:var(--bone);background:transparent;border:0;border-bottom:1px solid var(--edge);border-radius:0;padding:6px 2px;min-width:170px}
select option{background:#1b110a;color:var(--bone)}
input::placeholder{color:#7a6755}
button{font:inherit;color:var(--bone);background:transparent;border:1px solid var(--edge);padding:10px 20px;cursor:pointer}
button:hover{border-color:var(--hot);color:var(--hot)}
:focus-visible{outline:2px solid var(--ice);outline-offset:3px}
.wrap{overflow-x:auto}
table{width:100%;border-collapse:collapse;min-width:520px}
th{text-align:left;font-weight:400;color:var(--mute);font-size:.9rem;padding:8px 10px;border-bottom:1px solid var(--edge)}
td{padding:13px 10px;border-bottom:1px solid var(--line);vertical-align:middle}
tbody tr:hover{background:rgba(255,122,47,.06)}
.n{text-align:right;font-variant-numeric:tabular-nums}
.x{font-weight:500;font-size:1.1rem}
.sub{display:block;font-size:.85rem;color:var(--mute)}
.gauge{position:relative;height:4px;background:var(--track);min-width:130px}
.gauge i{display:block;height:100%;background:var(--dust)}
.gauge::after{content:"";position:absolute;left:var(--watch);top:-4px;bottom:-4px;width:1px;background:var(--mute);opacity:.7}
tr.near .gauge i{background:var(--ice)}
tr.hit .gauge i{background:var(--hot);box-shadow:0 0 10px var(--glow)}
.tag{color:var(--mute)}
tr.near .tag{color:var(--ice)}
tr.hit .tag{color:var(--hot)}
tr.near td:first-child{box-shadow:inset 2px 0 0 var(--ice)}
tr.hit td:first-child{box-shadow:inset 2px 0 0 var(--hot)}
.empty{color:var(--mute);padding:16px 0}
details{color:var(--mute);margin-top:22px}
summary{cursor:pointer}
details p{max-width:64ch}
footer{color:var(--mute);font-size:.85rem;margin-top:26px}
@media (prefers-reduced-motion:no-preference){.strip{animation:rise 1.4s ease-out both}@keyframes rise{from{opacity:0}to{opacity:1}}}
@media (max-width:560px){.opt{display:none}table{min-width:0}main{padding-top:36px}.hero{margin-top:36px}}
</style>
</head>
<body>
<main>
<h1>xG since last goal</h1>
<p class="upd" id="upd">__UPD__</p>
<section class="hero">
  <p class="k">Highest this season</p>
  <h2 id="topname">__TOPNAME__</h2>
  <p id="topline">__TOPLINE__</p>
  <div class="scale" aria-hidden="true">__STRIP__</div>
</section>
<p id="sum">__SUM__</p>
<p id="fast">__FAST__</p>
__SUB__
<div class="controls">
  <label class="f">Find a player<input id="q" type="search" placeholder="Name"></label>
  <label class="f">Team<select id="team"><option value="">All teams</option></select></label>
  <label class="f">Sort by<select id="sort"><option value="xg">Most xG since last goal</option><option value="fast">Fastest to reach the target</option></select></label>
</div>
<div class="wrap"><table>
  <thead><tr><th>Player</th><th class="opt">Progress</th><th class="n">xG</th><th class="n">Games</th><th>Status</th></tr></thead>
  <tbody id="body">__ROWS__</tbody>
</table></div>
<div class="empty" id="empty" hidden>No players match.</div>
<p><button id="more" hidden>Show more players</button></p>
__NOSCRIPT__
<details><summary>How to read this</summary>
<p>Expected goals (xG) rates each shot by how likely it was to score. Adding those up since a player’s last goal shows how many good chances they have had without scoring. A high number means they are getting looks and may be due.</p>
<p>Every season is counted on its own. Nothing carries over from last season, so when a player has not scored yet this season, the count starts on opening night.</p>
<p>The strip near the top plots every player with at least 1 xG. Dashed lines mark where a player starts to count as getting close and where they reach the target. The thin mark on each progress bar shows the same getting-close point.</p>
<p>Games counts the games the player’s team has played since the last goal, so games a player missed to injury are counted too. “Reached in 9 games” means it took 9 team games after the last goal to pile up the target xG, and a lower number means a faster build-up.</p>
</details>
<footer><p>xG data from MoneyPuck.com. Updated once a day.</p></footer>
</main>
<script>
const D = __DATA__, T = __TARGET__;
const $ = id => document.getElementById(id);
const LABEL = ["Building", "Getting close", "Reached"], CLS = ["", "near", "hit"];
const SORTS = {
  xg: (a, b) => b[2] - a[2],
  fast: (a, b) => (a[7] || 99999) - (b[7] || 99999) || b[2] - a[2]
};
const gm = n => n + (n === 1 ? " game" : " games");
let shown = 40;
function cell(text, cls) { const td = document.createElement("td"); td.textContent = text; if (cls) td.className = cls; return td; }
function render() {
  const q = $("q").value.trim().toLowerCase(), team = $("team").value;
  const list = D.filter(p => (!team || p[1] === team) && (!q || p[0].toLowerCase().includes(q))).sort(SORTS[$("sort").value]);
  const filtered = Boolean(q || team), limit = filtered ? 100 : shown;
  const rows = list.slice(0, limit).map(p => {
    const tr = document.createElement("tr"); tr.className = CLS[p[5]];
    const c1 = cell(p[0]), sub = document.createElement("span");
    sub.className = "sub"; sub.textContent = p[1] + (p[4] ? "" : " (no goal yet this season)");
    c1.appendChild(sub); tr.appendChild(c1);
    const c2 = document.createElement("td"), g = document.createElement("div"), bar = document.createElement("i");
    c2.className = "opt";
    g.className = "gauge"; g.setAttribute("role", "img"); g.setAttribute("aria-label", p[2].toFixed(2) + " of " + T + " xG");
    bar.style.width = Math.min(100, p[2] / T * 100) + "%"; g.appendChild(bar); c2.appendChild(g); tr.appendChild(c2);
    tr.appendChild(cell(p[2].toFixed(2), "n x")); tr.appendChild(cell(p[3], "n"));
    const label = p[5] === 2 ? "Reached in " + gm(p[7]) : LABEL[p[5]];
    tr.appendChild(cell(label + (p[6] ? " (new today)" : ""), "tag"));
    return tr;
  });
  const body = $("body"); body.textContent = "";
  rows.forEach(tr => body.appendChild(tr));
  $("empty").hidden = list.length > 0;
  $("more").hidden = filtered || list.length <= limit;
}
try {
  [...new Set(D.map(p => p[1]))].filter(Boolean).sort().forEach(t => {
    const o = document.createElement("option"); o.value = o.textContent = t; $("team").appendChild(o);
  });
  $("q").addEventListener("input", render);
  $("team").addEventListener("change", render);
  $("sort").addEventListener("change", render);
  $("more").addEventListener("click", () => { shown += 40; render(); });
  render();
} catch (e) { /* the page above is already complete without scripts */ }
</script>
</body>
</html>
"""


def gm(n):
    return f"{n} game" + ("" if n == 1 else "s")


def row_html(r):
    cls = {"": "", "approaching": "near", "reached": "hit"}[r["status"]]
    if r["status"] == "reached":
        label = f"Reached in {gm(r['to_target'])}"
    else:
        label = {"": "Building", "approaching": "Getting close"}[r["status"]]
    if r["new"]:
        label += " (new today)"
    sub = r["team"] + ("" if r["seen_goal"] else " (no goal yet this season)")
    pct = min(100, r["xg"] / TARGET * 100)
    return (f'<tr class="{cls}"><td>{html.escape(r["name"])}<span class="sub">{html.escape(sub)}</span></td>'
            f'<td class="opt"><div class="gauge" role="img" aria-label="{r["xg"]:.2f} of {TARGET:g} xG">'
            f'<i style="width:{pct:.1f}%"></i></div></td>'
            f'<td class="n x">{r["xg"]:.2f}</td><td class="n">{r["games"]}</td>'
            f'<td class="tag">{html.escape(label)}</td></tr>')


def static_parts(ordered, season, now):
    """Everything the visitor needs to see, written straight into the page (no script needed)."""
    esc = html.escape
    top = ordered[0]
    reached = [r for r in ordered if r["status"] == "reached"]
    near = sum(1 for r in ordered if r["status"] == "approaching")
    n = len(reached)
    summary = (f"{n} {'player has' if n == 1 else 'players have'} reached {TARGET:g} xG since their last goal. "
               f"{near} {'more is' if near == 1 else 'more are'} between {WATCH_XG:g} and {TARGET:g}.")
    fast = ""
    if reached:
        f = min(reached, key=lambda r: r["to_target"])
        fast = f"Fastest build this season: {f['name']}, {gm(f['to_target'])}."
    if top["status"] == "reached":
        topline = f"{top['xg']:.2f} xG since the last goal. Reached in {gm(top['to_target'])}."
    else:
        topline = (f"{top['xg']:.2f} xG in {gm(top['games'])} so far"
                   + ("" if top["seen_goal"] else ", no goal yet this season") + ".")
    axis = max(TARGET, top["xg"]) * 1.1

    def pos(v):
        return f"{v / axis * 100:.2f}%"

    ticks = []
    for i, r in enumerate(ordered):
        if r["xg"] < 1:
            continue
        cls = "tick" + {"reached": " hit", "approaching": " near", "": ""}[r["status"]] + (" lead" if i == 0 else "")
        ticks.append(f'<i class="{cls}" style="left:{pos(r["xg"])}"></i>')
    strip = (f'<div class="strip" id="strip"><b class="mark" style="left:{pos(WATCH_XG)}"></b>'
             f'<b class="mark" style="left:{pos(TARGET)}"></b>{"".join(ticks)}</div>'
             f'<span class="lab" style="left:{pos(WATCH_XG)}">{WATCH_XG:g}</span>'
             f'<span class="lab" style="left:{pos(TARGET)}">{TARGET:g}</span>')
    sub = ""
    if FORM_URL.startswith(("http://", "https://")):
        sub = (f'<p id="sub">Want an email when someone gets close? '
               f'<a href="{esc(FORM_URL)}">Subscribe here</a>.</p>')
    noscript = (f'<noscript><p class="empty">Showing the top 60 of {len(ordered)} players. '
                'Turn on JavaScript to search and sort everyone.</p></noscript>')
    return dict(UPD=esc(f"{season_label(season)} season. Updated {now:%B} {now.day}, {now.year} (UTC)."),
                SUM=esc(summary), FAST=esc(fast), TOPNAME=esc(top["name"]), TOPLINE=esc(topline),
                STRIP=strip, SUB=sub, ROWS="".join(row_html(r) for r in ordered[:60]), NOSCRIPT=noscript,
                WATCHPCT=f"{min(100, WATCH_XG / TARGET * 100):.1f}%")


def write_dashboard(rows, season):
    """Writes docs/index.html: the page with today's numbers written into it."""
    now = datetime.now(timezone.utc)
    codes = {"": 0, "approaching": 1, "reached": 2}
    ordered = sorted(rows, key=lambda r: -r["xg"])  # everyone, so a player who just scored is still searchable
    data = [[r["name"], r["team"], r["xg"], r["games"], int(r["seen_goal"]), codes[r["status"]],
             int(r["new"]), r["to_target"]] for r in ordered]
    parts = static_parts(ordered, season, now)
    parts["DATA"] = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
    parts["TARGET"] = json.dumps(TARGET)
    page = re.sub(r"__([A-Z]+)__", lambda m: parts[m.group(1)], PAGE)
    folder = Path(__file__).with_name("docs")
    folder.mkdir(exist_ok=True)
    (folder / "index.html").write_text(page, encoding="utf-8")


def main():
    OUT.mkdir(exist_ok=True)
    rows, season = compute()
    state_file = OUT / "state.json"
    prev = json.loads(state_file.read_text()) if state_file.exists() else None
    mark_new(rows, prev)

    print(f"xG since last goal, {season_label(season)} season only, {len(rows)} players")
    for r in sorted((r for r in rows if r["status"]), key=lambda r: -r["xg"]):
        print(f"{r['xg']:5.2f}  {r['name']:<24}{r['team']:<5}{r['status']:<12}{r['games']:>3} games"
              f"{'  (reached in ' + str(r['to_target']) + ')' if r['to_target'] else ''}{'  NEW' if r['new'] else ''}")

    if not DRY_RUN and "--test" not in sys.argv:
        write_dashboard(rows, season)

    if "--test" in sys.argv:
        if not SMTP_USER and not DRY_RUN:
            raise SystemExit("SMTP_USER is not set, so there is nobody to send the test to.")
        subject, body = build_email(rows, season, test=True)
        send_all([SMTP_USER], subject, body)
        print(f"Test email handled for {SMTP_USER or 'dry run'}. No state was changed.")
        return

    if prev is None:
        print("First run: saving a starting point. No alerts are sent this time.")
    elif any(r["new"] for r in rows):
        recipients = load_subscribers()
        if recipients:
            subject, body = build_email(rows, season)
            if send_all(recipients, subject, body) == 0:
                raise SystemExit("No emails could be sent. Nothing was saved, so the next run will try again.")
        else:
            print("There are new alerts but nobody is subscribed yet.")
    else:
        print("Nothing new today.")

    if not DRY_RUN:  # saved last, so a failed send gets retried next run
        state_file.write_text(json.dumps({r["id"]: r["xg"] for r in rows}))


if __name__ == "__main__":
    main()
