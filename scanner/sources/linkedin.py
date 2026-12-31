"""LinkedIn public (logged-out) job search. No account is used, and requests are rate limited."""
import random
import re
import time

from bs4 import BeautifulSoup

from ..common import in_israel, Job, get, log, strip_html

SEARCH = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
DETAIL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{id}"


def _pause():
    time.sleep(random.uniform(2.5, 5.0))


# When LinkedIn starts refusing or timing out, every further search would wait out its timeouts and
# retries (over a minute each) and the run would run out of time before scoring anything. After this
# many failures in a row the remaining searches of the run are skipped.
MAX_FAILS_IN_ROW = 6
_fails = 0


def search(keywords, location="Israel", hours=24, pages=2, remote=False):
    global _fails
    jobs = []
    if _fails >= MAX_FAILS_IN_ROW:
        return jobs
    for page in range(pages):
        # newest first: by relevance, a fresh (or reposted) job can sit beyond the pages we read for hours
        params = {"keywords": keywords, "location": location, "f_TPR": f"r{hours * 3600}", "start": page * 25,
                  "sortBy": "DD"}
        if remote:
            params["f_WT"] = 2  # LinkedIn's "Remote" workplace filter
        r = get(SEARCH, params=params, retries=1, timeout=15)
        _pause()
        if not r or r.status_code != 200:
            _fails += 1
            log.warning("LinkedIn search '%s' blocked or failed (%s)", keywords, r.status_code if r else "none")
            if _fails == MAX_FAILS_IN_ROW:
                log.warning("LinkedIn failed %d times in a row: skipping its other searches this run", _fails)
            break
        _fails = 0
        soup = BeautifulSoup(r.text, "html.parser")
        cards = soup.select("li")
        if not cards:
            break
        for c in cards:
            title = c.select_one(".base-search-card__title")
            link = c.select_one("a.base-card__full-link") or c.select_one("a")
            if not title or not link:
                continue
            company = c.select_one(".base-search-card__subtitle")
            loc = c.select_one(".job-search-card__location")
            t = c.select_one("time")
            url = link.get("href", "").split("?")[0]
            m = re.search(r"-(\d+)$", url) or re.search(r"(\d{8,})", url)
            jobs.append(Job(
                title=title.get_text(strip=True),
                company=company.get_text(strip=True) if company else "",
                url=url,
                location=loc.get_text(strip=True) if loc else location,
                posted=t.get("datetime", "") if t else "",
                source="linkedin",
                extra={"li_id": m.group(1) if m else None, **({"remote": True} if remote else {})},
            ))
    return jobs


def fetch_description(job: Job):
    li_id = job.extra.get("li_id")
    if not li_id:
        return
    r = get(DETAIL.format(id=li_id))
    _pause()
    if r and r.status_code == 200:
        soup = BeautifulSoup(r.text, "html.parser")
        body = soup.select_one(".show-more-less-html__markup") or soup
        job.description = strip_html(str(body))[:6000]


def fetch_queries(queries, hours=24, pages=2):
    out, seen = [], set()
    for q in queries:
        for j in search(q, hours=hours, pages=pages):
            if j.id not in seen:
                seen.add(j.id)
                out.append(j)
    log.info("LinkedIn: %d jobs", len(out))
    return out


def _norm(name):
    name = re.sub(r"\([^)]*\)", " ", (name or "").lower())
    name = re.sub(r"\b(israel|ltd|inc|technologies|technology|group|systems|labs?|the)\b|[^\w\s]", " ", name)
    return " ".join(name.split())


def same_company(listed, posted):
    """True when a LinkedIn card's company is the listed company (\"Hibob\" ~ \"HiBob\", \"Bank Leumi\" ~ \"Leumi\")."""
    a, b = _norm(listed), _norm(posted)
    if not a or not b:
        return False
    if len(a) <= 3 or len(b) <= 3:
        return a == b
    return a == b or re.search(rf"\b{re.escape(a)}\b", b) is not None or re.search(rf"\b{re.escape(b)}\b", a) is not None


FOUND_BY_NAME = {}  # name -> matching jobs found in this run


def fetch_companies_by_name(names, hours=72):
    """Jobs at companies whose own job board can't be read, found by searching LinkedIn for the name.
    Only cards whose company matches the name are kept (a name search also returns other companies)."""
    out, seen = [], set()
    FOUND_BY_NAME.clear()
    for name in names:
        query = re.sub(r"\s*\([^)]*\)", "", name).replace(" Israel", "").strip()
        got = search(query, hours=hours, pages=1)
        FOUND_BY_NAME[name] = None if got is None else 0
        for j in got:
            if j.id not in seen and same_company(name, j.company):
                seen.add(j.id)
                out.append(j)
                FOUND_BY_NAME[name] += 1
    log.info("LinkedIn by company name: %d companies, %d jobs", len(names), len(out))
    return out


def fetch_remote_queries(queries):
    """Fully remote jobs that LinkedIn lists as open to candidates in Israel (mostly companies abroad)."""
    out, seen = [], set()
    for q in queries:
        for j in search(q, hours=72, pages=1, remote=True):
            if in_israel(j.location):
                # an Israeli company's remote/hybrid job: it belongs with the jobs in Israel, not the abroad tab
                j.extra.pop("remote", None)
            if j.id not in seen:
                seen.add(j.id)
                out.append(j)
    log.info("LinkedIn remote: %d jobs", len(out))
    return out
