"""Dagelijkse run: per bedrijf vacatures ophalen, nieuwe beoordelen, verdwenen sluiten, feed schrijven.

Gebruik: python -m scraper.main [--only TEKST] [--region REGIO] [--limit N] [--no-llm]
"""
import argparse
import csv
import hashlib
import json
import re
import sys
import threading
import traceback
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlparse, urlunparse

from bs4 import BeautifulSoup

from . import ats, output
from .http import fetch_page_text, html_to_text

ROOT = Path(__file__).resolve().parent.parent
STATE_PATH = ROOT / "data" / "state.json"
TODAY = date.today().isoformat()

MAX_ACTIVE_PER_COMPANY = 2   # zoveel vacatures per bedrijf in de feed
SPARE_CANDIDATES = 3         # zoveel extra kandidaten beoordelen als de eerste keus afvalt
CLOSE_AFTER_MISSING = 2   # zoveel geslaagde runs achter elkaar niet meer gezien: gesloten
WORKERS = 8
MAX_MINUTES = 100         # daarna geen nieuwe bedrijven meer starten; de rest volgt bij de volgende run
ALLOWED_TAGS = {"p", "h3", "h4", "ul", "ol", "li", "strong", "em", "b", "i", "br"}

lock = threading.Lock()


def load_state():
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {"companies": {}, "jobs": {}}


def save_state(state):
    STATE_PATH.parent.mkdir(exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")


MAX_AGE_DAYS = 30      # zo lang staat een vacature in de feed; JBoard laat hem na 30 dagen ook verlopen
NO_REPEAT_DAYS = 90    # zo lang wordt dezelfde functie bij hetzelfde bedrijf daarna niet opnieuw opgenomen


def days_ago(n):
    return (date.fromisoformat(TODAY) - timedelta(days=n)).isoformat()


def expire_old(state, log):
    """Vacatures die MAX_AGE_DAYS in de feed staan gaan eruit, zodat er plek komt voor andere."""
    limit, n = days_ago(MAX_AGE_DAYS), 0
    for j in state["jobs"].values():
        if j["status"] == "active" and j["first_seen"] <= limit:
            j.update(status="expired", expired_on=TODAY, description_html="",
                     reason="%d dagen in de feed gestaan" % MAX_AGE_DAYS)
            n += 1
    if n:
        log.append("%d vacatures stonden %d dagen in de feed en zijn losgelaten." % (n, MAX_AGE_DAYS))


TRACKING = ("utm_", "source=", "ref=", "refid=", "trackingid=", "position=", "pagenum=", "gh_src=", "lever-source")


def norm_title(title):
    return re.sub(r"\s+", " ", title or "").casefold().strip()


def titles(j):
    """Alle titels waaronder een opgeslagen vacature bekend is (zoals op de site en zoals gepubliceerd)."""
    return {norm_title(j.get("title")), norm_title(j.get("src_title"))} - {""}


def public_id(k, j):
    return j.get("pid") or output.job_id(k)


def norm_url(url):
    u = urlparse(url.strip())
    query = "&".join(p for p in u.query.split("&") if p and not p.lower().startswith(TRACKING))
    if "linkedin.com" in u.netloc.lower():
        query = ""   # LinkedIn plakt bij elk bezoek andere volgcodes aan dezelfde vacature
    return urlunparse((u.scheme, u.netloc.lower(), u.path.rstrip("/") or "/", "", query, ""))


def clean_html(raw):
    soup = BeautifulSoup(raw or "", "html.parser")
    for t in soup(["script", "style", "iframe", "form", "img"]):
        t.decompose()
    for t in soup.find_all(True):
        if t.name in ("h1", "h2"):
            t.name = "h3"
        if t.name == "div":
            t.name = "p"
        if t.name not in ALLOWED_TAGS:
            t.unwrap()
        else:
            t.attrs = {}
    return re.sub(r"\s+\n", "\n", str(soup)).strip()


def company_key(c):
    return "%s|%s" % (c["region"], c["company"])


def list_candidates(c, cstate, use_llm):
    """Geeft (kandidaten, bron). Gooit een fout als de bron niet bruikbaar was."""
    target = c["ats_url"] or cstate.get("ats_url")
    found = ats.detect(target) if target else None
    url = c["careers_url"] or c["website"]
    if found:
        try:
            return ats.fetch(*found), "ats:" + found[0]
        except Exception:  # noqa: BLE001 - feed niet beschikbaar: lees de lijstpagina zelf uit
            url = ats.fallback_page(*found) or url
            if not url or (ats.detect(url) and not ats.fallback_page(*found)):
                raise
    # In companies.csv kan careers_url "linkedin" of "none" zijn: bewust overslaan, geen fout.
    marker = (url or "").strip().lower()
    if marker == "linkedin":
        raise Skip("alleen LinkedIn (niet uit te lezen zonder login)")
    if marker == "none":
        raise Skip("geen vacaturepagina bekend")
    if not url:
        raise Skip("geen carrièrepagina bekend")
    if "linkedin.com" in url:
        raise Skip("alleen LinkedIn (niet uit te lezen zonder login)")
    try:
        try:
            return _generic(c, cstate, url, use_llm, depth=0)
        except Skip:
            raise
        except Exception:  # noqa: BLE001 - carrièrepagina verhuisd of stuk: zoek de link via de homepage
            home = c["website"]
            if not home or norm_url(home) == norm_url(url):
                raise
            return _generic(c, cstate, home, use_llm, depth=0)
    except RuntimeError as e:
        # Geen vacaturepagina opgegeven en op de website is er ook geen te vinden: dat is geen storing.
        if not c["careers_url"] and "not_a_careers_page" in str(e):
            raise Skip("geen vacaturepagina op de website")
        raise


MAX_HOPS = 3   # zo vaak doorklikken naar "bekijk alle vacatures" of een externe vacaturesite
URL_RE = re.compile(r"\]\((https?://[^)\s]+)\)")


def _read(c, cstate, url, use_llm, browser):
    """Haalt één pagina op en laat Claude die uitlezen. Geeft (resultaat, tekst, manier)."""
    cache = cstate.get("pages", {}).get(url)
    text, how = fetch_page_text(url, browser=browser or bool(cache and cache.get("browser")))
    if len(text) < 80:
        raise RuntimeError("pagina leeg of geblokkeerd")
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()
    if cache and cache["hash"] == digest:
        return cache["result"], text, how
    if not use_llm:
        raise Skip("pagina gewijzigd; Claude nodig (--no-llm)")
    from . import llm

    res = llm.extract_listing(c["company"], url, text)
    if res is None:
        raise RuntimeError("Claude weigerde de pagina")
    cstate.setdefault("pages", {})[url] = {"hash": digest, "result": res, "browser": how == "browser"}
    return res, text, how


def _usable(res):
    return (res["page_kind"] == "listing" and res["jobs"]) or res["page_kind"] == "no_openings" or (
        res["page_kind"] == "links_elsewhere" and res.get("follow_url"))


def _generic(c, cstate, url, use_llm, depth, seen_urls=None):
    seen_urls = seen_urls if seen_urls is not None else set()
    seen_urls.add(norm_url(url))
    res, text, how = _read(c, cstate, url, use_llm, browser=False)
    # Veel vacaturelijsten worden pas door JavaScript opgebouwd: levert de kale pagina niets op,
    # kijk dan nog eens met een echte browser.
    # Een homepage zonder link naar vacatures hoeft niet opnieuw in een browser: dat levert zelden iets op.
    worth_a_browser = res["page_kind"] != "not_a_careers_page" or norm_url(url) != norm_url(c["website"] or "")
    if not _usable(res) and how == "http" and worth_a_browser:
        try:
            res2, text2, how2 = _read(c, cstate, url, use_llm, browser=True)
            if _usable(res2) or len(text2) > len(text):
                res, text, how = res2, text2, how2
        except Skip:
            raise
        except Exception:  # noqa: BLE001 - browser lukte niet: verder met wat we hadden
            pass
    kind = res["page_kind"]
    if kind != "listing" or not res["jobs"]:
        # Een link naar een bekend vacaturesysteem op de pagina is de betrouwbaarste bron.
        links = [res.get("follow_url") or ""] + URL_RE.findall(text)
        for link in links:
            found = ats.detect(link) if link in text else None
            if found:
                try:
                    jobs = ats.fetch(*found)
                except Exception:  # noqa: BLE001
                    continue
                cstate["ats_url"] = link
                return jobs, "ats:" + found[0]
        follow = res.get("follow_url") or ""
        if kind == "links_elsewhere" and follow in text and follow:
            if "linkedin.com" in follow:
                raise Skip("verwijst naar LinkedIn")
            if depth < MAX_HOPS and norm_url(follow) not in seen_urls:
                return _generic(c, cstate, follow, use_llm, depth + 1, seen_urls)
    if kind in ("blocked_or_empty", "not_a_careers_page", "links_elsewhere"):
        raise RuntimeError("geen vacaturelijst gevonden (%s)" % kind)
    cands = []
    for j in res["jobs"]:
        # Alleen links die echt op de pagina staan; voorkomt verzonnen URL's.
        if j["url"] and j["url"] in text and j["title"].strip():
            if norm_url(j["url"]) == norm_url(url):
                j = dict(j, url=url.split("#")[0] + "#" + re.sub(r"[^a-z0-9]+", "-", j["title"].lower()).strip("-"))
            cands.append(j)
    return cands, "pagina:" + how


class Skip(Exception):
    pass


def process_company(c, state, use_llm, log):
    key = company_key(c)
    with lock:
        cstate = state["companies"].setdefault(key, {})
    try:
        cands, source = list_candidates(c, cstate, use_llm)
    except Skip as e:
        cstate.update(status="overgeslagen", note=str(e))
        return
    except Exception as e:  # noqa: BLE001
        cstate.update(status="fout", note="%s: %s" % (type(e).__name__, str(e)[:200]),
                      fails=cstate.get("fails", 0) + 1)
        return
    seen = {}
    for cand in cands:
        if cand.get("url", "").startswith("http"):
            seen.setdefault(norm_url(cand["url"]) + ("#" + cand["url"].split("#", 1)[1] if "#" in cand["url"] else ""), cand)
    with lock:
        mine = {k: j for k, j in state["jobs"].items() if j["company_key"] == key}
    # Zusterbedrijven delen soms één vacaturesite: een vacature die een ander bedrijf afwees
    # mag dit bedrijf één keer zelf beoordelen.
    def is_new(k):
        j = state["jobs"].get(k)
        if j is None:
            return True
        # "skipped" = wel gezien maar nooit beoordeeld (geen plek): telt opnieuw mee zodra er plek is.
        return j["status"] == "skipped" or (
            j["status"] == "rejected" and key not in j.get("judged_by", [j["company_key"]]))

    # Staan er meer in de feed dan het maximum (bijv. na het verlagen ervan), kies dan opnieuw.
    if sum(1 for j in mine.values() if j["status"] == "active") > MAX_ACTIVE_PER_COMPANY:
        for j in mine.values():
            if j["status"] == "active":
                j.update(status="skipped", reason="opnieuw kiezen: boven het maximum per bedrijf", description_html="")
    new = [(k, cand) for k, cand in seen.items() if is_new(k)]
    for k, j in mine.items():
        if k in seen:
            j["last_seen"], j["missing"] = TODAY, 0
            if j["status"] == "closed":
                j["status"] = "active"
        elif j.get("missed_on") != TODAY:   # een tweede run op dezelfde dag telt niet als nog een keer gemist
            j["missing"], j["missed_on"] = j.get("missing", 0) + 1, TODAY
            if j["status"] == "active" and j["missing"] >= CLOSE_AFTER_MISSING:
                j["status"], j["closed_on"] = "closed", TODAY
    # Dezelfde functie staat al in de feed en is vandaag nog gezien: niet nog een keer opnemen.
    # Ook niet: een functie die kort geleden na de maximale termijn uit de feed is gegaan.
    live, recent = set(), days_ago(NO_REPEAT_DAYS)
    for k, j in mine.items():
        if (j["status"] == "active" and k in seen) or (j["status"] == "expired" and j.get("expired_on", "") > recent):
            live |= titles(j)
    new = [(k, cand) for k, cand in new if norm_title(cand["title"]) not in live]
    # Opnieuw geplaatst: zelfde functie, nieuw adres bij de werkgever. De nieuwe neemt de plek en het
    # publieke adres van de oude over, zodat de link op valued.work blijft werken.
    reposts, fresh = [], []
    for k, cand in new:
        t = norm_title(cand["title"])
        old = next(((ok, oj) for ok, oj in sorted(mine.items(), key=lambda x: x[1]["first_seen"], reverse=True)
                    if ok not in seen and ok != k and t in titles(oj) and not oj.get("moved")
                    and (oj["status"] == "active" or (oj["status"] == "closed" and oj.get("closed_on")))), None)
        if old and not any(r[2][0] == old[0] for r in reposts):
            reposts.append((k, cand, old))
        else:
            fresh.append((k, cand))
    added = 0
    if use_llm and (reposts or fresh):
        from . import llm

        moved = 0
        for k, cand, (ok, oj) in reposts:
            was_active = oj["status"] == "active"
            if not was_active and sum(1 for j in mine.values() if j["status"] == "active") + moved >= MAX_ACTIVE_PER_COMPANY:
                fresh.append((k, cand))
                continue
            try:
                if _assess_and_store(state, k, c, cand, llm, pid=public_id(ok, oj), first_seen=oj["first_seen"]):
                    oj.update(status="closed", closed_on=oj.get("closed_on") or TODAY, moved=k,
                              reason="opnieuw geplaatst door de werkgever")
                    moved += 1
                    added += 0 if was_active else 1
            except Exception as e:  # noqa: BLE001
                log.append("%s | %s: %s" % (c["company"], cand["title"], str(e)[:160]))
        active = sum(1 for j in mine.values() if j["status"] == "active")
        slots = MAX_ACTIVE_PER_COMPANY - active - moved
        new, got = fresh, 0
        # Meer kandidaten dan plekken: Claude kiest op titel de beste, in volgorde van voorkeur.
        if new and slots > 0 and len(new) > slots:
            order = list(dict.fromkeys(llm.triage(c, [cand for _, cand in new], slots + SPARE_CANDIDATES)))
            new = [new[i] for i in order]
        taken = set()
        for k, cand in new[: max(slots, 0) + SPARE_CANDIDATES]:
            if got >= slots:
                break
            if norm_title(cand["title"]) in taken:
                continue
            try:
                ok_ = _assess_and_store(state, k, c, cand, llm)
                got += ok_
                if ok_:
                    taken.add(norm_title(cand["title"]))
            except Exception as e:  # noqa: BLE001 - één vacature mag de rest niet tegenhouden
                log.append("%s | %s: %s" % (c["company"], cand["title"], str(e)[:160]))
        added += got
    cstate.update(status="ok", note=source, fails=0, last_ok=TODAY, listed=len(seen), new=added)


def drop_duplicates(state, log):
    """Zusterbedrijven zetten dezelfde vacature soms op elk hun eigen vacaturesite: houd er één."""
    first = {}
    for k in sorted(state["jobs"], key=lambda k: (state["jobs"][k]["first_seen"], state["jobs"][k]["company_key"])):
        j = state["jobs"][k]
        if j["status"] != "active":
            continue
        u = urlparse(j["url"])
        path = u.path.rstrip("/")
        sigs = [(j["title"].casefold().strip(), path)]
        # Zelfde vacaturenummer bij hetzelfde vacaturesysteem (bijv. twee Personio-subdomeinen).
        if re.search(r"/\d{6,}$", path):
            sigs.append((".".join(u.netloc.lower().split(".")[-2:]), path))
        hit = next((first[s] for s in sigs if s in first and first[s]["company_key"] != j["company_key"]), None)
        if hit:
            j.update(status="rejected", reason="dubbel met %s" % hit["company"], description_html="")
            log.append("%s | %s: dubbel met %s, niet opgenomen" % (j["company"], j["title"], hit["company"]))
        else:
            for s in sigs:
                first.setdefault(s, j)


def drop_same_title(state, log):
    """Eén bedrijf, twee keer dezelfde functietitel in de feed: houd er één, de andere wacht op een plek."""
    first = {}
    # Eerst wie het laatst nog op de site van de werkgever stond, daarna de oudste.
    order = sorted(state["jobs"], key=lambda k: (state["jobs"][k]["first_seen"], k))
    for k in sorted(order, key=lambda k: state["jobs"][k]["last_seen"], reverse=True):
        j = state["jobs"][k]
        if j["status"] != "active":
            continue
        sig = (j["company_key"], norm_title(j["title"]))
        if sig in first:
            j.update(status="skipped", reason="zelfde functie staat al in de feed", description_html="")
            log.append("%s | %s: staat al in de feed, niet dubbel opgenomen" % (j["company"], j["title"]))
        else:
            first[sig] = j


def _assess_and_store(state, k, c, cand, llm, **keep):
    desc = cand.get("description_html") or ""
    if not desc and cand.get("detail"):
        desc = ats.fetch_detail(cand["detail"])
    if desc:
        text = html_to_text(desc, cand["url"], keep_links=False)
    else:
        text, _ = fetch_page_text(cand["url"].split("#")[0])
    res = llm.assess(c, cand, text, write_description=not desc)
    if res is None:
        return 0
    ok = res["is_open_vacancy"] and res["relevant"]
    body = clean_html(desc or res["description_html"])
    if ok and len(BeautifulSoup(body, "html.parser").get_text()) < 200:
        ok, res["reason"] = False, "geen bruikbare vacaturetekst"
    _store(state, k, c, cand, "active" if ok else "rejected", reason=res["reason"], title=res["title"] or cand["title"],
           category=res["category"], job_type=res["job_type"], location=res["location"] or cand.get("location", ""),
           remote=bool(res["remote"] or cand.get("remote")), description_html=body if ok else "",
           src_title=cand["title"], **(keep if ok else {}))
    return 1 if ok else 0


def _store(state, k, c, cand, status, **extra):
    job = {
        "company_key": company_key(c), "company": c["company"], "company_url": c["website"], "region": c["region"],
        "country": c["country"], "title": cand["title"], "url": cand["url"].split("#")[0],
        "location": cand.get("location", ""), "status": status, "first_seen": TODAY, "last_seen": TODAY, "missing": 0,
    }
    job.update(extra)
    with lock:
        old = state["jobs"].get(k)
        judged = (old.get("judged_by", [old["company_key"]]) if old else []) + [job["company_key"]]
        if old and status != "active" and old["status"] != "skipped":
            old["judged_by"] = judged
            return
        job["judged_by"] = judged
        state["jobs"][k] = job


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only")
    ap.add_argument("--region")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--no-llm", action="store_true")
    args = ap.parse_args()

    companies = list(csv.DictReader((ROOT / "companies.csv").open(encoding="utf-8")))
    if args.region:
        companies = [c for c in companies if c["region"] == args.region]
    if args.only:
        companies = [c for c in companies if args.only.lower() in c["company"].lower()]
    if args.limit:
        companies = companies[: args.limit]

    state, log = load_state(), []
    # Gewijzigde selectieregels: alles opnieuw laten kiezen, zodat de feed de nieuwe regels volgt.
    rules = hashlib.sha1(((ROOT / "criteria.md").read_text(encoding="utf-8") + str(MAX_ACTIVE_PER_COMPANY))
                         .encode("utf-8")).hexdigest()
    if state.get("rules") != rules:
        for j in state["jobs"].values():
            if j["status"] in ("active", "rejected"):
                j.update(status="skipped", reason="opnieuw kiezen: selectieregels gewijzigd", description_html="")
                j.pop("judged_by", None)
        state["rules"] = rules
        log.append("Selectieregels gewijzigd: alle vacatures worden opnieuw gekozen.")

    expire_old(state, log)
    started, late = time.time(), []
    # Bedrijven die de vorige keer niet aan de beurt kwamen of het langst geleden slaagden, gaan voor.
    companies.sort(key=lambda c: state["companies"].get(company_key(c), {}).get("last_try", ""))

    def run(c):
        if time.time() - started > MAX_MINUTES * 60:
            late.append(c["company"])
            return
        t0 = time.time()
        cstate = state["companies"].setdefault(company_key(c), {})
        try:
            process_company(c, state, not args.no_llm, log)
        except Exception:  # noqa: BLE001
            log.append("%s: %s" % (c["company"], traceback.format_exc(limit=2)))
            cstate.update(status="fout", note="onverwachte fout")
        cstate["last_try"] = "%s %06d" % (TODAY, int(time.time() - started))
        print("%4ds  %-13s %s (%.0fs)" % (time.time() - started, cstate.get("status", "?"), c["company"],
                                          time.time() - t0), flush=True)

    with ThreadPoolExecutor(WORKERS) as pool:
        list(pool.map(run, companies))
    if late:
        log.append("Tijd op: %d bedrijven niet bekeken, die gaan de volgende run voor." % len(late))

    drop_duplicates(state, log)
    drop_same_title(state, log)
    save_state(state)
    stats = output.write_all(state, [company_key(c) for c in companies], log, ROOT)
    print(stats["summary"])
    # Laat de workflow falen (GitHub mailt dan) als de run als geheel onbetrouwbaar was.
    tried = stats["ok"] + stats["errors"]
    if tried >= 10 and stats["errors"] > 0.5 * tried:
        sys.exit("Meer dan de helft van de bedrijven gaf een fout; feed niet vertrouwen.")


if __name__ == "__main__":
    main()
