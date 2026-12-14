"""Daily growth: add up to ~100+ new high-tech / fintech / gaming companies to the scan.

1. Candidates: job boards seen in the public Common Crawl index (Comeet, Greenhouse, Lever, Ashby,
   Workable; harvested once a week into growth/pool.json) plus company boards found in the VC
   portfolio boards (docs/data/discovered.json), and boards guessed from the names of companies seen
   hiring in Israel on LinkedIn (docs/data/seen_companies.json, checked first).
2. Each new candidate's board is fetched. It qualifies only with at least one opening in Israel,
   or a remote opening that can be done from Israel.
3. Claude sorts the qualifying companies into high-tech / fintech / gaming / other; "other"
   (retail, staffing agencies, NGOs, ...) is dropped.
4. The day's picks go to added_companies.json (scanned every run by main.py) and the day's list to
   growth/<date>.json, which the daily chat report reads.
"""
import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import unquote

import yaml
from pydantic import BaseModel

from .common import get, in_israel, log, norm
from .discover import SKIP, _cc
from .sources import ats
from .sources.remote import ELIGIBLE, eligible

ROOT = Path(__file__).resolve().parent.parent
GROWTH = ROOT / "growth"
POOL = GROWTH / "pool.json"
ADDED = ROOT / "added_companies.json"
DAILY_TARGET = int(os.environ.get("GROW_TARGET", "120"))
CHECKS_PER_DAY = int(os.environ.get("GROW_CHECKS", "4000"))
RECHECK_DAYS = 21  # a board with nothing relevant today may have openings in three weeks

# Common Crawl query -> (ats, regex turning a crawled URL into that ATS's slug)
HOSTS = {
    "www.comeet.com/jobs/*": ("comeet", re.compile(r"comeet\.com/jobs/([\w.-]+)/([0-9A-F]{2}\.[0-9A-F]{3})", re.I), lambda m: f"{m[1].lower()}/{m[2].upper()}"),
    "apply.workable.com/*": ("workable", re.compile(r"apply\.workable\.com/([\w-]+)", re.I), lambda m: m[1].lower()),
    "boards.greenhouse.io/*": ("greenhouse", re.compile(r"greenhouse\.io/([\w-]+)", re.I), lambda m: m[1].lower()),
    "job-boards.greenhouse.io/*": ("greenhouse", re.compile(r"greenhouse\.io/([\w-]+)", re.I), lambda m: m[1].lower()),
    "jobs.lever.co/*": ("lever", re.compile(r"lever\.co/([\w-]+)", re.I), lambda m: m[1].lower()),
    "jobs.ashbyhq.com/*": ("ashby", re.compile(r"ashbyhq\.com/([\w.%-]+)", re.I), lambda m: m[1]),
    "jobs.smartrecruiters.com/*": ("smartrecruiters", re.compile(r"smartrecruiters\.com/([\w-]+)", re.I), lambda m: m[1]),
    "careers.smartrecruiters.com/*": ("smartrecruiters", re.compile(r"smartrecruiters\.com/([\w-]+)", re.I), lambda m: m[1]),
    "*.breezy.hr": ("breezy", re.compile(r"//([\w-]+)\.breezy\.hr", re.I), lambda m: m[1].lower()),
    "*.bamboohr.com": ("bamboohr", re.compile(r"//([\w-]+)\.bamboohr\.com/careers", re.I), lambda m: m[1].lower()),
    "*.recruitee.com": ("recruitee", re.compile(r"//([\w-]+)\.recruitee\.com", re.I), lambda m: m[1].lower()),
}
SUBDOMAIN_SKIP = {"www", "api", "app", "careers", "jobs", "help", "support", "status", "blog", "marketing", "assets", "static"}
CRAWLS = 4  # Common Crawl snapshots read per harvest
LOOKBACK = 14  # snapshots within reach (about a year; one comes out every few weeks)
REMOTE_WORDS = re.compile(r"remote|anywhere|worldwide|distributed", re.I)


def _load(path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def harvest(done):
    """Read up to CRAWLS snapshots not read before, newest first, going back about a year.
    A board that has been around for months is as good as a new one, so older snapshots count too."""
    r = get("https://index.commoncrawl.org/collinfo.json", timeout=60)
    apis = [c["cdx-api"] for c in r.json()[:LOOKBACK]] if r is not None and r.status_code == 200 else []
    apis = [a for a in apis if a.split("/")[-1].replace("-index", "") not in done][:CRAWLS]
    found = set()
    for api in apis:
        for prefix, (kind, rx, to_slug) in HOSTS.items():
            r = _cc(api, {"url": prefix, "output": "json", "showNumPages": "true"})
            pages = r.json().get("pages", 0) if r else 0
            for p in range(pages):
                time.sleep(2)
                r = _cc(api, {"url": prefix, "output": "json", "fl": "url", "page": p})
                if not r:
                    continue
                for m in rx.finditer(r.text):
                    slug = to_slug(m)
                    if slug.split("/")[0].lower() not in SKIP | SUBDOMAIN_SKIP and not slug.lower().endswith((".js", ".css", ".png")):
                        found.add((kind, slug))
            log.info("Common Crawl %s %s: %d boards so far", api.split("/")[-1], prefix, len(found))
    return sorted(found), [a.split("/")[-1].replace("-index", "") for a in apis]


def _comeet_uid(kind, slug):
    """The company uid inside any Comeet slug form ("name/52.004", "52.004|token", site urls)."""
    if not str(kind).startswith("comeet"):
        return None
    m = re.search(r"(?<![\w.])([0-9A-F]{2}\.[0-9]{3})(?![\w])", str(slug), re.I)
    return ("comeet_uid", m.group(1).upper()) if m else None


def _known():
    """Boards and company names already in the scan, so nothing is added twice."""
    cfg = yaml.safe_load((ROOT / "sources.yaml").read_text())
    boards, names = set(), set()
    entries = []
    for sec in ("companies", "gaming", "startups", "remote_companies"):
        entries += cfg.get(sec, []) or []
    entries += _load(ROOT / "discovered_boards.json", []) + _load(ADDED, [])
    for e in entries:
        if isinstance(e, str):
            names.add(norm(e))
            continue
        names.add(norm(e.get("name", "")))
        if e.get("slug"):
            boards.add((e.get("ats"), str(e["slug"]).lower()))
            boards.add(_comeet_uid(e.get("ats"), e["slug"]))
    for n, v in _load(ROOT / "docs" / "data" / "ats_cache.json", {}).items():
        names.add(norm(n))
        if v.get("ats"):
            boards.add((v["ats"], str(v["slug"]).lower()))
            boards.add(_comeet_uid(v["ats"], v["slug"]))
    for q in cfg.get("linkedin_queries", []) or []:
        names.add(norm(str(q)))
    names.discard("")
    boards.discard(None)
    return boards, names


def _name(kind, slug):
    try:
        if kind == "greenhouse":
            r = get(f"https://boards-api.greenhouse.io/v1/boards/{slug}", retries=0)
            if r is not None and r.status_code == 200:
                return r.json().get("name") or None
        if kind == "workable":
            r = get(f"https://apply.workable.com/api/v1/widget/accounts/{slug}", retries=0)
            if r is not None and r.status_code == 200:
                return r.json().get("name") or None
        if kind == "comeet":
            r = get(f"https://www.comeet.com/jobs/{slug}", retries=0)
            if r is not None and r.status_code == 200:
                m = re.search(r'"company_name"\s*:\s*"([^"]+)"', r.text) or re.search(r"<title>\s*([^<|–-]+?)\s*(?:[|–-]|Careers|Jobs|</title>)", r.text)
                if m:
                    return m[1].strip()
    except ValueError:
        pass
    return None


NOT_ISRAEL = re.compile(r"\b(us|usa|u\.s\.|united states|canada|latam|americas?|uk only|india|apac|philippines|brazil|mexico)\b", re.I)


def _open_to_israel(loc):
    """Stricter than the scan's own check: a bare "Remote" (often US-only) is not enough to add a
    company; the location has to say worldwide / EMEA / Israel / a nearby time zone."""
    loc = loc or ""
    return bool(REMOTE_WORDS.search(loc) and eligible(loc) and ELIGIBLE.search(loc) and not NOT_ISRAEL.search(loc))


def _linkedin_guesses():
    """Companies seen hiring in Israel on LinkedIn (docs/data/seen_companies.json, written by each scan):
    their board on Greenhouse / Ashby / Lever / Workable usually carries the company name as its slug."""
    out = []
    for name in _load(ROOT / "docs" / "data" / "seen_companies.json", {}):
        base = re.sub(r"\b(ltd|inc|llc|technologies|technology|group|israel|labs?|ai|io|hq|™|®)\b\.?", " ", name, flags=re.I)
        words = re.findall(r"[a-z0-9]+", unquote(base).lower())
        if not words:
            continue
        slugs = {"".join(words), "-".join(words)}
        for kind in ("greenhouse", "ashby", "lever", "workable"):
            out += [(kind, s, name + GUESS_MARK) for s in sorted(slugs)]
        out.append(("site", "".join(words), name + GUESS_MARK))  # its own careers page (embedded Comeet etc.)
    return out


SITE_PATTERNS = [
    (re.compile(r'"comeet_token"\s*:\s*"([0-9A-F]+)"\s*,\s*"comeet_uid"\s*:\s*"([0-9A-F]{2}\.[0-9A-F]{3})"', re.I),
     "comeet_api", lambda m: f"{m[2]}|{m[1]}"),
    (re.compile(r'"comeet_uid"\s*:\s*"([0-9A-F]{2}\.[0-9A-F]{3})"\s*,\s*"comeet_token"\s*:\s*"([0-9A-F]+)"', re.I),
     "comeet_api", lambda m: f"{m[1]}|{m[2]}"),
    (re.compile(r"comeet\.com/jobs/([\w.-]+)/([0-9A-F]{2}\.[0-9A-F]{3})", re.I), "comeet", lambda m: f"{m[1].lower()}/{m[2].upper()}"),
    (re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board\?for=)?([\w-]+)", re.I), "greenhouse", lambda m: m[1].lower()),
    (re.compile(r"jobs\.ashbyhq\.com/([\w.%-]+)", re.I), "ashby", lambda m: m[1]),
    (re.compile(r"jobs\.lever\.co/([\w-]+)", re.I), "lever", lambda m: m[1].lower()),
    (re.compile(r"apply\.workable\.com/([\w-]+)", re.I), "workable", lambda m: m[1].lower()),
]


def _site_board(word):
    """Finds the job board behind a company's own careers page: <word>.com/.ai/.io/.co.il, /careers first."""
    if not 2 <= len(word) <= 40:  # a long company name is no domain (and breaks URL parsing)
        return None
    for tld in ("com", "ai", "io", "co.il"):
        for path in ("/careers/", "/"):
            try:
                r = get(f"https://{word}.{tld}{path}", timeout=15, retries=0)
            except Exception:
                r = None
            if r is None or r.status_code != 200:
                if path == "/careers/" and r is None:
                    break  # no such site
                continue
            for pat, kind, slug in SITE_PATTERNS:
                m = pat.search(r.text)
                if m and slug(m).lower() not in SKIP:
                    return kind, slug(m)
    return None


GUESS_MARK = " \u2063"  # marks a board whose slug was guessed from a LinkedIn company name


def check(item):
    kind, slug, name = item
    guessed = bool(name and name.endswith(GUESS_MARK))
    if guessed:
        name = name[: -len(GUESS_MARK)]
    if kind == "site":
        try:
            found = _site_board(slug)
        except Exception:
            found = None
        if not found:
            return None
        kind, slug = found
    try:
        jobs = ats.FETCHERS[kind](slug, name or slug) or []
    except Exception:
        return None
    # BambooHR / Breezy / Recruitee fetchers fill an empty location with "Israel" (they were written
    # for known Israeli companies), so for discovery a bare "Israel" there proves nothing.
    vague = kind in ("bamboohr", "breezy", "recruitee")
    il = [j for j in jobs if in_israel(j.location) and not (vague and j.location.strip() == "Israel")]
    rem = [j for j in jobs if _open_to_israel(j.location) and not in_israel(j.location)]
    if guessed:
        rem = []  # a guessed slug may be another company with the same name; only Israeli openings count
    if not il and not rem:
        return None
    name = name or _name(kind, slug) or re.sub(r"[-_]+", " ", unquote(slug.split("/")[0])).title()
    name = re.sub(r"\s+(careers|jobs)$", "", unquote(name).strip(), flags=re.I)
    return {"name": name, "ats": kind, "slug": slug, "israel_jobs": len(il), "remote_jobs": len(rem),
            "titles": [j.title for j in (il or rem)][:8]}


class Label(BaseModel):
    n: int  # the company's number in the list
    sector: str  # hightech / fintech / gaming / other (kept loose; anything else counts as other)


class Sectors(BaseModel):
    labels: list[Label]


def classify(hits):
    """One sector per company. Without an API key every hit counts as high-tech."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return ["hightech"] * len(hits)
    import anthropic
    client = anthropic.Anthropic()
    out = []
    for i in range(0, len(hits), 25):
        batch = hits[i:i + 25]
        lines = "\n".join(f"{n + 1}. {h['name']} | open roles: {'; '.join(h['titles'])}" for n, h in enumerate(batch))
        try:
            resp = client.messages.parse(
                model=os.environ.get("CLAUDE_MODEL", "claude-haiku-5-5"),
                max_tokens=4000,
                output_config={"effort": "low"},
                system=("Classify each company by what it does, judging from its name and open roles. "
                        "fintech = payments, banking, lending, insurance tech, trading, crypto, accounting software. "
                        "gaming = game studios, game publishers, iGaming/betting tech, game tools. "
                        "hightech = any other technology company (software, cyber, AI, data, cloud, hardware, "
                        "semiconductors, health tech, e-commerce tech, marketing tech). "
                        "other = not a technology company: staffing/recruiting agencies, retail, restaurants, "
                        "NGOs, schools, government, real estate, manufacturing without a tech product, or unclear. "
                        "Return one label per company with its number n, each sector one of: hightech, fintech, gaming, other."),
                messages=[{"role": "user", "content": lines}],
                output_format=Sectors,
            )
            got = {l.n: re.sub(r"[^a-z]", "", l.sector.lower()) for l in (resp.parsed_output.labels if resp.parsed_output else [])}
        except Exception as e:  # API error or an answer that doesn't fit the schema
            log.warning("Classification failed: %s", str(e)[:300])
            got = {}
        labels = [got.get(n + 1, "unknown") for n in range(len(batch))]
        labels = [l if l in ("hightech", "fintech", "gaming", "other") else "unknown" for l in labels]
        log.info("Sectors: %s", ", ".join(f"{h['name']}={l}" for h, l in zip(batch, labels)))
        out += labels
    return out


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    GROWTH.mkdir(exist_ok=True)
    today = date.today().isoformat()
    if (GROWTH / f"{today}.json").exists() and not os.environ.get("GROW_FORCE"):
        log.info("Today's growth run already happened")  # GitHub's delayed schedule can fire after the scan started it
        return
    pool = _load(POOL, {"harvested": None, "candidates": [], "checked": {}})

    # Harvest whenever the pool is nearly used up and there are snapshots not read yet.
    done = pool.setdefault("crawls_done", [])
    unchecked = sum(1 for c in pool["candidates"] if f"{c[0]}:{c[1].lower()}" not in pool.get("checked", {}))
    if unchecked < 1000:
        fresh, read = harvest(set(done))
        if fresh:
            pool["candidates"] = sorted({tuple(c) for c in pool["candidates"]} | set(fresh))
            pool["harvested"] = today
            done += read
            POOL.write_text(json.dumps(pool, ensure_ascii=False))  # an hour of crawling; keep it even if a later step fails
    vc = [(v[0], v[1], n) for n, v in _load(ROOT / "docs" / "data" / "discovered.json", {}).items()]
    seen_li = _linkedin_guesses()

    boards, names = _known()
    checked = pool.setdefault("checked", {})

    def due(kind, slug):
        last = checked.get(f"{kind}:{slug.lower()}")
        return not last or (date.today() - date.fromisoformat(last)).days >= RECHECK_DAYS

    todo, seen = [], set()
    # VC portfolio companies first (known tech companies with Israeli ties), then the crawl pool.
    for kind, slug, name in seen_li + vc + [(c[0], c[1], None) for c in pool["candidates"]]:
        key = (kind, slug.lower())
        if (kind not in ats.FETCHERS and kind != "site") or key in boards or _comeet_uid(kind, slug) in boards or key in seen or (name and norm(name) in names) or not due(kind, slug):
            continue
        seen.add(key)
        todo.append((kind, slug, name))
    todo = todo[:CHECKS_PER_DAY]
    log.info("Checking %d candidate boards", len(todo))

    with ThreadPoolExecutor(16) as ex:
        results = list(ex.map(check, todo))
    for kind, slug, _ in todo:
        checked[f"{kind}:{slug.lower()}"] = today
    # Qualifying boards not classified on an earlier day (more than the daily target) come first.
    hits, used = [], set(names)
    for h in pool.get("pending", []) + [r for r in results if r]:
        if (h["ats"], h["slug"].lower()) in boards or _comeet_uid(h["ats"], h["slug"]) in boards:
            continue
        if h and norm(h["name"]) not in used:
            used.add(norm(h["name"]))
            hits.append(h)
    # Israeli openings first, then remote-only companies
    hits.sort(key=lambda h: (-min(h["israel_jobs"], 20), -h["remote_jobs"], h["name"].lower()))
    log.info("%d boards qualify; classifying", len(hits))

    picked, i, unsure = [], 0, []
    while i < len(hits) and len(picked) < DAILY_TARGET:
        chunk = hits[i:i + 50]
        i += len(chunk)
        for h, s in zip(chunk, classify(chunk)):
            if s == "unknown":
                unsure.append(h)  # no answer for it: try again tomorrow
                continue
            if s == "other":
                continue
            if h["israel_jobs"] == 0 and sum(p["israel_jobs"] == 0 for p in picked) >= DAILY_TARGET * 0.3:
                continue  # keep most of each day's additions Israeli
            picked.append({**h, "sector": s})
    pool["pending"] = picked[DAILY_TARGET:] + unsure + hits[i:]  # tomorrow's head start
    for p in pool["pending"]:
        p.pop("sector", None)
    picked = picked[:DAILY_TARGET]

    added = _load(ADDED, [])
    for p in picked:
        added.append({"name": p["name"], "ats": p["ats"], "slug": p["slug"], "sector": p["sector"],
                      "remote_only": p["israel_jobs"] == 0, "added": today})
        # a company counted today is not checked again tomorrow
        checked[f"{p['ats']}:{p['slug'].lower()}"] = "9999-12-31"
    ADDED.write_text(json.dumps(added, indent=1, ensure_ascii=False))
    POOL.write_text(json.dumps(pool, ensure_ascii=False))
    day_file = GROWTH / f"{today}.json"
    prev = json.loads(day_file.read_text()) if day_file.exists() else {}
    day_file.write_text(json.dumps({
        "date": today, "checked": prev.get("checked", 0) + len(todo),
        "qualified": prev.get("qualified", 0) + len(hits),
        "added": prev.get("added", []) + picked,
        "pending": len(pool["pending"]),
        "pool_left": sum(1 for c in pool["candidates"] if due(c[0], c[1]) and (c[0], c[1].lower()) not in boards),
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }, indent=1, ensure_ascii=False))
    log.info("Added %d companies", len(picked))


if __name__ == "__main__":
    main()
