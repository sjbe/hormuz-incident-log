#!/usr/bin/env python3
"""Hormuz incident log poller for the Raspberry Pi (runs from cron every 5 minutes).

GitHub's own schedule for the update workflow is unreliable, and UKMTO's feed blocks many cloud and
office networks, so the Pi watches the feed from home. When the feed changes it starts the GitHub
workflow (workflow_dispatch), which merges the reports, rebuilds the page and sends any alerts. The
email password and everything else stay in GitHub; the Pi only holds a token that can start workflows.

Files, in ~/.config/hormuz-poller/:
  token   a fine-grained GitHub token for this repository only, with Actions: read and write
  state   fingerprint of the feed at the last workflow start (written by this script)
Prints only when it starts the workflow or something fails, so the cron log stays small.
"""
import hashlib
import json
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

FEED = "https://sccd.royalnavy.mod.uk/api/ukmto/all"
DISPATCH = "https://api.github.com/repos/sjbe/hormuz-incident-log/actions/workflows/update.yml/dispatches"
CONF = Path.home() / ".config" / "hormuz-poller"
# The fields build.py stores: a change in any of them is worth a workflow run.
KEYS = ["sitecoreId", "incidentNumber", "incidentTypeName", "place", "vesselType", "utcDateOfIncident",
        "utcDateCreated", "locationLatitude", "locationLongitude", "otherDetails"]


def log(msg):
    print(f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ} {msg}", flush=True)


def fingerprint():
    req = urllib.request.Request(FEED, headers={"User-Agent": "hormuz-incident-log/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        feed = json.loads(r.read().decode("utf-8"))
    if not isinstance(feed, list) or not feed:
        raise ValueError(f"unexpected feed: {type(feed).__name__} of length {len(feed) if hasattr(feed, '__len__') else '?'}")
    rows = sorted(json.dumps([x.get(k) for k in KEYS], ensure_ascii=False) for x in feed)
    return hashlib.sha256("\n".join(rows).encode()).hexdigest(), len(feed)


def start_workflow(token):
    req = urllib.request.Request(DISPATCH, data=b'{"ref":"main"}', method="POST", headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "hormuz-incident-log-pi"})
    with urllib.request.urlopen(req, timeout=30) as r:
        if r.status != 204:
            raise RuntimeError(f"GitHub answered {r.status}")


def main():
    state_file, token_file = CONF / "state", CONF / "token"
    try:
        fp, count = fingerprint()
    except Exception as e:  # noqa: BLE001 - any failure is logged and retried on the next run
        log(f"feed error: {e}")
        return 1
    if state_file.exists() and state_file.read_text().strip() == fp:
        return 0
    if not token_file.exists():
        log(f"feed changed ({count} reports) but there is no token at {token_file}; not starting the workflow")
        return 1
    try:
        start_workflow(token_file.read_text().strip())
    except Exception as e:  # noqa: BLE001
        log(f"could not start the workflow: {e}")
        return 1  # state not saved, so the next run tries again
    CONF.mkdir(parents=True, exist_ok=True)
    state_file.write_text(fp + "\n")
    log(f"feed changed ({count} reports); started the update workflow")
    return 0


if __name__ == "__main__":
    sys.exit(main())
