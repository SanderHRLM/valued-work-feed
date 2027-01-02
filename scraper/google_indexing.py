"""Meldt vacaturepagina's van valued.work bij Google via de Indexing API.

Draait als laatste stap na elke scraper-run (zie .github/workflows/indexing.yml).

- Leest https://www.valued.work/sitemap.xml en alle sitemaps met "sitemap-jobs-" in de naam, en neemt
  alleen losse vacatures (/jobs/<nummer>-...). URL's van de feed zelf worden nooit gemeld.
- Nieuwe vacature: alleen melden (URL_UPDATED) als de pagina status 200 geeft en JobPosting-gegevens bevat.
- Eerder gemelde vacature die niet meer in de sitemap staat: alleen bij status 404 of 410 melden als
  URL_DELETED, en maar één keer.
- Een al gemelde URL wordt nooit opnieuw gemeld.
- Maximaal 150 meldingen per dag, nieuwste vacatures eerst; de rest volgt bij een volgende run.
- Eén seconde pauze tussen verzoeken aan valued.work. Stopt bij fout 403 of 429 van Google.

Sleutel: pad naar het JSON-bestand van het serviceaccount in GOOGLE_INDEXING_KEY_FILE. De inhoud wordt
nooit geprint en hoort nooit in de repository.

Gebruik:
  python -m scraper.google_indexing                 # gewone run
  python -m scraper.google_indexing --dry-run       # alleen laten zien wat er zou gebeuren
  python -m scraper.google_indexing --test-url URL  # één vacature testen
  python -m scraper.google_indexing --limit 10      # hooguit 10 meldingen (test)
"""
import argparse
import html
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
STATE_PATH = ROOT / "data" / "indexing_state.json"
REPORT_PATH = ROOT / "data" / "indexing_last_run.md"

SITEMAP_INDEX = "https://www.valued.work/sitemap.xml"
JOB_URL = re.compile(r"^https://www\.valued\.work/jobs/(\d+)-")
ENDPOINT = "https://indexing.googleapis.com/v3/urlNotifications:publish"
SCOPE = "https://www.googleapis.com/auth/indexing"
DAILY_LIMIT = 150
PAGE_DELAY = 1.0           # seconden tussen verzoeken aan valued.work
RECHECK_DAYS = 7           # verdwenen vacature die nog geen 404 geeft: zo vaak opnieuw kijken
TODAY = date.today().isoformat()
UA = "valued-work-indexing/1.0 (+https://www.valued.work)"

_session = requests.Session()
_session.headers.update({"User-Agent": UA})
_last_request = [0.0]


class Stop(Exception):
    """Google weigert (403) of knijpt af (429): deze run niets meer melden."""


def polite_get(url):
    wait = _last_request[0] + PAGE_DELAY - time.time()
    if wait > 0:
        time.sleep(wait)
    try:
        return _session.get(url, timeout=(10, 30), allow_redirects=True)
    finally:
        _last_request[0] = time.time()


# ------------------------------------------------------------------ status --
def load_state():
    if STATE_PATH.exists():
        s = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    else:
        s = {}
    s.setdefault("updated", {})   # url -> datum van geslaagde URL_UPDATED-melding
    s.setdefault("deleted", {})   # url -> datum van geslaagde URL_DELETED-melding
    s.setdefault("checked", {})   # url -> datum laatste controle van een verdwenen vacature
    s.setdefault("quota", {"date": TODAY, "used": 0})
    if s["quota"].get("date") != TODAY:
        s["quota"] = {"date": TODAY, "used": 0}
    return s


def save_state(s):
    STATE_PATH.parent.mkdir(exist_ok=True)
    STATE_PATH.write_text(json.dumps(s, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- sitemap --
def _locs(xml_text):
    root = ET.fromstring(xml_text)
    return [e.text.strip() for e in root.iter() if e.tag.endswith("loc") and e.text]


def sitemap_job_urls():
    r = polite_get(SITEMAP_INDEX)
    r.raise_for_status()
    urls = []
    for sm in _locs(r.content):
        if "sitemap-jobs-" not in sm:
            continue
        rr = polite_get(sm)
        rr.raise_for_status()
        urls += [u for u in _locs(rr.content) if JOB_URL.match(u)]
    return list(dict.fromkeys(urls))


def job_number(url):
    m = JOB_URL.match(url)
    return int(m.group(1)) if m else 0


# ------------------------------------------------------------------- pagina --
def job_posting(page):
    """Geeft het JobPosting-object uit de JSON-LD van de pagina, of None."""
    for m in re.finditer(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", page, re.S | re.I):
        try:
            data = json.loads(m.group(1).strip())
        except ValueError:
            continue
        stack = [data]
        while stack:
            x = stack.pop()
            if isinstance(x, list):
                stack += x
            elif isinstance(x, dict):
                t = x.get("@type")
                if t == "JobPosting" or (isinstance(t, list) and "JobPosting" in t):
                    return x
                stack += [v for v in x.values() if isinstance(v, (dict, list))]
    return None


def posting_title(posting):
    """De echte titel uit de JobPosting (niet uit de URL: JBoard laat niet-Latijnse tekens weg in de slug)."""
    return html.unescape(str((posting or {}).get("title") or "")).strip()


def check_page(url):
    """Geeft (status, jobposting-object of None). Status 0 bij een verbindingsfout."""
    try:
        r = polite_get(url)
    except requests.RequestException:
        return 0, None
    # Doorgestuurd naar een andere pagina: niet de vacature zelf.
    if r.history and r.url.rstrip("/") != url.rstrip("/"):
        return r.history[0].status_code, None
    return r.status_code, job_posting(r.text) if r.status_code == 200 else None


# ----------------------------------------------------------------- google --
def google_session(key_file):
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2 import service_account

    creds = service_account.Credentials.from_service_account_file(key_file, scopes=[SCOPE])
    return AuthorizedSession(creds)


def publish(gs, url, kind):
    r = gs.post(ENDPOINT, json={"url": url, "type": kind}, timeout=30)
    if r.status_code in (403, 429):
        try:
            msg = r.json().get("error", {}).get("message", "")
        except ValueError:
            msg = r.text[:300]
        raise Stop("Google gaf %d: %s" % (r.status_code, msg))
    if r.status_code != 200:
        try:
            msg = r.json().get("error", {}).get("message", "")
        except ValueError:
            msg = r.text[:200]
        return False, "%d %s" % (r.status_code, msg)
    return True, ""


# -------------------------------------------------------------------- run --
def run(args):
    report = {"updated": [], "deleted": [], "errors": [], "skipped": [], "queue": 0, "stopped": "", "titles": {}}
    key_file = os.environ.get("GOOGLE_INDEXING_KEY_FILE", "")
    if not args.dry_run and not (key_file and Path(key_file).is_file()):
        print("Sleutel ontbreekt: zet GOOGLE_INDEXING_KEY_FILE op het pad van het JSON-bestand van het "
              "serviceaccount (in GitHub Actions: secret GOOGLE_INDEXING_KEY). Er is niets gemeld.")
        return report, 0
    state = load_state()
    gs = None if args.dry_run else google_session(key_file)
    budget = max(0, DAILY_LIMIT - state["quota"]["used"])
    if args.limit:
        budget = min(budget, args.limit)

    if args.test_url:
        todo_new, todo_gone = [args.test_url], []
    else:
        in_sitemap = sitemap_job_urls()
        known = set(state["updated"]) | set(state["deleted"])
        todo_new = sorted((u for u in in_sitemap if u not in known), key=job_number, reverse=True)
        present = set(in_sitemap)
        recheck_before = (date.fromisoformat(TODAY) - timedelta(days=RECHECK_DAYS)).isoformat()
        todo_gone = sorted(
            (u for u in state["updated"] if u not in present and u not in state["deleted"]
             and state["checked"].get(u, "") <= recheck_before),
            key=job_number, reverse=True)

    try:
        # Eerst verdwenen vacatures (klein aantal, en Google moet ze snel kwijt), dan nieuwe, nieuwste eerst.
        for url in todo_gone:
            if budget <= 0:
                report["queue"] += 1
                continue
            status, _ = check_page(url)
            state["checked"][url] = TODAY
            if status not in (404, 410):
                continue
            if args.dry_run:
                report["deleted"].append(url)
                budget -= 1
                continue
            ok, err = publish(gs, url, "URL_DELETED")
            if ok:
                state["deleted"][url] = TODAY
                state["checked"].pop(url, None)
                report["deleted"].append(url)
                budget -= 1
                state["quota"]["used"] += 1
            else:
                report["errors"].append("%s: %s" % (url, err))
        for i, url in enumerate(todo_new):
            if budget <= 0:
                report["queue"] = report["queue"] + len(todo_new) - i
                break
            if not JOB_URL.match(url):
                report["skipped"].append("%s: geen vacature-URL van valued.work" % url)
                continue
            status, posting = check_page(url)
            if status != 200 or not posting:
                report["skipped"].append("%s: status %s%s" % (url, status, "" if posting else ", geen JobPosting"))
                continue
            title = posting_title(posting)
            if not title:
                report["skipped"].append("%s: JobPosting zonder titel" % url)
                continue
            report["titles"][url] = title
            if args.dry_run:
                report["updated"].append(url)
                budget -= 1
                continue
            ok, err = publish(gs, url, "URL_UPDATED")
            if ok:
                state["updated"][url] = TODAY
                report["updated"].append(url)
                budget -= 1
                state["quota"]["used"] += 1
            else:
                report["errors"].append("%s: %s" % (url, err))
    except Stop as e:
        report["stopped"] = str(e)
        # wat nog niet aan de beurt kwam, blijft in de wachtrij
        done = set(report["updated"]) | set(report["deleted"])
        report["queue"] = sum(1 for u in todo_new if u not in done and u not in state["updated"])
    if not args.dry_run:
        save_state(state)
    return report, 1 if report["stopped"] else 0


def summary(report, dry_run):
    lines = [
        "# Google Indexing API %s%s" % (datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                                        " (proefrun, niets gemeld)" if dry_run else ""),
        "",
        "- Nieuw gemeld: **%d**" % len(report["updated"]),
        "- Verwijderd gemeld: **%d**" % len(report["deleted"]),
        "- Fouten: **%d**" % len(report["errors"]),
        "- Nog in de wachtrij: **%d**" % report["queue"],
    ]
    if report["stopped"]:
        lines += ["", "**Gestopt:** " + report["stopped"]]
    for title, key in (("Gemeld", "updated"), ("Verwijderd gemeld", "deleted"), ("Fouten", "errors"),
                       ("Overgeslagen", "skipped")):
        if report[key]:
            items = report[key][:200]
            if key in ("updated", "deleted"):
                items = [("%s: %s" % (report["titles"][x], x)) if report["titles"].get(x) else x for x in items]
            lines += ["", "## %s" % title] + ["- " + x for x in items]
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--test-url")
    ap.add_argument("--limit", type=int, help="hooguit zoveel meldingen deze run (bijv. 10 voor een test)")
    args = ap.parse_args()
    report, code = run(args)
    text = summary(report, args.dry_run)
    print(text)
    if not args.dry_run and not args.test_url:
        REPORT_PATH.write_text(text, encoding="utf-8")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text)
    sys.exit(code)


if __name__ == "__main__":
    main()
