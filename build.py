#!/usr/bin/env python3
"""Hormuz incident log: pull the UKMTO incident feed into a data bank, rebuild the
public page, and email alerts for new Strait of Hormuz incidents.

Usage:
  python3 build.py update            fetch the feed, merge, rebuild the page, send pending alerts
  python3 build.py merge <file.json> merge a saved fetch instead of fetching (for testing)
  python3 build.py build             rebuild the page and CSV from the data bank
  python3 build.py ack <id> [...]    mark incidents as already emailed
  python3 build.py ack-all           mark every stored Hormuz incident as emailed

Email settings come from environment variables (GitHub repository secrets):
  SMTP_USER, SMTP_PASSWORD   Gmail address and app password used to send (a dedicated alerts account)
  ALERT_FROM_NAME            optional sender name, default "Hormuz Incident Log"
  ALERT_TO                   recipient(s), comma-separated
  SMTP_HOST, SMTP_PORT       optional, default smtp.gmail.com:465
  PAGE_URL                   optional link to the public page (default: GitHub Pages URL)
Without SMTP_USER/SMTP_PASSWORD/ALERT_TO, alerts stay pending and are sent on a later run.
"""
import csv
import json
import os
import re
import smtplib
import sys
import urllib.request
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
INCIDENTS = DATA / "incidents.json"
STATE = DATA / "state.json"
SITE = ROOT / "docs"
PAGE = SITE / "index.html"
CSV_OUT = SITE / "incidents.csv"
TEMPLATE = ROOT / "template.html"

API = "https://sccd.royalnavy.mod.uk/api/ukmto/all"
SOURCE = "https://www.ukmto.org/recent-incidents"
FIELDS = ["id", "n", "type", "place", "vessel", "date", "created", "lat", "lon", "text"]
DIGEST_AT = 5  # this many pending alerts or more go out as one digest email


# ---------- storage ----------

def load(path, default):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def save(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1, ensure_ascii=False) + "\n")
    tmp.replace(path)


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------- fetching ----------

def clean_text(t):
    t = (t or "").replace("\r", "")
    t = re.sub(r"Vessels are advised to[\s\S]*$", "", t, flags=re.I)
    return re.sub(r"\s+", " ", t).strip()


def fetch_feed():
    req = urllib.request.Request(API, headers={"User-Agent": "hormuz-incident-log/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        raw = json.loads(r.read().decode("utf-8"))
    if not isinstance(raw, list):
        raise SystemExit(f"Unexpected feed format: {type(raw).__name__}")
    items = []
    for x in raw:
        try:
            lat, lon = round(float(x.get("locationLatitude")), 3), round(float(x.get("locationLongitude")), 3)
        except (TypeError, ValueError):
            lat = lon = None
        items.append({"id": x.get("sitecoreId"), "n": x.get("incidentNumber"), "type": x.get("incidentTypeName"),
                      "place": x.get("place"), "vessel": (x.get("vesselType") or "").strip(),
                      "date": x.get("utcDateOfIncident"), "created": x.get("utcDateCreated"),
                      "lat": lat, "lon": lon, "text": clean_text(x.get("otherDetails"))})
    return {"fetchedAt": now_iso(), "total": len(raw), "items": items}


def read_fetch(path):
    raw = json.loads(Path(path).read_text())
    if isinstance(raw, list) and raw and isinstance(raw[0], dict) and "text" in raw[0] and "type" in raw[0]:
        text = raw[0]["text"]
        raw = json.loads(text[: text.rfind("}") + 1])  # saved browser-tool output
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
        raise SystemExit("fetch file has no 'items' list")
    return raw


# ---------- derived fields ----------

def is_hormuz(inc):
    return "hormuz" in (inc.get("place") or "").lower() or "strait of hormuz" in (inc.get("text") or "").lower()


METHODS = [
    (r"hijack|in command of the vessel", "Hijacked"),
    (r"attempted boarding|attempt(ed)? to board", "Attempted boarding"),
    (r"\bboarded\b", "Boarded"),
    (r"\bmines?\b", "Mine"),
    (r"missile", "Missile"),
    (r"\bdrones?\b|\buav\b|unmanned", "Drone"),
    (r"struck|hit by", "Struck by projectile"),
    (r"explosion|projectile", "Explosion nearby"),
    (r"fired upon|small arms|gunfire|shots fired", "Fired upon"),
    (r"hailed|instructed to (turn|alter|stop)|ordered to", "Hailed and ordered to divert"),
    (r"on fire|\bfire\b", "Vessel on fire"),
    (r"approach", "Approached by craft"),
    (r"military forces", "Encounter with military forces"),
    (r"jamming|interference|gnss|\bgps\b", "Navigation interference"),
    (r"\battack", "Attack, method not stated"),
]
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]


def method(inc):
    t = (inc.get("text") or "").lower()
    for pat, label in METHODS:
        if re.search(pat, t):
            if label == "Struck by projectile" and "projectile" not in t:
                return "Struck"
            return label
    return ""


def where(inc):
    m = re.search(r"(\d+(?:\.\d+)?\s?NM\s+[A-Za-z]+\s+of\s+[^.]{2,60}?)(?:\.|$)", inc.get("text") or "")
    if m:
        return re.sub(r"\s+", " ", m.group(1)).strip().rstrip(",")
    return inc.get("place") or ""


def report_date(inc):
    """The 'Incident Date/Time' in the report text, as ISO, when it disagrees with UKMTO's date field."""
    m = re.search(r"Incident Date:\s*(\d{1,2})\s+([A-Za-z]{3})[a-z]*\s+(\d{2,4})(?:.{0,20}?Incident Time:\s*(\d{4})\s*UTC)?",
                  inc.get("text") or "", re.I)
    if not m or m.group(2).lower() not in MONTHS:
        return None
    year = int(m.group(3)) + (2000 if len(m.group(3)) == 2 else 0)
    iso = f"{year:04d}-{MONTHS.index(m.group(2).lower()) + 1:02d}-{int(m.group(1)):02d}"
    if iso == (inc.get("date") or "")[:10]:
        return None
    if m.group(4):
        iso += f"T{m.group(4)[:2]}:{m.group(4)[2:]}:00Z"
    return iso


def enrich(inc):
    out = dict(inc)
    out.update(method=method(inc), where=where(inc), hormuz=is_hormuz(inc), reportDate=report_date(inc))
    return out


# ---------- merge ----------

def merge(fetched):
    store = {i["id"]: i for i in load(INCIDENTS, [])}
    state = load(STATE, {"alerted": []})
    new, updated = [], []
    for item in fetched["items"]:
        item = {k: item.get(k) for k in FIELDS}
        if not item["id"]:
            continue
        old = store.get(item["id"])
        if old is None:
            item["firstSeen"] = fetched.get("fetchedAt")
            store[item["id"]] = item
            new.append(item["id"])
        else:
            diff = {k: v for k, v in item.items() if old.get(k) != v}
            if diff:
                old.update(diff)
                old["lastUpdated"] = fetched.get("fetchedAt")
                updated.append(item["id"])
    changed = bool(new or updated)
    if changed:
        state["lastChange"] = fetched.get("fetchedAt")
        save(INCIDENTS, sorted(store.values(), key=lambda i: (i["date"] or "", i["n"] or 0)))
        save(STATE, state)
    if changed or not PAGE.exists():
        build()
    return {"new": new, "updated": updated, "changed": changed, "pending_alerts": pending()}


def pending():
    alerted = set(load(STATE, {"alerted": []})["alerted"])
    rows = [enrich(i) for i in load(INCIDENTS, []) if is_hormuz(i) and i["id"] not in alerted]
    return sorted(rows, key=lambda i: i["date"] or "")


def ack(ids=None):
    store = load(INCIDENTS, [])
    state = load(STATE, {"alerted": []})
    known = {i["id"] for i in store}
    if ids is None:
        ids = [i["id"] for i in store if is_hormuz(i)]
    unknown = [i for i in ids if i not in known]
    if unknown:
        raise SystemExit(f"unknown incident ids: {unknown}")
    before = set(state["alerted"])
    state["alerted"] = sorted(before | set(ids))
    save(STATE, state)
    return len(set(ids) - before)


# ---------- email ----------

def fmt_dt(iso, with_time=True):
    if not iso:
        return "unknown"
    t = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    s = f"{t.day} {t.strftime('%b %Y')}"
    return s + (f", {t.strftime('%H%M')} UTC" if with_time and len(iso) > 10 else "")


def page_url():
    if os.environ.get("PAGE_URL"):
        return os.environ["PAGE_URL"]
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" in repo:
        owner, name = repo.split("/", 1)
        return f"https://{owner.lower()}.github.io/{name}/"
    return SOURCE


def incident_block(i):
    lines = [
        f"Date: {fmt_dt(i['date'])}",
        f"Type: {i['type']}",
        f"What happened: {i['method'] or 'not stated'}",
        f"Vessel: {i['vessel'] or 'not stated'}",
        f"Location: {i['where']}" + (f" ({i['lat']}, {i['lon']})" if i.get("lat") is not None else ""),
        f"UKMTO number: #{i['n']}",
        f"Posted by UKMTO: {fmt_dt(i['created'])}",
    ]
    if i.get("reportDate"):
        lines.append(f"Note: the report text gives the incident date as {fmt_dt(i['reportDate'])}.")
    lines += ["", "UKMTO report:", i["text"] or "(no text)"]
    return "\n".join(lines)


def compose(batch):
    links = f"\n\nFull log: {page_url()}\nSource: {SOURCE}\n"
    if len(batch) == 1:
        i = batch[0]
        subject = f"UKMTO: new Strait of Hormuz incident - {i['type']} (#{i['n']}), {fmt_dt(i['date'], False)}"
        body = "UKMTO has listed a new incident in the Strait of Hormuz.\n\n" + incident_block(i) + links
    else:
        subject = f"UKMTO: {len(batch)} new Strait of Hormuz incidents"
        body = (f"UKMTO has listed {len(batch)} new incidents in the Strait of Hormuz, newest first.\n\n"
                + "\n\n----------\n\n".join(incident_block(i) for i in reversed(batch)) + links)
    return subject, body


def send_alerts(alerts):
    user, password, to = (os.environ.get(k, "").strip() for k in ("SMTP_USER", "SMTP_PASSWORD", "ALERT_TO"))
    if not alerts:
        return 0
    if not (user and password and to):
        print(f"{len(alerts)} alert(s) pending; email is not configured (SMTP_USER, SMTP_PASSWORD, ALERT_TO).")
        return 0
    batches = [alerts] if len(alerts) >= DIGEST_AT else [[a] for a in alerts]
    host, port = os.environ.get("SMTP_HOST") or "smtp.gmail.com", int(os.environ.get("SMTP_PORT") or 465)
    sent = 0
    with smtplib.SMTP_SSL(host, port, timeout=60) as smtp:
        smtp.login(user, password)
        for batch in batches:
            subject, body = compose(batch)
            msg = EmailMessage()
            msg["From"] = formataddr((os.environ.get("ALERT_FROM_NAME") or "Hormuz Incident Log", user))
            msg["To"], msg["Subject"] = to, subject
            msg.set_content(body)
            smtp.send_message(msg)
            ack([i["id"] for i in batch])  # only after the send succeeded
            sent += 1
    return sent


# ---------- page ----------

SKELETON_HEAD = ('<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
                 '<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">\n'
                 '<style>body{margin:0}[hidden]{display:none!important}</style>\n')


def build():
    store = [enrich(i) for i in load(INCIDENTS, [])]
    state = load(STATE, {})
    SITE.mkdir(parents=True, exist_ok=True)
    with CSV_OUT.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["incident_date_utc", "ukmto_number", "type", "what_happened", "vessel", "location", "place",
                    "lat", "lon", "strait_of_hormuz", "reported_utc", "date_in_report_text_if_different", "details"])
        for i in sorted(store, key=lambda i: i["date"] or "", reverse=True):
            w.writerow([i["date"], i["n"], i["type"], i["method"], i["vessel"], i["where"], i["place"], i["lat"],
                        i["lon"], "yes" if i["hormuz"] else "no", i["created"], i["reportDate"] or "", i["text"]])
    payload = {
        "incidents": [{k: i.get(k) for k in ["id", "n", "type", "method", "vessel", "where", "place", "date",
                                              "created", "reportDate", "lat", "lon", "hormuz", "text"]}
                      for i in store],
        "lastChange": state.get("lastChange"),
    }
    blob = json.dumps(payload, ensure_ascii=False).replace("<", "\\u003c")
    tpl = TEMPLATE.read_text().replace("/*__DATA__*/null", blob)
    split = tpl.index('<div class="wrap">')  # title, fonts and styles go in <head>
    PAGE.write_text(SKELETON_HEAD + tpl[:split] + "</head>\n<body>\n" + tpl[split:] + "\n</body>\n</html>\n")
    (SITE / ".nojekyll").touch()


# ---------- main ----------

def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "update":
        result = merge(fetch_feed())
        sent = send_alerts(result["pending_alerts"])
        print(json.dumps({"new": len(result["new"]), "updated": len(result["updated"]),
                          "pending_alerts": len(result["pending_alerts"]), "emails_sent": sent}))
    elif cmd == "merge" and len(argv) == 3:
        print(json.dumps(merge(read_fetch(argv[2])), ensure_ascii=False))
    elif cmd == "build":
        build()
    elif cmd == "ack" and len(argv) > 2:
        print(json.dumps({"acknowledged": ack(argv[2:])}))
    elif cmd == "ack-all":
        print(json.dumps({"acknowledged": ack()}))
    elif cmd == "check-email":  # log in to the mail server and log out, sending nothing
        user, password = os.environ.get("SMTP_USER", ""), os.environ.get("SMTP_PASSWORD", "")
        host, port = os.environ.get("SMTP_HOST") or "smtp.gmail.com", int(os.environ.get("SMTP_PORT") or 465)
        with smtplib.SMTP_SSL(host, port, timeout=60) as smtp:
            smtp.login(user, password)
        print(f"Email login OK. Alerts go to {len(os.environ.get('ALERT_TO', '').split(','))} recipient(s).")
    elif cmd == "send-test":  # one sample alert to TEST_TO only, using the latest Hormuz incident
        user, password, to = (os.environ.get(k, "").strip() for k in ("SMTP_USER", "SMTP_PASSWORD", "TEST_TO"))
        if not (user and password and to):
            raise SystemExit("send-test needs SMTP_USER, SMTP_PASSWORD and TEST_TO")
        latest = max((enrich(i) for i in load(INCIDENTS, []) if is_hormuz(i)), key=lambda i: i["date"] or "")
        subject, body = compose([latest])
        msg = EmailMessage()
        msg["From"] = formataddr((os.environ.get("ALERT_FROM_NAME") or "Hormuz Incident Log", user))
        msg["To"], msg["Subject"] = to, "[TEST] " + subject
        msg.set_content("This is a test of the Hormuz alert email. The incident below is the most recent one "
                        "already on record, not a new report.\n\n" + body)
        host, port = os.environ.get("SMTP_HOST") or "smtp.gmail.com", int(os.environ.get("SMTP_PORT") or 465)
        with smtplib.SMTP_SSL(host, port, timeout=60) as smtp:
            smtp.login(user, password)
            smtp.send_message(msg)
        print(f"Test email sent (UKMTO #{latest['n']}).")
    elif cmd == "since-days":  # used only by the interim Mac task, which reads the feed via a browser
        print(30)
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
