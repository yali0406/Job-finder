"""Hiring posts that people and recruiters write in the LinkedIn feed (not job listings).

LinkedIn's own post search needs a logged-in account, so we don't use the user's account. Instead an Apify
actor (harvestapi/linkedin-post-search, no cookies) searches recent posts, then Claude reads each new post
once and pulls out the roles it offers. Each role becomes a normal Job that goes through the same filter and
scoring. (A search engine, Brave, was tried first: its index had no LinkedIn posts newer than a year.)

Needs the APIFY_TOKEN secret. Apify's free plan gives $5 of usage a month and pauses (never charges) when it
runs out; the actor costs about $2 per 1,000 posts, so runs are spaced out (see `hours` and `max_posts`
in sources.yaml) to stay inside it.
"""
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, Field

from ..common import Job, log, post

API = "https://api.apify.com/v2/acts"
ACTOR = "harvestapi/linkedin-post-search"
SEEN_FILE = Path(__file__).resolve().parents[2] / "docs" / "data" / "linkedin_posts_seen.json"
SEEN_KEEP_DAYS = 45


class Role(BaseModel):
    title: str = Field(description="The job title as the post names it, in English if the post gives one")
    company: str = Field(description="Hiring company, or empty if the post doesn't say")
    location: str = Field(description="City or 'Israel' / 'Remote' as stated, empty if not stated")


class PostRoles(BaseModel):
    is_hiring_post: bool = Field(description="True only if the post announces open positions someone can apply to")
    in_israel: bool = Field(description="True if the roles are in Israel or remote-friendly for someone in Israel")
    roles: list[Role]


EXTRACT = """You read a LinkedIn post (or the part a search engine showed of it) and list the open positions
it announces. Only count roles that are actually hiring now; ignore posts by people looking for a job,
congratulations, event announcements and general advice. Keep the company name as written.
List only roles located in Israel (or remote and open to someone in Israel), at most 15; posts that list
many jobs around the world usually have none or few of those."""


def _post_id(url):
    return hashlib.sha1(url.encode()).hexdigest()[:16]


def _clean_url(url):
    return url.split("?")[0].rstrip("/")


def search(queries, token, actor, posted_limit="24h", max_posts=10):
    """One actor run for all queries; returns [{url, text, author, headline, posted}]."""
    r = post(f"{API}/{actor.replace('/', '~')}/run-sync-get-dataset-items",
             params={"token": token, "timeout": 280}, timeout=300,
             json={"searchQueries": queries, "postedLimit": posted_limit, "sortBy": "date",
                   "maxPosts": max_posts, "scrapeReactions": False, "scrapeComments": False})
    if r is None or r.status_code not in (200, 201):
        log.warning("Apify LinkedIn post search failed (%s): %s", r.status_code if r is not None else "none",
                    (r.text[:300] if r is not None else ""))
        return []
    out = []
    for it in r.json():
        if not isinstance(it, dict) or it.get("type", "post") != "post":
            continue
        url = _clean_url(it.get("linkedinUrl") or it.get("url") or "")
        text = it.get("content") or ""
        if not url or not text:
            continue
        author = it.get("author") or {}
        posted = it.get("postedAt") or {}
        out.append({"url": url, "text": text, "author": author.get("name", ""),
                    "headline": author.get("info") or author.get("position") or "",
                    "posted": posted.get("date", "") if isinstance(posted, dict) else str(posted)})
    return out


def _author(url):
    """linkedin.com/posts/jane-doe-1234_we-are-hiring-... -> jane-doe"""
    m = re.search(r"/posts/([^_/]+)_", url)
    return re.sub(r"-[0-9a-f]{6,}$|-\d+$", "", m.group(1)) if m else ""


def _extract(client, model, text):
    try:
        resp = client.messages.parse(
            model=model, max_tokens=4000, output_config={"effort": "low"},
            system=EXTRACT,
            messages=[{"role": "user", "content": text[:6000]}],
            output_format=PostRoles,
        )
    except Exception as e:  # API errors, or a reply cut off mid-JSON: skip this post, keep the others
        log.warning("Claude couldn't read a LinkedIn post: %s", str(e)[:200])
        return None
    return resp.parsed_output


def _due(cfg):
    """True on the scans whose Israel-time hour is listed in `hours` (scans run hourly, about 06:17-23:17)."""
    from zoneinfo import ZoneInfo
    hours = cfg.get("hours") or [10, 19]
    return datetime.now(ZoneInfo("Asia/Jerusalem")).hour in hours


def fetch(cfg, force=False):
    cfg = cfg or {}
    token = os.environ.get("APIFY_TOKEN")
    if not token:
        log.info("LinkedIn posts: APIFY_TOKEN not set, skipping")
        return []
    if not os.environ.get("ANTHROPIC_API_KEY"):
        log.info("LinkedIn posts: ANTHROPIC_API_KEY not set, skipping (posts need Claude to read the role)")
        return []
    if not force and not _due(cfg):
        return []

    import anthropic
    client = anthropic.Anthropic()
    model = os.environ.get("CLAUDE_MODEL", "claude-haiku-5-5")
    try:
        seen = json.loads(SEEN_FILE.read_text())
    except (FileNotFoundError, ValueError):
        seen = {}
    now = datetime.now(timezone.utc)
    today = now.date().isoformat()

    # A query is a string (uses max_posts) or {q: ..., max_posts: N}; one actor run per distinct limit.
    queries = cfg.get("queries", [])
    by_limit = {}
    for q in queries:
        q = q if isinstance(q, dict) else {"q": q}
        by_limit.setdefault(int(q.get("max_posts") or cfg.get("max_posts", 10)), []).append(q["q"])
    posts = {}
    for limit, qs in by_limit.items():
        for p in search(qs, token, cfg.get("actor", ACTOR), cfg.get("posted_limit", "24h"), limit):
            posts.setdefault(p["url"], p)
    log.info("LinkedIn posts: %d posts from %d searches", len(posts), len(queries))

    jobs = []
    for url, p in posts.items():
        pid = _post_id(url)
        entry = seen.get(pid)
        if entry is None:
            text = f"Posted by: {p['author']} ({p['headline']})\n\n{p['text']}" if p["author"] else p["text"]
            parsed = _extract(client, model, text)
            if parsed is None:
                continue  # try again next time
            roles = [r.model_dump() for r in parsed.roles] if parsed.is_hiring_post and parsed.in_israel else []
            entry = seen[pid] = {"url": url, "roles": roles, "text": text[:4000], "first": today}
        entry["last"] = today
        for i, role in enumerate(entry["roles"]):
            if not role.get("title"):
                continue
            j = Job(
                title=role["title"],
                company=role.get("company") or f"פוסט של {p['author'] or _author(url) or 'לינקדאין'}",
                url=url,
                location=role.get("location") or "Israel",
                source="linkedin-post",
                description=entry["text"],
                posted=p.get("posted", ""),
                id=f"{pid}{i}",
            )
            jobs.append(j)

    cutoff = (now.date().toordinal() - SEEN_KEEP_DAYS)
    seen = {k: v for k, v in seen.items()
            if datetime.fromisoformat(v.get("last", today)).date().toordinal() >= cutoff}
    SEEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    SEEN_FILE.write_text(json.dumps(seen, ensure_ascii=False, indent=1, sort_keys=True))
    log.info("LinkedIn posts: %d roles", len(jobs))
    return jobs
