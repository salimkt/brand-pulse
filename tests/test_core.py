import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from langchain_core.messages import AIMessage
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

from app import analytics, datafix, sources
from app.agent import Agent, run_offline, make_tools
from app.browser import BrowserPool, fingerprint, resolve_key, BrowserError
from app.files import FileStore, extract_text
from app.posts import PostQueue, compose_url

ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 3, tzinfo=timezone.utc)


def m(source, title, text="", days_ago=1, eng=0):
    return {"source": source, "title": title, "url": f"https://e.x/{title[:8]}", "text": text,
            "published": (NOW - timedelta(days=days_ago)).isoformat(), "engagement": eng, "author": ""}


# ---------------------------------------------------------------- analytics
def test_sentiment_lexicon_and_negation():
    assert analytics.sentiment("I love it, great and fast") > 0.5
    assert analytics.sentiment("buggy, slow and expensive") < -0.5
    assert analytics.sentiment("not bad at all") > 0


def test_brand_match_is_case_sensitive_for_capitalised_terms():
    assert not sources.mentions_term("Notion", "the notion that this works")
    assert sources.mentions_term("Notion", "we moved to Notion last year")
    assert sources.mentions_term("hubspot", "HubSpot CRM is fine")


def test_report_gaps_and_focus_sentiment():
    rows = [m("news", "Acme launches v2", days_ago=2),
            m("hackernews", "Acme is broken and slow, refund please", days_ago=1, eng=50),
            m("hackernews", "My weekend project", "Great weekend. Terrible weather, awful traffic. I use Acme for notes."),
            m("news", "Old story", days_ago=60)]
    status = {"news": {"ok": True}, "hackernews": {"ok": True}, "reddit": {"ok": True},
              "youtube": {"ok": False, "error": "no key"}}
    r = analytics.build_report("Acme", rows, status, 30, now=NOW)
    assert r["totals"]["mentions"] == 3  # 60-day-old story excluded
    kinds = {(g["kind"], g["channel"]) for g in r["gaps"]}
    assert ("no_presence", "reddit") in kinds          # available channel with zero mentions
    assert ("unanswered_negative", "hackernews") in kinds
    neg_titles = [g["why"] for g in r["gaps"] if g["kind"] == "unanswered_negative"]
    assert all("weekend" not in t for t in neg_titles)  # passing mention isn't scored on the rant
    assert not any(g["channel"] == "youtube" for g in r["gaps"])  # unavailable is not a gap


def test_share_of_voice_gap():
    status = {"news": {"ok": True}}
    r = analytics.build_report("Acme", [m("news", "Acme news")], status, 30,
                               competitors={"Globex": [m("news", f"Globex {i}") for i in range(5)]}, now=NOW)
    assert any(g["kind"] == "share_of_voice" for g in r["gaps"])


# ---------------------------------------------------------------- data fixing
def test_datafix_finds_and_applies_fixes():
    cols, rows = datafix.parse_csv((ROOT / "data/samples/leads_messy.csv").read_text())
    rep = datafix.check(cols, rows, "971")
    by = rep["by_kind"]
    for kind in ("duplicate", "invalid_email", "phone_format", "url_scheme", "date_format", "number_format", "missing"):
        assert by.get(kind), kind
    fixes = {(i["row"], i["kind"]): i for i in rep["issues"]}
    assert fixes[(1, "invalid_email")]["new"] == "james.cole@gmail.com"
    assert fixes[(0, "phone_format")]["new"] == "+971501234567"
    assert fixes[(2, "date_format")]["new"] == "2026-11-02"
    assert fixes[(5, "invalid_email")]["new"] is None  # unfixable is flagged, not guessed
    out = datafix.apply(cols, rows, rep["issues"], {i["id"] for i in rep["issues"] if i["fixable"]})
    _, fixed = datafix.parse_csv(out)
    assert len(fixed) == len(rows) - 1  # duplicate dropped
    assert fixed[1]["name"] == "James Cole" and fixed[1]["email"] == "james.cole@gmail.com"


def test_datafix_changes_nothing_unless_accepted():
    cols, rows = datafix.parse_csv((ROOT / "data/samples/leads_messy.csv").read_text())
    rep = datafix.check(cols, rows)
    _, same = datafix.parse_csv(datafix.apply(cols, rows, rep["issues"], set()))
    assert same == rows


# ---------------------------------------------------------------- posts
def test_compose_urls_are_encoded():
    assert compose_url("x", "a&b #c").startswith("https://x.com/intent/post?text=a%26b%20%23c")
    assert "/r/sales/submit" in compose_url("reddit", "hi", "t", "r/sales")
    with pytest.raises(ValueError):
        compose_url("myspace", "x")


def test_post_queue_scoped_by_workspace():
    async def go():
        q = PostQueue()
        p = await q.draft("ws1", "x", "hello")
        assert await q.list("ws2") == [] and (await q.list("ws1"))[0]["status"] == "pending"
        with pytest.raises(ValueError):
            await q.draft("ws1", "x", "y" * 300)  # over X's limit
        assert (await q.update("ws1", p["id"], status="rejected", note="no"))["status"] == "rejected"
        with pytest.raises(KeyError):
            await q.get("ws2", p["id"])
    asyncio.run(go())


# ---------------------------------------------------------------- keys + files
def test_keys_resolve_from_client_and_are_fingerprinted():
    with pytest.raises(BrowserError):
        resolve_key(None)
    assert resolve_key(" bb_x ") == "bb_x"
    fp = fingerprint("bb_secret")
    assert len(fp) == 16 and "secret" not in fp


def test_file_store_and_eml_extraction():
    fs = FileStore()
    eml = b"From: a@x.io\nTo: b@y.io\nSubject: Invoice due\nDate: Tue, 1 Dec 2026 10:00:00 +0000\n\nPlease pay by Friday."
    fs.put("w", "mail.eml", eml, "message/rfc822")
    assert fs.list("w")[0]["name"] == "mail.eml"
    assert "Invoice due" in fs.text("w", "mail.eml") and "Friday" in fs.text("w", "mail.eml")
    assert fs.list("other") == []
    with pytest.raises(ValueError):
        fs.put("w", "big.bin", b"0" * (9 * 1024 * 1024), "")


# ---------------------------------------------------------------- agent
class FakeLive:
    def __init__(self):
        self.calls = []
        self.lock = asyncio.Lock()

    async def click(self, text):
        self.calls.append(("click", text))
        return {"clicked": text}

    async def open_url(self, url):
        self.calls.append(("open", url))
        return {"url": url, "title": "T", "text": "hello", "links": []}


class FakePool(BrowserPool):
    def __init__(self):
        super().__init__()
        self.live = FakeLive()

    async def get_or_start(self, api_key):
        return self.live

    def current(self, api_key):
        return None


def tools_by_name(pool):
    return {t.name: t for t in make_tools(pool, "bb_test", PostQueue(), "ws")}


def test_submit_click_is_gated_until_confirmed():
    pool = FakePool()
    t = tools_by_name(pool)
    out = asyncio.run(t["click"].ainvoke({"text": "Submit application"}))
    assert out.startswith("BLOCKED") and pool.live.calls == []
    asyncio.run(t["click"].ainvoke({"text": "Submit application", "confirmed": True}))
    asyncio.run(t["click"].ainvoke({"text": "Next page"}))
    assert pool.live.calls == [("click", "Submit application"), ("click", "Next page")]


def test_browser_tools_need_a_key():
    tools = {t.name: t for t in make_tools(FakePool(), None, PostQueue(), "ws")}
    with pytest.raises(Exception, match="Browserbase"):
        asyncio.run(tools["open_url"].ainvoke({"url": "example.com"}))


def test_offline_commands():
    pool = FakePool()
    tools = make_tools(pool, "bb_test", PostQueue(), "ws")
    answer, steps = asyncio.run(run_offline("open example.com", tools))
    assert steps[0]["tool"] == "open_url" and pool.live.calls == [("open", "example.com")]
    answer, steps = asyncio.run(run_offline("hello there", tools))
    assert steps == [] and "Offline mode" in answer


def test_llm_agent_loop_calls_tools_and_keeps_memory():
    pool = FakePool()
    agent = Agent(pool, PostQueue(), FileStore())
    class ScriptedModel(GenericFakeChatModel):
        def bind_tools(self, tools, **kw):  # tool calls are scripted below
            return self

    llm = ScriptedModel(messages=iter([
        AIMessage("", tool_calls=[{"name": "open_url", "args": {"url": "https://jobs.example"}, "id": "c1"}]),
        AIMessage("Opened the jobs page."),
        AIMessage("Still here."),
    ]))
    out = asyncio.run(agent.chat("t1", "open the jobs page", llm, "bb_test", profile="Name: Test"))
    assert out["steps"] == [{"tool": "open_url", "args": {"url": "https://jobs.example"}}]
    assert out["answer"] == "Opened the jobs page." and pool.live.calls == [("open", "https://jobs.example")]
    out2 = asyncio.run(agent.chat("t1", "thanks", llm, "bb_test"))
    assert out2["answer"] == "Still here." and out2["steps"] == []
    ws = __import__("app.browser", fromlist=["x"]).fingerprint("bb_test")
    hist = asyncio.run(agent.store.get_thread(ws, "t1"))
    assert [h["role"] for h in hist] == ["user", "agent", "user", "agent"]
    assert hist[1]["steps"][0]["tool"] == "open_url"
