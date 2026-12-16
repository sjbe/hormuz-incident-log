#!/usr/bin/env python3
"""Hormuz incident log: pull the UKMTO incident feed into a data bank, rebuild the
public page, and email alerts for new incidents in the Strait of Hormuz, the Arabian (Persian) Gulf
and the Gulf of Oman (ALERT_AREAS).

Usage:
  python3 build.py update            fetch the feed, merge, rebuild the page, send pending alerts
  python3 build.py merge <file.json> merge a saved fetch instead of fetching (for testing)
  python3 build.py build             rebuild the page and CSV from the data bank
  python3 build.py ack <id> [...]    mark incidents as already emailed
  python3 build.py ack-all           mark every stored incident in the alert area as emailed

Email settings come from environment variables (GitHub repository secrets):
  SMTP_USER, SMTP_PASSWORD   Gmail address and app password used to send (a dedicated alerts account)
  ALERT_FROM_NAME            optional sender name, default "Hormuz Incident Log"
  ALERT_TO                   recipient(s), comma-separated
  SMTP_HOST, SMTP_PORT       optional, default smtp.gmail.com:465
  PAGE_URL                   optional link to the public page (default: GitHub Pages URL)
Without SMTP_USER/SMTP_PASSWORD/ALERT_TO, alerts stay pending and are sent on a later run.
Only reports UKMTO posted in the last ALERT_MAX_AGE_DAYS (default 3) are emailed: when the feed reaches
further back and turns up older reports, they go into the log without an alert.
"""
import csv
import html
import json
import os
import re
import smtplib
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from pathlib import Path

import maps

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
INCIDENTS = DATA / "incidents.json"
STATE = DATA / "state.json"
SITE = ROOT / "docs"
PAGE = SITE / "index.html"
CSV_OUT = SITE / "incidents.csv"
MAPS = SITE / "maps"
TEMPLATE = ROOT / "template.html"

API = "https://sccd.royalnavy.mod.uk/api/ukmto/all"
SOURCE = "https://www.ukmto.org/maritime-security-alerts"
FIELDS = ["id", "n", "type", "place", "vessel", "date", "created", "lat", "lon", "text", "pdf"]
DIGEST_AT = 5  # this many pending alerts or more go out as one digest email
ALERT_MAX_AGE_DAYS = float(os.environ.get("ALERT_MAX_AGE_DAYS") or 3)  # older reports are logged, not emailed


def report_url(inc):
    """UKMTO's own PDF of this report (each update has its own), or UKMTO's list of alerts if there is none.
    UKMTO's site has no link that opens a single alert, so the PDF is the closest."""
    return inc.get("pdf") or SOURCE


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


def pdf_url(u):
    u = (u or "").strip()
    return u if u.startswith("https://www.ukmto.org/") else None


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
                      "lat": lat, "lon": lon, "text": clean_text(x.get("otherDetails")),
                      "pdf": pdf_url(x.get("pdf"))})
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


# Alerts cover the Strait and the waters on either side of it. UKMTO's place names for these include
# "Strait of Hormuz", "Gulf of Oman", "Persian Gulf" and "Northern/Central/Southern Arabian Gulf".
ALERT_AREAS = ("strait of hormuz", "arabian gulf", "persian gulf", "gulf of oman")
ALERT_AREA_NAME = "the Strait of Hormuz, the Gulf and the Gulf of Oman"


def in_alert_area(inc):
    place = (inc.get("place") or "").lower()
    return is_hormuz(inc) or any(a in place for a in ALERT_AREAS)


def area_name(inc):
    """The incident's area as it reads in an email: "the Gulf of Oman", "the Northern Arabian Gulf"."""
    place = (inc.get("place") or "").strip()
    return "the " + place if any(a in place.lower() for a in ALERT_AREAS) else "the Strait of Hormuz"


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

REISSUE_WINDOW_DAYS = 30  # UKMTO numbers restart every year, so a repeated number only counts within this window


def same_report(a, b):
    """Whether b reissues report a: same UKMTO number, posted within REISSUE_WINDOW_DAYS."""
    ta, tb = parse_iso(a.get("created")), parse_iso(b.get("created"))
    return (a["id"] != b["id"] and a.get("n") is not None and a.get("n") == b.get("n") and ta and tb
            and abs(tb - ta) <= timedelta(days=REISSUE_WINDOW_DAYS))


def withdrawn_ids(store, in_feed):
    """Reports to leave off the page so that it matches UKMTO's own list: those that left the feed while
    reports older than them are still in it (UKMTO withdrew or replaced them). Reports older than everything
    in the feed have aged out of it and stay on the page as history. Nothing is deleted from the data bank,
    so a report that comes back into the feed comes back onto the page."""
    feed_times = [t for t in (parse_iso(i.get("created")) for i in store.values() if i["id"] in in_feed) if t]
    if not feed_times:
        return set()
    oldest = min(feed_times)
    return {i["id"] for i in store.values()
            if i["id"] not in in_feed and (parse_iso(i.get("created")) or oldest) >= oldest}


def merge(fetched):
    store = {i["id"]: i for i in load(INCIDENTS, [])}
    state = load(STATE, {"alerted": []})
    state.pop("superseded", None)  # an earlier version dropped reissued reports; UKMTO lists both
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
                if "lat" in diff or "lon" in diff:
                    (MAPS / f"{item['id']}.png").unlink(missing_ok=True)
                old.update(diff)
                old["lastUpdated"] = fetched.get("fetchedAt")
                updated.append(item["id"])
    # UKMTO's site only shows what is in its feed, so only those incidents get a link to it.
    in_feed = sorted(i["id"] for i in fetched["items"] if i.get("id"))
    # A reissue of an emailed report with the same text is not news; one with new text is emailed as an update.
    alerted = set(state.get("alerted", []))
    repeats = [i for i in new if in_alert_area(store[i]) and any(
        o["id"] in alerted and same_report(o, store[i]) and o.get("text") == store[i].get("text")
        for o in store.values())]
    if repeats:
        state["alerted"] = sorted(alerted | set(repeats))
    changed = bool(new or updated or repeats)
    feed_moved = state.get("inFeed") != in_feed
    state["inFeed"] = in_feed
    if changed:
        state["lastChange"] = fetched.get("fetchedAt")
        save(INCIDENTS, sorted(store.values(), key=lambda i: (i["date"] or "", i["n"] or 0)))
    if changed or feed_moved:
        save(STATE, state)
    if changed or feed_moved or not PAGE.exists():
        build()
    else:
        ensure_maps(list(store.values()))
    too_old = [i for i in new if in_alert_area(store[i]) and not recent(store[i])]
    return {"new": new, "updated": updated, "repeats_not_emailed": repeats, "changed": changed, "too_old_to_alert": too_old,
            "pending_alerts": pending()}


def map_png(i):
    """The incident's map image (drawn on first use and saved for the page), or None without a position."""
    if i.get("lat") is None or i.get("lon") is None:
        return None
    path = MAPS / f"{i['id']}.png"
    if not path.exists():
        MAPS.mkdir(parents=True, exist_ok=True)
        path.write_bytes(maps.render(i["lat"], i["lon"]))
    return path.read_bytes()


def ensure_maps(store):
    """Draw any missing maps; redraw all of them when the map style version changes."""
    MAPS.mkdir(parents=True, exist_ok=True)
    ver = MAPS / "VERSION"
    if not ver.exists() or ver.read_text().strip() != maps.STYLE_VERSION:
        for f in MAPS.glob("*.png"):
            f.unlink()
        ver.write_text(maps.STYLE_VERSION + "\n")
    for i in store:
        map_png(i)


def parse_iso(iso):
    try:
        t = datetime.fromisoformat((iso or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def recent(inc, now=None):
    """Whether UKMTO posted the report recently enough to email. Without a usable date, it counts as recent."""
    posted = parse_iso(inc.get("created")) or parse_iso(inc.get("date"))
    if posted is None:
        return True
    return posted >= (now or datetime.now(timezone.utc)) - timedelta(days=ALERT_MAX_AGE_DAYS)


def pending(now=None):
    """Incidents in the alert area not yet emailed and posted recently enough to be news."""
    alerted = set(load(STATE, {"alerted": []})["alerted"])
    store = load(INCIDENTS, [])
    rows = [enrich(i) for i in store if in_alert_area(i) and i["id"] not in alerted and recent(i, now)]
    for r in rows:
        earlier = [o for o in store if same_report(o, r) and (o.get("created") or "") < (r.get("created") or "")]
        r["updates"] = max((o.get("created") for o in earlier), default=None)
    return sorted(rows, key=lambda i: i["date"] or "")


def ack(ids=None):
    store = load(INCIDENTS, [])
    state = load(STATE, {"alerted": []})
    known = {i["id"] for i in store}
    if ids is None:
        ids = [i["id"] for i in store if in_alert_area(i)]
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
        f"UKMTO's report (PDF): {report_url(i)}" if i.get("pdf") else f"UKMTO's alerts: {SOURCE}",
    ]
    if i.get("updates"):
        lines.insert(0, f"This updates UKMTO's earlier report #{i['n']}, posted {fmt_dt(i['updates'])}.")
    if i.get("reportDate"):
        lines.append(f"Note: the report text gives the incident date as {fmt_dt(i['reportDate'])}.")
    lines += ["", "UKMTO report:", i["text"] or "(no text)"]
    return "\n".join(lines)


def compose(batch):
    links = f"\n\nFull log: {page_url()}\nSource: {SOURCE}\n"
    if len(batch) == 1:
        i = batch[0]
        if i.get("updates"):
            subject = (f"UKMTO: update to incident #{i['n']} in {area_name(i)} - {i['type']}, "
                       f"{fmt_dt(i['date'], False)}")
            body = f"UKMTO has updated a report on an incident in {area_name(i)}.\n\n" + incident_block(i) + links
        else:
            subject = f"UKMTO: new incident in {area_name(i)} - {i['type']} (#{i['n']}), {fmt_dt(i['date'], False)}"
            body = f"UKMTO has listed a new incident in {area_name(i)}.\n\n" + incident_block(i) + links
    else:
        subject = f"UKMTO: {len(batch)} new incidents in {ALERT_AREA_NAME}"
        body = (f"UKMTO has listed {len(batch)} new incidents in {ALERT_AREA_NAME}, newest first.\n\n"
                + "\n\n----------\n\n".join(incident_block(i) for i in reversed(batch)) + links)
    return subject, body


VESSEL_NAMES = {"cargo": "Cargo ship", "merchant": "Merchant vessel", "other": "Vessel", "": "Vessel"}
HEADLINES = {
    "Struck by projectile": "{V} struck by projectile", "Struck": "{V} struck",
    "Explosion nearby": "Explosion near {v}", "Vessel on fire": "{V} on fire",
    "Hailed and ordered to divert": "{V} hailed and ordered to divert", "Attack, method not stated": "{V} attacked",
    "Hijacked": "{V} hijacked", "Boarded": "{V} boarded", "Attempted boarding": "Attempted boarding of {v}",
    "Mine": "Mine incident involving {v}", "Missile": "Missile attack on {v}", "Drone": "Drone attack on {v}",
    "Fired upon": "{V} fired upon", "Approached by craft": "{V} approached by craft",
    "Encounter with military forces": "{V} in encounter with military forces",
    "Navigation interference": "Navigation interference reported",
}


def headline(i):
    v = VESSEL_NAMES.get((i.get("vessel") or "").strip().lower(), (i.get("vessel") or "Vessel").strip().capitalize())
    pattern = HEADLINES.get(i.get("method") or "", "Incident involving {v}")
    lower = v.lower() if v != v.upper() else v
    return pattern.format(V=v, v=("a " + lower) if not lower.startswith(("a ", "an ")) else lower)


def position(i):
    if i.get("lat") is None or i.get("lon") is None:
        return ""
    return f"{maps.dm(i['lat'], 'N', 'S', 2)} {maps.dm(i['lon'], 'E', 'W', 3)}"


def pill_colors(t):
    t = (t or "").lower()
    if re.search(r"attack|hijack|boarding", t):
        return "#b3261e", "#fbe9e7"
    if "suspicious" in t:
        return "#8a5a00", "#fdf1d8"
    return "#3c5568", "#e7eef3"


def incident_html(i, cid):
    e = html.escape
    fg, bg = pill_colors(i["type"])
    rows = [("Location", i["where"] if i["where"] and i["where"] != i["place"] else ""), ("Position", position(i)),
            ("Vessel", i["vessel"] or "not stated"), ("Posted by UKMTO", fmt_dt(i["created"]))]
    if i.get("updates"):
        rows.insert(0, ("Update", f"This updates UKMTO's earlier report #{i['n']}, posted {fmt_dt(i['updates'])}."))
    if i.get("reportDate"):
        rows.append(("Note", f"The report text gives the incident date as {fmt_dt(i['reportDate'])}."))
    facts = "".join(
        f'<tr><td style="padding:6px 12px 6px 0;color:#5b6b78;font-size:13px;white-space:nowrap;vertical-align:top">{e(k)}</td>'
        f'<td style="padding:6px 0;font-size:14px;color:#14202b">{e(v)}</td></tr>' for k, v in rows if v)
    img = (f'<tr><td style="padding:4px 24px 8px"><img src="cid:{cid}" width="552" alt="Map of the incident position, '
           f'{e(i["where"] or "")}" style="display:block;width:100%;max-width:552px;height:auto;border:1px solid #d6dde3;'
           f'border-radius:6px"></td></tr>') if cid else ""
    return f"""
<tr><td style="padding:24px 24px 10px">
  <span style="display:inline-block;font-size:12px;font-weight:bold;letter-spacing:.04em;text-transform:uppercase;color:{fg};background:{bg};padding:4px 8px;border-radius:4px">{e(i['type'] or 'Incident')}</span>
  <span style="font-size:12px;color:#5b6b78;padding-left:6px">UKMTO #{e(str(i['n']))}</span>
  <h1 style="margin:12px 0 4px;font-size:24px;line-height:1.2;color:#14202b;font-weight:bold">{e(headline(i))}</h1>
  <div style="font-size:15px;color:#5b6b78">{e(fmt_dt(i['date']))} &middot; {e(i['place'] or '')}</div>
</td></tr>
{img}
<tr><td style="padding:6px 24px 4px"><table role="presentation" cellpadding="0" cellspacing="0" border="0">{facts}</table></td></tr>
<tr><td style="padding:12px 24px 20px">
  <div style="font-size:12px;color:#5b6b78;text-transform:uppercase;letter-spacing:.06em;margin-bottom:6px">UKMTO report</div>
  <div style="font-size:14px;line-height:1.55;color:#14202b;background:#f3f5f7;border-left:3px solid #c9d3db;padding:12px 14px;border-radius:0 6px 6px 0">{e(i['text'] or 'No details given.')}</div>
  <a href="{e(report_url(i))}" style="display:inline-block;margin-top:8px;font-size:13px;color:#0f4c6e">{"UKMTO's report (PDF)" if i.get("pdf") else "UKMTO's list of alerts"}</a>
</td></tr>"""


def compose_html(batch, cids, intro):
    e = html.escape
    blocks = '<tr><td style="padding:0 24px"><div style="border-top:1px solid #d6dde3"></div></td></tr>'.join(
        incident_html(i, cids.get(i["id"])) for i in batch)
    return f"""<!doctype html><html><body style="margin:0;padding:0;background:#eef2f5">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#eef2f5"><tr><td align="center" style="padding:24px 12px">
<table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0" style="width:100%;max-width:600px;background:#ffffff;border-radius:8px;overflow:hidden;font-family:Helvetica,Arial,sans-serif">
<tr><td style="background:#14202b;padding:14px 24px;font-size:12px;letter-spacing:.08em;text-transform:uppercase;color:#ffffff">UKMTO alert &middot; {e(area_name(batch[0])[4:] if len(batch) == 1 else "Hormuz, the Gulf and the Gulf of Oman")}</td></tr>
{f'<tr><td style="padding:18px 24px 0;font-size:14px;color:#14202b;background:#fdf1d8">{e(intro)}<div style="height:14px"></div></td></tr>' if intro else ''}
{blocks}
<tr><td style="padding:4px 24px 26px">
  <a href="{e(page_url())}" style="display:inline-block;background:#0f4c6e;color:#ffffff;text-decoration:none;font-size:14px;font-weight:bold;padding:10px 16px;border-radius:6px">Open the incident log</a>
  <a href="{SOURCE}" style="display:inline-block;color:#0f4c6e;font-size:14px;padding:10px 12px">UKMTO source</a>
</td></tr>
<tr><td style="padding:14px 24px;background:#f3f5f7;font-size:12px;line-height:1.5;color:#5b6b78">Sent automatically by the Hormuz Incident Log when UKMTO lists a new incident in the Strait of Hormuz, the Gulf or the Gulf of Oman. Times are UTC. Map: Natural Earth.</td></tr>
</table></td></tr></table></body></html>"""


def build_message(batch, to, user, test=False):
    subject, body = compose(batch)
    intro = ("This is a test of the Hormuz alert email. The incident below is the most recent one already on "
             "record, not a new report.") if test else ""
    if test:
        subject, body = "[TEST] " + subject, intro + "\n\n" + body
    ordered = batch if len(batch) == 1 else list(reversed(batch))  # digests list newest first
    cids = {i["id"]: make_msgid(domain="hormuz-incident-log")[1:-1] for i in ordered if map_png(i)}
    msg = EmailMessage()
    msg["From"] = formataddr((os.environ.get("ALERT_FROM_NAME") or "Hormuz Incident Log", user))
    msg["To"], msg["Subject"] = to, subject
    msg.set_content(body)
    msg.add_alternative(compose_html(ordered, cids, intro), subtype="html")
    html_part = msg.get_payload()[1]
    for i in ordered:
        if i["id"] in cids:
            html_part.add_related(map_png(i), maintype="image", subtype="png", cid=f"<{cids[i['id']]}>",
                                  filename=f"ukmto-{i['n']}-map.png")
    return msg


def smtp_session():
    user, password = os.environ.get("SMTP_USER", "").strip(), os.environ.get("SMTP_PASSWORD", "").strip()
    host, port = os.environ.get("SMTP_HOST") or "smtp.gmail.com", int(os.environ.get("SMTP_PORT") or 465)
    smtp = smtplib.SMTP_SSL(host, port, timeout=60)
    smtp.login(user, password)
    return smtp, user


def send_alerts(alerts):
    user, password, to = (os.environ.get(k, "").strip() for k in ("SMTP_USER", "SMTP_PASSWORD", "ALERT_TO"))
    if not alerts:
        return 0
    if not (user and password and to):
        print(f"{len(alerts)} alert(s) pending; email is not configured (SMTP_USER, SMTP_PASSWORD, ALERT_TO).")
        return 0
    batches = [alerts] if len(alerts) >= DIGEST_AT else [[a] for a in alerts]
    sent = 0
    smtp, user = smtp_session()
    with smtp:
        for batch in batches:
            smtp.send_message(build_message(batch, to, user))
            ack([i["id"] for i in batch])  # only after the send succeeded
            sent += 1
    return sent


# ---------- page ----------

SKELETON_HEAD = ('<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
                 '<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">\n'
                 '<style>body{margin:0}[hidden]{display:none!important}</style>\n')


def build():
    raw = load(INCIDENTS, [])
    state = load(STATE, {})
    in_feed = set(state["inFeed"]) if "inFeed" in state else {i["id"] for i in raw}
    gone = withdrawn_ids({i["id"]: i for i in raw}, in_feed)
    store = [enrich(i) for i in raw if i["id"] not in gone]
    for i in store:
        i["link"] = i.get("pdf")
        i["inFeed"] = i["id"] in in_feed
    SITE.mkdir(parents=True, exist_ok=True)
    ensure_maps(store)
    with CSV_OUT.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["incident_date_utc", "ukmto_number", "type", "what_happened", "vessel", "location", "place",
                    "lat", "lon", "strait_of_hormuz", "reported_utc", "date_in_report_text_if_different", "details",
                    "ukmto_link"])
        for i in sorted(store, key=lambda i: i["date"] or "", reverse=True):
            w.writerow([i["date"], i["n"], i["type"], i["method"], i["vessel"], i["where"], i["place"], i["lat"],
                        i["lon"], "yes" if i["hormuz"] else "no", i["created"], i["reportDate"] or "", i["text"],
                        i["link"] or ""])
    payload = {
        "incidents": [{k: i.get(k) for k in ["id", "n", "type", "method", "vessel", "where", "place", "date",
                                              "created", "reportDate", "lat", "lon", "hormuz", "text", "link", "inFeed"]}
                      | {"map": (MAPS / f"{i['id']}.png").exists()} for i in store],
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
                          "repeats_not_emailed": len(result["repeats_not_emailed"]),
                          "old_reports_not_emailed": len(result["too_old_to_alert"]),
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
    elif cmd in ("send-test", "preview-email"):  # sample alert from the latest incident in the alert area
        latest = max((enrich(i) for i in load(INCIDENTS, []) if in_alert_area(i)), key=lambda i: i["date"] or "")
        if cmd == "preview-email":  # write the email to a file instead of sending: preview-email <out.eml>
            Path(argv[2]).write_bytes(bytes(build_message([latest], "test@example.com", "alerts@example.com", True)))
            return
        to = os.environ.get("TEST_TO", "").strip()
        if not (to and os.environ.get("SMTP_USER") and os.environ.get("SMTP_PASSWORD")):
            raise SystemExit("send-test needs SMTP_USER, SMTP_PASSWORD and TEST_TO")
        smtp, user = smtp_session()
        with smtp:
            smtp.send_message(build_message([latest], to, user, test=True))
        print(f"Test email sent (UKMTO #{latest['n']}).")
    elif cmd == "since-days":  # used only by the interim Mac task, which reads the feed via a browser
        print(30)
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
