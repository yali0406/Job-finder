"""Hiring posts that people and recruiters write in the LinkedIn feed (not job listings).

LinkedIn's own post search needs a logged-in account, so we don't touch it. Instead we ask the Brave Search
API for public posts it has indexed under linkedin.com/posts, then have Claude read each new post once and
pull out the roles it offers. Each role becomes a normal Job that goes through the same filter and scoring.

Needs the BRAVE_API_KEY secret. Brave gives $5 of free credit a month (about 1,000 searches), so searches run
only on some scans (see `every_hours` in sources.yaml) to stay inside it.
"""
import hashlib
import html
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, Field

from ..common import Job, get, log, strip_html

API = "https://api.search.brave.com/res/v1/web/search"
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
congratulations, event announcements and general advice. Keep the company name as written."""


def _post_id(url):
    return hashlib.sha1(url.encode()).hexdigest()[:16]


def _clean_url(url):
    return url.split("?")[0].rstrip("/")


def search(query, key, freshness="pw"):
    r = get(API, params={"q": query, "count": 20, "freshness": freshness, "extra_snippets": "true"},
            headers={"X-Subscription-Token": key, "Accept": "application/json"})
    if not r or r.status_code != 200:
        log.warning("Brave search '%s' failed (%s): %s", query, r.status_code if r else "none",
                    (r.text[:200] if r is not None else ""))
        return []
    out = []
    for res in (r.json().get("web") or {}).get("results", []):
        url = _clean_url(res.get("url", ""))
        if "linkedin.com/posts/" not in url and "linkedin.com/feed/update/" not in url:
            continue
        text = "\n".join([res.get("title", ""), res.get("description", "")] + (res.get("extra_snippets") or []))
        out.append({"url": url, "text": strip_html(text), "age": res.get("page_age") or res.get("age") or ""})
    return out


def _full_text(url):
    """Public posts often open without logging in; if LinkedIn asks to sign in we keep the search snippet."""
    r = get(url)
    if not r or r.status_code != 200 or "authwall" in r.url:
        return ""
    m = re.search(r'<meta[^>]+(?:property|name)="(?:og:)?description"[^>]+content="([^"]*)"', r.text)
    return html.unescape(m.group(1)) if m else ""


def _author(url):
    """linkedin.com/posts/jane-doe-1234_we-are-hiring-... -> jane-doe"""
    m = re.search(r"/posts/([^_/]+)_", url)
    return re.sub(r"-[0-9a-f]{6,}$|-\d+$", "", m.group(1)) if m else ""


def _extract(client, model, text):
    import anthropic
    try:
        resp = client.messages.parse(
            model=model, max_tokens=1500, output_config={"effort": "low"},
            system=EXTRACT,
            messages=[{"role": "user", "content": text[:6000]}],
            output_format=PostRoles,
        )
    except anthropic.APIError as e:
        log.warning("Claude couldn't read a LinkedIn post: %s", str(e)[:200])
        return None
    return resp.parsed_output


def _due(cfg):
    every = int(cfg.get("every_hours") or 3)
    israel_hour = (datetime.now(timezone.utc).hour + 2) % 24  # close enough year-round for spacing runs
    return israel_hour % every == 0


def fetch(cfg, force=False):
    cfg = cfg or {}
    key = os.environ.get("BRAVE_API_KEY")
    if not key:
        log.info("LinkedIn posts: BRAVE_API_KEY not set, skipping")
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

    posts = {}
    for q in cfg.get("queries", []):
        for p in search(q, key, cfg.get("freshness", "pw")):
            posts.setdefault(p["url"], p)
    log.info("LinkedIn posts: %d posts from %d searches", len(posts), len(cfg.get("queries", [])))

    jobs = []
    for url, p in posts.items():
        pid = _post_id(url)
        entry = seen.get(pid)
        if entry is None:
            text = _full_text(url)
            text = f"{text}\n\n(search snippet)\n{p['text']}" if text else p["text"]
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
                company=role.get("company") or f"פוסט של {_author(url) or 'לינקדאין'}",
                url=url,
                location=role.get("location") or "Israel",
                source="linkedin-post",
                description=entry["text"],
                posted=p.get("age", ""),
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
