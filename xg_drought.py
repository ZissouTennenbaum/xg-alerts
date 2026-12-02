#!/usr/bin/env python3
"""xG since last goal: a daily NHL tracker that emails subscribers.
Standard library only.

Every season is counted on its own. When a new season starts, everyone's count
starts again at zero, and nothing carries over from the season before.

  python xg_drought.py            normal run: emails subscribers about NEW approaching/reached players
  python xg_drought.py --test     sends one sample email to SMTP_USER only, changes nothing else
  DRY_RUN=1 python xg_drought.py  prints the emails instead of sending them, changes nothing
"""
import bisect, csv, io, json, os, smtplib, sys, urllib.error, urllib.request, zipfile
from datetime import date, datetime, timezone
from email.message import EmailMessage
from pathlib import Path


def current_season_start():
    t = date.today()
    return t.year if t.month >= 10 else t.year - 1


TARGET = float(os.getenv("TARGET_XG") or 5)   # xG since last goal that counts as "reached"
APPROACH = 0.8                                # "getting close" starts at 80% of the target
SEASON_ENV = os.getenv("SEASON")              # optional: force one season, e.g. 2025 for 2025-26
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
    """Reads ONE season. A game's id starts with its season (2026020123 is the 2026-27 season),
    so any row from another season is thrown away, even if it is sitting in the same file."""
    by, team_games = {}, {}
    for r in read_shots(year):
        gid = int(r["game_id"])
        if gid // 1_000_000 != year:
            continue
        team = r["teamCode"]
        team_games.setdefault(team, set()).add(gid)   # every game this team has played so far
        if not r.get("shooterName") or not r.get("shooterPlayerId"):
            continue
        p = by.setdefault(r["shooterPlayerId"], {"name": r["shooterName"], "shots": []})
        goal = r.get("event") == "GOAL" or float(r.get("goal") or 0) == 1
        p["shots"].append((gid, int(float(r.get("period") or 0)), float(r.get("time") or 0),
                           int(float(r.get("shotID") or 0)), float(r["xGoal"] or 0), goal, team))
    return by, team_games


def compute():
    year = SEASON
    try:
        by, team_games = load_season(year)
    except urllib.error.HTTPError as e:
        if e.code == 404 and not SEASON_ENV:   # early October: the new season's file is not out yet
            year -= 1
            print(f"Note: no shot file for {year + 1} yet. Showing {season_label(year)} until it appears.")
            try:
                by, team_games = load_season(year)
            except urllib.error.URLError as e2:
                raise SystemExit(f"Could not download the {year} shot data: {e2}")
        else:
            raise SystemExit(f"Could not download the {year} shot data: {e}")
    except urllib.error.URLError as e:
        raise SystemExit(f"Could not download the {year} shot data: {e}")

    games_by_team = {t: sorted(g) for t, g in team_games.items()}
    rows = []
    for pid, p in by.items():
        p["shots"].sort()  # game, period, clock
        xg = n = goal_game = 0        # goal_game 0 means: no goal yet this season
        seen = False
        hit_game = hit_team = None    # where the count first reached the target
        for g, _per, _t, _s, x, goal, team in p["shots"]:
            if goal:
                xg = n = 0
                goal_game, seen = g, True
                hit_game = hit_team = None
                continue
            xg += x
            n += 1
            if hit_game is None and round(xg, 2) >= TARGET:
                hit_game, hit_team = g, team
        team = p["shots"][-1][6]
        mine = games_by_team[team]
        games = len(mine) - bisect.bisect_right(mine, goal_game)   # team games since the last goal
        to_target = 0
        if hit_game is not None:                                    # team games it took to reach the target
            theirs = games_by_team[hit_team]
            to_target = max(1, bisect.bisect_right(theirs, hit_game) - bisect.bisect_right(theirs, goal_game))
        rows.append(dict(id=pid, name=p["name"], team=team, xg=round(xg, 2), shots=n, games=games,
                         to_target=to_target, seen_goal=seen))
    return rows, year


def status(x):
    return "reached" if x >= TARGET else "approaching" if x >= TARGET * APPROACH else ""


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
    floor = f"{APPROACH * TARGET:g}"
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
<title>xG since last goal</title>
<style>
:root{--bg:#eef3f7;--panel:#fff;--ink:#14202b;--mute:#5b6b79;--line:#d3dde5;--red:#c8102e;--amber:#a85f00;--blue:#1f5f8b;--track:#dde6ed;color-scheme:light dark}
@media (prefers-color-scheme:dark){:root{--bg:#0e1923;--panel:#162531;--ink:#e6eef5;--mute:#93a5b4;--line:#27394a;--red:#ff4d63;--amber:#f0a030;--blue:#6bb4e6;--track:#223445}}
*{box-sizing:border-box}
[hidden]{display:none!important}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,"Segoe UI",sans-serif}
main{max-width:920px;margin:0 auto;padding:24px 16px 48px}
h1{font:700 2.2rem/1.1 "Barlow Condensed","Arial Narrow",system-ui,sans-serif;margin:0 0 6px}
.lead{margin:0 0 4px;color:var(--mute);max-width:62ch}
.upd{margin:0 0 18px;color:var(--mute);font-size:.9rem}
#sum{font-weight:600;margin:0 0 6px}
#fast{margin:0 0 14px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:16px;margin-bottom:16px}
.controls{display:flex;flex-wrap:wrap;gap:14px;margin-bottom:12px}
label.f{display:flex;flex-direction:column;font-size:.85rem;color:var(--mute);gap:4px}
input,select,button{font:inherit;color:var(--ink);background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:6px 8px}
input{width:200px}
button{cursor:pointer;padding:8px 14px}
:focus-visible{outline:2px solid var(--blue);outline-offset:2px}
.wrap{overflow-x:auto}
table{width:100%;border-collapse:collapse;min-width:520px}
th{text-align:left;font-weight:600;color:var(--mute);font-size:.85rem;padding:6px 8px;border-bottom:1px solid var(--line)}
td{padding:9px 8px;border-bottom:1px solid var(--line);vertical-align:middle}
.n{text-align:right;font-variant-numeric:tabular-nums}
.sub{display:block;font-size:.8rem;color:var(--mute)}
.gauge{height:10px;background:var(--track);border-radius:5px 0 0 5px;border-right:3px solid var(--red);min-width:120px;overflow:hidden}
.gauge i{display:block;height:100%;background:var(--blue)}
tr.near .gauge i{background:var(--amber)}
tr.hit .gauge i{background:var(--red)}
.tag{font-weight:600;font-size:.85rem}
tr.near .tag{color:var(--amber)}
tr.hit .tag{color:var(--red)}
tr.near td:first-child{box-shadow:inset 4px 0 0 var(--amber)}
tr.hit td:first-child{box-shadow:inset 4px 0 0 var(--red)}
.empty{color:var(--mute);padding:14px 0}
details{color:var(--mute);margin-top:6px}
details p{max-width:66ch}
footer{color:var(--mute);font-size:.85rem}
@media (max-width:560px){.opt{display:none}table{min-width:0}.gauge{min-width:70px}}
</style>
</head>
<body>
<main>
<h1>xG since last goal</h1>
<p class="lead">Which NHL skaters are due? This adds up the expected goals from every shot a player has taken since they last scored this season.</p>
<p class="upd" id="upd"></p>
<p id="sum"></p>
<p id="fast"></p>
<p id="sub" hidden>Want an email when someone gets close? <a id="sublink" href="#">Subscribe here</a>.</p>
<div class="panel">
  <div class="controls">
    <label class="f">Find a player<input id="q" type="search" placeholder="Name"></label>
    <label class="f">Team<select id="team"><option value="">All teams</option></select></label>
    <label class="f">Sort by<select id="sort"><option value="xg">Most xG since last goal</option><option value="fast">Fastest to reach the target</option></select></label>
  </div>
  <div class="wrap"><table>
    <thead><tr><th>Player</th><th>Progress to goal line</th><th class="n">xG</th><th class="n opt">Shots</th><th class="n opt">Games</th><th>Status</th></tr></thead>
    <tbody id="body"></tbody>
  </table></div>
  <div class="empty" id="empty" hidden>No players match.</div>
  <p><button id="more" hidden>Show more players</button></p>
</div>
<details><summary>How to read this</summary>
<p>Expected goals (xG) rates each shot by how likely it was to score. Adding those up since a player’s last goal shows how many good chances they have had without scoring. A high number means they are getting looks and may be due.</p>
<p>Every season is counted on its own. Nothing carries over from last season, so when a player has not scored yet this season, the count starts on opening night.</p>
<p>The red line at the end of each bar is the target. Shots are unblocked attempts. Games counts the games the player’s team has played since his last goal, so games he missed to injury are counted too. “Reached in 9 games” means it took 9 team games after his last goal to pile up the target xG, and a lower number means a faster build-up.</p>
</details>
<footer><p>xG data from MoneyPuck.com. Updated once a day.</p></footer>
</main>
<script>
const D = __DATA__, T = __TARGET__, UPDATED = __UPDATED__, FORM = __FORM__, SEASON = __SEASON__;
const $ = id => document.getElementById(id);
const LABEL = ["Building", "Getting close", "Reached"], CLS = ["", "near", "hit"];
const SORTS = {
  xg: (a, b) => b[2] - a[2],
  fast: (a, b) => (a[8] || 99999) - (b[8] || 99999) || b[2] - a[2]
};
const gm = n => n + (n === 1 ? " game" : " games");
let shown = 40;
$("upd").textContent = SEASON + " season. Updated " + UPDATED + " (UTC).";
const reached = D.filter(p => p[6] === 2), near = D.filter(p => p[6] === 1).length;
$("sum").textContent = reached.length + (reached.length === 1 ? " player has" : " players have") + " reached " + T + " xG since their last goal. " +
  near + (near === 1 ? " more is" : " more are") + " within 20% of it.";
if (reached.length) {
  const f = reached.reduce((a, b) => (b[8] < a[8] ? b : a));
  $("fast").textContent = "Fastest build this season: " + f[0] + ", " + gm(f[8]) + ".";
}
if (FORM && /^https?:\/\//.test(FORM)) { $("sublink").href = FORM; $("sub").hidden = false; }
[...new Set(D.map(p => p[1]))].filter(Boolean).sort().forEach(t => {
  const o = document.createElement("option"); o.value = o.textContent = t; $("team").appendChild(o);
});
function cell(text, cls) { const td = document.createElement("td"); td.textContent = text; if (cls) td.className = cls; return td; }
function render() {
  const q = $("q").value.trim().toLowerCase(), team = $("team").value;
  const list = D.filter(p => (!team || p[1] === team) && (!q || p[0].toLowerCase().includes(q))).sort(SORTS[$("sort").value]);
  const filtered = Boolean(q || team), limit = filtered ? 100 : shown;
  const body = $("body"); body.textContent = "";
  list.slice(0, limit).forEach(p => {
    const tr = document.createElement("tr"); tr.className = CLS[p[6]];
    const c1 = cell(p[0]), sub = document.createElement("span");
    sub.className = "sub"; sub.textContent = p[1] + (p[5] ? "" : " (no goal yet this season)");
    c1.appendChild(sub); tr.appendChild(c1);
    const c2 = document.createElement("td"), g = document.createElement("div"), bar = document.createElement("i");
    g.className = "gauge"; g.setAttribute("role", "img"); g.setAttribute("aria-label", p[2].toFixed(2) + " of " + T + " xG");
    bar.style.width = Math.min(100, p[2] / T * 100) + "%"; g.appendChild(bar); c2.appendChild(g); tr.appendChild(c2);
    const x = cell(p[2].toFixed(2), "n"); x.style.fontWeight = "700"; tr.appendChild(x);
    tr.appendChild(cell(p[3], "n opt")); tr.appendChild(cell(p[4], "n opt"));
    const label = p[6] === 2 ? "Reached in " + gm(p[8]) : LABEL[p[6]];
    tr.appendChild(cell(label + (p[7] ? " (new today)" : ""), "tag"));
    body.appendChild(tr);
  });
  $("empty").hidden = list.length > 0;
  $("more").hidden = filtered || list.length <= limit;
}
$("q").addEventListener("input", render);
$("team").addEventListener("change", render);
$("sort").addEventListener("change", render);
$("more").addEventListener("click", () => { shown += 40; render(); });
render();
</script>
</body>
</html>
"""


def write_dashboard(rows, season):
    """Writes docs/index.html: a static page with today's numbers built in."""
    now = datetime.now(timezone.utc)
    codes = {"": 0, "approaching": 1, "reached": 2}
    data = [[r["name"], r["team"], r["xg"], r["shots"], r["games"], int(r["seen_goal"]), codes[r["status"]],
             int(r["new"]), r["to_target"]]
            for r in sorted(rows, key=lambda r: -r["xg"])]  # everyone, so a player who just scored is still searchable
    page = (PAGE.replace("__TARGET__", json.dumps(TARGET))
                .replace("__UPDATED__", json.dumps(f"{now.strftime('%B')} {now.day}, {now.year}"))
                .replace("__FORM__", json.dumps(FORM_URL))
                .replace("__SEASON__", json.dumps(season_label(season)))
                .replace("__DATA__", json.dumps(data, separators=(",", ":")).replace("</", "<\\/")))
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
