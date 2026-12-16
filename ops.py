#!/usr/bin/env python3
"""Problem alerts for the Hormuz incident log itself, sent to OPS_ALERT_TO (never to the incident list).

The Pi and GitHub watch each other:
  - The Pi (pi/poll.py) checks every hour that the published log matches UKMTO's feed, that reports from the
    alert area were emailed and that the update workflow is not failing. It reports by starting the "Pi check-in"
    workflow (health.yml), which runs `ops.py email` when there is a problem.
  - Each update run on GitHub runs `ops.py check-pi`, which emails when the Pi has not checked in for
    PI_SILENT_HOURS (the Pi is off, offline, or its token has expired).
If sending itself fails, the workflow run fails and GitHub emails the repository owner about the failed run.

Usage:
  python3 ops.py email      send OPS_SUBJECT and OPS_MESSAGE
  python3 ops.py check-pi   email if the Pi has gone quiet, and again once it is back

Environment: SMTP_USER, SMTP_PASSWORD (as for build.py), OPS_ALERT_TO, and for check-pi GITHUB_TOKEN and
GITHUB_REPOSITORY (both set by GitHub Actions).
"""
import json
import os
import smtplib
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path

STATE = Path(__file__).resolve().parent / "data" / "state.json"
PI_SILENT_HOURS = 3  # the Pi checks in every hour
REPEAT_HOURS = 12  # an ongoing problem is emailed again after this long


def now():
    return datetime.now(timezone.utc)


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def send(subject, body):
    """Email OPS_ALERT_TO. Raises if email is not set up or sending fails, so the run shows as failed."""
    user, password = os.environ.get("SMTP_USER", "").strip(), os.environ.get("SMTP_PASSWORD", "").strip()
    to = os.environ.get("OPS_ALERT_TO", "").strip()
    if not (user and password and to):
        raise SystemExit(f"Cannot send problem alert (needs SMTP_USER, SMTP_PASSWORD, OPS_ALERT_TO): {subject}")
    msg = EmailMessage()
    msg["From"] = formataddr(("Hormuz Incident Log", user))
    msg["To"], msg["Subject"] = to, f"Hormuz log: {subject}"
    repo = os.environ.get("GITHUB_REPOSITORY", "sjbe/hormuz-incident-log")
    msg.set_content(f"{body.strip()}\n\n--\nSent by the Hormuz Incident Log's own health checks, not about an "
                    f"incident. Workflow runs: https://github.com/{repo}/actions\n")
    host, port = os.environ.get("SMTP_HOST") or "smtp.gmail.com", int(os.environ.get("SMTP_PORT") or 465)
    with smtplib.SMTP_SSL(host, port, timeout=60) as smtp:
        smtp.login(user, password)
        smtp.send_message(msg)
    print(f"Problem alert sent: {subject}")


def last_checkin():
    repo, token = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"]
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/actions/workflows/health.yml/runs?per_page=1",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "User-Agent": "hormuz-incident-log"})
    with urllib.request.urlopen(req, timeout=30) as r:
        runs = json.load(r).get("workflow_runs") or []
    return parse(runs[0]["created_at"]) if runs else None


def check_pi(t=None, last=None):
    """Email when the Pi has not checked in for PI_SILENT_HOURS (repeated every REPEAT_HOURS), and once when
    it is back. Its state lives in data/state.json under "ops", which the update workflow commits."""
    t = t or now()
    last = last if last is not None else last_checkin()
    state = json.loads(STATE.read_text()) if STATE.exists() else {"alerted": []}
    ops = state.get("ops", {})
    emailed = parse(ops.get("piSilentEmailedAt"))
    quiet = last is None or t - last > timedelta(hours=PI_SILENT_HOURS)
    seen = f"{last:%d %b %H:%M} UTC" if last else "never"
    if quiet and (emailed is None or t - emailed > timedelta(hours=REPEAT_HOURS)):
        send("the Raspberry Pi has stopped checking in",
             f"The Pi (trumppi) last checked in {seen}. It normally checks in every hour.\n\n"
             "Until it is back, new UKMTO reports reach the log and the alert emails only when GitHub's own "
             "schedule happens to run, which can be many hours late.\n\nLikely causes: the Pi is off or offline, "
             "or its GitHub token has expired. Its log is ~/hormuz-poller/poll.log.")
        ops["piSilentEmailedAt"] = iso(t)
    elif not quiet and emailed:
        send("the Raspberry Pi is checking in again", f"The Pi checked in at {seen}. No action needed.")
        ops.pop("piSilentEmailedAt")
    else:
        print(f"Pi last checked in {seen}; {'still quiet, already emailed' if quiet else 'OK'}.")
        return
    state["ops"] = ops
    STATE.write_text(json.dumps(state, indent=1, ensure_ascii=False) + "\n")


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "email":
        send(os.environ.get("OPS_SUBJECT") or "problem", os.environ.get("OPS_MESSAGE") or "")
    elif cmd == "check-pi":
        check_pi()
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
