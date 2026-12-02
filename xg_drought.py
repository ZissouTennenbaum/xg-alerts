#!/usr/bin/env python3
"""xG since last goal: a daily NHL tracker that emails subscribers.
Standard library only.

  python xg_drought.py            normal run: emails subscribers about NEW approaching/reached players
  python xg_drought.py --test     sends one sample email to SMTP_USER only, changes nothing else
  DRY_RUN=1 python xg_drought.py  prints the emails instead of sending them, changes nothing
"""
import csv, io, json, os, smtplib, sys, urllib.error, urllib.request, zipfile
from datetime import date, datetime, timezone
from email.message import EmailMessage
from pathlib import Path


def current_season_start():
    t = date.today()
    return t.year if t.month >= 10 else t.year - 1


TARGET = float(os.getenv("TARGET_XG") or 5)   # xG since last goal that counts as "reached"
APPROACH = 0.8                                # "getting close" starts at 80% of the target
if os.getenv("SEASONS"):
    SEASONS = [int(s) for s in os.getenv("SEASONS").split(",")]
else:
    SEASONS = [current_season_start() - 1, current_season_start()]  # last season + this one
URL = os.getenv("XG_URL_TEMPLATE") or "https://peter-tanner.com/moneypuck/downloads/shots_{year}.zip"
OUT = Path(__file__).with_name("xg_output")
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
SUBS_URL = os.getenv("SUBSCRIBERS_CSV_URL", "")
FORM_URL = os.getenv("FORM_URL", "")
DASHBOARD_URL = os.getenv("DASHBOARD_URL", "")
DRY_RUN = os.getenv("DRY_RUN") == "1"
NEEDED = {"game_id", "shooterPlayerId", "shooterName", "teamCode", "xGoal"}


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "xg-tracker"})
    return urllib.request.urlopen(req, timeout=180).read()


def read_shots(year):
    path = OUT / f"shots_{year}.zip"
    if year == max(SEASONS) or not path.exists():  # only the current season changes
        path.write_bytes(fetch(URL.format(year=year)))
    with zipfile.ZipFile(path) as z:
        name = next(n for n in z.namelist() if n.lower().endswith(".csv"))
        with z.open(name) as f:
            reader = csv.DictReader(io.TextIOWrapper(f, encoding="utf-8"))
            missing = NEEDED - set(reader.fieldnames or [])
            if missing:
                raise SystemExit(f"The MoneyPuck file for {year} is missing columns: {', '.join(sorted(missing))}")
            yield from reader


def compute():
    by = {}
    for y in SEASONS:
        try:
            for r in read_shots(y):
                if not r.get("shooterName") or not r.get("shooterPlayerId"):
                    continue
                p = by.setdefault(r["shooterPlayerId"], {"name": r["shooterName"], "shots": []})
                goal = r.get("event") == "GOAL" or float(r.get("goal") or 0) == 1
                p["shots"].append((int(r["game_id"]), int(float(r.get("period") or 0)), float(r.get("time") or 0),
                                   int(float(r.get("shotID") or 0)), float(r["xGoal"] or 0), goal, r["teamCode"]))
        except urllib.error.HTTPError as e:
            if e.code == 404 and y == max(SEASONS) and len(SEASONS) > 1:
                print(f"Note: no shot file for {y} yet (404). Skipping it.")
                continue
            raise SystemExit(f"Could not download the {y} shot data: {e}")
        except urllib.error.URLError as e:
            raise SystemExit(f"Could not download the {y} shot data: {e}")
    rows = []
    for pid, p in by.items():
        p["shots"].sort()  # game, period, clock: streaks carry across seasons
        xg = n = games = 0
        last, seen = None, False
        for g, _per, _t, _s, x, goal, _team in p["shots"]:
            if goal:
                xg = n = games = 0
                last, seen = None, True
                continue
            xg += x
            n += 1
            if g != last:
                games += 1
                last = g
        rows.append(dict(id=pid, name=p["name"], team=p["shots"][-1][6], xg=round(xg, 2),
                         shots=n, games=games, seen_goal=seen))
    return rows


def status(x):
    return "reached" if x >= TARGET else "approaching" if x >= TARGET * APPROACH else ""


def mark_new(rows, prev):
    for r in rows:
        r["status"] = status(r["xg"])
        r["new"] = bool(prev is not None and r["status"] and r["status"] != status(prev.get(r["id"], 0)))


def describe(r):
    note = "" if r["seen_goal"] else " (no goal in the data loaded)"
    return f" - {r['name']} ({r['team']}): {r['xg']:.2f} xG, {r['shots']} shots, {r['games']} games{note}"


def build_email(rows, test=False):
    hit = [r for r in rows if r["new"] and r["status"] == "reached"]
    near = [r for r in rows if r["new"] and r["status"] == "approaching"]
    current = sorted((r for r in rows if r["status"]), key=lambda r: -r["xg"])
    floor = f"{APPROACH * TARGET:g}"
    out = ["This is a test email. Nothing below is a real new alert.", ""] if test else []
    if hit:
        out += [f"Reached {TARGET:g} xG since their last goal:"] + [describe(r) for r in hit] + [""]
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
#sum{font-weight:600;margin:0 0 14px}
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
.tag{font-weight:600;font-size:.85rem;white-space:nowrap}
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
<p class="lead">Which NHL skaters are due? This adds up the expected goals from every shot a player has taken since they last scored.</p>
<p class="upd" id="upd"></p>
<p id="sum"></p>
<p id="sub" hidden>Want an email when someone gets close? <a id="sublink" href="#">Subscribe here</a>.</p>
<div class="panel">
  <div class="controls">
    <label class="f">Find a player<input id="q" type="search" placeholder="Name"></label>
    <label class="f">Team<select id="team"><option value="">All teams</option></select></label>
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
<p>The red line at the end of each bar is the target. Shots are unblocked attempts, and games counts the games where the player took at least one. A player marked “no goal in the data loaded” has not scored in the seasons this page covers, so the count starts from their first shot.</p>
</details>
<footer><p>xG data from MoneyPuck.com. Updated once a day.</p></footer>
</main>
<script>
const D = __DATA__, T = __TARGET__, UPDATED = __UPDATED__, FORM = __FORM__;
const $ = id => document.getElementById(id);
const LABEL = ["Building", "Getting close", "Reached"], CLS = ["", "near", "hit"];
let shown = 40;
$("upd").textContent = "Updated " + UPDATED + " (UTC).";
const hit = D.filter(p => p[6] === 2).length, near = D.filter(p => p[6] === 1).length;
$("sum").textContent = hit + (hit === 1 ? " player has" : " players have") + " reached " + T + " xG since their last goal. " +
  near + (near === 1 ? " more is" : " more are") + " within 20% of it.";
if (FORM && /^https?:\/\//.test(FORM)) { $("sublink").href = FORM; $("sub").hidden = false; }
[...new Set(D.map(p => p[1]))].filter(Boolean).sort().forEach(t => {
  const o = document.createElement("option"); o.value = o.textContent = t; $("team").appendChild(o);
});
function cell(text, cls) { const td = document.createElement("td"); td.textContent = text; if (cls) td.className = cls; return td; }
function render() {
  const q = $("q").value.trim().toLowerCase(), team = $("team").value;
  const list = D.filter(p => (!team || p[1] === team) && (!q || p[0].toLowerCase().includes(q)));
  const filtered = Boolean(q || team), limit = filtered ? 100 : shown;
  const body = $("body"); body.textContent = "";
  list.slice(0, limit).forEach(p => {
    const tr = document.createElement("tr"); tr.className = CLS[p[6]];
    const c1 = cell(p[0]), sub = document.createElement("span");
    sub.className = "sub"; sub.textContent = p[1] + (p[5] ? "" : " (no goal in the data loaded)");
    c1.appendChild(sub); tr.appendChild(c1);
    const c2 = document.createElement("td"), g = document.createElement("div"), bar = document.createElement("i");
    g.className = "gauge"; g.setAttribute("role", "img"); g.setAttribute("aria-label", p[2].toFixed(2) + " of " + T + " xG");
    bar.style.width = Math.min(100, p[2] / T * 100) + "%"; g.appendChild(bar); c2.appendChild(g); tr.appendChild(c2);
    const x = cell(p[2].toFixed(2), "n"); x.style.fontWeight = "700"; tr.appendChild(x);
    tr.appendChild(cell(p[3], "n opt")); tr.appendChild(cell(p[4], "n opt"));
    tr.appendChild(cell(LABEL[p[6]] + (p[7] ? " (new today)" : ""), "tag"));
    body.appendChild(tr);
  });
  $("empty").hidden = list.length > 0;
  $("more").hidden = filtered || list.length <= limit;
}
$("q").addEventListener("input", render);
$("team").addEventListener("change", render);
$("more").addEventListener("click", () => { shown += 40; render(); });
render();
</script>
</body>
</html>
"""


def write_dashboard(rows):
    """Writes docs/index.html: a static page with today's numbers built in."""
    now = datetime.now(timezone.utc)
    codes = {"": 0, "approaching": 1, "reached": 2}
    data = [[r["name"], r["team"], r["xg"], r["shots"], r["games"], int(r["seen_goal"]), codes[r["status"]], int(r["new"])]
            for r in sorted(rows, key=lambda r: -r["xg"])]  # everyone, so a player who just scored is still searchable
    page = (PAGE.replace("__TARGET__", json.dumps(TARGET))
                .replace("__UPDATED__", json.dumps(f"{now.strftime('%B')} {now.day}, {now.year}"))
                .replace("__FORM__", json.dumps(FORM_URL))
                .replace("__DATA__", json.dumps(data, separators=(",", ":")).replace("</", "<\\/")))
    folder = Path(__file__).with_name("docs")
    folder.mkdir(exist_ok=True)
    (folder / "index.html").write_text(page, encoding="utf-8")


def main():
    OUT.mkdir(exist_ok=True)
    rows = compute()
    state_file = OUT / "state.json"
    prev = json.loads(state_file.read_text()) if state_file.exists() else None
    mark_new(rows, prev)

    print(f"xG since last goal, seasons {SEASONS}, {len(rows)} players")
    for r in sorted((r for r in rows if r["status"]), key=lambda r: -r["xg"]):
        print(f"{r['xg']:5.2f}  {r['name']:<24}{r['team']:<5}{r['status']}{'  NEW' if r['new'] else ''}")

    if not DRY_RUN and "--test" not in sys.argv:
        write_dashboard(rows)

    if "--test" in sys.argv:
        if not SMTP_USER and not DRY_RUN:
            raise SystemExit("SMTP_USER is not set, so there is nobody to send the test to.")
        subject, body = build_email(rows, test=True)
        send_all([SMTP_USER], subject, body)
        print(f"Test email handled for {SMTP_USER or 'dry run'}. No state was changed.")
        return

    if prev is None:
        print("First run: saving a starting point. No alerts are sent this time.")
    elif any(r["new"] for r in rows):
        recipients = load_subscribers()
        if recipients:
            subject, body = build_email(rows)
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
