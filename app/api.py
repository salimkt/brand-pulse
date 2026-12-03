"""FastAPI backend. Holds no secrets: the phone sends its own keys per request.

Headers:
  X-BB-API-Key   Browserbase key (remote browser)       - required for browser features
  X-LLM-API-Key  Gemini / Claude key (agent reasoning)  - optional; offline mode without it
  X-Client-Id    random id the app generates once       - scopes files/posts when no BB key
"""

from __future__ import annotations

import logging
import os
import uuid
from pathlib import Path

from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from contextlib import asynccontextmanager

from . import datafix, db
from .agent import Agent, product_report
from .browser import BrowserError, BrowserPool, fingerprint, resolve_key
from .files import FileStore
from .llm import DEFAULT_MODELS, PROVIDERS, LLMChoice, MissingAPIKey, make_llm
from .posts import PLATFORMS, PostQueue, publish

log = logging.getLogger("brand_pulse")
WEB_DIR = Path(__file__).resolve().parent.parent / "web"

pool = BrowserPool()
queue = PostQueue()
files = FileStore()
agent = Agent(pool, queue, files)
datasets: dict[str, dict] = {}
storage = {"kind": "memory", "problem": None}


async def attach_store(store, problem=None):
    """Point every component at one history store (+ matching checkpointer)."""
    pool.store = queue.store = agent.store = store
    agent.checkpointer = await db.make_checkpointer(store)
    storage.update(kind=store.kind, problem=problem)


async def reconnect_loop(every: int = 60):
    """A free-tier database may be asleep at boot: keep trying, then switch over."""
    import asyncio

    while storage["problem"]:
        await asyncio.sleep(every)
        store, problem = await db.open_store()
        if not problem:
            await attach_store(store)
            log.info("history database connected")


@asynccontextmanager
async def lifespan(_app):
    import asyncio

    store, problem = await db.open_store()
    await attach_store(store, problem)
    task = asyncio.create_task(reconnect_loop()) if problem else None
    yield
    if task:
        task.cancel()
    await pool.store.close()


app = FastAPI(title="Brand Pulse API", version="0.2.0", lifespan=lifespan,
              description="Mobile browser agent: remote browser, Gemini agent, analytics, approvals, data fixes, history.")
app.add_middleware(CORSMiddleware,
                   allow_origins=[o.strip() for o in os.getenv("CORS_ORIGINS", "*").split(",") if o.strip()],
                   allow_methods=["*"], allow_headers=["*"])

def workspace(bb_key: str | None, client_id: str | None) -> str:
    if bb_key:
        return fingerprint(bb_key)
    if client_id:
        return "client:" + fingerprint(client_id)
    raise HTTPException(400, "Missing X-BB-API-Key or X-Client-Id header")


def bb_or_400(bb_key: str | None) -> str:
    try:
        return resolve_key(bb_key)
    except BrowserError as e:
        raise HTTPException(400, str(e)) from None


# ------------------------------------------------------------------ meta
@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/config")
def config():
    return {"providers": PROVIDERS, "default_models": DEFAULT_MODELS, "platforms": PLATFORMS,
            "server_browser_key": bool(os.getenv("BROWSERBASE_API_KEY")),
            "history": storage["kind"], "history_problem": storage["problem"]}


# ------------------------------------------------------------------ remote browser
@app.post("/api/browser/start")
async def browser_start(x_bb_api_key: str | None = Header(None)):
    try:
        lb = await pool.get_or_start(bb_or_400(x_bb_api_key))
    except BrowserError as e:
        raise HTTPException(502, str(e)) from None
    return {"session_id": lb.session_id, "live_url": lb.live_url, "url": lb.page.url}


@app.get("/api/browser")
async def browser_status(x_bb_api_key: str | None = Header(None)):
    lb = pool.current(bb_or_400(x_bb_api_key))
    return {"running": bool(lb), "live_url": lb.live_url if lb else None,
            "url": lb.page.url if lb else None}


@app.post("/api/browser/stop")
async def browser_stop(x_bb_api_key: str | None = Header(None)):
    return {"stopped": await pool.stop(bb_or_400(x_bb_api_key))}


# ------------------------------------------------------------------ agent chat
class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    thread_id: str = "main"
    provider: str = "gemini"
    model: str | None = None
    profile: str = Field("", max_length=6000)


@app.post("/api/chat")
async def chat(body: ChatIn, x_llm_api_key: str | None = Header(None),
               x_bb_api_key: str | None = Header(None), x_client_id: str | None = Header(None)):
    try:
        llm = make_llm(LLMChoice(body.provider, body.model or None), x_llm_api_key)
    except (MissingAPIKey, ValueError) as e:
        raise HTTPException(400, str(e)) from None
    bb = x_bb_api_key or os.getenv("BROWSERBASE_API_KEY") or None
    ws = workspace(x_bb_api_key, x_client_id)  # same rule as every other endpoint
    try:
        out = await agent.chat(body.thread_id, body.message, llm, bb, body.profile, workspace=ws)
    except Exception as e:  # noqa: BLE001 - LLM/provider errors go back to the phone readably
        raise HTTPException(502, f"Agent error: {type(e).__name__}: {str(e)[:300]}") from None
    lb = pool.current(bb) if bb else None
    out["browser"] = {"running": bool(lb), "live_url": lb.live_url if lb else None}
    return out


# ------------------------------------------------------------------ insights
class InsightsIn(BaseModel):
    product: str = Field(min_length=2, max_length=80)
    competitors: list[str] = []
    days: int = Field(30, ge=1, le=90)


@app.post("/api/insights")
async def insights(body: InsightsIn, x_reddit_credentials: str | None = Header(None),
                   x_bb_api_key: str | None = Header(None), x_client_id: str | None = Header(None)):
    comps = [c.strip() for c in body.competitors if c.strip()]
    report = await product_report(body.product.strip(), comps, body.days, x_reddit_credentials)
    if x_bb_api_key or x_client_id:
        report["report_id"] = await pool.store.add_report(workspace(x_bb_api_key, x_client_id), report, comps)
    return report


# ------------------------------------------------------------------ posts + approvals
class PostIn(BaseModel):
    platform: str
    text: str = Field(min_length=1, max_length=40000)
    reason: str = ""
    title: str = ""
    subreddit: str = ""


class ApproveIn(BaseModel):
    text: str | None = None
    auto_submit: bool = False


@app.get("/api/posts")
async def list_posts(x_bb_api_key: str | None = Header(None), x_client_id: str | None = Header(None)):
    return await queue.list(workspace(x_bb_api_key, x_client_id))


@app.post("/api/posts")
async def create_post(body: PostIn, x_bb_api_key: str | None = Header(None), x_client_id: str | None = Header(None)):
    try:
        return await queue.draft(workspace(x_bb_api_key, x_client_id), body.platform, body.text, body.reason,
                           body.title, body.subreddit, source="user")
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


@app.post("/api/posts/{post_id}/approve")
async def approve_post(post_id: str, body: ApproveIn, x_bb_api_key: str | None = Header(None),
                       x_client_id: str | None = Header(None)):
    ws = workspace(x_bb_api_key, x_client_id)
    try:
        post = await queue.get(ws, post_id)
    except KeyError:
        raise HTTPException(404, "post not found") from None
    if post["status"] in ("published", "rejected"):
        raise HTTPException(409, f"post is already {post['status']}")
    if body.text:
        post = await queue.update(ws, post_id, text=body.text.strip(), status=post["status"], note="edited")
    key = bb_or_400(x_bb_api_key)
    post = await queue.update(ws, post_id, status="approved", note="approved on phone")
    try:
        lb = await pool.get_or_start(key)
        async with lb.lock:
            result = await publish(lb, post, body.auto_submit)
    except BrowserError as e:
        raise HTTPException(502, str(e)) from None
    post = await queue.update(ws, post_id, status=result["status"], note=result["note"])
    return {"post": post, "live_url": lb.live_url, **result}


@app.post("/api/posts/{post_id}/reject")
async def reject_post(post_id: str, x_bb_api_key: str | None = Header(None), x_client_id: str | None = Header(None)):
    try:
        return await queue.update(workspace(x_bb_api_key, x_client_id), post_id, status="rejected", note="rejected")
    except KeyError:
        raise HTTPException(404, "post not found") from None


@app.post("/api/posts/{post_id}/published")
async def mark_published(post_id: str, x_bb_api_key: str | None = Header(None), x_client_id: str | None = Header(None)):
    try:
        return await queue.update(workspace(x_bb_api_key, x_client_id), post_id, status="published",
                            note="confirmed by user")
    except KeyError:
        raise HTTPException(404, "post not found") from None


# ------------------------------------------------------------------ history
@app.get("/api/history/threads")
async def history_threads(x_bb_api_key: str | None = Header(None), x_client_id: str | None = Header(None)):
    return await pool.store.list_threads(workspace(x_bb_api_key, x_client_id))


@app.get("/api/history/threads/{thread_id}")
async def history_thread(thread_id: str, x_bb_api_key: str | None = Header(None),
                         x_client_id: str | None = Header(None)):
    return await pool.store.get_thread(workspace(x_bb_api_key, x_client_id), thread_id)


@app.delete("/api/history/threads/{thread_id}")
async def delete_thread(thread_id: str, x_bb_api_key: str | None = Header(None),
                        x_client_id: str | None = Header(None)):
    ws = workspace(x_bb_api_key, x_client_id)
    try:  # also forget the agent's working memory for this thread
        await agent.checkpointer.adelete_thread(f"{ws}:{thread_id}")
    except NotImplementedError:
        pass
    return {"deleted": await pool.store.delete_thread(ws, thread_id)}


@app.get("/api/history/reports")
async def history_reports(x_bb_api_key: str | None = Header(None), x_client_id: str | None = Header(None)):
    return await pool.store.list_reports(workspace(x_bb_api_key, x_client_id))


@app.get("/api/history/reports/{report_id}")
async def history_report(report_id: str, x_bb_api_key: str | None = Header(None),
                         x_client_id: str | None = Header(None)):
    r = await pool.store.get_report(workspace(x_bb_api_key, x_client_id), report_id)
    if r is None:
        raise HTTPException(404, "report not found")
    return {**r, "report_id": report_id}


# ------------------------------------------------------------------ uploaded files
@app.get("/api/files")
def list_files(x_bb_api_key: str | None = Header(None), x_client_id: str | None = Header(None)):
    return files.list(workspace(x_bb_api_key, x_client_id))


@app.post("/api/files")
async def upload(file: UploadFile = File(...), x_bb_api_key: str | None = Header(None),
                 x_client_id: str | None = Header(None)):
    try:
        return files.put(workspace(x_bb_api_key, x_client_id), file.filename or "upload",
                         await file.read(), file.content_type or "")
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


@app.delete("/api/files/{name}")
def delete_file(name: str, x_bb_api_key: str | None = Header(None), x_client_id: str | None = Header(None)):
    return {"deleted": files.delete(workspace(x_bb_api_key, x_client_id), name)}


# ------------------------------------------------------------------ data fixing
@app.post("/api/data/check")
async def data_check(file: UploadFile = File(...), default_country_code: str = Form("")):
    raw = await file.read()
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(400, "CSV larger than 5 MB")
    try:
        columns, rows = datafix.parse_csv(raw.decode("utf-8", "replace"))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"Could not read CSV: {e}") from None
    if not columns:
        raise HTTPException(400, "CSV has no header row")
    report = datafix.check(columns, rows, default_country_code.strip().lstrip("+"))
    token = uuid.uuid4().hex[:12]
    if len(datasets) > 50:
        datasets.pop(next(iter(datasets)))
    datasets[token] = {"name": file.filename, "columns": columns, "rows": rows, "issues": report["issues"]}
    return {"token": token, "file": file.filename, **report, "preview": rows[:20]}


class ApplyIn(BaseModel):
    token: str
    accepted: list[str]


@app.post("/api/data/apply", response_class=PlainTextResponse)
def data_apply(body: ApplyIn):
    ds = datasets.get(body.token)
    if not ds:
        raise HTTPException(404, "dataset expired; upload it again")
    return datafix.apply(ds["columns"], ds["rows"], ds["issues"], set(body.accepted))


if WEB_DIR.exists():
    app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
