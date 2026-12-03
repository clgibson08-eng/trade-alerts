"""
Kalshi picks from Action Network, pulled through Google News search feeds (free, no key).

Action Network doesn't publish an official feed for its Kalshi articles, so each source in
config.yaml (`news: sources:`) is a Google News search. New articles are kept for the dashboard,
and sources marked `email: true` (like "Kalshi Trade of the Day") also send you an email.
"""
import email.utils
import logging
import re
import xml.etree.ElementTree as ET
from urllib.parse import quote_plus

import pandas as pd
import requests

log = logging.getLogger("news")
KEEP = 150


def _feed_url(query: str) -> str:
    return f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=en-US&gl=US&ceid=US:en"


def parse_rss(xml_text: str) -> list[dict]:
    root = ET.fromstring(xml_text)
    out = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        src = it.find("source")
        source = (src.text or "").strip() if src is not None else ""
        if source and title.endswith(" - " + source):
            title = title[: -len(source) - 3].strip()
        pub = it.findtext("pubDate")
        try:
            t = pd.Timestamp(email.utils.parsedate_to_datetime(pub)).tz_convert("America/New_York")
        except Exception:
            t = None
        out.append({"title": title, "url": (it.findtext("link") or "").strip(),
                    "time": str(t) if t is not None else None, "source": source})
    return out


def _key(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


def refresh(cfg: dict, st: dict, now: pd.Timestamp, fetch=None) -> list[dict]:
    """Updates st['news'] in place. Returns NEW items (each tagged with its source name)."""
    nc = cfg.get("news", {})
    sources = nc.get("sources", [])
    n = st.setdefault("news", {"items": [], "last_fetch": None, "error": None, "seeded": False})
    if not sources:
        return []
    if n["last_fetch"] and now - pd.Timestamp(n["last_fetch"]) < pd.Timedelta(minutes=nc.get("refresh_minutes", 60)):
        return []
    n["last_fetch"], n["error"] = str(now), None
    fetch = fetch or (lambda url: requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0 trade-alerts"}).text)
    exclude = [x.lower() for x in nc.get("exclude_words", [])]
    max_age = pd.Timedelta(days=nc.get("max_age_days", 21))
    have = {_key(i["title"]) for i in n["items"]}
    new, errors = [], []
    for s in sources:
        try:
            items = parse_rss(fetch(_feed_url(s["query"])))
        except Exception as e:
            log.warning("news source %s failed: %s", s["name"], e)
            errors.append(f"Couldn't load \"{s['name']}\" ({type(e).__name__}); will retry next hour")
            continue
        for it in items:
            low = it["title"].lower()
            if any(w in low for w in exclude):
                continue
            if s.get("title_must_include") and s["title_must_include"].lower() not in low:
                continue
            if it["time"] and now - pd.Timestamp(it["time"]) > max_age:
                continue
            k = _key(it["title"])
            if k in have:
                continue
            have.add(k)
            it.update({"feed": s["name"], "pinned": bool(s.get("pin")), "email": bool(s.get("email"))})
            new.append(it)
    if errors:
        n["error"] = "; ".join(errors)
        log.warning("news errors: %s", n["error"])
    rules = {s["name"]: s for s in sources}

    def still_ok(i):  # re-apply current filters, so config changes also clean up saved items
        s = rules.get(i.get("feed"))
        if not s:
            return False
        low = i["title"].lower()
        return (not any(w in low for w in exclude)
                and (not s.get("title_must_include") or s["title_must_include"].lower() in low))

    n["items"] = sorted([i for i in new + n["items"] if still_ok(i)],
                        key=lambda i: i.get("time") or "", reverse=True)[:KEEP]
    new = [i for i in new if still_ok(i)]
    # First successful run: don't email a pile of old articles, just remember them.
    if not n["seeded"]:
        n["seeded"] = not errors or bool(n["items"])
        return []
    return new
