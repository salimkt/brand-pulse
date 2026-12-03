"""Human-approved posting.

The agent and the gap finder can only *draft* posts. A draft goes into an
approval queue; publishing happens only after a person approves it on their
phone. Publishing opens the platform's own compose page, pre-filled, in the
user's signed-in remote browser. By default the person taps the platform's
Post button themselves in the live view; ``auto_submit`` lets the agent press
it after approval.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from urllib.parse import quote

RUNTIME_DIR = Path(os.getenv("RUNTIME_DIR", Path(__file__).resolve().parent.parent / "data" / "runtime"))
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
    """Small JSON-file store, keyed by workspace fingerprint."""

    def __init__(self, path: Path | None = None):
        self.path = path or RUNTIME_DIR / "posts.json"

    def _load(self) -> list[dict]:
        return json.loads(self.path.read_text()) if self.path.exists() else []

    def _save(self, items: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(items, indent=2))

    def list(self, workspace: str) -> list[dict]:
        return [p for p in self._load() if p["workspace"] == workspace][::-1]

    def draft(self, workspace: str, platform: str, text: str, reason: str = "",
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
        items = self._load()
        items.append(item)
        self._save(items)
        return item

    def get(self, workspace: str, post_id: str) -> dict:
        for p in self._load():
            if p["id"] == post_id and p["workspace"] == workspace:
                return p
        raise KeyError(post_id)

    def update(self, workspace: str, post_id: str, **changes) -> dict:
        items = self._load()
        for p in items:
            if p["id"] == post_id and p["workspace"] == workspace:
                note = changes.pop("note", None)
                p.update(changes)
                p["history"].append({"at": time.time(), "status": p["status"], "note": note})
                self._save(items)
                return p
        raise KeyError(post_id)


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
