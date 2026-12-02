#!/usr/bin/env python3
"""xG since last goal: a daily NHL tracker that emails subscribers.
Standard library only.

  python xg_drought.py            normal run: emails subscribers about NEW approaching/reached players
  python xg_drought.py --test     sends one sample email to SMTP_USER only, changes nothing else
  DRY_RUN=1 python xg_drought.py  prints the emails instead of sending them, changes nothing
"""
import csv, io, json, os, smtplib, sys, urllib.error, urllib.request, zipfile
from datetime import date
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
        raise SystemExit(f"Could not read the subscriber list: {e}")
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
                print(f"Could not email {to}: {e}")
    return sent


def main():
    OUT.mkdir(exist_ok=True)
    rows = compute()
    state_file = OUT / "state.json"
    prev = json.loads(state_file.read_text()) if state_file.exists() else None
    mark_new(rows, prev)

    print(f"xG since last goal, seasons {SEASONS}, {len(rows)} players")
    for r in sorted((r for r in rows if r["status"]), key=lambda r: -r["xg"]):
        print(f"{r['xg']:5.2f}  {r['name']:<24}{r['team']:<5}{r['status']}{'  NEW' if r['new'] else ''}")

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
