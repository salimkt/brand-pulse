"""FastAPI backend.

Who is calling, and with which keys, is resolved once per request (``caller``):

  Authorization: Bearer <token>   signed-in account -> its encrypted saved keys
  X-BB-API-Key                    Browserbase key (overrides the saved one)
  X-LLM-API-Key                   Gemini / Claude key (overrides the saved one)
  X-Backup-API-Key                free backup model key (Groq / OpenRouter / Cerebras)
  X-Reddit-Credentials            optional Reddit app "id:secret"
  X-Client-Id                     random device id; scopes history when signed out

History is scoped to the account when signed in, else to the Browserbase key
fingerprint, else to the device id.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import auth, datafix, db
from .agent import Agent, product_report
from .browser import BrowserError, BrowserPool, fingerprint, resolve_key
from .files import FileStore
from .llm import (BACKUP_PROVIDERS, DEFAULT_MODELS, PROVIDERS, LLMChoice, MissingAPIKey, describe_error,
                  list_models, make_llm)
from .posts import PLATFORMS, PostQueue, publish

log = logging.getLogger("brand_pulse")
WEB_DIR = Path(__file__).resolve().parent.parent / "web"

pool = BrowserPool()
queue = PostQueue()
files = FileStore()
agent = Agent(pool, queue, files)
datasets: dict[str, dict] = {}
storage = {"kind": "memory", "problem": None}


def store():
    return pool.store


async def attach_store(st, problem=None):
    """Point every component at one history store (+ matching checkpointer)."""
    pool.store = queue.store = agent.store = st
    agent.checkpointer = await db.make_checkpointer(st)
    storage.update(kind=st.kind, problem=problem)


async def reconnect_loop(every: int = 60):
    """A free-tier database may be asleep at boot: keep trying, then switch over."""
    while storage["problem"]:
        await asyncio.sleep(every)
        st, problem = await db.open_store()
        if not problem:
            await attach_store(st)
            log.info("history database connected")


@asynccontextmanager
async def lifespan(_app):
    st, problem = await db.open_store()
    await attach_store(st, problem)
    task = asyncio.create_task(reconnect_loop()) if problem else None
    yield
    if task:
        task.cancel()
    await pool.store.close()


app = FastAPI(title="Brand Pulse API", version="0.3.0", lifespan=lifespan,
              description="Mobile browser agent: accounts, remote browser, resilient LLM agent, analytics, "
                          "approvals, data fixes, history.")
app.add_middleware(CORSMiddleware,
                   allow_origins=[o.strip() for o in os.getenv("CORS_ORIGINS", "*").split(",") if o.strip()],
                   allow_methods=["*"], allow_headers=["*"])


# ------------------------------------------------------------------ who is calling
@dataclass
class Caller:
    user: dict | None = None
    saved: dict = field(default_factory=dict)
    bb_key: str | None = None
    llm_key: str | None = None
    backup_key: str | None = None
    reddit: str | None = None
    client_id: str | None = None

    @property
    def workspace(self) -> str:
        if self.user:
            return "user:" + self.user["id"]
        if self.bb_key:
            return fingerprint(self.bb_key)
        if self.client_id:
            return "client:" + fingerprint(self.client_id)
        raise HTTPException(400, "Sign in, or send X-BB-API-Key / X-Client-Id")

    def browser_key(self) -> str:
        try:
            return resolve_key(self.bb_key)
        except BrowserError as e:
            raise HTTPException(400, str(e)) from None


def _bearer(request: Request) -> str | None:
    h = request.headers.get("authorization", "")
    return h[7:].strip() if h.lower().startswith("bearer ") else None


async def caller(request: Request) -> Caller:
    h = request.headers
    user, saved = None, {}
    tok = _bearer(request)
    if tok:
        user = await store().session_user(auth.token_hash(tok))
        if not user:
            raise HTTPException(401, "Session expired - please sign in again")
        try:
            saved = auth.decrypt_creds(await store().get_creds(user["id"]))
        except Exception as e:  # noqa: BLE001 - e.g. APP_SECRET rotated
            log.warning("could not decrypt saved credentials: %s", type(e).__name__)
            saved = {}
    return Caller(user=user, saved=saved,
                  bb_key=h.get("x-bb-api-key") or saved.get("bb_key"),
                  llm_key=h.get("x-llm-api-key") or saved.get("llm_key"),
                  backup_key=h.get("x-backup-api-key") or saved.get("backup_key"),
                  reddit=h.get("x-reddit-credentials") or saved.get("reddit_creds"),
                  client_id=h.get("x-client-id"))


async def signed_in(c: Caller = Depends(caller)) -> Caller:
    if not c.user:
        raise HTTPException(401, "Sign in first")
    return c


# ------------------------------------------------------------------ meta
@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/config")
def config():
    return {"providers": PROVIDERS, "backup_providers": list(BACKUP_PROVIDERS), "default_models": DEFAULT_MODELS,
            "platforms": PLATFORMS, "server_browser_key": bool(os.getenv("BROWSERBASE_API_KEY")),
            "history": storage["kind"], "history_problem": storage["problem"],
            "accounts": storage["kind"] == "postgres" or os.getenv("ALLOW_MEMORY_ACCOUNTS") == "1",
            "signup": os.getenv("ALLOW_SIGNUP", "1") == "1", "vault": auth.vault_enabled()}


# ------------------------------------------------------------------ accounts
class Credentials(BaseModel):
    username: str = Field(min_length=1, max_length=40)
    password: str = Field(min_length=1, max_length=200)


async def _issue(user: dict) -> dict:
    tok, th, exp = auth.new_token()
    await store().add_session(th, user["id"], exp)
    return {"token": tok, "user": {"id": user["id"], "username": user["username"]}, "expires_at": exp}


def _accounts_available():
    if not config()["accounts"]:
        raise HTTPException(503, "Accounts need the database, which is unavailable right now")


@app.post("/api/auth/register")
async def register(body: Credentials):
    _accounts_available()
    if os.getenv("ALLOW_SIGNUP", "1") != "1":
        raise HTTPException(403, "Sign-up is closed on this server")
    try:
        auth.validate_new_account(body.username, body.password)
        user = await store().create_user(body.username, auth.hash_password(body.password))
    except (auth.AuthError, ValueError) as e:
        raise HTTPException(400, str(e)) from None
    return await _issue(user)


@app.post("/api/auth/login")
async def login(body: Credentials):
    _accounts_available()
    user = await store().get_user_by_name(body.username)
    if not user or not auth.verify_password(body.password, user["password_hash"]):
        await asyncio.sleep(0.5)  # blunt online guessing a little
        raise HTTPException(401, "Wrong username or password")
    return await _issue(user)


@app.post("/api/auth/logout")
async def logout(request: Request):
    tok = _bearer(request)
    if tok:
        await store().delete_session(auth.token_hash(tok))
    return {"ok": True}


@app.get("/api/auth/me")
async def me(c: Caller = Depends(signed_in)):
    return {"user": c.user, "credentials": auth.public_view(c.saved), "vault": auth.vault_enabled()}


class CredsIn(BaseModel):
    bb_key: str | None = None
    llm_key: str | None = None
    backup_key: str | None = None
    reddit_creds: str | None = None
    provider: str | None = None
    model: str | None = None
    backup_provider: str | None = None
    backup_model: str | None = None
    profile: str | None = Field(None, max_length=6000)


@app.put("/api/credentials")
async def save_credentials(body: CredsIn, c: Caller = Depends(signed_in)):
    """Save keys/preferences for this account. Omitted = unchanged, "" = remove."""
    merged = auth.merge_update(c.saved, {k: (v.strip() if isinstance(v, str) else v)
                                         for k, v in body.model_dump().items()})
    try:
        await store().set_creds(c.user["id"], auth.encrypt_creds(merged))
    except auth.AuthError as e:
        raise HTTPException(503, str(e)) from None
    return {"credentials": auth.public_view(merged)}


# ------------------------------------------------------------------ models
@app.get("/api/models")
async def models(provider: str, c: Caller = Depends(caller)):
    """Models the caller's key can use. Backup providers use the backup key."""
    key = c.backup_key if provider in BACKUP_PROVIDERS else c.llm_key
    if provider == "offline":
        return {"provider": provider, "models": []}
    if not key:
        raise HTTPException(400, f"Add a {provider} API key first")
    try:
        return {"provider": provider, "default": DEFAULT_MODELS.get(provider), "models": await list_models(provider, key)}
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"Could not list {provider} models: {describe_error(e)}") from None


# ------------------------------------------------------------------ remote browser
@app.post("/api/browser/start")
async def browser_start(c: Caller = Depends(caller)):
    try:
        lb = await pool.get_or_start(c.browser_key())
    except BrowserError as e:
        raise HTTPException(502, str(e)) from None
    return {"session_id": lb.session_id, "live_url": lb.live_url, "url": lb.page.url}


@app.get("/api/browser")
async def browser_status(c: Caller = Depends(caller)):
    lb = pool.current(c.browser_key())
    return {"running": bool(lb), "live_url": lb.live_url if lb else None, "url": lb.page.url if lb else None}


@app.post("/api/browser/stop")
async def browser_stop(c: Caller = Depends(caller)):
    return {"stopped": await pool.stop(c.browser_key())}


# ------------------------------------------------------------------ agent chat
class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    thread_id: str = "main"
    provider: str | None = None
    model: str | None = None
    backup_provider: str | None = None
    backup_model: str | None = None
    profile: str | None = Field(None, max_length=6000)


@app.post("/api/chat")
async def chat(body: ChatIn, c: Caller = Depends(caller)):
    provider = body.provider or c.saved.get("provider") or "gemini"
    model = body.model or (c.saved.get("model") if provider == c.saved.get("provider") else None)
    bprov = body.backup_provider or c.saved.get("backup_provider")
    bmodel = body.backup_model or (c.saved.get("backup_model") if bprov == c.saved.get("backup_provider") else None)
    try:
        llm = make_llm(LLMChoice(provider, model or None), c.llm_key,
                       LLMChoice(bprov, bmodel or None) if bprov in BACKUP_PROVIDERS else None, c.backup_key)
    except (MissingAPIKey, ValueError) as e:
        raise HTTPException(400, str(e)) from None
    bb = c.bb_key or os.getenv("BROWSERBASE_API_KEY") or None
    ws = c.workspace
    profile = body.profile if body.profile is not None else c.saved.get("profile", "")
    try:
        out = await agent.chat(body.thread_id, body.message, llm, bb, profile, workspace=ws)
    except Exception as e:  # noqa: BLE001 - every model in the chain failed
        tried = ", ".join(llm.labels) if llm else provider
        hint = "" if c.backup_key else " Add a free backup model (Groq/OpenRouter/Cerebras) in Settings."
        raise HTTPException(502, f"All models failed ({tried}): {describe_error(e)}.{hint}") from None
    lb = pool.current(bb) if bb else None
    out["browser"] = {"running": bool(lb), "live_url": lb.live_url if lb else None}
    return out


# ------------------------------------------------------------------ insights
class InsightsIn(BaseModel):
    product: str = Field(min_length=2, max_length=80)
    competitors: list[str] = []
    days: int = Field(30, ge=1, le=90)


@app.post("/api/insights")
async def insights(body: InsightsIn, c: Caller = Depends(caller)):
    comps = [x.strip() for x in body.competitors if x.strip()]
    report = await product_report(body.product.strip(), comps, body.days, c.reddit)
    if c.user or c.bb_key or c.client_id:
        report["report_id"] = await store().add_report(c.workspace, report, comps)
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
async def list_posts(c: Caller = Depends(caller)):
    return await queue.list(c.workspace)


@app.post("/api/posts")
async def create_post(body: PostIn, c: Caller = Depends(caller)):
    try:
        return await queue.draft(c.workspace, body.platform, body.text, body.reason, body.title, body.subreddit,
                                 source="user")
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


@app.post("/api/posts/{post_id}/approve")
async def approve_post(post_id: str, body: ApproveIn, c: Caller = Depends(caller)):
    ws = c.workspace
    try:
        post = await queue.get(ws, post_id)
    except KeyError:
        raise HTTPException(404, "post not found") from None
    if post["status"] in ("published", "rejected"):
        raise HTTPException(409, f"post is already {post['status']}")
    if body.text:
        post = await queue.update(ws, post_id, text=body.text.strip(), status=post["status"], note="edited")
    key = c.browser_key()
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
async def reject_post(post_id: str, c: Caller = Depends(caller)):
    try:
        return await queue.update(c.workspace, post_id, status="rejected", note="rejected")
    except KeyError:
        raise HTTPException(404, "post not found") from None


@app.post("/api/posts/{post_id}/published")
async def mark_published(post_id: str, c: Caller = Depends(caller)):
    try:
        return await queue.update(c.workspace, post_id, status="published", note="confirmed by user")
    except KeyError:
        raise HTTPException(404, "post not found") from None


# ------------------------------------------------------------------ history
@app.get("/api/history/threads")
async def history_threads(c: Caller = Depends(caller)):
    return await store().list_threads(c.workspace)


@app.get("/api/history/threads/{thread_id}")
async def history_thread(thread_id: str, c: Caller = Depends(caller)):
    return await store().get_thread(c.workspace, thread_id)


@app.delete("/api/history/threads/{thread_id}")
async def delete_thread(thread_id: str, c: Caller = Depends(caller)):
    ws = c.workspace
    try:  # also forget the agent's working memory for this thread
        await agent.checkpointer.adelete_thread(f"{ws}:{thread_id}")
    except NotImplementedError:
        pass
    return {"deleted": await store().delete_thread(ws, thread_id)}


@app.get("/api/history/reports")
async def history_reports(c: Caller = Depends(caller)):
    return await store().list_reports(c.workspace)


@app.get("/api/history/reports/{report_id}")
async def history_report(report_id: str, c: Caller = Depends(caller)):
    r = await store().get_report(c.workspace, report_id)
    if r is None:
        raise HTTPException(404, "report not found")
    return {**r, "report_id": report_id}


# ------------------------------------------------------------------ uploaded files
@app.get("/api/files")
def list_files(c: Caller = Depends(caller)):
    return files.list(c.workspace)


@app.post("/api/files")
async def upload(file: UploadFile = File(...), c: Caller = Depends(caller)):
    try:
        return files.put(c.workspace, file.filename or "upload", await file.read(), file.content_type or "")
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


@app.delete("/api/files/{name}")
def delete_file(name: str, c: Caller = Depends(caller)):
    return {"deleted": files.delete(c.workspace, name)}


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
