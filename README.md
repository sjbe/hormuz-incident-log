# Hormuz Incident Log

A running log of maritime security incidents that UKMTO reports in the Strait of Hormuz, with email alerts for new ones.

- **Page:** `docs/index.html`, published with GitHub Pages. `docs/incidents.csv` has the same data as a spreadsheet.
- **Data bank:** `data/incidents.json` keeps every incident ever seen. UKMTO's own feed only holds recent reports, so older ones live only here. UKMTO sometimes revises a report by posting it again under a new id with the same number; the log keeps only the newest version, records the dropped ids in `data/state.json` (`superseded`) and does not email the revision again.
- **Schedule:** `.github/workflows/update.yml` runs `python3 build.py update` every 15 minutes. GitHub's own scheduled runs are unreliable (in December 2026 they ran only 1–4 times a day), so an outside cron service starts the workflow through GitHub's API (`workflow_dispatch`) every 15 minutes, using a fine-grained token limited to this repository with Actions read and write access. The workflow's own schedule is a backup. It reads the UKMTO feed (`https://sccd.royalnavy.mod.uk/api/ukmto/all`), the same data behind https://www.ukmto.org/recent-incidents. It then adds new or updated incidents, rebuilds the page and emails any new Strait of Hormuz incident.
- **Alerts:** these need three repository secrets: `SMTP_USER` (the Gmail address that sends), `SMTP_PASSWORD` (a Gmail app password) and `ALERT_TO` (recipients, comma-separated). `data/state.json` records which incidents have been emailed. Without the secrets, alerts wait and go out once the secrets are added. Only reports UKMTO posted in the last 3 days are emailed (set `ALERT_MAX_AGE_DAYS` to change this): if the feed starts reaching further back and turns up older reports, they go into the log and onto the page without an alert.

"What happened" labels and locations are pulled from the wording of each UKMTO report by simple pattern matching (`METHODS` in `build.py`).

Each incident links to its report on UKMTO's own site (`recent-incidents#<id>`, which opens that report on UKMTO's map). UKMTO only shows what is in its feed, so `data/state.json` keeps the ids of incidents still in the feed (`inFeed`), and incidents that have dropped off get no link.
