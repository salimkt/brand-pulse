"""Runs the history store and the LangGraph checkpointer against real Postgres.

Uses TEST_DATABASE_URL if set, else an embedded server from `pgserver` if it is
installed; otherwise the module is skipped (CI uses a Postgres service)."""

import asyncio
import os

import pytest

from app import db


def _url():
    if os.getenv("TEST_DATABASE_URL"):
        return os.environ["TEST_DATABASE_URL"]
    pgserver = pytest.importorskip("pgserver")
    import tempfile
    return pgserver.get_server(tempfile.mkdtemp(prefix="bp-pg-"), cleanup_mode="stop").get_uri()


@pytest.fixture(scope="module")
def url():
    return _url()


def test_pg_store_roundtrip(url):
    async def go():
        store, problem = await db.open_store(url)
        assert problem is None and store.kind == "postgres"
        ws = "ws-" + os.urandom(4).hex()
        try:
            await store.set_context(ws, "ctx1")
            await store.set_context(ws, "ctx2")
            assert await store.get_context(ws) == "ctx2"

            await store.add_message(ws, "t1", "user", "find jobs in Dubai")
            await store.add_message(ws, "t1", "agent", "Here are 5", [{"tool": "web_search", "args": {"q": "x"}}], "llm")
            await store.add_message(ws, "t2", "user", "news about Figma")
            threads = await store.list_threads(ws)
            assert [t["thread_id"] for t in threads] == ["t2", "t1"]
            assert threads[1]["title"] == "find jobs in Dubai" and threads[1]["messages"] == 2
            msgs = await store.get_thread(ws, "t1")
            assert msgs[1]["steps"][0]["tool"] == "web_search"
            assert await store.delete_thread(ws, "t1") == 2

            rid = await store.add_report(ws, {"product": "Figma", "days": 30, "totals": {"mentions": 3}}, ["Canva"])
            assert (await store.list_reports(ws))[0]["competitors"] == ["Canva"]
            assert (await store.get_report(ws, rid))["product"] == "Figma"
            assert await store.get_report("other", rid) is None

            post = {"id": "p" + os.urandom(3).hex(), "workspace": ws, "status": "pending", "created": 1, "history": []}
            await store.save_post(post)
            post["status"] = "rejected"
            await store.save_post(post)
            assert (await store.get_post(ws, post["id"]))["status"] == "rejected"
            assert await store.get_post("other", post["id"]) is None
        finally:
            await store.close()

    asyncio.run(go())


def test_agent_memory_survives_restart(url):
    """The checkpointer is in Postgres: a new process sees the conversation."""
    from langchain_core.messages import AIMessage
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

    from app.agent import Agent
    from app.posts import PostQueue
    from tests.test_core import FakePool

    class Scripted(GenericFakeChatModel):
        def bind_tools(self, tools, **kw):
            return self

    thread = "t-" + os.urandom(4).hex()

    async def session(reply):
        store, _ = await db.open_store(url)
        try:
            agent = Agent(FakePool(), PostQueue(store), store=store, checkpointer=await db.make_checkpointer(store))
            llm = Scripted(messages=iter([AIMessage(reply)]))
            await agent.chat(thread, "hi " + reply, llm, "bb_test")
            graph_state = await agent.checkpointer.aget_tuple(
                {"configurable": {"thread_id": f"{__import__('app.browser', fromlist=['x']).fingerprint('bb_test')}:{thread}",
                                  "checkpoint_ns": ""}})
            return len(graph_state.checkpoint["channel_values"]["messages"])
        finally:
            await store.close()

    assert asyncio.run(session("one")) == 2
    assert asyncio.run(session("two")) == 4  # previous turn was loaded from Postgres


def test_pg_accounts_sessions_and_vault(url):
    import time
    from app import auth

    async def go():
        store, _ = await db.open_store(url)
        try:
            name = "u" + os.urandom(3).hex()
            u = await store.create_user(name, auth.hash_password("pw123456"))
            with pytest.raises(ValueError):
                await store.create_user(name.upper(), "x")
            assert (await store.get_user_by_name(name.upper()))["id"] == u["id"]
            tok, th, exp = auth.new_token()
            await store.add_session(th, u["id"], exp)
            assert (await store.session_user(th))["username"] == name
            await store.add_session("expired", u["id"], time.time() - 10)
            assert await store.session_user("expired") is None
            await store.set_creds(u["id"], b"blob1")
            await store.set_creds(u["id"], b"blob2")
            assert await store.get_creds(u["id"]) == b"blob2"
            await store.delete_session(th)
            assert await store.session_user(th) is None
        finally:
            await store.close()

    asyncio.run(go())
