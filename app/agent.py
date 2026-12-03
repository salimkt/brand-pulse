"""The browser agent: a LangGraph tool-calling loop.

    START -> agent --(tool calls?)--> tools -> agent ... -> END

The LLM chooses tools; the tools act on the user's remote Browserbase browser
or call public data sources. Posting is deliberately not a tool: the agent can
only *draft* a post into the approval queue. Conversation memory is kept per
thread with a LangGraph checkpointer; API keys are captured in tool closures,
never in graph state, so they are never checkpointed.

Without an LLM key the agent runs in offline mode: a small command parser
("open example.com", "news <topic>", "analyze <product>", ...) that calls the
same tools, so the whole app is usable as a demo.
"""

from __future__ import annotations

import json
import re
from typing import Annotated, TypedDict

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode

from . import analytics, sources
from .browser import BrowserPool, fingerprint
from .posts import PostQueue

MAX_STEPS = 14
SYSTEM = """You are Brand Pulse, a personal browser agent the user drives from their phone.
You control a real remote Chrome browser the user can watch live in the app.
Typical jobs: web research and search, news, product/social analytics, filling and submitting
job applications, reading and summarising email (e.g. Gmail open in the browser, or uploaded
.eml/.mbox/.txt files), and drafting posts.

Rules:
- Browser: open_url / web_search / read_page / click / type_text / scroll / go_back.
- Forms (job applications etc.): call form_fields first, then fill each field from the user's
  PROFILE and uploaded files (list_files / read_file; attach a CV with upload_file).
  If a required answer is not in the profile, ASK the user instead of inventing it.
- Final actions (submit an application, send an email, buy, delete, post) need explicit consent:
  stop, summarise exactly what will be sent, and ask. Only after the user says yes in chat,
  call click with confirmed=true.
- Never type passwords, one-time codes or payment card details, and never solve CAPTCHAs:
  ask the user to do that in the live view, then continue.
- Posting to social media: only draft_post (a human approves it in the Approvals tab).
- Email summaries: group by importance (action needed / FYI / promotions), give sender,
  subject, the ask, and any deadline.
- Only report numbers that tools returned. Be brief: the user reads on a phone.
Answer in short markdown with bullet points and include source links."""
RISKY = re.compile(r"\b(submit|apply|send|post|publish|tweet|pay|buy|purchase|order|place order|confirm|delete|remove)\b", re.I)


class AgentState(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]


def _short(obj, limit: int = 3500) -> str:
    s = json.dumps(obj, ensure_ascii=False, default=str)
    return s if len(s) <= limit else s[:limit] + "…(truncated)"


def compact_report(r: dict) -> dict:
    return {"product": r["product"], "days": r["days"], "totals": r["totals"],
            "channels": [{k: c[k] for k in ("name", "available", "mentions", "avg_sentiment")} for c in r["channels"]],
            "trend": r["trend"], "share_of_voice": r["share_of_voice"],
            "gaps": [{k: g.get(k) for k in ("kind", "channel", "priority", "why", "suggested_platform")} for g in r["gaps"]],
            "top_mentions": [{k: m[k] for k in ("source", "title", "url", "label")} for m in r["top_mentions"][:5]]}


def make_tools(pool: BrowserPool, bb_key: str | None, queue: PostQueue, workspace: str, files=None):
    async def browser():
        if not bb_key:
            raise RuntimeError("Browser tools need a Browserbase API key (add it in Settings).")
        return await pool.get_or_start(bb_key)

    async def run(fn_name: str, *args):
        lb = await browser()
        async with lb.lock:
            return await getattr(lb, fn_name)(*args)

    @tool
    async def open_url(url: str) -> str:
        """Open a URL in the remote browser and return the page title, text and links."""
        return _short(await run("open_url", url))

    @tool
    async def web_search(query: str) -> str:
        """Search the web in the remote browser; returns the top results with URLs."""
        return _short(await run("web_search", query))

    @tool
    async def read_page() -> str:
        """Read the current page: URL, title, visible text and links."""
        return _short(await run("snapshot"))

    @tool
    async def click(text: str, confirmed: bool = False) -> str:
        """Click a button or link by its visible text. Final actions (Submit, Apply, Send, Post,
        Buy, Delete...) need confirmed=true, which you may only set after the user agreed in chat."""
        if RISKY.search(text) and not confirmed:
            return ("BLOCKED: this looks like a final action. Summarise what will be submitted/sent and "
                    "ask the user to confirm; then call click again with confirmed=true.")
        return _short(await run("click", text))

    @tool
    async def form_fields() -> str:
        """List the form fields on the current page (label, type, required, options, current value)."""
        return _short(await run("form_fields"), 6000)

    @tool
    async def select_option(field: str, option: str) -> str:
        """Choose an option in a dropdown found by its label."""
        return _short(await run("select_option", field, option))

    @tool
    async def set_checkbox(field: str, checked: bool = True) -> str:
        """Tick or untick a checkbox/radio found by its label."""
        return _short(await run("set_checked", field, checked))

    @tool
    def list_files() -> str:
        """List files the user uploaded (CV, cover letter, email exports, CSVs)."""
        return _short(files.list(workspace) if files else [])

    @tool
    def read_file(name: str) -> str:
        """Read the text of an uploaded file (PDF, DOCX, EML, MBOX, TXT, CSV)."""
        if not files:
            return "No files uploaded."
        return files.text(workspace, name)

    @tool
    async def upload_file(field: str, name: str) -> str:
        """Attach an uploaded file (e.g. the CV) to a file input on the page, found by its label."""
        if not files:
            return "No files uploaded."
        f = files.get(workspace, name)
        return _short(await run("upload", field, f["name"], f["content"], f["mime"]))

    @tool
    async def type_text(field: str, text: str, submit: bool = False) -> str:
        """Type into an input found by its label or placeholder; submit=True presses Enter."""
        return _short(await run("type_text", field, text, submit))

    @tool
    async def scroll(direction: str = "down") -> str:
        """Scroll the page 'down' or 'up'."""
        return _short(await run("scroll", direction))

    @tool
    async def go_back() -> str:
        """Go back to the previous page."""
        return _short(await run("back"))

    @tool
    async def search_news(query: str, days: int = 7) -> str:
        """Latest news articles about a topic from Google News (no browser needed)."""
        mentions, status = await sources.collect(query, days, ["news"])
        return _short({"status": status, "articles": [{k: m[k] for k in ("title", "url", "author", "published")}
                                                       for m in mentions[:12]]}, 9000)

    @tool
    async def analyze_product(product: str, competitors: list[str] | None = None, days: int = 30) -> str:
        """Social + news analytics for a product: mentions, sentiment, trend, share of voice and gaps."""
        return _short(compact_report(await product_report(product, competitors or [], days)), 6000)

    @tool
    async def draft_post(platform: str, text: str, reason: str, title: str = "", subreddit: str = "") -> str:
        """Draft a post (platform: x, linkedin or reddit) into the human approval queue. Does NOT publish."""
        item = await queue.draft(workspace, platform, text, reason, title, subreddit, source="agent")
        return _short({"queued_for_approval": item["id"], "platform": item["platform"]})

    return [open_url, web_search, read_page, click, type_text, scroll, go_back, form_fields,
            select_option, set_checkbox, list_files, read_file, upload_file,
            search_news, analyze_product, draft_post]


async def product_report(product: str, competitors: list[str], days: int = 30,
                         reddit_creds: str | None = None) -> dict:
    mentions, status = await sources.collect(f'"{product}"', days, reddit_creds=reddit_creds)
    comp = {}
    for c in competitors[:3]:
        cm, _ = await sources.collect(f'"{c}"', days, ["news", "hackernews"])
        comp[c] = cm
    if comp:  # compare like with like: same sources for every name
        mine = [m for m in mentions if m["source"] in ("news", "hackernews")]
        report = analytics.build_report(product, mentions, status, days)
        report["share_of_voice"] = analytics.build_report(product, mine, status, days, comp)["share_of_voice"]
        report["gaps"] = analytics.find_gaps(product, report["channels"], report["mentions"], report["share_of_voice"])
        return report
    return analytics.build_report(product, mentions, status, days)


def build_graph(llm, tools, checkpointer, profile: str = ""):
    tool_node = ToolNode(tools, handle_tool_errors=lambda e: f"Tool error: {e}")
    bound = llm.bind_tools(tools)

    async def agent(state: AgentState):
        sys = SYSTEM + (f"\n\nPROFILE (from the user, use for forms):\n{profile[:4000]}" if profile else "")
        msgs = [SystemMessage(sys)] + state["messages"]
        return {"messages": [await bound.ainvoke(msgs)]}

    def route(state: AgentState):
        last = state["messages"][-1]
        steps = sum(isinstance(m, ToolMessage) for m in state["messages"][-40:])
        return "tools" if getattr(last, "tool_calls", None) and steps < MAX_STEPS else END

    g = StateGraph(AgentState)
    g.add_node("agent", agent)
    g.add_node("tools", tool_node)
    g.add_edge(START, "agent")
    g.add_conditional_edges("agent", route, ["tools", END])
    g.add_edge("tools", "agent")
    return g.compile(checkpointer=checkpointer)


# ---------------------------------------------------------------------- offline mode
COMMANDS = [
    (re.compile(r"^(?:open|go to|visit|launch)\s+(\S+)", re.I), "open_url", lambda m: {"url": m.group(1)}),
    (re.compile(r"^(?:news|search news(?: for| about)?)\s+(.+)", re.I), "search_news", lambda m: {"query": m.group(1)}),
    (re.compile(r"^(?:analy[sz]e|analytics(?: for)?|status of)\s+(.+?)(?:\s+vs\.?\s+(.+))?$", re.I), "analyze_product",
     lambda m: {"product": m.group(1).strip(),
                "competitors": [c.strip() for c in re.split(r",|\bvs\.?\b", m.group(2) or "") if c.strip()]}),
    (re.compile(r"^(?:search|google|find)\s+(.+)", re.I), "web_search", lambda m: {"query": m.group(1)}),
    (re.compile(r"^(?:read|read page|what's on the page)$", re.I), "read_page", lambda m: {}),
    (re.compile(r"^click\s+(.+)", re.I), "click", lambda m: {"text": m.group(1).strip('"\'')}),
    (re.compile(r"^scroll(?:\s+(up|down))?", re.I), "scroll", lambda m: {"direction": m.group(1) or "down"}),
    (re.compile(r"^back$", re.I), "go_back", lambda m: {}),
    (re.compile(r"^(?:fields|form|form fields)$", re.I), "form_fields", lambda m: {}),
    (re.compile(r"^(?:files|my files)$", re.I), "list_files", lambda m: {}),
]
HELP = ("Offline mode (no LLM key). Try: `open example.com`, `search best CRM for SMB`, "
        "`news electric scooters`, `analyze Notion vs Coda`, `read`, `click Sign in`, `scroll`, `back`, `fields`, `files`. "
        "Add a Gemini or Claude key in Settings for free-form requests.")


async def run_offline(text: str, tools) -> tuple[str, list[dict]]:
    by_name = {t.name: t for t in tools}
    for rx, name, args_fn in COMMANDS:
        m = rx.match(text.strip())
        if not m:
            continue
        args = args_fn(m)
        try:
            raw = await by_name[name].ainvoke(args)
        except Exception as e:  # noqa: BLE001 - surface tool errors to the user
            return f"⚠️ {e}", [{"tool": name, "args": args, "error": str(e)}]
        return format_offline(name, raw), [{"tool": name, "args": args}]
    return HELP, []


def format_offline(name: str, raw: str) -> str:
    try:
        data = json.loads(raw)
    except ValueError:  # truncated or plain text: show a readable excerpt, never raw JSON soup
        return "Done. " + re.sub(r'[{}\[\]"]', " ", raw)[:500]
    if name == "search_news":
        arts = data["articles"]
        return "**Latest news**\n" + "\n".join(f"- [{a['title']}]({a['url']})" for a in arts[:10]) if arts else "No recent news found."
    if name == "web_search":
        return "**Results**\n" + "\n".join(f"- [{r['title']}]({r['url']})" for r in data["results"])
    if name == "analyze_product":
        t = data["totals"]
        lines = [f"**{data['product']}**: {t['mentions']} mentions in {data['days']} days "
                 f"({t['positive']} positive, {t['negative']} negative, net {t['net_sentiment']:+})."]
        lines += [f"- {c['name']}: {c['mentions'] if c['available'] else 'unavailable'}" for c in data["channels"]]
        if data["gaps"]:
            lines.append("**Gaps**: " + "; ".join(g["why"] for g in data["gaps"][:4]))
        lines.append("Open the Insights tab for the full report and suggested posts.")
        return "\n".join(lines)
    if name in ("open_url", "read_page"):
        return f"**{data.get('title') or data.get('url')}**\n{data.get('url')}\n\n{data.get('text', '')[:600]}…"
    return "Done: " + raw[:300]


class Agent:
    """Runs the graph per request. Conversation memory = LangGraph checkpointer
    (Postgres when configured); readable chat history = the history store."""

    def __init__(self, pool: BrowserPool, queue: PostQueue, files=None, store=None, checkpointer=None):
        from .db import MemoryStore

        self.pool, self.queue, self.files = pool, queue, files
        self.store = store or MemoryStore()
        self.checkpointer = checkpointer or InMemorySaver()

    async def chat(self, thread_id: str, text: str, llm, bb_key: str | None, profile: str = "",
                   workspace: str | None = None) -> dict:
        workspace = workspace or (fingerprint(bb_key) if bb_key else "no-browser")
        await self.store.add_message(workspace, thread_id, "user", text)
        tools = make_tools(self.pool, bb_key, self.queue, workspace, self.files)
        if llm is None:
            answer, steps = await run_offline(text, tools)
            out = {"answer": answer, "steps": steps, "mode": "offline"}
        else:
            out = await self._run_llm(workspace, thread_id, text, llm, tools, profile)
        await self.store.add_message(workspace, thread_id, "agent", out["answer"], out["steps"], out["mode"])
        return out

    async def _run_llm(self, workspace, thread_id, text, llm, tools, profile) -> dict:
        graph = build_graph(llm, tools, self.checkpointer, profile)
        cfg = {"configurable": {"thread_id": f"{workspace}:{thread_id}"}, "recursion_limit": 2 * MAX_STEPS + 4}
        before = len((await graph.aget_state(cfg)).values.get("messages", []))
        out = await graph.ainvoke({"messages": [HumanMessage(text)]}, cfg)
        new = out["messages"][before:]
        steps = [{"tool": c["name"], "args": c["args"]} for m in new if isinstance(m, AIMessage)
                 for c in (m.tool_calls or [])]
        final = next((m for m in reversed(new) if isinstance(m, AIMessage) and not m.tool_calls), None)
        content = final.content if final else "I hit the step limit; ask me to continue."
        if isinstance(content, list):
            content = "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content)
        meta = getattr(final, "response_metadata", None) or {}
        model = meta.get("model_name") or meta.get("model") or ""
        return {"answer": content, "steps": steps, "mode": "llm", "model": model}
