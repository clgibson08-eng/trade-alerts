"""
Trader feed from X (Twitter) using the official X API v2.

X charges per post read (about $0.005 each, pay-per-use credits bought at developer.x.com).
To keep costs predictable this module:
  - looks up each account's user ID once and remembers it
  - only asks for posts newer than the last one it saw (since_id)
  - skips replies and reposts
  - stops for the day once `max_posts_per_day` posts have been read

Needs the GitHub Secret X_BEARER_TOKEN. Without it, the feed is simply off.
"""
import logging
import os
import re

import pandas as pd
import requests

log = logging.getLogger("xfeed")
API = "https://api.x.com/2"
KEEP = 200  # posts kept for the dashboard


def enabled() -> bool:
    return bool(os.environ.get("X_BEARER_TOKEN"))


def _get(path, params):
    r = requests.get(API + path, params=params, timeout=15,
                     headers={"Authorization": f"Bearer {os.environ['X_BEARER_TOKEN']}"})
    if r.status_code == 429:
        raise RuntimeError("X rate limit hit")
    if r.status_code == 402:
        raise RuntimeError("X API credits used up; add credits at developer.x.com")
    r.raise_for_status()
    return r.json()


def highlight(text: str, terms: list[str]) -> list[str]:
    low = text.lower()
    return [t for t in terms if re.search(r"(?<![\w$])" + re.escape(t.lower()) + r"(?!\w)", low)]


def refresh(cfg: dict, st: dict, now: pd.Timestamp) -> list[dict]:
    """Updates st['x'] in place. Returns the list of NEW posts."""
    xc = cfg.get("x_feed", {})
    x = st.setdefault("x", {"ids": {}, "since": {}, "posts": [], "day": None, "read_today": 0,
                            "last_fetch": None, "error": None})
    accounts = [a.lstrip("@") for a in xc.get("accounts", []) if a]
    if not enabled() or not accounts:
        return []
    if x["last_fetch"] and now - pd.Timestamp(x["last_fetch"]) < pd.Timedelta(minutes=xc.get("refresh_minutes", 60)):
        return []
    if x["day"] != str(now.date()):
        x["day"], x["read_today"] = str(now.date()), 0
    cap = xc.get("max_posts_per_day", 100)
    x["last_fetch"], x["error"] = str(now), None
    new = []
    try:
        missing = [a for a in accounts if a.lower() not in x["ids"]]
        if missing:
            j = _get("/users/by", {"usernames": ",".join(missing), "user.fields": "name,profile_image_url"})
            for u in j.get("data", []):
                x["ids"][u["username"].lower()] = {"id": u["id"], "name": u["name"], "username": u["username"],
                                                   "img": u.get("profile_image_url")}
        for a in accounts:
            u = x["ids"].get(a.lower())
            if not u:
                continue
            room = cap - x["read_today"]
            if room < 5:
                log.info("X daily post cap reached (%d)", cap)
                break
            p = {"max_results": min(10, room), "exclude": "replies,retweets",
                 "tweet.fields": "created_at,public_metrics"}
            if x["since"].get(u["id"]):
                p["since_id"] = x["since"][u["id"]]
            j = _get(f"/users/{u['id']}/tweets", p)
            data = j.get("data", [])
            x["read_today"] += len(data)
            if data:
                x["since"][u["id"]] = max(data, key=lambda d: int(d["id"]))["id"]
            for d in data:
                m = d.get("public_metrics", {})
                post = {"id": d["id"], "user": u["username"], "name": u["name"], "img": u.get("img"),
                        "text": d["text"], "time": d.get("created_at"),
                        "likes": m.get("like_count", 0), "reposts": m.get("retweet_count", 0),
                        "url": f"https://x.com/{u['username']}/status/{d['id']}",
                        "tags": highlight(d["text"], xc.get("highlight_terms", []))}
                new.append(post)
    except Exception as e:
        x["error"] = str(e)
        log.warning("X feed error: %s", e)
    have = {p["id"] for p in x["posts"]}
    x["posts"] = sorted([p for p in new if p["id"] not in have] + x["posts"],
                        key=lambda p: p.get("time") or "", reverse=True)[:KEEP]
    return new
