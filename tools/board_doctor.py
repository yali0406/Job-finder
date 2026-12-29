"""Diagnose job boards the scanner reports as dead (docs/data/coverage.json status "dead"):
prints what each board URL answers now, and which ATS links the company's own careers page uses,
so a moved board (new Comeet uid, EU Greenhouse, renamed slug) can be fixed in sources.yaml."""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from scanner.common import get, post  # noqa: E402

# Careers pages for companies whose board is dead (the user confirmed eToro, Tabnine and Riverside are live).
CAREERS = {
    "eToro": "https://www.etoro.com/about/careers/",
    "Tabnine": "https://www.tabnine.com/careers/",
    "Riverside": "https://riverside.fm/careers",
    "SAM Seamless Network": "https://securingsam.com/careers/",
    "Ask-AI": "https://www.ask-ai.com/careers",
    "Explorium": "https://www.explorium.ai/careers/",
    "Netafim": "https://www.netafim.com/en/careers/",
    "Browsi": "https://browsi.com/careers/",
    "BeamUP": "https://www.beamup.ai/careers",
    "Daylight": "https://daylight.ai/careers",
    "Neo Security": "https://www.neosec.com/careers",
    "Radiant Security": "https://radiantsecurity.ai/careers",
    "Tomorrow.io": "https://www.tomorrow.io/careers/",
    "Abnormal Security": "https://abnormalsecurity.com/careers",
    "ParaZero": "https://parazero.com/careers/",
    "Elspec": "https://www.elspec-ltd.com/careers/",
}
ATS_RE = re.compile(r"(comeet\.(?:com|co)/jobs/[\w.-]+/[0-9A-F]{2}\.[0-9A-F]{3}|company-uid=\"?[0-9A-F.]+|"
                    r"token\W{1,4}[0-9A-F]{30,40}|(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board\?for=)?[\w-]+|"
                    r"jobs\.ashbyhq\.com/[\w.%-]+|jobs\.lever\.co/[\w-]+|apply\.workable\.com/[\w-]+|"
                    r"[\w-]+\.wd\d+\.myworkdayjobs\.com/[\w-]+|[\w-]+\.bamboohr\.com|[\w-]+\.breezy\.hr)", re.I)


def status(r):
    return f"{r.status_code} {r.url}" if r is not None else "no answer"


def board(kind, slug):
    if kind == "comeet":
        r = get(f"https://www.comeet.com/jobs/{slug}")
        has = r is not None and "COMPANY_POSITIONS_DATA" in r.text
        return f"{status(r)} positions_data={has}"
    if kind == "comeet_api":
        uid, token = slug.split("|")
        return status(get(f"https://www.comeet.co/careers-api/2.0/company/{uid}/positions", params={"token": token}))
    if kind == "greenhouse":
        us = get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
        eu = get(f"https://boards-api.eu.greenhouse.io/v1/boards/{slug}/jobs")
        return f"us={status(us)} eu={status(eu)}"
    if kind == "ashby":
        return status(get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}"))
    if kind == "workday":
        tenant, wd, site = slug.split("|")
        r = post(f"https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs",
                 json={"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": "Israel"})
        body = (r.text[:150].replace("\n", " ") if r is not None else "")
        return f"{status(r)} {body}"
    r = get(slug.split("|")[0])
    return status(r)


def snippet(url, pat, n=6):
    r = get(url)
    if r is None:
        return "no answer"
    hits = sorted(set(re.findall(pat, r.text)))[:n]
    return f"{r.status_code} {r.url} len={len(r.text)} {hits}"


if "--test" in sys.argv:
    # Read-only: run the scanner's own fetchers on boards just fixed in sources.yaml / added_companies.json.
    from scanner.common import in_israel  # noqa: E402
    from scanner.sources import ats  # noqa: E402
    for name, kind, slug in [("eToro", "careers_links", "https://www.etoro.com/about/careers/|/about/careers/position"),
                             ("Riverside", "careers_links", "https://careers.riverside.com/|/careers"),
                             ("Netafim", "careers_links", "https://careers.netafim.com/jobs"),
                             ("Browsi", "comeet_site", "https://browsi.com/careers/"),
                             ("DriveWealth", "ashby", "drivewealth"), ("Skelar", "ashby", "SKELAR")]:
        try:
            jobs = ats.FETCHERS[kind](slug, name)
        except Exception as e:
            print("TEST   ", name, "error", e, flush=True)
            continue
        il = [j for j in jobs or [] if in_israel(j.location)]
        print("TEST   ", name, "None" if jobs is None else f"{len(jobs)} jobs, {len(il)} Israel", flush=True)
        for j in (jobs or [])[:6]:
            print("        ", j.title, "|", j.location, "|", j.url, flush=True)
    sys.exit()

if "--detail" in sys.argv:
    # Read-only: public careers pages and Comeet pages, to find where each company's job list lives now.
    for slug in ("etoro/41.009", "netafim/B7.002", "explorium/B4.00E", "monday/41.00B"):
        print("COMEET ", slug, snippet(f"https://www.comeet.com/jobs/{slug}", r"[A-Z_]{8,}_DATA|\"name\":\"[^\"]{3,40}"), flush=True)
    links = r'(?:src|href|data-[\w-]+)="([^"]*(?:job|career|position|comeet|greenhouse|ashby|lever|workable|api)[^"]*)"'
    for name, url in [("eToro", "https://www.etoro.com/about/careers/"), ("Riverside", "https://careers.riverside.com"),
                      ("Netafim", "https://careers.netafim.com/"), ("Browsi", "https://browsi.com/careers/"),
                      ("Explorium", "https://www.explorium.ai/"), ("Ask-AI", "https://www.ask-ai.com/"),
                      ("Abnormal", "https://abnormal.ai/careers"), ("BeamUP", "https://www.beamup.ai/"),
                      ("Radiant", "https://radiantsecurity.ai/"), ("Automattic", "https://automattic.com/work-with-us/"),
                      ("DriveWealth", "https://www.drivewealth.com/careers/"), ("Treasury Prime", "https://www.treasuryprime.com/careers"),
                      ("Gradient", "https://gradient.ai/careers"), ("Skelar", "https://skelar.tech/"),
                      ("P2P.org", "https://p2p.org/careers"), ("ParaZero", "https://parazero.com/careers/"),
                      ("Elspec", "https://www.elspec-ltd.com/careers/")]:
        print("LINKS  ", name, snippet(url, links, 20), flush=True)
    sys.exit()

cov = json.loads((ROOT / "docs/data/coverage.json").read_text())
dead = sorted((n, v["board"]) for n, v in cov.items() if v.get("status") == "dead")
for name, b in dead:
    kind, slug = b.split(":", 1)
    try:
        print(f"BOARD  {name} [{b}] -> {board(kind, slug)}", flush=True)
    except Exception as e:
        print(f"BOARD  {name} [{b}] -> error {e}", flush=True)
for name, url in CAREERS.items():
    r = get(url)
    found = sorted(set(ATS_RE.findall(r.text))) if r is not None else []
    print(f"PAGE   {name} {status(r)} -> {found[:8]}", flush=True)
