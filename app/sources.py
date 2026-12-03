"""Public mention sources, read with plain HTTP (no browser minutes spent).

Each fetcher returns a list of Mention dicts and never raises: a source that is
down or blocks the server is reported as unavailable instead, so one flaky
source never breaks the whole report.
"""

from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote_plus

import httpx

UA = {"User-Agent": "Mozilla/5.0 (compatible; BrandPulse/0.1; +https://github.com/salimkt/brand-pulse)"}


def _mention(source: str, title: str, url: str, when: datetime | None, text: str = "",
             engagement: int = 0, author: str = "") -> dict:
    return {"source": source, "title": title.strip(), "url": url, "text": text.strip()[:500],
            "published": (when or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(),
            "engagement": engagement, "author": author}


async def google_news(client: httpx.AsyncClient, query: str, days: int = 30) -> list[dict]:
    url = (f"https://news.google.com/rss/search?q={quote_plus(query)}+when:{days}d"
           "&hl=en-US&gl=US&ceid=US:en")
    r = await client.get(url)
    r.raise_for_status()
    out = []
    for item in ET.fromstring(r.text).iter("item"):
        when = item.findtext("pubDate")
        src = item.find("source")
        out.append(_mention("news", item.findtext("title") or "", item.findtext("link") or "",
                            parsedate_to_datetime(when) if when else None,
                            author=src.text if src is not None and src.text else ""))
    return out[:60]


async def reddit(client: httpx.AsyncClient, query: str, days: int = 30, creds: str | None = None) -> list[dict]:
    """Reddit blocks anonymous API calls, so this uses app-only OAuth.
    creds = "client_id:client_secret" of a free 'script' app from reddit.com/prefs/apps."""
    creds = creds or os.getenv("REDDIT_CREDENTIALS")
    if not creds or ":" not in creds:
        raise RuntimeError("add Reddit app credentials (client_id:secret) in Settings to enable")
    cid, secret = creds.split(":", 1)
    tok = await client.post("https://www.reddit.com/api/v1/access_token", auth=(cid.strip(), secret.strip()),
                            data={"grant_type": "client_credentials"})
    tok.raise_for_status()
    t = "week" if days <= 7 else "month" if days <= 31 else "year"
    r = await client.get("https://oauth.reddit.com/search",
                         params={"q": query, "sort": "new", "limit": 50, "t": t, "raw_json": 1},
                         headers={"Authorization": f"bearer {tok.json()['access_token']}"})
    r.raise_for_status()
    out = []
    for child in r.json().get("data", {}).get("children", []):
        d = child["data"]
        out.append(_mention("reddit", d.get("title", ""), "https://www.reddit.com" + d.get("permalink", ""),
                            datetime.fromtimestamp(d.get("created_utc", 0), timezone.utc),
                            d.get("selftext", ""), d.get("score", 0) + d.get("num_comments", 0),
                            "r/" + d.get("subreddit", "")))
    return out


async def hacker_news(client: httpx.AsyncClient, query: str, days: int = 30) -> list[dict]:
    since = int(datetime.now(timezone.utc).timestamp()) - days * 86400
    r = await client.get("https://hn.algolia.com/api/v1/search_by_date",
                         params={"query": query, "tags": "(story,comment)",
                                 "numericFilters": f"created_at_i>{since}", "hitsPerPage": 50})
    r.raise_for_status()
    out = []
    for h in r.json().get("hits", []):
        title = h.get("title") or h.get("story_title") or ""
        out.append(_mention("hackernews", title, f"https://news.ycombinator.com/item?id={h['objectID']}",
                            datetime.fromtimestamp(h["created_at_i"], timezone.utc),
                            h.get("comment_text") or h.get("story_text") or "",
                            (h.get("points") or 0) + (h.get("num_comments") or 0), h.get("author", "")))
    return out


async def youtube(client: httpx.AsyncClient, query: str, days: int = 30) -> list[dict]:
    key = os.getenv("YOUTUBE_API_KEY")
    if not key:
        raise RuntimeError("set YOUTUBE_API_KEY to enable")
    after = datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() - days * 86400, timezone.utc)
    r = await client.get("https://www.googleapis.com/youtube/v3/search",
                         params={"part": "snippet", "q": query, "type": "video", "maxResults": 25,
                                 "order": "date", "publishedAfter": after.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                 "key": key})
    r.raise_for_status()
    return [_mention("youtube", i["snippet"]["title"], f"https://www.youtube.com/watch?v={i['id']['videoId']}",
                     datetime.fromisoformat(i["snippet"]["publishedAt"].replace("Z", "+00:00")),
                     i["snippet"].get("description", ""), author=i["snippet"].get("channelTitle", ""))
            for i in r.json().get("items", [])]


FETCHERS = {"news": google_news, "reddit": reddit, "hackernews": hacker_news, "youtube": youtube}


async def collect(query: str, days: int = 30, sources: list[str] | None = None,
                  reddit_creds: str | None = None) -> tuple[list[dict], dict]:
    """Fetch every source; return (mentions, status per source).

    Results are filtered to items that really mention the term: when the term is
    capitalised (a brand like "Notion"), the match is case-sensitive so the
    ordinary word ("the notion that...") is not counted."""
    import asyncio

    names = sources or list(FETCHERS)
    async with httpx.AsyncClient(headers=UA, timeout=20, follow_redirects=True) as client:
        results = await asyncio.gather(
            *((reddit(client, query, days, reddit_creds) if n == "reddit" else FETCHERS[n](client, query, days))
              for n in names), return_exceptions=True)
    term = query.strip('"')
    mentions, status = [], {}
    for name, res in zip(names, results):
        if isinstance(res, Exception):
            status[name] = {"ok": False, "error": str(res)[:160]}
        else:
            res = [m for m in res if mentions_term(term, m["title"] + " " + m["text"])
                   or (name == "news" and not m["text"])]  # news RSS has titles only; Google already matched it
            status[name] = {"ok": True, "count": len(res)}
            mentions.extend(res)
    return mentions, status


def mentions_term(term: str, text: str) -> bool:
    flags = 0 if term[:1].isupper() and not term.isupper() else re.I
    return re.search(rf"(?<![\w-]){re.escape(term)}(?![\w-])", text, flags) is not None
