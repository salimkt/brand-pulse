"""Remote browser sessions on Browserbase, driven with Playwright over CDP.

The phone never runs automation itself: a mobile web page cannot control other
sites. Instead each user gets a real Chromium in Browserbase. The agent drives
it through Playwright, and the phone shows Browserbase's interactive live view
in an iframe, so a person can watch, take over, or sign in to a site.

Bring-your-own-key: the client sends its Browserbase API key in the
X-BB-API-Key header (kept in the browser's sessionStorage). The server keeps
the key only in memory while a session is live and never writes it anywhere;
on disk it stores only a SHA-256 fingerprint mapped to the Browserbase context
id, so sign-ins (cookies + local storage) survive between sessions.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, quote_plus, urlparse

import httpx

BB_API = "https://api.browserbase.com/v1"
RUNTIME_DIR = Path(os.getenv("RUNTIME_DIR", Path(__file__).resolve().parent.parent / "data" / "runtime"))
MAX_TEXT = 6000


class BrowserError(RuntimeError):
    pass


class Browserbase:
    """Thin REST client. Only the endpoints this app needs."""

    def __init__(self, api_key: str, project_id: str | None = None):
        if not api_key:
            raise BrowserError("Add your Browserbase API key in Settings (sent as X-BB-API-Key)")
        self.api_key = api_key
        self._project_id = project_id or ""
        self.http = httpx.AsyncClient(base_url=BB_API, timeout=30,
                                      headers={"X-BB-API-Key": self.api_key})

    async def _req(self, method: str, path: str, **kw) -> dict | list:
        r = await self.http.request(method, path, **kw)
        if r.status_code >= 400:
            raise BrowserError(f"Browserbase {method} {path} -> {r.status_code}: {r.text[:300]}")
        return r.json() if r.content else {}

    async def project_id(self) -> str:
        if not self._project_id:
            projects = await self._req("GET", "/projects")
            if not projects:
                raise BrowserError("No Browserbase project found for this API key")
            self._project_id = projects[0]["id"]
        return self._project_id

    async def create_context(self) -> str:
        return (await self._req("POST", "/contexts", json={"projectId": await self.project_id()}))["id"]

    async def create_session(self, context_id: str | None) -> dict:
        body: dict = {"projectId": await self.project_id(),
                      "browserSettings": {"viewport": {"width": 1280, "height": 800}}}
        if context_id:
            body["browserSettings"]["context"] = {"id": context_id, "persist": True}
        timeout = int(os.getenv("BB_SESSION_TIMEOUT", "900"))
        try:
            return await self._req("POST", "/sessions", json={**body, "timeout": timeout})
        except BrowserError:  # plan may cap the timeout: fall back to the project default
            return await self._req("POST", "/sessions", json=body)

    async def live_urls(self, session_id: str) -> dict:
        return await self._req("GET", f"/sessions/{session_id}/debug")

    async def release(self, session_id: str) -> None:
        await self._req("POST", f"/sessions/{session_id}",
                        json={"projectId": await self.project_id(), "status": "REQUEST_RELEASE"})


def _load_contexts() -> dict:
    f = RUNTIME_DIR / "contexts.json"
    return json.loads(f.read_text()) if f.exists() else {}


def _save_contexts(data: dict) -> None:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    (RUNTIME_DIR / "contexts.json").write_text(json.dumps(data, indent=2))


@dataclass
class LiveBrowser:
    """One connected remote browser plus the page the agent is driving."""

    session_id: str
    live_url: str
    bb: "Browserbase"
    pw: object
    browser: object
    page: object
    started: float = field(default_factory=time.time)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    # ---- actions the agent's tools call -------------------------------------------------
    async def open_url(self, url: str) -> dict:
        if not urlparse(url).scheme:
            url = "https://" + url
        await self.page.goto(url, wait_until="domcontentloaded", timeout=45_000)
        return await self.snapshot()

    async def web_search(self, query: str) -> dict:
        await self.page.goto(f"https://html.duckduckgo.com/html/?q={quote_plus(query)}",
                             wait_until="domcontentloaded", timeout=45_000)
        results = await self.page.eval_on_selector_all(
            "a.result__a",
            "els => els.slice(0, 8).map(a => ({title: a.innerText.trim(), url: a.href}))")
        for r in results:  # DuckDuckGo wraps links in a redirect: unwrap to the real URL
            target = parse_qs(urlparse(r["url"]).query).get("uddg")
            if target:
                r["url"] = target[0]
        return {"query": query, "results": results}

    async def snapshot(self) -> dict:
        title = await self.page.title()
        text = await self.page.evaluate("() => document.body ? document.body.innerText : ''")
        links = await self.page.eval_on_selector_all(
            "a[href]", "els => els.filter(a => a.innerText.trim()).slice(0, 25)"
            ".map(a => ({text: a.innerText.trim().slice(0, 80), url: a.href}))")
        return {"url": self.page.url, "title": title,
                "text": " ".join(text.split())[:MAX_TEXT], "links": links}

    async def click(self, text: str) -> dict:
        for loc in (self.page.get_by_role("button", name=text),
                    self.page.get_by_role("link", name=text),
                    self.page.get_by_text(text)):
            if await loc.count():
                await loc.first.click(timeout=10_000)
                await self.page.wait_for_load_state("domcontentloaded")
                return {"clicked": text, "url": self.page.url}
        raise BrowserError(f"Nothing clickable named '{text}' on {self.page.url}")

    async def type_text(self, field_name: str, text: str, submit: bool = False) -> dict:
        for loc in (self.page.get_by_label(field_name), self.page.get_by_placeholder(field_name),
                    self.page.get_by_role("textbox", name=field_name),
                    self.page.get_by_role("searchbox", name=field_name)):
            if await loc.count():
                if (await loc.first.get_attribute("type") or "").lower() == "password":
                    raise BrowserError("The agent never types passwords: sign in yourself in the live view")
                await loc.first.fill(text, timeout=10_000)
                if submit:
                    await loc.first.press("Enter")
                    await self.page.wait_for_load_state("domcontentloaded")
                return {"typed_into": field_name, "url": self.page.url}
        raise BrowserError(f"No input field '{field_name}' on {self.page.url}")

    async def form_fields(self) -> dict:
        """Every visible input on the page with its label, so the agent can fill forms."""
        fields = await self.page.evaluate("""() => {
          const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
          const labelOf = el => {
            if (el.labels && el.labels.length) return el.labels[0].innerText.trim();
            return (el.getAttribute('aria-label') || el.placeholder || el.name || el.id || '').trim();
          };
          return [...document.querySelectorAll('input, textarea, select')]
            .filter(el => vis(el) || el.type === 'file')
            .filter(el => !['hidden', 'submit', 'button', 'image', 'reset'].includes(el.type))
            .slice(0, 60)
            .map(el => ({label: labelOf(el).slice(0, 100), tag: el.tagName.toLowerCase(), type: el.type || '',
                         required: !!el.required, value: el.type === 'password' ? '' : (el.value || '').slice(0, 80),
                         options: el.tagName === 'SELECT' ? [...el.options].slice(0, 30).map(o => o.text.trim()) : undefined}));
        }""")
        return {"url": self.page.url, "fields": fields}

    def _field(self, name: str):
        return [self.page.get_by_label(name), self.page.get_by_placeholder(name),
                self.page.get_by_role("textbox", name=name), self.page.get_by_role("combobox", name=name),
                self.page.locator(f'[name="{name}"]'), self.page.locator(f'[id="{name}"]')]

    async def _first(self, name: str):
        for loc in self._field(name):
            if await loc.count():
                return loc.first
        raise BrowserError(f"No field '{name}' on {self.page.url}")

    async def select_option(self, field_name: str, option: str) -> dict:
        loc = await self._first(field_name)
        await loc.select_option(label=option, timeout=10_000)
        return {"selected": option, "in": field_name}

    async def set_checked(self, field_name: str, checked: bool = True) -> dict:
        loc = await self._first(field_name)
        await loc.set_checked(checked, timeout=10_000)
        return {"checked": checked, "field": field_name}

    async def upload(self, field_name: str, filename: str, content: bytes, mime: str) -> dict:
        loc = None
        for cand in self._field(field_name) + [self.page.locator('input[type="file"]')]:
            if await cand.count():
                loc = cand.first
                break
        if loc is None:
            raise BrowserError(f"No file input '{field_name}' on {self.page.url}")
        await loc.set_input_files({"name": filename, "mimeType": mime, "buffer": content}, timeout=20_000)
        return {"uploaded": filename, "to": field_name}

    async def scroll(self, direction: str = "down") -> dict:
        await self.page.mouse.wheel(0, 700 if direction == "down" else -700)
        return {"scrolled": direction}

    async def back(self) -> dict:
        await self.page.go_back(wait_until="domcontentloaded")
        return {"url": self.page.url}


def fingerprint(api_key: str) -> str:
    """Stable, non-reversible id for a key: used as the workspace name."""
    return hashlib.sha256(api_key.encode()).hexdigest()[:16]


def resolve_key(header_key: str | None) -> str:
    """Client header first; a server env key is only a local-dev fallback."""
    key = (header_key or "").strip() or os.getenv("BROWSERBASE_API_KEY", "")
    if not key:
        raise BrowserError("Add your Browserbase API key in Settings (sent as X-BB-API-Key)")
    return key


class BrowserPool:
    """At most one live browser per Browserbase key (free plans allow few)."""

    def __init__(self, client_factory=Browserbase):
        self.client_factory = client_factory
        self.sessions: dict[str, LiveBrowser] = {}  # workspace fingerprint -> browser

    async def get_or_start(self, api_key: str) -> LiveBrowser:
        ws = fingerprint(api_key)
        lb = self.current(api_key)
        if lb:
            return lb
        bb = self.client_factory(api_key)
        contexts = _load_contexts()
        if ws not in contexts:
            contexts[ws] = await bb.create_context()
            _save_contexts(contexts)
        try:
            created = await bb.create_session(contexts[ws])
        except BrowserError:  # stale context (e.g. deleted in dashboard): make a fresh one
            contexts[ws] = await bb.create_context()
            _save_contexts(contexts)
            created = await bb.create_session(contexts[ws])
        from playwright.async_api import async_playwright

        pw = await async_playwright().start()
        browser = await pw.chromium.connect_over_cdp(created["connectUrl"])
        ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        live = await bb.live_urls(created["id"])
        lb = LiveBrowser(session_id=created["id"], live_url=live["debuggerFullscreenUrl"],
                         bb=bb, pw=pw, browser=browser, page=page)
        self.sessions[ws] = lb
        return lb

    def current(self, api_key: str) -> LiveBrowser | None:
        lb = self.sessions.get(fingerprint(api_key))
        return lb if lb and lb.browser.is_connected() else None

    async def stop(self, api_key: str) -> bool:
        lb = self.sessions.pop(fingerprint(api_key), None)
        if not lb:
            return False
        try:
            await lb.browser.close()
            await lb.pw.stop()
        finally:
            await lb.bb.release(lb.session_id)
        return True
