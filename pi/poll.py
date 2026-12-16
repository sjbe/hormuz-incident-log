#!/usr/bin/env python3
"""Hormuz incident log poller for the Raspberry Pi (runs from cron every 5 minutes).

GitHub's own schedule for the update workflow is unreliable, and UKMTO's feed blocks many cloud and
office networks, so the Pi watches the feed from home. When the feed changes it starts the GitHub
workflow (workflow_dispatch), which merges the reports, rebuilds the page and sends any alerts. The
email password and everything else stay in GitHub; the Pi only holds a token that can start workflows.

Once an hour it also checks the whole system and reports to the "Pi check-in" workflow (health.yml),
which emails any problem to OPS_ALERT_TO. GitHub in turn notices if these check-ins stop (ops.py).
The hourly checks:
  - the Pi has been unable to read UKMTO's feed for over FEED_DOWN_MINUTES
  - the public page does not list exactly the reports in UKMTO's feed, LATE_MINUTES after the feed last changed
    (older reports that have aged out of the feed may stay on the page as history)
  - a report from the alert area (Hormuz, the Gulf, the Gulf of Oman) has been in the log for over LATE_MINUTES without being emailed
  - the latest update workflow run failed
  - this Pi's GitHub token expires within TOKEN_WARN_DAYS
A problem is emailed when it first appears, again every REPEAT_HOURS while it lasts, and once when it clears.

It also pings an independent watchdog (healthchecks.io) on every run, with "/fail" while a problem is open.
If the pings stop because the Pi, its connection or this script has died, or a problem is reported, the
watchdog emails directly, without going through GitHub or the alerts Gmail account.

Files, in ~/.config/hormuz-poller/:
  token        a fine-grained GitHub token for this repository only, with Actions: read and write
  healthcheck_url  the watchdog's ping URL (optional)
  state.json   what this script remembers between runs (written by it)
Prints only when it starts a workflow or something fails, so the cron log stays small.
  python3 poll.py            normal run (cron)
  python3 poll.py --check    run the hourly checks now and print them, without starting any workflow
"""
import hashlib
import json
import re
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

FEED = "https://sccd.royalnavy.mod.uk/api/ukmto/all"
REPO = "sjbe/hormuz-incident-log"
API = f"https://api.github.com/repos/{REPO}"
RAW = f"https://raw.githubusercontent.com/{REPO}/main"
PAGE = "https://sjbe.github.io/hormuz-incident-log/"
CONF = Path.home() / ".config" / "hormuz-poller"
# The fields build.py stores: a change in any of them is worth a workflow run.
KEYS = ["sitecoreId", "incidentNumber", "incidentTypeName", "place", "vesselType", "utcDateOfIncident",
        "utcDateCreated", "locationLatitude", "locationLongitude", "otherDetails", "pdf"]
CHECK_EVERY_MINUTES = 55  # cron runs every 5, so this means about once an hour
LATE_MINUTES = 30
FEED_DOWN_MINUTES = 60
ALERT_MAX_AGE_DAYS = 3  # as in build.py: older reports are logged, not emailed
TOKEN_WARN_DAYS = 14
REPEAT_HOURS = 12


def now():
    return datetime.now(timezone.utc)


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(s):
    if not s:
        return None
    try:
        t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def log(msg):
    print(f"{iso(now())} {msg}", flush=True)


def get(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": "hormuz-incident-log/1.0", **(headers or {})})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8")), r.headers


def github(path, token, body=None):
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "hormuz-incident-log-pi"}
    req = urllib.request.Request(API + path, headers=headers, method="POST" if body else "GET",
                                 data=json.dumps(body).encode() if body else None)
    with urllib.request.urlopen(req, timeout=30) as r:
        return (json.loads(r.read() or b"null") if r.status != 204 else None), r.headers


def dispatch(workflow, token, inputs=None):
    github(f"/actions/workflows/{workflow}/dispatches", token, {"ref": "main", "inputs": inputs or {}})


def load_state():
    try:
        return json.loads((CONF / "state.json").read_text())
    except (FileNotFoundError, ValueError):
        old = CONF / "state"  # the first version kept only the fingerprint
        return {"fingerprint": old.read_text().strip()} if old.exists() else {}


def save_state(state):
    CONF.mkdir(parents=True, exist_ok=True)
    tmp = CONF / "state.json.tmp"
    tmp.write_text(json.dumps(state, indent=1) + "\n")
    tmp.replace(CONF / "state.json")
    (CONF / "state").unlink(missing_ok=True)


# ---------- the checks ----------

def page_incidents():
    """The incidents embedded in the public page, as its visitors get them."""
    req = urllib.request.Request(PAGE, headers={"User-Agent": "hormuz-incident-log/1.0", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=60) as r:
        html = r.read().decode("utf-8")
    m = re.search(r'<script type="application/json" id="data">(.*?)</script>', html, re.S)
    if not m:
        raise ValueError("no incident data found in the page")
    return json.loads(m.group(1))["incidents"]


ALERT_AREAS = ("strait of hormuz", "arabian gulf", "persian gulf", "gulf of oman")  # as in build.py


def in_alert_area(inc):
    place = (inc.get("place") or "").lower()
    return ("hormuz" in place or "strait of hormuz" in (inc.get("text") or "").lower()
            or any(a in place for a in ALERT_AREAS))


def label(inc):
    return f"#{inc.get('n')} ({inc.get('place') or 'unknown place'}, posted {inc.get('created') or '?'})"


def find_problems(state, token, t):
    """{key: text} of everything wrong right now. Keys stay the same while a problem lasts."""
    problems = {}
    down = parse(state.get("feedErrorSince"))
    if down and t - down > timedelta(minutes=FEED_DOWN_MINUTES):
        problems["feed"] = (f"The Pi has not been able to read UKMTO's feed since {down:%d %b %H:%M} UTC. "
                            f"Last error: {state.get('feedError')}")
    late = t - timedelta(minutes=LATE_MINUTES)
    settled = (parse(state.get("feedChangedAt")) or t) < late
    feed_ids, oldest = set(state.get("firstSeen", {})), parse(state.get("feedOldest"))
    if settled and feed_ids and oldest:
        try:
            page = page_incidents()
        except Exception as e:  # noqa: BLE001
            problems["page"] = f"The Pi could not read the public page ({PAGE}): {e}"
        else:
            shown = {i["id"]: i for i in page}
            missing = sorted(feed_ids - set(shown))
            extra = sorted(i for i, inc in shown.items()
                           if i not in feed_ids and (parse(inc.get("created")) or t) >= oldest)
            if missing or extra:
                parts = []
                if missing:
                    parts.append(f"{len(missing)} report(s) in UKMTO's feed are not on the page (UKMTO ids: "
                                 + ", ".join(missing[:10]) + ")")
                if extra:
                    parts.append(f"{len(extra)} report(s) on the page are no longer in UKMTO's feed: "
                                 + ", ".join(label(shown[i]) for i in extra[:10]))
                problems["mismatch"] = ("The public page does not match UKMTO's feed, which last changed "
                                        f"{state.get('feedChangedAt')}. " + "; ".join(parts) + ". The update "
                                        "workflow may not be running, saving or publishing.")
    try:
        log_items, _ = get(f"{RAW}/data/incidents.json")
        log_state, _ = get(f"{RAW}/data/state.json")
    except Exception as e:  # noqa: BLE001
        problems["published"] = f"The Pi could not read the published log from GitHub: {e}"
    else:
        alerted = set(log_state.get("alerted", []))
        recent = t - timedelta(days=ALERT_MAX_AGE_DAYS)
        unsent = [i for i in log_items
                  if in_alert_area(i) and i["id"] not in alerted and (parse(i.get("created")) or t) >= recent
                  and (parse(i.get("firstSeen")) or t) < late]
        if unsent:
            problems["unsent"] = (f"{len(unsent)} report(s) from the alert area are in the log but have not been "
                                  "emailed after " + f"{LATE_MINUTES} minutes: " + ", ".join(map(label, unsent)) +
                                  ". Check the email settings (SMTP_USER, SMTP_PASSWORD, ALERT_TO) and the latest "
                                  "update run.")
    try:
        runs, headers = github("/actions/workflows/update.yml/runs?per_page=1&status=completed", token)
    except Exception as e:  # noqa: BLE001
        problems["github"] = f"The Pi could not read the update workflow's runs from GitHub: {e}"
    else:
        run = (runs.get("workflow_runs") or [None])[0]
        if run and run.get("conclusion") in ("failure", "timed_out", "startup_failure"):
            problems["run-failed"] = (f"The latest update workflow run {run.get('conclusion').replace('_', ' ')}"
                                      f" ({run.get('created_at')}): {run.get('html_url')}")
        expires = headers.get("github-authentication-token-expiration")
        if expires:
            try:
                when = datetime.strptime(expires.replace(" UTC", " +0000"), "%Y-%m-%d %H:%M:%S %z")
            except ValueError:
                when = None
            if when and when - t < timedelta(days=TOKEN_WARN_DAYS):
                problems["token"] = (f"The Pi's GitHub token expires on {when:%d %b %Y}. Make a new fine-grained "
                                     f"token for {REPO} with Actions: read and write, then save it on the Pi with: "
                                     "ssh -t trumppi 'umask 077; cat > ~/.config/hormuz-poller/token'")
    return problems


def report(state, problems, token, t):
    """Check in with GitHub, emailing a problem only when it is new, has lasted REPEAT_HOURS, or has cleared."""
    before = state.get("problems", {})
    emailed = parse(state.get("problemsEmailedAt"))
    inputs = {}
    if problems and (set(problems) - set(before) or not emailed or t - emailed > timedelta(hours=REPEAT_HOURS)):
        inputs = {"subject": "problem found by the Pi's hourly check" if len(problems) == 1
                  else f"{len(problems)} problems found by the Pi's hourly check",
                  "message": "\n\n".join(problems.values())}
    elif before and not problems:
        inputs = {"subject": "all clear again", "message": "The Pi's hourly check found no problems. Earlier:\n\n"
                  + "\n\n".join(before.values())}
    dispatch("health.yml", token, inputs)
    if inputs:
        log(f"checked: {len(problems)} problem(s); emailed: {inputs['subject']}")
        state["problemsEmailedAt"] = iso(t) if problems else None
    state["problems"] = problems


# ---------- main ----------

def poll(state, t):
    """Read the feed and remember when each report was first seen. Returns (fingerprint, count) or None."""
    try:
        feed, _ = get(FEED, {"Accept": "application/json"})
        if not isinstance(feed, list) or not feed:
            raise ValueError(f"unexpected feed: {str(feed)[:80]}")
    except Exception as e:  # noqa: BLE001 - logged, retried next run, reported by the hourly check
        state.setdefault("feedErrorSince", iso(t))
        state["feedError"] = str(e)[:300]
        log(f"feed error: {e}")
        return None
    state.pop("feedErrorSince", None)
    state.pop("feedError", None)
    seen = state.get("firstSeen", {})
    state["firstSeen"] = {x["sitecoreId"]: seen.get(x["sitecoreId"], iso(t)) for x in feed if x.get("sitecoreId")}
    times = [p for p in (parse(x.get("utcDateCreated")) for x in feed) if p]
    state["feedOldest"] = iso(min(times)) if times else None
    rows = sorted(json.dumps([x.get(k) for k in KEYS], ensure_ascii=False) for x in feed)
    return hashlib.sha256("\n".join(rows).encode()).hexdigest(), len(feed)


def main(argv):
    t, state = now(), load_state()
    token_file = CONF / "token"
    token = token_file.read_text().strip() if token_file.exists() else ""
    if "--check" in argv:
        poll(state, t)
        problems = find_problems(state, token, t)
        print(json.dumps(problems, indent=1) if problems else "No problems found.")
        return 0
    if not token:
        log(f"no token at {token_file}; not starting any workflow")
        return 1
    status = 0
    result = poll(state, t)
    state.setdefault("feedChangedAt", iso(t))  # first run: start the page check LATE_MINUTES from now
    if result and result[0] != state.get("fingerprint"):
        try:
            dispatch("update.yml", token)
            state["fingerprint"] = result[0]
            state["feedChangedAt"] = iso(t)
            log(f"feed changed ({result[1]} reports); started the update workflow")
        except Exception as e:  # noqa: BLE001 - fingerprint not saved, so the next run tries again
            log(f"could not start the update workflow: {e}")
            status = 1
    if t - (parse(state.get("lastCheck")) or datetime.min.replace(tzinfo=timezone.utc)) >= timedelta(minutes=CHECK_EVERY_MINUTES):
        try:
            report(state, find_problems(state, token, t), token, t)
            state["lastCheck"] = iso(t)
        except Exception as e:  # noqa: BLE001 - GitHub notices the missing check-in and emails
            log(f"could not check in with GitHub: {e}")
            status = 1
    ping_watchdog(state)
    save_state(state)
    return status


def ping_watchdog(state):
    """Tell the independent watchdog this run happened, and whether a problem is open."""
    url_file = CONF / "healthcheck_url"
    if not url_file.exists():
        return
    url, problems = url_file.read_text().strip(), state.get("problems") or {}
    if state.get("feedErrorSince"):
        problems = {**problems, "feed-now": f"Feed error since {state['feedErrorSince']}: {state.get('feedError')}"}
    try:
        req = urllib.request.Request(url.rstrip("/") + ("/fail" if state.get("problems") else ""),
                                     data="\n\n".join(problems.values()).encode()[:10000] or b"OK",
                                     headers={"User-Agent": "hormuz-incident-log-pi"})
        urllib.request.urlopen(req, timeout=15).close()
    except Exception as e:  # noqa: BLE001 - the watchdog itself notices the missing ping
        log(f"could not ping the watchdog: {e}")


if __name__ == "__main__":
    sys.exit(main(sys.argv))
