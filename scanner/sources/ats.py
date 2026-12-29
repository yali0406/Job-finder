"""Company career pages hosted on public ATS (applicant tracking system) APIs.

Each company in sources.yaml is matched to an ATS + slug once (auto-detect), and the
result is cached in docs/data/ats_cache.json so later runs only hit the right endpoint.
"""
import json
import re

import requests
from datetime import datetime, timezone, timedelta

from ..common import ISRAEL_HINTS as ISRAEL_IN_TEXT, Job, get, in_israel, log, post, strip_html


def _greenhouse(slug, company):
    r = get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", params={"content": "true"})
    if not r or r.status_code != 200:
        return None
    return [
        Job(
            title=j.get("title", ""),
            company=company,
            url=j.get("absolute_url", ""),
            location=(j.get("location") or {}).get("name", ""),
            description=strip_html(_unescape(j.get("content", ""))),
            posted=j.get("updated_at", ""),
            source="greenhouse",
        )
        for j in r.json().get("jobs", [])
    ]


def _lever(slug, company, host="api.lever.co"):
    r = get(f"https://{host}/v0/postings/{slug}", params={"mode": "json"})
    if not r or r.status_code != 200 or not isinstance(r.json(), list):
        return None
    jobs = []
    for j in r.json():
        cats = j.get("categories") or {}
        loc = ", ".join(x for x in (cats.get("allLocations") or [cats.get("location")]) if x)
        posted = ""
        if j.get("createdAt"):
            posted = datetime.fromtimestamp(j["createdAt"] / 1000, timezone.utc).isoformat()
        jobs.append(Job(
            title=j.get("text", ""),
            company=company,
            url=j.get("hostedUrl", ""),
            location=loc,
            description=j.get("descriptionPlain", "") + "\n" + "\n".join(
                f"{l.get('text','')}: {strip_html(l.get('content',''))}" for l in j.get("lists", [])
            ),
            posted=posted,
            source="lever",
        ))
    return jobs


def _lever_eu(slug, company):
    return _lever(slug, company, host="api.eu.lever.co")


def _workday(slug, company):
    """slug format: 'tenant|wdN|site', e.g. 'nvidia|wd5|NVIDIAExternalCareerSite'."""
    try:
        tenant, wd, site = slug.split("|")
    except ValueError:
        return None
    base = f"https://{tenant}.{wd}.myworkdayjobs.com"
    jobs = []
    for offset in range(0, 400, 20):
        r = post(f"{base}/wday/cxs/{tenant}/{site}/jobs",
                 json={"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": "Israel"})
        if not r or r.status_code != 200:
            return jobs or None
        try:
            posts = r.json().get("jobPostings") or []
        except ValueError:  # Workday sometimes answers with an HTML maintenance page
            return jobs or None
        for j in posts:
            jobs.append(Job(
                title=j.get("title", ""),
                company=company,
                url=f"{base}/en-US/{site}{j.get('externalPath', '')}",
                location=j.get("locationsText", ""),
                posted=j.get("postedOn", ""),
                source="workday",
                extra={"detail": f"{base}/wday/cxs/{tenant}/{site}{j.get('externalPath', '')}"},
            ))
        if len(posts) < 20:
            break
    return jobs


def _ashby(slug, company):
    r = get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
    if not r or r.status_code != 200:
        return None
    jobs = []
    for j in r.json().get("jobs", []):
        locs = [j.get("location", "")] + [s.get("location", "") for s in j.get("secondaryLocations", [])]
        jobs.append(Job(
            title=j.get("title", ""),
            company=company,
            url=j.get("jobUrl", ""),
            location=", ".join(l for l in locs if l),
            description=j.get("descriptionPlain", ""),
            posted=j.get("publishedAt", ""),
            source="ashby",
        ))
    return jobs


def _smartrecruiters(slug, company):
    r = get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings", params={"country": "il", "limit": 100})
    if not r or r.status_code != 200:
        return None
    data = r.json()
    if data.get("totalFound", 0) == 0 and not data.get("content"):
        # SmartRecruiters returns 200 + empty list for unknown companies; treat as "not found"
        # unless the company exists with jobs elsewhere.
        probe = get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings", params={"limit": 1})
        if not probe or probe.status_code != 200 or not probe.json().get("content"):
            return None
    content = list(data.get("content", []))
    # big employers (e.g. Check Point) have more than one page; without paging, jobs past the first
    # 100 would flicker in and out between runs and get dropped as "closed"
    while len(content) < min(data.get("totalFound", 0), 1000):
        more = get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
                   params={"country": "il", "limit": 100, "offset": len(content)})
        page = more.json().get("content", []) if more and more.status_code == 200 else []
        if not page:
            break
        content += page
    jobs = []
    for j in content:
        loc = j.get("location") or {}
        jobs.append(Job(
            title=j.get("name", ""),
            company=company,
            url=f"https://jobs.smartrecruiters.com/{slug}/{j.get('id')}",
            location=", ".join(x for x in [loc.get("city"), loc.get("country")] if x),
            posted=j.get("releasedDate", ""),
            source="smartrecruiters",
            extra={"detail": f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{j.get('id')}"},
        ))
    return jobs


def _workable(slug, company):
    r = get(f"https://apply.workable.com/api/v1/widget/accounts/{slug}")
    if not r or r.status_code != 200:
        return None
    jobs = []
    for j in r.json().get("jobs", []):
        jobs.append(Job(
            title=j.get("title", ""),
            company=company,
            url=j.get("url") or j.get("shortlink", ""),
            location=", ".join(x for x in [j.get("city"), j.get("country")] if x),
            posted=j.get("published_on", ""),
            source="workable",
        ))
    return jobs


def _comeet(slug, company):
    """slug format: '<company-slug>/<uid>', e.g. 'monday/41.00B' (from the company's comeet.com/jobs URL)."""
    if "/" not in slug:
        return None
    r = get(f"https://www.comeet.com/jobs/{slug}")
    if not r or r.status_code != 200:
        return None
    m = re.search(r"COMPANY_POSITIONS_DATA\s*=\s*", r.text)
    if not m:
        return None
    try:
        positions, _ = json.JSONDecoder().raw_decode(r.text, m.end())
    except json.JSONDecodeError:
        return None
    jobs = []
    for j in positions:
        loc = j.get("location") or {}
        details = " ".join(strip_html(d.get("value") or "") for d in j.get("details") or [])
        jobs.append(Job(
            title=j.get("name", ""),
            company=company,
            url=j.get("url_comeet_hosted_page") or j.get("url_active_page", ""),
            location=", ".join(x for x in [loc.get("city"), "Israel" if loc.get("country") == "IL" else loc.get("country")] if x),
            description=details,
            posted=j.get("time_updated", ""),
            source="comeet",
        ))
    return jobs


def _comeet_site(slug, company):
    """Companies that embed Comeet on their own careers page (e.g. Coralogix): slug is that page's URL;
    each position is a link like /careers/co/<location>/<uid>/<title-slug>/all/."""
    r = get(slug)
    if not r or r.status_code != 200:
        return None
    jobs, seen = [], set()
    for m in re.finditer(r'href="([^"]*/co/([\w-]+)/([0-9A-F]{2}\.[0-9A-F]{3}[\w.-]*)/([\w-]+)/all/?)"', r.text):
        url, loc, uid, title = m.groups()
        if uid in seen:
            continue
        seen.add(uid)
        jobs.append(Job(title=title.replace("-", " ").title(), company=company,
                        url=url if url.startswith("http") else requests.compat.urljoin(slug, url),
                        location=loc.replace("-", " ").title(), source="comeet"))
    return jobs


def _comeet_api(slug, company):
    """Companies whose careers page embeds Comeet's widget: slug is '<uid>|<token>' taken from that page
    (the widget's public careers API; the token is published in the page itself)."""
    uid, _, token = slug.partition("|")
    r = get(f"https://www.comeet.co/careers-api/2.0/company/{uid}/positions",
            params={"token": token, "details": "true"})
    if not r or r.status_code != 200:
        return None
    try:
        rows = r.json()
    except ValueError:
        return None
    jobs = []
    for x in rows if isinstance(rows, list) else []:
        loc = x.get("location") or {}
        details = " ".join(strip_html(d.get("value") or "") for d in x.get("details") or [])
        jobs.append(Job(title=x.get("name", ""), company=company,
                        url=x.get("url_active_page") or x.get("url_comeet_hosted_page") or "",
                        location=", ".join(v for v in [loc.get("city"), "Israel" if loc.get("country") == "IL" else loc.get("country")] if v) or loc.get("name") or "",
                        description=details, posted=x.get("time_updated", ""), source="comeet"))
    return jobs


def _bamboohr(slug, company):
    r = get(f"https://{slug}.bamboohr.com/careers/list", headers={"Accept": "application/json"})
    if not r or r.status_code != 200:
        return None
    try:
        rows = r.json().get("result", [])
    except ValueError:
        return None
    jobs = []
    for x in rows:
        title = x.get("jobOpeningName", "")
        where = ""
        for loc in (x.get("location") or {}, x.get("atsLocation") or {}):
            where = where or ", ".join(v for v in [loc.get("city"), loc.get("state"), loc.get("country")] if v)
        if not where:
            # no location: a title like "Engineer (LatAm Only)" says where it is; otherwise assume the Israeli office
            m = (re.search(r"\(([^)]*?)\s+only\)", title, re.I)
                 or re.search(r"\b(latam|europe|emea|argentina|brazil|mexico|chile|colombia|peru|uruguay|usa?|uk)\b", title, re.I))
            where = m.group(1) if m else "Israel"
        jobs.append(Job(title=title, company=company,
                        url=f"https://{slug}.bamboohr.com/careers/{x.get('id')}",
                        location=where, source="bamboohr"))
    return jobs


def _breezy(slug, company):
    r = get(f"https://{slug}.breezy.hr/json")
    if not r or r.status_code != 200:
        return None
    try:
        rows = r.json()
    except ValueError:
        return None
    return [Job(title=x.get("name", ""), company=company, url=x.get("url", ""),
                location=((x.get("location") or {}).get("name") or "Israel"), source="breezy")
            for x in rows if isinstance(x, dict)]


def _recruitee(slug, company):
    r = get(f"https://{slug}.recruitee.com/api/offers/")
    if not r or r.status_code != 200:
        return None
    try:
        rows = r.json().get("offers", [])
    except ValueError:
        return None
    return [Job(title=x.get("title", ""), company=company, url=x.get("careers_url", ""),
                location=x.get("location") or x.get("country") or "Israel",
                description=strip_html(x.get("description") or ""), source="recruitee")
            for x in rows]


def _json_api(slug, company):
    """Careers pages that load their jobs from a plain JSON list (e.g. Xpend Marketing's /api/jobs).
    slug is '<api url>|<job page url with {id}>'; each item has id, title, location, description."""
    api, _, page = slug.partition("|")
    r = get(api)
    if not r or r.status_code != 200:
        return None
    try:
        rows = r.json()
    except ValueError:
        return None
    if isinstance(rows, dict):
        rows = rows.get("jobs") or []
    return [Job(title=x.get("title", ""), company=company,
                url=page.format(id=x.get("id")) if page else api,
                location=x.get("location") or "Israel",
                description=strip_html(" ".join(str(x.get(k) or "") for k in ("description", "requirements", "experience"))),
                posted=x.get("updated_at") or x.get("created_at") or "", source="careers_page")
            for x in rows if isinstance(x, dict)]


# Links that lead to a single job posting, on a company's own careers page.
_JOB_HREF = re.compile(r"job|career|position|opening|vacanc|apply|/role|/co/|comeet|greenhouse|lever\.co|ashbyhq|"
                       r"workable|bamboohr|breezy|recruitee|teamtailor|hibob|jobvite|icims|personio|pinpoint|"
                       r"rippling|smartrecruiters|myworkdayjobs|משר|דרוש", re.I)
_JOB_TITLE = re.compile(r"\b(engineer|analyst|manager|developer|specialist|representative|designer|lead|director|"
                        r"associate|coordinator|executive|scientist|architect|consultant|administrator|intern|"
                        r"student|officer|devops|sre|accountant|controller|recruiter|writer|artist|producer|"
                        r"researcher|technician|agent|partner|owner|head|vp|bdr|sdr|pmo)\b|"
                        r"מפתח|מנהל|אנליסט|רכז|נציג|מהנדס|סטודנט|דרוש|ראש צוות|מתאם|יועץ", re.I)
_NOT_JOB = re.compile(r"blog|news|read more|learn more|webinar|case stud|podcast|press|tour|pricing|contact|"
                      r"talk to|book a|request|sign ?up|log ?in|privacy|terms|cookie|about us|our team|"
                      r"meet the|all jobs|view all|open positions|see all|careers?$|join us|explore|report|leadership$", re.I)


_GENERIC_LINK = re.compile(r"^(view|see|read)?\s*(role|job|position|details|more)\b.{0,15}$", re.I)
_ROLE_PAGE = re.compile(r"/(careers?|jobs?|positions?|roles?|openings?)/[\w-]{3,}/?$", re.I)


def _page_info(url):
    """(title, text near the title) of a job's own page, or (None, "")."""
    r = get(url, retries=0, timeout=15)
    if not r or r.status_code != 200:
        return None, ""
    m = re.search(r"<h1\b[^>]*>([\s\S]{2,300}?)</h1>", r.text, re.I) or re.search(r"<title>([^<]{2,200})</title>", r.text, re.I)
    if not m:
        return None, ""
    near = strip_html(r.text[m.end():m.end() + 6000])[:1500]
    return _unescape(re.sub(r"\s+", " ", strip_html(m.group(1))).strip()), near


def _page_title(url):
    return _page_info(url)[0]


def _careers_page(slug, company):
    """Generic reader for a company's own careers page that lists jobs as plain links
    (no job-board system we know). slug is the careers page URL. Descriptions are read
    from each job's page later, only for jobs that pass the title pre-filter."""
    r = get(slug)
    if not r or r.status_code != 200:
        return None
    jobs, seen = [], set()
    for m in re.finditer(r'<a\b[^>]*href="([^"#]+)"[^>]*>([\s\S]{0,300}?)</a>', r.text, re.I):
        href, inner = m.groups()
        text = re.sub(r"\s+", " ", strip_html(inner)).strip()
        parts = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"<[^>]+>", inner)]
        title = _unescape(next((p for p in parts if _JOB_TITLE.search(p)), text))[:120]
        if (not text or _GENERIC_LINK.match(text)) and _ROLE_PAGE.search(href) and len(jobs) < 40:
            # cards whose link just says "View role" (or is an empty overlay link): the title is on the job's own page
            title = _page_title(requests.compat.urljoin(r.url, _unescape(href))) or title
        if not (4 < len(title) < 100) or len(title.split()) < 2:
            continue
        if not _JOB_TITLE.search(title) or _NOT_JOB.search(title):
            continue
        url = requests.compat.urljoin(r.url, _unescape(href))
        if url.rstrip("/") == r.url.rstrip("/") or not _JOB_HREF.search(url):
            continue
        if url in seen or re.search(r"linkedin\.|indeed\.|glassdoor\.|facebook\.", url):
            continue
        seen.add(url)
        loc = ""
        lm = ISRAEL_IN_TEXT.search(text)
        jobs.append(Job(title=title, company=company, url=url,
                        location=lm.group(0) if lm else "Israel", source="careers_page"))
    return jobs


_ABROAD = re.compile(r"\b(London|UK|United Kingdom|Cyprus|Limassol|USA|United States|New York|Australia|Sydney|"
                     r"Germany|Berlin|Spain|Madrid|Netherlands|Amsterdam|France|Paris|India|Mexico|Brazil|Peru|Chile|"
                     r"Italy|Turkey|South Africa|Japan|Singapore|Dubai|UAE|Romania|Poland|Ukraine|Gibraltar|Canada)\b")


def _careers_links(slug, company):
    """Careers pages whose job cards are links one level below the page (e.g. /careers/<role>) with the
    title split across tags: slug is the page URL (or "URL|/path" when the roles sit under /path),
    and each title is read from the job's own page."""
    from urllib.parse import urlparse
    slug, _, prefix = slug.partition("|")  # "page|/positions" when the role pages sit under another path
    r = get(slug)
    if not r or r.status_code != 200:
        return None
    base = (prefix or urlparse(r.url).path).rstrip("/")
    jobs = []
    for href in dict.fromkeys(re.findall(r'href="([^"#?]+)"', r.text)):
        url = requests.compat.urljoin(r.url, _unescape(href))
        path = urlparse(url).path.rstrip("/")
        if not path.startswith(base + "/") or "/" in path[len(base) + 1:] or len(jobs) >= 40:
            continue
        title, near = _page_info(url)
        if not title or not (4 < len(title) < 120):
            continue
        title = re.split(r"\s+[|·]\s+", title)[0].strip()  # "Role | Company" page titles; keep "Role - US East"
        # Companies hiring in several countries (eToro, Netafim): the job is in Israel only if its title or
        # the text right under it says so. A page with no location word at all is taken as Israel.
        loc = "Israel" if in_israel(title) or in_israel(near) or not _ABROAD.search(title + " " + near) else "Abroad"
        jobs.append(Job(title=title, company=company, url=url, location=loc, source="careers_page"))
    return jobs


def _linkedin_links(slug, company):
    """Careers pages that just link each opening to its LinkedIn post (e.g. Geckos Games): slug is the page URL.
    Each post is read through LinkedIn's public job page."""
    from bs4 import BeautifulSoup
    r = get(slug)
    if not r or r.status_code != 200:
        return None
    jobs = []
    for li_id in dict.fromkeys(re.findall(r"linkedin\.com/jobs/view/(?:[\w-]*-)?(\d{8,})", r.text)):
        d = get(f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{li_id}")
        if not d or d.status_code != 200:
            continue
        soup = BeautifulSoup(d.text, "html.parser")
        title = soup.select_one(".top-card-layout__title, h2")
        if not title:
            continue
        loc = soup.select_one(".topcard__flavor--bullet")
        body = soup.select_one(".show-more-less-html__markup")
        jobs.append(Job(title=title.get_text(strip=True), company=company,
                        url=f"https://www.linkedin.com/jobs/view/{li_id}/",
                        location=loc.get_text(strip=True) if loc else "Israel",
                        description=strip_html(str(body))[:6000] if body else "",
                        source="careers_page", extra={"li_id": li_id}))
    return jobs


def _jibe(base, company):
    """iCIMS "Jibe" career sites (careers.<company>.com) expose their openings at /api/jobs."""
    base = base.rstrip("/")
    jobs, page = [], 1
    while page <= 30:
        r = get(f"{base}/api/jobs", params={"page": page, "limit": 100})
        if not r or r.status_code != 200:
            return None if page == 1 else jobs
        try:
            data = r.json()
        except ValueError:
            return None if page == 1 else jobs
        rows = data.get("jobs") or []
        for row in rows:
            x = row.get("data", row)
            loc = x.get("full_location") or x.get("location_name") or ", ".join(
                v for v in (x.get("city"), x.get("country")) if v)
            url = x.get("apply_url") or (f"{base}/jobs/{x.get('slug') or x.get('req_id')}" if x.get("slug") or x.get("req_id") else base)
            jobs.append(Job(title=x.get("title", ""), company=company, url=url, location=loc or "",
                            description=strip_html(x.get("description") or ""), source="jibe"))
        if len(rows) < 100 or len(jobs) >= int(data.get("totalCount") or data.get("count") or 0):
            break
        page += 1
    return jobs


def _atlassian(_slug, company):
    """Atlassian lists all openings as JSON behind its careers page."""
    r = get("https://www.atlassian.com/endpoint/careers/listings")
    if not r or r.status_code != 200:
        return None
    try:
        rows = r.json()
    except ValueError:
        return None
    if isinstance(rows, dict):
        rows = rows.get("listings") or rows.get("jobs") or []
    jobs = []
    for x in rows:
        locs = x.get("locations") or []
        loc = "; ".join(l if isinstance(l, str) else (l.get("name") or "") for l in locs)
        url = (x.get("portalJobPost") or {}).get("portalUrl") or x.get("applyUrl") or \
            f"https://www.atlassian.com/company/careers/details/{x.get('id')}"
        jobs.append(Job(title=x.get("title", ""), company=company, url=url, location=loc,
                        description=strip_html(x.get("overview") or x.get("description") or ""), source="atlassian"))
    return jobs


def _ppltx(base, company):
    """ppltx Jobs (jobs.ppltx.co.il): a recruiter's board; each card is a link with the title, 📍 city and work mode.
    The client company isn't named, so jobs carry the board's name."""
    base = base.rstrip("/")
    r = get(base + "/")
    if not r or r.status_code != 200:
        return None
    jobs, seen = [], set()
    for m in re.finditer(r'<a\b[^>]*href="(/[^"#?/]+)"[^>]*>([\s\S]{5,1500}?)</a>', r.text, re.I):
        href, inner = m.groups()
        text = re.sub(r"\s+", " ", strip_html(inner)).strip()
        if "📍" not in text or href in seen:
            continue
        seen.add(href)
        title, _, rest = text.partition("📍")
        title = re.sub(r"\s*\[[A-Z]{1,3}\]\s*$", "", title.strip())  # drop the recruiter's internal code, e.g. [S]
        loc = re.split(r"[🏢🏠🏡💻←]", rest)[0].strip()
        jobs.append(Job(title=_unescape(title), company=company, url=base + href,
                        location=(loc + ", Israel") if loc else "Israel", source="ppltx"))
    return jobs


FETCHERS = {
    "greenhouse": _greenhouse,
    "lever": _lever,
    "ashby": _ashby,
    "smartrecruiters": _smartrecruiters,
    "workable": _workable,
    "comeet": _comeet,
    "lever_eu": _lever_eu,
    "workday": _workday,
    "comeet_site": _comeet_site,
    "bamboohr": _bamboohr,
    "breezy": _breezy,
    "recruitee": _recruitee,
    "careers_page": _careers_page,
    "careers_links": _careers_links,
    "json_api": _json_api,
    "comeet_api": _comeet_api,
    "linkedin_links": _linkedin_links,
    "jibe": _jibe,
    "atlassian": _atlassian,
    "ppltx": _ppltx,
}
AUTODETECT_ORDER = ["greenhouse", "lever", "ashby", "workable", "smartrecruiters"]


def _unescape(s):
    import html
    return html.unescape(s or "")


def slug_candidates(name: str):
    base = re.sub(r"\s*(israel|ltd|inc)\b\.?", "", name, flags=re.I).strip()
    base = base.split("/")[0].strip()
    low = base.lower()
    cands = [
        re.sub(r"[^a-z0-9]", "", low),
        re.sub(r"[^a-z0-9]+", "-", low).strip("-"),
        re.sub(r"[^a-z0-9]", "", low.replace(".com", "")),
    ]
    out = []
    for c in cands:
        if c and c not in out:
            out.append(c)
    return out


# ATS links as they appear on a company's own careers page -> (ats, slug).
CAREERS_LINKS = [
    ("comeet", re.compile(r"comeet\.(?:com|co)/jobs/([\w.-]+)/([0-9A-F]{2}\.[0-9A-F]{3})", re.I), lambda m: f"{m[1]}/{m[2]}"),
    ("greenhouse", re.compile(r"(?:boards|job-boards)(?:-api)?\.(?:eu\.)?greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?([\w-]+)", re.I), lambda m: m[1]),
    ("lever_eu", re.compile(r"jobs\.eu\.lever\.co/([\w-]+)", re.I), lambda m: m[1]),
    ("lever", re.compile(r"jobs\.lever\.co/([\w-]+)", re.I), lambda m: m[1]),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([\w.%-]+)", re.I), lambda m: m[1]),
    ("smartrecruiters", re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/([\w-]+)", re.I), lambda m: m[1]),
    ("workable", re.compile(r"apply\.workable\.com/([\w-]+)", re.I), lambda m: m[1]),
]


def detect_from_careers(url: str, name: str):
    """Read the company's careers page and follow the first job-board link that answers."""
    r = get(url)
    if not r or r.status_code != 200:
        log.info("%s: careers page %s unreachable (%s)", name, url, r.status_code if r else "no response")
        return None, None, None
    seen = set()
    for ats, rx, to_slug in CAREERS_LINKS:
        for m in rx.finditer(r.text):
            slug = to_slug(m)
            if (ats, slug) in seen or slug.lower() in ("embed", "js", "v1"):
                continue
            seen.add((ats, slug))
            jobs = FETCHERS[ats](slug, name)
            if jobs is not None:
                return ats, slug, jobs
    log.info("%s: no known job board linked from %s", name, url)
    return None, None, None


def detect(name: str, careers: str | None = None):
    if careers:
        ats, slug, jobs = detect_from_careers(careers, name)
        if ats:
            return ats, slug, jobs
    for ats in AUTODETECT_ORDER:
        for slug in slug_candidates(name):
            jobs = FETCHERS[ats](slug, name)
            if jobs:  # non-empty list => company found with open jobs
                return ats, slug, jobs
    return None, None, []


# Looking up an unknown company's job board tries many URLs and can take ~30s, so cap how many
# lookups one run does; the rest wait for the next run (otherwise a big batch of new companies
# pushes the run past its time limit before anything is saved).
MAX_DETECT_PER_RUN = 25
_detected_this_run = 0
# Companies whose own job board couldn't be read in this run (none known, or it didn't answer).
# The scan searches LinkedIn for them by name, a slice per run, so no listed company goes unscanned.
UNSCANNED = set()
# What each listed company's board returned in this run (written to docs/data/coverage.json).
BOARDS = {}


def fetch_companies(companies, cache: dict, israel_only=True):
    """companies: list of str or {name, ats, slug} or {name, careers}. cache: mutated in place."""
    global _detected_this_run
    now = datetime.now(timezone.utc)
    all_jobs = []
    for entry in companies:
        if isinstance(entry, str):
            entry = {"name": entry}
        name = entry["name"]
        ats, slug = entry.get("ats"), entry.get("slug")
        cached = cache.get(name, {})
        if not ats and cached.get("ats"):
            ats, slug = cached["ats"], cached["slug"]

        jobs = None
        if ats:
            try:
                jobs = FETCHERS[ats](slug, name)
            except Exception as e:  # one company's odd answer must never stop the whole scan
                log.warning("%s: %s/%s failed: %s", name, ats, slug, e)
                jobs = None
            if jobs is None:
                log.warning("%s: %s/%s stopped responding", name, ats, slug)
                UNSCANNED.add(name)
        else:
            # Retry unknown companies at most once a week.
            # A newly added careers page is tried right away.
            last = cached.get("checked")
            new_page = entry.get("careers") and cached.get("careers") != entry.get("careers")
            if last and not new_page and now - datetime.fromisoformat(last) < timedelta(days=7):
                UNSCANNED.add(name)
                BOARDS[name] = {"board": None, "status": "no board"}
                continue
            if _detected_this_run >= MAX_DETECT_PER_RUN:
                UNSCANNED.add(name)
                BOARDS[name] = {"board": None, "status": "no board"}
                continue
            _detected_this_run += 1
            try:
                ats, slug, jobs = detect(name, entry.get("careers"))
            except Exception as e:
                log.warning("%s: job-board lookup failed: %s", name, e)
                ats, slug, jobs = None, None, []
            cache[name] = {"ats": ats, "slug": slug, "checked": now.isoformat(), "careers": entry.get("careers")}
            if ats:
                log.info("%s: detected %s/%s", name, ats, slug)
            else:
                UNSCANNED.add(name)

        if name in UNSCANNED:
            BOARDS[name] = {"board": f"{ats}:{slug}" if ats else None, "status": "dead" if ats else "no board"}
        else:
            BOARDS[name] = {"board": f"{ats}:{slug}", "status": "ok", "jobs": len(jobs or []),
                            "israel": sum(in_israel(j.location) for j in jobs or [])}
        jobs = jobs or []
        if israel_only:
            jobs = [j for j in jobs if in_israel(j.location)]
        all_jobs.extend(jobs)
    return all_jobs


def fetch_description(job: Job):
    """For sources whose list endpoint has no description, fetch it for jobs we're about to score."""
    if job.description:
        return
    url = job.extra.get("detail")
    if not url:
        # No API for details (Comeet, VC boards): read the public job page itself.
        if job.url:
            r = get(job.url)
            if r and r.status_code == 200 and "html" in r.headers.get("content-type", ""):
                desc = _embedded_details(r.text)
                if len(desc or "") < 200:  # a bare title in the page's metadata isn't a description
                    desc = strip_html(r.text)
                job.description = desc[:8000]
        if len(job.description or "") < 300 and job.extra.get("getro_page"):
            # Many company career sites render client-side; the VC board keeps its own copy of the text.
            r = get(job.extra["getro_page"])
            if r and r.status_code == 200:
                desc = _getro_description(r.text)
                if desc:
                    job.description = desc[:8000]
        return
    r = get(url)
    if not r or r.status_code != 200:
        return
    data = r.json()
    if job.source == "smartrecruiters":
        sections = (data.get("jobAd") or {}).get("sections") or {}
        job.description = strip_html(" ".join((v or {}).get("text", "") for v in sections.values()))
    elif job.source == "workday":
        job.description = strip_html((data.get("jobPostingInfo") or {}).get("jobDescription", ""))


def _getro_description(html: str) -> str:
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        return ""
    best = ""

    def walk(o):
        nonlocal best
        if isinstance(o, dict):
            for k, v in o.items():
                if k in ("description", "descriptionHtml", "description_html") and isinstance(v, str) and len(v) > len(best):
                    best = v
                else:
                    walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    try:
        walk(json.loads(m.group(1)))
    except json.JSONDecodeError:
        return ""
    return strip_html(best)


def _embedded_details(html: str) -> str:
    """Comeet pages render client-side; the description sits in a JSON "details" array in a script."""
    texts = []
    for m in re.finditer(r'"details"\s*:\s*(?=\[)', html):
        try:
            arr, _ = json.JSONDecoder().raw_decode(html, m.end())
        except json.JSONDecodeError:
            continue
        for d in arr if isinstance(arr, list) else []:
            if isinstance(d, dict) and d.get("value"):
                texts.append(f"{d.get('name', '')}: {strip_html(d['value'])}")
        if texts:
            break
    return "\n".join(texts)
