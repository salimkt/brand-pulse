"""Turn raw mentions into a sales-team report: volume, sentiment, trend,
share of voice against competitors, and the *gaps*, meaning channels where the
product is missing and negative threads nobody from the company has answered.
Gaps become suggested posts, which a person must approve before anything is
published.

Everything here is deterministic so numbers are reproducible and testable; an
LLM (if configured) only rewrites the suggested post copy.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

POSITIVE = set("""love great awesome amazing excellent good best fast easy recommend helpful reliable
impressed perfect fantastic smooth solid happy worth nice brilliant intuitive stable powerful win
beautiful favorite favourite superb""".split())
NEGATIVE = set("""bad terrible awful worst slow broken bug buggy crash crashes hate expensive
overpriced scam useless disappointed disappointing refund issue issues problem problems fail
failed failing poor annoying confusing outage down laggy cancel cancelled unreliable hack
breach lawsuit recall complaint""".split())
NEGATORS = {"not", "no", "never", "isn't", "wasn't", "don't", "doesn't", "didn't", "can't", "won't"}
WORD = re.compile(r"[a-z']+")

CHANNELS = {"news": "News coverage", "reddit": "Reddit", "hackernews": "Hacker News", "youtube": "YouTube"}
POST_TARGETS = {"reddit": "reddit", "hackernews": "x", "news": "linkedin", "youtube": "x"}


def sentiment(text: str) -> float:
    """Score in [-1, 1] from a small lexicon with one-word negation."""
    words = WORD.findall(text.lower())
    score, hits = 0, 0
    for i, w in enumerate(words):
        val = 1 if w in POSITIVE else -1 if w in NEGATIVE else 0
        if not val:
            continue
        if i and words[i - 1] in NEGATORS:
            val = -val
        score += val
        hits += 1
    return round(score / hits, 2) if hits else 0.0


SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")


def focus_text(term: str, text: str) -> str:
    """Only the sentences that mention the product, so a passing mention inside a
    long, unrelated rant doesn't count as negative sentiment about the product."""
    t = term.lower().strip('"')
    hits = [x for x in SENTENCE.split(text) if t in x.lower()]
    return " ".join(hits) if hits else text[:280]


def label(score: float) -> str:
    return "positive" if score > 0.15 else "negative" if score < -0.15 else "neutral"


def _mentions_of(term: str, items: list[dict]) -> list[dict]:
    t = term.lower()
    return [m for m in items if t in (m["title"] + " " + m["text"]).lower()]


def build_report(product: str, mentions: list[dict], status: dict, days: int = 30,
                 competitors: dict[str, list[dict]] | None = None,
                 now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    rows = []
    for m in mentions:
        when = datetime.fromisoformat(m["published"])
        if when < since:
            continue
        s = sentiment(focus_text(product, m["title"] + ". " + m["text"]))
        rows.append({**m, "sentiment": s, "label": label(s)})
    rows.sort(key=lambda r: r["published"], reverse=True)

    by_source = defaultdict(list)
    for r in rows:
        by_source[r["source"]].append(r)
    labels = Counter(r["label"] for r in rows)
    total = len(rows)

    # weekly trend, oldest first
    weeks = max(1, days // 7)
    trend = []
    for w in range(weeks - 1, -1, -1):
        end = now - timedelta(days=7 * w)
        start = end - timedelta(days=7)
        bucket = [r for r in rows if start <= datetime.fromisoformat(r["published"]) < end]
        trend.append({"week_ending": end.date().isoformat(), "mentions": len(bucket),
                      "negative": sum(r["label"] == "negative" for r in bucket)})

    channels = []
    for src, name in CHANNELS.items():
        st = status.get(src, {"ok": False, "error": "not queried"})
        items = by_source.get(src, [])
        channels.append({"source": src, "name": name, "available": st.get("ok", False),
                         "error": st.get("error"), "mentions": len(items),
                         "avg_sentiment": round(sum(i["sentiment"] for i in items) / len(items), 2) if items else None})

    sov = None
    if competitors:
        counts = {product: total, **{c: len(v) for c, v in competitors.items()}}
        all_n = sum(counts.values()) or 1
        sov = [{"name": k, "mentions": v, "share": round(v / all_n, 3)} for k, v in counts.items()]

    gaps = find_gaps(product, channels, rows, sov)
    net = round((labels["positive"] - labels["negative"]) / total, 2) if total else 0.0
    return {
        "product": product, "days": days, "generated_at": now.isoformat(),
        "totals": {"mentions": total, "positive": labels["positive"], "neutral": labels["neutral"],
                   "negative": labels["negative"], "net_sentiment": net},
        "channels": channels, "trend": trend, "share_of_voice": sov, "gaps": gaps,
        "top_mentions": _dedupe(sorted(rows, key=lambda r: r["engagement"], reverse=True))[:10],
        "recent_negative": [r for r in rows if r["label"] == "negative"][:8],
        "mentions": rows[:100],
    }


def find_gaps(product: str, channels: list[dict], rows: list[dict], sov: list[dict] | None) -> list[dict]:
    """Where the product is missing or under fire: each gap carries a suggested post."""
    gaps = []
    for ch in channels:
        if ch["available"] and ch["mentions"] == 0:
            gaps.append({"kind": "no_presence", "channel": ch["source"], "priority": "high",
                         "why": f"No {ch['name']} mentions of {product} in the period.",
                         "suggested_platform": POST_TARGETS[ch["source"]],
                         "suggested_post": template_post(product, "awareness", ch["source"])})
        elif ch["available"] and ch["mentions"] < 3:
            gaps.append({"kind": "low_presence", "channel": ch["source"], "priority": "medium",
                         "why": f"Only {ch['mentions']} {ch['name']} mention(s) of {product}.",
                         "suggested_platform": POST_TARGETS[ch["source"]],
                         "suggested_post": template_post(product, "awareness", ch["source"])})
    negatives = [r for r in rows if r["sentiment"] <= -0.3 and product.lower() in r["title"].lower()] or \
        [r for r in rows if r["sentiment"] <= -0.5]
    for r in _dedupe(negatives)[:3]:
        gaps.append({"kind": "unanswered_negative", "channel": r["source"], "priority": "high",
                     "why": f"Negative thread: \"{r['title'][:90]}\"", "url": r["url"],
                     "suggested_platform": "reddit" if r["source"] == "reddit" else "x",
                     "suggested_post": template_post(product, "response", r["source"], r["title"])})
    if sov:
        mine = next(s for s in sov if s["name"] == product)
        leader = max(sov, key=lambda s: s["mentions"])
        if leader["name"] != product and leader["mentions"] > 2 * max(mine["mentions"], 1):
            gaps.append({"kind": "share_of_voice", "channel": "all", "priority": "medium",
                         "why": f"{leader['name']} has {leader['mentions']} mentions vs {mine['mentions']} for {product}.",
                         "suggested_platform": "linkedin",
                         "suggested_post": template_post(product, "comparison", "linkedin", leader["name"])})
    order = {"high": 0, "medium": 1, "low": 2}
    return sorted(gaps, key=lambda g: order[g["priority"]])


def template_post(product: str, intent: str, channel: str, subject: str = "") -> str:
    if intent == "response":
        return (f"Thanks for raising this. We're the {product} team and we'd like to help. "
                f"Could you share a few details (or DM us) so we can look into it today?")
    if intent == "comparison":
        return (f"Evaluating options like {subject}? Here's what teams tell us they get from {product} "
                f"and how to try it in under 10 minutes. Happy to answer questions in the comments.")
    return (f"New to {product}? Here's a 2-minute look at what it does, who it's for, "
            f"and how teams are using it this month. Questions welcome.")


def _dedupe(rows: list[dict]) -> list[dict]:
    seen, out = set(), []
    for r in rows:
        k = r["title"].lower().strip()
        if k and k not in seen:
            seen.add(k)
            out.append(r)
    return out
