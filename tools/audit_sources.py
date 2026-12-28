"""Check that every company in sources.yaml is actually scanned: prints one line per company with
its board and how many jobs (and Israel jobs) that board returns right now."""
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from scanner.common import in_israel  # noqa: E402
from scanner.sources import ats  # noqa: E402

cfg = yaml.safe_load((ROOT / "sources.yaml").read_text())
cache = json.loads((ROOT / "docs/data/ats_cache.json").read_text())
entries = []
for sec in ("companies", "gaming", "startups"):
    for e in cfg.get(sec) or []:
        entries.append((sec, e if isinstance(e, dict) else {"name": e}))
for q in cfg.get("linkedin_queries") or []:
    if not isinstance(q, str):
        print("BADQUERY", q)


def check(item):
    sec, e = item
    name, kind, slug = e["name"], e.get("ats"), e.get("slug")
    src = "listed"
    if not kind and cache.get(name, {}).get("ats"):
        kind, slug, src = cache[name]["ats"], cache[name]["slug"], "detected"
    if not kind:
        return f"NOBOARD\t{sec}\t{name}\t{e.get('careers') or ''}"
    try:
        jobs = ats.FETCHERS[kind](slug, name)
    except Exception as ex:
        return f"ERROR\t{sec}\t{name}\t{kind}:{slug}\t{type(ex).__name__}: {str(ex)[:80]}"
    if jobs is None:
        return f"DEAD\t{sec}\t{name}\t{kind}:{slug}\t{src}"
    il = sum(in_israel(j.location) for j in jobs)
    return f"OK\t{sec}\t{name}\t{kind}:{slug}\t{src}\t{len(jobs)}\t{il}"


with ThreadPoolExecutor(12) as ex:
    for line in ex.map(check, entries):
        print(line, flush=True)
