"""Human-approved posting.

The agent and the gap finder can only *draft* posts. A draft goes into an
approval queue; publishing happens only after a person approves it on their
phone. Publishing opens the platform's own compose page, pre-filled, in the
user's signed-in remote browser. By default the person taps the platform's
Post button themselves in the live view; ``auto_submit`` lets the agent press
it after approval.
"""

from __future__ import annotations

import time
import uuid
from urllib.parse import quote

PLATFORMS = ("x", "linkedin", "reddit")
NAMES = {"x": "X", "linkedin": "LinkedIn", "reddit": "Reddit"}
LIMITS = {"x": 280, "linkedin": 3000, "reddit": 40000}
SUBMIT_BUTTONS = {"x": ['[data-testid="tweetButton"]', '[data-testid="tweetButtonInline"]'],
                  "linkedin": ['button.share-actions__primary-action'],
                  "reddit": ['button[type="submit"]:has-text("Post")']}


def compose_url(platform: str, text: str, title: str = "", subreddit: str = "") -> str:
    if platform == "x":
        return f"https://x.com/intent/post?text={quote(text)}"
    if platform == "linkedin":
        return f"https://www.linkedin.com/feed/?shareActive=true&text={quote(text)}"
    if platform == "reddit":
        sub = subreddit.strip().removeprefix("r/") or "test"
        return (f"https://www.reddit.com/r/{quote(sub)}/submit?type=TEXT"
                f"&title={quote(title or text[:80])}&text={quote(text)}")
    raise ValueError(f"platform must be one of {PLATFORMS}")


class PostQueue:
    """Approval queue on top of the history store (Postgres or memory)."""

    def __init__(self, store=None):
        from .db import MemoryStore

        self.store = store or MemoryStore()

    async def list(self, workspace: str) -> list[dict]:
        return await self.store.list_posts(workspace)

    async def draft(self, workspace: str, platform: str, text: str, reason: str = "",
                    title: str = "", subreddit: str = "", source: str = "agent") -> dict:
        platform = platform.lower()
        if platform not in PLATFORMS:
            raise ValueError(f"platform must be one of {PLATFORMS}")
        text = text.strip()
        if not text:
            raise ValueError("post text is empty")
        if len(text) > LIMITS[platform]:
            raise ValueError(f"{platform} posts are limited to {LIMITS[platform]} characters")
        item = {"id": uuid.uuid4().hex[:10], "workspace": workspace, "platform": platform,
                "text": text, "title": title, "subreddit": subreddit, "reason": reason,
                "source": source, "status": "pending", "created": time.time(), "history": []}
        await self.store.save_post(item)
        return item

    async def get(self, workspace: str, post_id: str) -> dict:
        p = await self.store.get_post(workspace, post_id)
        if not p:
            raise KeyError(post_id)
        return p

    async def update(self, workspace: str, post_id: str, **changes) -> dict:
        p = await self.get(workspace, post_id)
        note = changes.pop("note", None)
        p.update(changes)
        p["history"].append({"at": time.time(), "status": p["status"], "note": note})
        await self.store.save_post(p)
        return p


async def publish(live, post: dict, auto_submit: bool = False) -> dict:
    """Open the pre-filled composer in the remote browser; optionally press Post."""
    url = compose_url(post["platform"], post["text"], post.get("title", ""), post.get("subreddit", ""))
    await live.page.goto(url, wait_until="domcontentloaded", timeout=45_000)
    await live.page.wait_for_timeout(2500)
    if "login" in live.page.url or "signin" in live.page.url or "/i/flow/" in live.page.url:
        return {"status": "needs_login", "note": f"Sign in to {NAMES[post['platform']]} in the live browser (Agent tab), then tap Approve again."}
    if not auto_submit:
        return {"status": "ready", "note": "Composer is open and pre-filled. Tap Post in the live browser to send."}
    for sel in SUBMIT_BUTTONS[post["platform"]]:
        btn = live.page.locator(sel)
        if await btn.count():
            await btn.first.click(timeout=10_000)
            await live.page.wait_for_timeout(3000)
            return {"status": "published", "note": f"Pressed Post on {NAMES[post['platform']]}."}
    return {"status": "ready", "note": "Couldn't find the Post button; tap it in the live browser."}
