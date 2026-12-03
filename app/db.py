"""History storage: Postgres when DATABASE_URL is set, in-memory otherwise.

What is saved, per workspace (SHA-256 fingerprint of the user's Browserbase
key, or of the device id when there is no key):

* chat history      - every message the user and agent exchanged, by thread
* insight reports   - each product analysis that was run
* posts             - the approval queue and each post's status history
* browser contexts  - fingerprint -> Browserbase context id (keeps sign-ins)

The LangGraph checkpointer (the agent's working memory) lives in the same
database through langgraph-checkpoint-postgres; see make_checkpointer().

API keys are never written here: only their fingerprints are.
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from typing import Any

log = logging.getLogger("brand_pulse.db")

SCHEMA = """
create table if not exists bp_contexts (
  workspace text primary key,
  context_id text not null,
  updated_at timestamptz not null default now()
);
create table if not exists bp_messages (
  id bigserial primary key,
  workspace text not null,
  thread_id text not null,
  role text not null check (role in ('user', 'agent')),
  text text not null,
  steps jsonb not null default '[]',
  mode text,
  created_at timestamptz not null default now()
);
create index if not exists bp_messages_thread on bp_messages (workspace, thread_id, id);
create table if not exists bp_reports (
  id text primary key,
  workspace text not null,
  product text not null,
  competitors jsonb not null default '[]',
  days int not null,
  totals jsonb not null,
  report jsonb not null,
  created_at timestamptz not null default now()
);
create index if not exists bp_reports_ws on bp_reports (workspace, created_at desc);
create table if not exists bp_posts (
  id text primary key,
  workspace text not null,
  data jsonb not null,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create index if not exists bp_posts_ws on bp_posts (workspace, created_at desc);
create table if not exists bp_users (
  id text primary key,
  username text not null unique,
  password_hash text not null,
  created_at timestamptz not null default now()
);
create table if not exists bp_sessions (
  token_hash text primary key,
  user_id text not null references bp_users(id) on delete cascade,
  expires_at timestamptz not null,
  created_at timestamptz not null default now()
);
create table if not exists bp_credentials (
  user_id text primary key references bp_users(id) on delete cascade,
  data bytea not null,
  updated_at timestamptz not null default now()
);
"""


def _title(text: str) -> str:
    t = " ".join(text.split())
    return t[:60] + ("…" if len(t) > 60 else "")


class MemoryStore:
    """Same interface, kept in process memory (tests, or when no DB is configured)."""

    kind = "memory"

    def __init__(self):
        self.contexts: dict[str, str] = {}
        self.messages: list[dict] = []
        self.reports: list[dict] = []
        self.posts: dict[str, dict] = {}
        self.users: dict[str, dict] = {}       # id -> {id, username, password_hash}
        self.sessions: dict[str, tuple] = {}   # token_hash -> (user_id, expires_at)
        self.creds: dict[str, bytes] = {}      # user_id -> encrypted blob

    async def close(self):
        pass

    # accounts
    async def create_user(self, username: str, password_hash: str) -> dict:
        if any(u["username"].lower() == username.lower() for u in self.users.values()):
            raise ValueError("username already taken")
        u = {"id": uuid.uuid4().hex[:16], "username": username, "password_hash": password_hash}
        self.users[u["id"]] = u
        return dict(u)

    async def get_user_by_name(self, username: str) -> dict | None:
        return next((dict(u) for u in self.users.values() if u["username"].lower() == username.lower()), None)

    async def set_password(self, user_id: str, password_hash: str) -> None:
        self.users[user_id]["password_hash"] = password_hash

    async def add_session(self, token_hash: str, user_id: str, expires_at: float) -> None:
        self.sessions[token_hash] = (user_id, expires_at)

    async def session_user(self, token_hash: str) -> dict | None:
        row = self.sessions.get(token_hash)
        if not row or row[1] < time.time():
            return None
        u = self.users.get(row[0])
        return {"id": u["id"], "username": u["username"]} if u else None

    async def delete_session(self, token_hash: str) -> None:
        self.sessions.pop(token_hash, None)

    async def get_creds(self, user_id: str) -> bytes | None:
        return self.creds.get(user_id)

    async def set_creds(self, user_id: str, blob: bytes) -> None:
        self.creds[user_id] = blob

    # contexts
    async def get_context(self, ws: str) -> str | None:
        return self.contexts.get(ws)

    async def set_context(self, ws: str, context_id: str) -> None:
        self.contexts[ws] = context_id

    # chat history
    async def add_message(self, ws, thread_id, role, text, steps=None, mode=None) -> None:
        self.messages.append({"workspace": ws, "thread_id": thread_id, "role": role, "text": text,
                              "steps": steps or [], "mode": mode, "created_at": time.time()})

    async def list_threads(self, ws: str, limit: int = 30) -> list[dict]:
        threads: dict[str, dict] = {}
        for m in self.messages:
            if m["workspace"] != ws:
                continue
            t = threads.setdefault(m["thread_id"], {"thread_id": m["thread_id"], "title": _title(m["text"]),
                                                     "messages": 0, "started_at": m["created_at"]})
            t["messages"] += 1
            t["updated_at"] = m["created_at"]
        return sorted(threads.values(), key=lambda t: t["updated_at"], reverse=True)[:limit]

    async def get_thread(self, ws: str, thread_id: str) -> list[dict]:
        return [{k: m[k] for k in ("role", "text", "steps", "mode", "created_at")}
                for m in self.messages if m["workspace"] == ws and m["thread_id"] == thread_id]

    async def delete_thread(self, ws: str, thread_id: str) -> int:
        before = len(self.messages)
        self.messages = [m for m in self.messages if not (m["workspace"] == ws and m["thread_id"] == thread_id)]
        return before - len(self.messages)

    # reports
    async def add_report(self, ws: str, report: dict, competitors: list[str]) -> str:
        rid = uuid.uuid4().hex[:12]
        self.reports.append({"id": rid, "workspace": ws, "product": report["product"], "competitors": competitors,
                             "days": report["days"], "totals": report["totals"], "report": report,
                             "created_at": time.time()})
        return rid

    async def list_reports(self, ws: str, limit: int = 30) -> list[dict]:
        rows = [r for r in self.reports if r["workspace"] == ws][::-1][:limit]
        return [{k: r[k] for k in ("id", "product", "competitors", "days", "totals", "created_at")} for r in rows]

    async def get_report(self, ws: str, rid: str) -> dict | None:
        return next((r["report"] for r in self.reports if r["workspace"] == ws and r["id"] == rid), None)

    # posts
    async def save_post(self, post: dict) -> None:
        self.posts[post["id"]] = json.loads(json.dumps(post))

    async def get_post(self, ws: str, post_id: str) -> dict | None:
        p = self.posts.get(post_id)
        return json.loads(json.dumps(p)) if p and p["workspace"] == ws else None

    async def list_posts(self, ws: str) -> list[dict]:
        return sorted((p for p in self.posts.values() if p["workspace"] == ws),
                      key=lambda p: p["created"], reverse=True)


class PgStore(MemoryStore):
    kind = "postgres"

    def __init__(self, pool):
        self.pool = pool

    @classmethod
    async def connect(cls, url: str) -> "PgStore":
        from psycopg.rows import dict_row
        from psycopg_pool import AsyncConnectionPool

        import psycopg

        probe = await psycopg.AsyncConnection.connect(url, connect_timeout=10)  # fail fast, no pool retries
        await probe.close()
        pool = AsyncConnectionPool(url, min_size=1, max_size=int(os.getenv("DB_POOL_MAX", "5")), open=False,
                                   kwargs={"autocommit": True, "prepare_threshold": None, "row_factory": dict_row,
                                           "connect_timeout": 15})
        await pool.open(wait=True, timeout=30)
        store = cls(pool)
        async with pool.connection() as c:
            await c.execute(SCHEMA)
        return store

    async def close(self):
        await self.pool.close()

    async def _all(self, sql: str, *args) -> list[dict]:
        async with self.pool.connection() as c:
            return await (await c.execute(sql, args)).fetchall()

    async def _one(self, sql: str, *args) -> dict | None:
        rows = await self._all(sql, *args)
        return rows[0] if rows else None

    async def _exec(self, sql: str, *args) -> int:
        async with self.pool.connection() as c:
            return (await c.execute(sql, args)).rowcount

    # accounts
    async def create_user(self, username, password_hash):
        import psycopg

        uid = uuid.uuid4().hex[:16]
        if await self._one("select 1 from bp_users where lower(username) = lower(%s)", username):
            raise ValueError("username already taken")
        try:
            await self._exec("insert into bp_users (id, username, password_hash) values (%s, %s, %s)",
                             uid, username, password_hash)
        except psycopg.errors.UniqueViolation:
            raise ValueError("username already taken") from None
        return {"id": uid, "username": username, "password_hash": password_hash}

    async def get_user_by_name(self, username):
        return await self._one("select id, username, password_hash from bp_users where lower(username) = lower(%s)",
                               username)

    async def set_password(self, user_id, password_hash):
        await self._exec("update bp_users set password_hash = %s where id = %s", password_hash, user_id)

    async def add_session(self, token_hash, user_id, expires_at):
        await self._exec("""insert into bp_sessions (token_hash, user_id, expires_at) values (%s, %s, to_timestamp(%s));
                            """, token_hash, user_id, expires_at)
        await self._exec("delete from bp_sessions where expires_at < now()")

    async def session_user(self, token_hash):
        return await self._one("""select u.id, u.username from bp_sessions s join bp_users u on u.id = s.user_id
                                  where s.token_hash = %s and s.expires_at > now()""", token_hash)

    async def delete_session(self, token_hash):
        await self._exec("delete from bp_sessions where token_hash = %s", token_hash)

    async def get_creds(self, user_id):
        row = await self._one("select data from bp_credentials where user_id = %s", user_id)
        return bytes(row["data"]) if row else None

    async def set_creds(self, user_id, blob):
        await self._exec("""insert into bp_credentials (user_id, data) values (%s, %s)
                            on conflict (user_id) do update set data = excluded.data, updated_at = now()""",
                         user_id, blob)

    # contexts
    async def get_context(self, ws):
        row = await self._one("select context_id from bp_contexts where workspace = %s", ws)
        return row["context_id"] if row else None

    async def set_context(self, ws, context_id):
        await self._exec("""insert into bp_contexts (workspace, context_id) values (%s, %s)
                            on conflict (workspace) do update set context_id = excluded.context_id, updated_at = now()""",
                         ws, context_id)

    # chat history
    async def add_message(self, ws, thread_id, role, text, steps=None, mode=None):
        from psycopg.types.json import Jsonb

        await self._exec("insert into bp_messages (workspace, thread_id, role, text, steps, mode) values (%s,%s,%s,%s,%s,%s)",
                         ws, thread_id, role, text, Jsonb(steps or []), mode)

    async def list_threads(self, ws, limit=30):
        rows = await self._all("""
            select thread_id, count(*) as messages, min(created_at) as started_at, max(created_at) as updated_at,
                   (array_agg(text order by id) filter (where role = 'user'))[1] as first_user
            from bp_messages where workspace = %s group by thread_id order by max(created_at) desc limit %s""",
            ws, limit)
        return [{"thread_id": r["thread_id"], "title": _title(r["first_user"] or "(no message)"),
                 "messages": r["messages"], "started_at": r["started_at"].timestamp(),
                 "updated_at": r["updated_at"].timestamp()} for r in rows]

    async def get_thread(self, ws, thread_id):
        rows = await self._all("""select role, text, steps, mode, created_at from bp_messages
                                  where workspace = %s and thread_id = %s order by id""", ws, thread_id)
        return [{**r, "created_at": r["created_at"].timestamp()} for r in rows]

    async def delete_thread(self, ws, thread_id):
        return await self._exec("delete from bp_messages where workspace = %s and thread_id = %s", ws, thread_id)

    # reports
    async def add_report(self, ws, report, competitors):
        from psycopg.types.json import Jsonb

        rid = uuid.uuid4().hex[:12]
        await self._exec("""insert into bp_reports (id, workspace, product, competitors, days, totals, report)
                            values (%s,%s,%s,%s,%s,%s,%s)""",
                         rid, ws, report["product"], Jsonb(competitors), report["days"],
                         Jsonb(report["totals"]), Jsonb(report))
        return rid

    async def list_reports(self, ws, limit=30):
        rows = await self._all("""select id, product, competitors, days, totals, created_at from bp_reports
                                  where workspace = %s order by created_at desc limit %s""", ws, limit)
        return [{**r, "created_at": r["created_at"].timestamp()} for r in rows]

    async def get_report(self, ws, rid):
        row = await self._one("select report from bp_reports where workspace = %s and id = %s", ws, rid)
        return row["report"] if row else None

    # posts
    async def save_post(self, post):
        from psycopg.types.json import Jsonb

        await self._exec("""insert into bp_posts (id, workspace, data) values (%s, %s, %s)
                            on conflict (id) do update set data = excluded.data, updated_at = now()""",
                         post["id"], post["workspace"], Jsonb(post))

    async def get_post(self, ws, post_id):
        row = await self._one("select data from bp_posts where workspace = %s and id = %s", ws, post_id)
        return row["data"] if row else None

    async def list_posts(self, ws):
        return [r["data"] for r in await self._all(
            "select data from bp_posts where workspace = %s order by created_at desc limit 100", ws)]


async def open_store(url: str | None = None) -> tuple[Any, str | None]:
    """Return (store, problem). Falls back to memory if the DB is unreachable,
    so a sleeping free-tier database never takes the whole app down."""
    url = url if url is not None else os.getenv("DATABASE_URL", "")
    if not url:
        return MemoryStore(), None
    try:
        return await PgStore.connect(url), None
    except Exception as e:  # noqa: BLE001
        msg = f"{type(e).__name__}: {str(e)[:200]}"
        log.warning("database unavailable, using memory: %s", msg)
        return MemoryStore(), msg


async def make_checkpointer(store):
    """Agent working memory: Postgres when available, else in-process."""
    if isinstance(store, PgStore):
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

        saver = AsyncPostgresSaver(store.pool)
        await saver.setup()
        return saver
    from langgraph.checkpoint.memory import InMemorySaver

    return InMemorySaver()
