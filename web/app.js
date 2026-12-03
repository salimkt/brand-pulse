/* Brand Pulse — mobile-first React app (React 18 UMD + htm, no build step). */
const { useState, useEffect, useRef, useCallback } = React;
const html = htm.bind(React.createElement);

/* ------------------------------------------------------------------ storage
 * Secrets (Browserbase / LLM / Reddit keys) live in sessionStorage by default:
 * gone when the tab closes. "Remember on this device" moves them to
 * localStorage. Nothing is ever sent anywhere except as request headers.     */
const SECRET_KEYS = ["bbKey", "llmKey", "redditCreds"];
const safe = (fn, fallback) => { try { return fn(); } catch { return fallback; } };
const remember = () => safe(() => localStorage.getItem("bp.remember") === "1", false);
function load(name, fallback = "") {
  const store = SECRET_KEYS.includes(name) && !remember() ? sessionStorage : localStorage;
  return safe(() => store.getItem("bp." + name), null) ?? fallback;
}
function save(name, value) {
  const secret = SECRET_KEYS.includes(name);
  const store = secret && !remember() ? sessionStorage : localStorage;
  safe(() => { if (value === "" || value == null) store.removeItem("bp." + name); else store.setItem("bp." + name, value); });
  if (secret && !remember()) safe(() => localStorage.removeItem("bp." + name));
}
function setRemember(on) {
  const vals = Object.fromEntries(SECRET_KEYS.map(k => [k, load(k)]));
  safe(() => localStorage.setItem("bp.remember", on ? "1" : "0"));
  for (const k of SECRET_KEYS) {
    safe(() => { sessionStorage.removeItem("bp." + k); localStorage.removeItem("bp." + k); });
    save(k, vals[k]);
  }
}
function clientId() {
  let id = load("clientId");
  if (!id) { id = (crypto.randomUUID ? crypto.randomUUID() : String(Math.random()).slice(2)); save("clientId", id); }
  return id;
}

/* ------------------------------------------------------------------ api */
const qs = new URLSearchParams(location.search);
function apiBase() {
  return (qs.get("api") || load("apiBase") || (window.BRAND_PULSE_API || "")).replace(/\/$/, "");
}
async function api(path, { method = "GET", body, form, raw } = {}) {
  const headers = { "X-Client-Id": clientId() };
  const bb = load("bbKey"), llm = load("llmKey"), rd = load("redditCreds");
  if (bb) headers["X-BB-API-Key"] = bb;
  if (llm) headers["X-LLM-API-Key"] = llm;
  if (rd) headers["X-Reddit-Credentials"] = rd;
  if (body) headers["Content-Type"] = "application/json";
  const res = await fetch(apiBase() + path, { method, headers, body: form || (body && JSON.stringify(body)) });
  if (!res.ok) {
    let msg = res.statusText;
    try { const j = await res.json(); msg = j.detail || msg; } catch {}
    throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
  }
  return raw ? res.text() : res.json();
}

/* ------------------------------------------------------------------ tiny safe markdown */
function esc(s) { return String(s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
function md(text) {
  const inline = s => esc(s)
    .replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, (_, t, u) => `<a href="${u}" target="_blank" rel="noopener noreferrer">${t}</a>`)
    .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
    .replace(/`([^`]+)`/g, "<code>$1</code>");
  const out = []; let list = false;
  for (const line of String(text || "").split("\n")) {
    const m = line.match(/^\s*(?:[-*•]|\d+\.)\s+(.*)/);
    if (m) { if (!list) { out.push("<ul>"); list = true; } out.push(`<li>${inline(m[1])}</li>`); continue; }
    if (list) { out.push("</ul>"); list = false; }
    const h = line.match(/^#{1,4}\s+(.*)/);
    if (h) out.push(`<p><b>${inline(h[1])}</b></p>`);
    else if (line.trim()) out.push(`<p>${inline(line)}</p>`);
  }
  if (list) out.push("</ul>");
  return out.join("");
}
const Md = ({ text }) => html`<div class="md" dangerouslySetInnerHTML=${{ __html: md(text) }}></div>`;

/* ------------------------------------------------------------------ shared bits */
function Toast({ toast }) {
  return toast ? html`<div class=${"toast " + (toast.error ? "err" : "")} role="status">${toast.text}</div>` : null;
}
const Icon = ({ d }) => html`<svg viewBox="0 0 24 24" width="22" height="22" aria-hidden="true"><path d=${d} fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
const ICONS = {
  agent: "M4 5h16v11H8l-4 4V5z M8 10h8 M8 13h5",
  insights: "M4 20V10 M10 20V4 M16 20v-7 M22 20H2",
  data: "M4 6c0-1.7 3.6-3 8-3s8 1.3 8 3-3.6 3-8 3-8-1.3-8-3z M4 6v12c0 1.7 3.6 3 8 3s8-1.3 8-3V6 M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3",
  approvals: "M9 12l2 2 4-4 M12 3l8 4v5c0 5-3.5 8-8 9-4.5-1-8-4-8-9V7l8-4z",
  settings: "M12 15a3 3 0 100-6 3 3 0 000 6z M19.4 15a1.7 1.7 0 00.3 1.8l.1.1a2 2 0 11-2.8 2.8l-.1-.1a1.7 1.7 0 00-1.8-.3 1.7 1.7 0 00-1 1.5V21a2 2 0 11-4 0v-.1a1.7 1.7 0 00-1.1-1.5 1.7 1.7 0 00-1.8.3l-.1.1a2 2 0 11-2.8-2.8l.1-.1a1.7 1.7 0 00.3-1.8 1.7 1.7 0 00-1.5-1H3a2 2 0 110-4h.1a1.7 1.7 0 001.5-1.1 1.7 1.7 0 00-.3-1.8l-.1-.1a2 2 0 112.8-2.8l.1.1a1.7 1.7 0 001.8.3H9a1.7 1.7 0 001-1.5V3a2 2 0 114 0v.1a1.7 1.7 0 001 1.5 1.7 1.7 0 001.8-.3l.1-.1a2 2 0 112.8 2.8l-.1.1a1.7 1.7 0 00-.3 1.8V9a1.7 1.7 0 001.5 1H21a2 2 0 110 4h-.1a1.7 1.7 0 00-1.5 1z",
};

function ago(ts) {
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return "just now";
  if (s < 3600) return Math.floor(s / 60) + " min ago";
  if (s < 86400) return Math.floor(s / 3600) + " h ago";
  return new Date(ts * 1000).toLocaleDateString(undefined, { day: "numeric", month: "short" });
}
function Sheet({ title, onClose, children }) {
  useEffect(() => {
    const k = e => e.key === "Escape" && onClose();
    addEventListener("keydown", k); return () => removeEventListener("keydown", k);
  }, []);
  return html`<div class="sheet-bg" onClick=${onClose}>
    <div class="sheet" role="dialog" aria-modal="true" aria-label=${title} onClick=${e => e.stopPropagation()}>
      <div class="sheet-head"><b>${title}</b><span class="grow"></span><button class="chip" onClick=${onClose}>Close</button></div>
      <div class="sheet-body">${children}</div>
    </div></div>`;
}

/* ------------------------------------------------------------------ live browser */
function LiveBrowser({ browser, setBrowser, notify, serverKey }) {
  const hasKey = !!load("bbKey") || serverKey;
  const [busy, setBusy] = useState(false);
  const [big, setBig] = useState(false);
  const start = async () => {
    setBusy(true);
    try { const r = await api("/api/browser/start", { method: "POST" }); setBrowser({ running: true, live_url: r.live_url }); }
    catch (e) { notify(e.message, true); }
    setBusy(false);
  };
  const stop = async () => {
    setBusy(true);
    try { await api("/api/browser/stop", { method: "POST" }); setBrowser({ running: false, live_url: null }); }
    catch (e) { notify(e.message, true); }
    setBusy(false);
  };
  if (!browser.running) {
    return html`<div class="live empty">
      <p>No browser running. The agent starts one when it needs it, or start it now to sign in to sites (Gmail, LinkedIn…). Sign-ins are remembered.</p>
      <button class="primary" onClick=${start} disabled=${busy || !hasKey}>${busy ? "Starting…" : "Start browser"}</button>
      ${!hasKey && html`<p class="muted small">Add your Browserbase key in Settings first.</p>`}
    </div>`;
  }
  return html`<div class=${"live " + (big ? "big" : "")}>
    <div class="livebar">
      <span class="dot"></span><span class="small">Live browser — tap to interact</span>
      <span class="grow"></span>
      <button class="chip" onClick=${() => setBig(!big)}>${big ? "Shrink" : "Expand"}</button>
      <a class="chip" href=${browser.live_url} target="_blank" rel="noopener">Open</a>
      <button class="chip" onClick=${stop} disabled=${busy}>Stop</button>
    </div>
    <iframe src=${browser.live_url} title="Live remote browser" allow="clipboard-read; clipboard-write"></iframe>
  </div>`;
}

/* ------------------------------------------------------------------ agent tab */
const QUICK = [
  ["News", "Search the latest news about "],
  ["Summarise Gmail", "Open https://mail.google.com, read my inbox and summarise the latest emails: what needs action, what's FYI."],
  ["Fill this form", "Read the form on the current page and fill it from my profile and CV. Ask me before submitting."],
  ["Find jobs", "Search for remote senior backend engineer jobs posted this week and list the best 5 with links."],
  ["Product buzz", "Analyze social and news status of "],
];
function AgentTab({ browser, setBrowser, notify, settings, serverKey }) {
  const [msgs, setMsgs] = useState(() => safe(() => JSON.parse(sessionStorage.getItem("bp.chat") || "[]"), []));
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [thread, setThread] = useState(() => load("thread") || "t" + Date.now());
  const endRef = useRef(null), fileRef = useRef(null), inputRef = useRef(null);
  const [threads, setThreads] = useState(null);
  const openHistory = async () => {
    setThreads([]);
    try { setThreads(await api("/api/history/threads")); } catch (e) { notify(e.message, true); setThreads(null); }
  };
  const openThread = async (id) => {
    try {
      const rows = await api("/api/history/threads/" + encodeURIComponent(id));
      setMsgs(rows.map(r => ({ role: r.role, text: r.text, steps: r.steps, mode: r.mode })));
      setThread(id); setThreads(null);
    } catch (e) { notify(e.message, true); }
  };
  const deleteThread = async (id) => {
    if (!confirm("Delete this conversation from history?")) return;
    try {
      await api("/api/history/threads/" + encodeURIComponent(id), { method: "DELETE" });
      setThreads(t => t.filter(x => x.thread_id !== id));
      if (id === thread) { setMsgs([]); setThread("t" + Date.now()); }
    } catch (e) { notify(e.message, true); }
  };
  useEffect(() => { safe(() => sessionStorage.setItem("bp.chat", JSON.stringify(msgs.slice(-60)))); endRef.current?.scrollIntoView({ behavior: "smooth" }); }, [msgs]);
  useEffect(() => save("thread", thread), [thread]);

  const send = async (t) => {
    const message = (t ?? text).trim();
    if (!message || busy) return;
    setText(""); setBusy(true);
    setMsgs(m => [...m, { role: "user", text: message }]);
    try {
      const r = await api("/api/chat", { method: "POST", body: {
        message, thread_id: thread, provider: settings.provider, model: settings.model || null, profile: load("profile") } });
      setMsgs(m => [...m, { role: "agent", text: r.answer, steps: r.steps, mode: r.mode }]);
      if (r.browser) setBrowser(r.browser);
    } catch (e) {
      setMsgs(m => [...m, { role: "agent", text: "⚠️ " + e.message, error: true }]);
    }
    setBusy(false);
  };
  const upload = async (ev) => {
    const f = ev.target.files[0]; ev.target.value = "";
    if (!f) return;
    const form = new FormData(); form.append("file", f);
    try { await api("/api/files", { method: "POST", form }); notify(`Uploaded ${f.name} — the agent can read or attach it`); }
    catch (e) { notify(e.message, true); }
  };
  const quick = (q) => { if (q.endsWith(" ")) { setText(q); inputRef.current?.focus(); } else send(q); };

  return html`<section class="tab agent-tab">
    <${LiveBrowser} browser=${browser} setBrowser=${setBrowser} notify=${notify} serverKey=${serverKey} />
    <div class="chat" aria-live="polite">
      ${msgs.length === 0 && html`<div class="hello">
        <p><b>What should I do?</b> I control a real browser you can watch above.</p>
        <p class="muted small">Mode: ${settings.provider === "offline" || !load("llmKey") ? "offline commands (add a Gemini key for free-form tasks)" : settings.provider}</p>
      </div>`}
      ${msgs.map((m, i) => html`<div key=${i} class=${"msg " + m.role + (m.error ? " err" : "")}>
        ${m.role === "agent" ? html`<${Md} text=${m.text} />` : m.text}
        ${m.steps?.length > 0 && html`<details class="steps"><summary>${m.steps.length} step${m.steps.length > 1 ? "s" : ""}</summary>
          <ol>${m.steps.map((s, j) => html`<li key=${j}><code>${s.tool}</code> ${esc(JSON.stringify(s.args)).slice(0, 120)}</li>`)}</ol></details>`}
      </div>`)}
      ${busy && html`<div class="msg agent typing"><span></span><span></span><span></span></div>`}
      <div ref=${endRef}></div>
    </div>
    <div class="quick">${QUICK.map(([l, q]) => html`<button key=${l} class="chip" onClick=${() => quick(q)} disabled=${busy}>${l}</button>`)}
      <button class="chip" onClick=${() => { setMsgs([]); setThread("t" + Date.now()); }}>New chat</button>
      <button class="chip" onClick=${openHistory}>History</button></div>
    ${threads && html`<${Sheet} title="Chat history" onClose=${() => setThreads(null)}>
      ${threads.length === 0 ? html`<p class="muted">No saved conversations yet.</p>` : html`<ul class="list">
        ${threads.map(t => html`<li key=${t.thread_id} class="hist">
          <button class="linkish" onClick=${() => openThread(t.thread_id)}>
            <span>${t.title}</span><span class="muted small">${t.messages} messages · ${ago(t.updated_at)}${t.thread_id === thread ? " · current" : ""}</span></button>
          <button class="chip" aria-label="Delete conversation" onClick=${() => deleteThread(t.thread_id)}>✕</button></li>`)}</ul>`}
    <//>`}
    <form class="composer" onSubmit=${e => { e.preventDefault(); send(); }}>
      <button type="button" class="iconbtn" aria-label="Attach a file (CV, email export)" onClick=${() => fileRef.current.click()}>＋</button>
      <input type="file" ref=${fileRef} hidden accept=".pdf,.docx,.txt,.md,.csv,.eml,.mbox,.json" onChange=${upload} />
      <textarea ref=${inputRef} rows="1" value=${text} placeholder="Ask the agent…" enterkeyhint="send"
        onInput=${e => setText(e.target.value)}
        onKeyDown=${e => { if (e.key === "Enter" && !e.shiftKey && !matchMedia("(pointer: coarse)").matches) { e.preventDefault(); send(); } }}></textarea>
      <button class="primary send" disabled=${busy || !text.trim()} aria-label="Send">➤</button>
    </form>
  </section>`;
}

/* ------------------------------------------------------------------ insights tab */
function Bars({ trend }) {
  const max = Math.max(1, ...trend.map(t => t.mentions));
  return html`<div class="bars" role="img" aria-label="Mentions per week">
    ${trend.map(t => html`<div class="bar" key=${t.week_ending} title=${`${t.week_ending}: ${t.mentions} mentions, ${t.negative} negative`}>
      <div class="fill" style=${{ height: (t.mentions / max * 100) + "%" }}>
        <div class="neg" style=${{ height: (t.mentions ? t.negative / t.mentions * 100 : 0) + "%" }}></div></div>
      <span>${t.mentions}</span><small>${t.week_ending.slice(5)}</small></div>`)}
  </div>`;
}
function InsightsTab({ notify, goApprovals }) {
  const [product, setProduct] = useState(load("product") || "");
  const [comps, setComps] = useState(load("competitors") || "");
  const [days, setDays] = useState(30);
  const [rep, setRep] = useState(null);
  const [busy, setBusy] = useState(false);
  const [past, setPast] = useState([]);
  const loadPast = () => api("/api/history/reports").then(setPast).catch(() => {});
  useEffect(() => { loadPast(); }, []);
  const openPast = async (r) => {
    try {
      setRep(await api("/api/history/reports/" + r.id));
      setProduct(r.product); setComps((r.competitors || []).join(", ")); setDays(r.days);
      scrollTo({ top: 0, behavior: "smooth" });
    } catch (e) { notify(e.message, true); }
  };
  const run = async (e) => {
    e?.preventDefault();
    if (product.trim().length < 2) return;
    save("product", product); save("competitors", comps);
    setBusy(true);
    try { setRep(await api("/api/insights", { method: "POST", body: { product, competitors: comps.split(",").map(s => s.trim()).filter(Boolean), days } })); loadPast(); }
    catch (e) { notify(e.message, true); }
    setBusy(false);
  };
  const queue = async (g, text, platform) => {
    try {
      await api("/api/posts", { method: "POST", body: { platform, text, reason: g.why, title: `${product}`, subreddit: "" } });
      notify("Queued for approval"); goApprovals();
    } catch (e) { notify(e.message, true); }
  };
  const t = rep?.totals;
  return html`<section class="tab">
    <form class="card" onSubmit=${run}>
      <h2>Product buzz</h2>
      <label>Product or brand<input value=${product} onInput=${e => setProduct(e.target.value)} placeholder="e.g. Notion" required /></label>
      <label>Competitors <span class="muted small">(comma separated, optional)</span><input value=${comps} onInput=${e => setComps(e.target.value)} placeholder="e.g. Coda, ClickUp" /></label>
      <div class="row">
        <label class="inline">Period<select value=${days} onChange=${e => setDays(+e.target.value)}>
          ${[7, 14, 30, 60, 90].map(d => html`<option key=${d} value=${d}>${d} days</option>`)}</select></label>
        <button class="primary" disabled=${busy}>${busy ? "Analysing…" : "Analyse"}</button>
      </div>
    </form>
    ${past.length > 0 && html`<details class="card"><summary><b>Past reports</b> <span class="muted">(${past.length})</span></summary>
      <ul class="list">${past.map(r => html`<li key=${r.id} class="hist"><button class="linkish" onClick=${() => openPast(r)}>
        <span>${r.product}${r.competitors?.length ? " vs " + r.competitors.join(", ") : ""}</span>
        <span class="muted small">${r.totals.mentions} mentions · net ${r.totals.net_sentiment > 0 ? "+" : ""}${r.totals.net_sentiment} · ${r.days}d · ${ago(r.created_at)}</span></button></li>`)}</ul>
    </details>`}
    ${rep && html`<div>
      ${rep.generated_at && html`<p class="muted small center">Report from ${new Date(rep.generated_at).toLocaleString()}</p>`}
      <div class="kpis">
        <div class="kpi"><div class="k">Mentions</div><div class="v">${t.mentions}</div></div>
        <div class="kpi"><div class="k">Net sentiment</div><div class=${"v " + (t.net_sentiment > 0.1 ? "pos" : t.net_sentiment < -0.1 ? "neg" : "")}>${t.net_sentiment > 0 ? "+" : ""}${t.net_sentiment}</div></div>
        <div class="kpi"><div class="k">Positive</div><div class="v pos">${t.positive}</div></div>
        <div class="kpi"><div class="k">Negative</div><div class="v neg">${t.negative}</div></div>
      </div>
      <div class="card"><h3>Weekly mentions <span class="muted small">(red = negative)</span></h3><${Bars} trend=${rep.trend} /></div>
      <div class="card"><h3>Channels</h3>
        <ul class="list">${rep.channels.map(c => html`<li key=${c.source}><b>${c.name}</b>
          <span class="grow"></span>${c.available ? html`<span>${c.mentions} · ${c.avg_sentiment ?? "–"}</span>` : html`<span class="muted small">${c.error}</span>`}</li>`)}</ul>
      </div>
      ${rep.share_of_voice && html`<div class="card"><h3>Share of voice</h3>
        ${rep.share_of_voice.map(s => html`<div class="sov" key=${s.name}><span>${s.name}</span><div class="track"><div style=${{ width: s.share * 100 + "%" }}></div></div><span>${Math.round(s.share * 100)}%</span></div>`)}</div>`}
      <div class="card"><h3>Gaps to act on (${rep.gaps.length})</h3>
        ${rep.gaps.length === 0 && html`<p class="muted">No gaps found.</p>`}
        ${rep.gaps.map((g, i) => html`<${Gap} key=${i} g=${g} onQueue=${queue} />`)}
      </div>
      <div class="card"><h3>Top mentions</h3>
        <ul class="list mentions">${rep.top_mentions.map((m, i) => html`<li key=${i}>
          <span class=${"pill " + m.label}>${m.label}</span>
          <a href=${m.url} target="_blank" rel="noopener noreferrer">${m.title || "(untitled)"}</a>
          <span class="muted small">${m.source} · ${m.published.slice(0, 10)}</span></li>`)}</ul>
      </div>
    </div>`}
  </section>`;
}
function Gap({ g, onQueue }) {
  const [text, setText] = useState(g.suggested_post);
  const [platform, setPlatform] = useState(g.suggested_platform);
  return html`<div class=${"gap " + g.priority}>
    <p><span class=${"pill " + (g.priority === "high" ? "negative" : "neutral")}>${g.priority}</span> ${g.why}
      ${g.url && html` <a href=${g.url} target="_blank" rel="noopener noreferrer">view</a>`}</p>
    <textarea rows="3" value=${text} onInput=${e => setText(e.target.value)} aria-label="Suggested post"></textarea>
    <div class="row"><select value=${platform} onChange=${e => setPlatform(e.target.value)} aria-label="Platform">
      <option value="x">X</option><option value="linkedin">LinkedIn</option><option value="reddit">Reddit</option></select>
      <button onClick=${() => onQueue(g, text, platform)}>Queue for approval</button></div>
  </div>`;
}

/* ------------------------------------------------------------------ data tab */
const KIND_LABEL = { missing: "Missing values", duplicate: "Duplicates", invalid_email: "Emails", phone_format: "Phones",
  url_scheme: "Websites", date_format: "Dates", number_format: "Numbers", casing: "Capitalisation", whitespace: "Extra spaces" };
function DataTab({ notify }) {
  const [rep, setRep] = useState(null);
  const [cc, setCc] = useState(load("countryCode") || "");
  const [accepted, setAccepted] = useState(new Set());
  const [busy, setBusy] = useState(false);
  const check = async (file) => {
    if (!file) return;
    save("countryCode", cc);
    const form = new FormData(); form.append("file", file); form.append("default_country_code", cc);
    setBusy(true);
    try {
      const r = await api("/api/data/check", { method: "POST", form });
      setRep(r); setAccepted(new Set(r.issues.filter(i => i.fixable).map(i => i.id)));
    } catch (e) { notify(e.message, true); }
    setBusy(false);
  };
  const toggle = id => setAccepted(s => { const n = new Set(s); n.has(id) ? n.delete(id) : n.add(id); return n; });
  const download = async () => {
    try {
      const csv = await api("/api/data/apply", { method: "POST", body: { token: rep.token, accepted: [...accepted] }, raw: true });
      const name = (rep.file || "data.csv").replace(/\.csv$/i, "") + "-fixed.csv";
      const file = new File([csv], name, { type: "text/csv" });
      if (navigator.canShare?.({ files: [file] })) { await navigator.share({ files: [file], title: name }); return; }
      const a = document.createElement("a"); a.href = URL.createObjectURL(file); a.download = name; a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 2000);
    } catch (e) { if (e.name !== "AbortError") notify(e.message, true); }
  };
  const groups = rep ? Object.entries(rep.issues.reduce((g, i) => ((g[i.kind] ||= []).push(i), g), {})) : [];
  return html`<section class="tab">
    <div class="card">
      <h2>Fix data</h2>
      <p class="muted small">Upload a leads / accounts / listings CSV. I find missing values, duplicates, bad emails, phone/date/number formats, and propose fixes. Nothing changes until you download.</p>
      <label>Default country code for phones <input value=${cc} onInput=${e => setCc(e.target.value)} placeholder="e.g. 971" inputmode="numeric" class="short" /></label>
      <label class="filebtn ${busy ? "disabled" : ""}">${busy ? "Checking…" : "Choose CSV"}<input type="file" accept=".csv,text/csv" hidden onChange=${e => { check(e.target.files[0]); e.target.value = ""; }} /></label>
      <p class="muted small">No file handy? <a href="#" onClick=${async e => { e.preventDefault(); const r = await fetch("samples/leads_messy.csv"); check(new File([await r.blob()], "leads_messy.csv", { type: "text/csv" })); }}>Try the sample</a></p>
    </div>
    ${rep && html`<div>
      <div class="kpis">
        <div class="kpi"><div class="k">Rows</div><div class="v">${rep.rows}</div></div>
        <div class="kpi"><div class="k">Issues</div><div class="v neg">${rep.issue_count}</div></div>
        <div class="kpi"><div class="k">Auto-fixable</div><div class="v pos">${rep.issues.filter(i => i.fixable).length}</div></div>
        <div class="kpi"><div class="k">Selected</div><div class="v">${accepted.size}</div></div>
      </div>
      ${groups.map(([kind, items]) => html`<details class="card issues" key=${kind} open=${items.length <= 6}>
        <summary><b>${KIND_LABEL[kind] || kind}</b> <span class="muted">(${items.length})</span></summary>
        <ul class="list">${items.map(i => html`<li key=${i.id} class="issue">
          <label class="check"><input type="checkbox" disabled=${!i.fixable} checked=${accepted.has(i.id)} onChange=${() => toggle(i.id)} />
          <span><span class="muted small">Row ${i.row + 1} · ${i.column}</span><br/>
            <s>${i.old || "(empty)"}</s> ${i.new != null ? html`→ <b>${i.new}</b>` : kind === "duplicate" ? html`→ <b>drop row</b>` : ""}
            <br/><span class="muted small">${i.note}</span></span></label></li>`)}</ul>
      </details>`)}
      <div class="sticky-actions"><button class="primary" onClick=${download}>Download fixed CSV (${accepted.size} fixes)</button></div>
    </div>`}
  </section>`;
}

/* ------------------------------------------------------------------ approvals tab */
function ApprovalsTab({ notify, setBrowser, active }) {
  const [posts, setPosts] = useState([]);
  const [busy, setBusy] = useState(null);
  const refresh = useCallback(async () => { try { setPosts(await api("/api/posts")); } catch (e) { notify(e.message, true); } }, []);
  useEffect(() => { if (active) refresh(); }, [active]);
  const act = async (p, action, extra) => {
    setBusy(p.id);
    try {
      const r = await api(`/api/posts/${p.id}/${action}`, { method: "POST", body: extra || {} });
      if (r.live_url) { setBrowser({ running: true, live_url: r.live_url }); notify(r.note); }
      await refresh();
    } catch (e) { notify(e.message, true); }
    setBusy(null);
  };
  const pending = posts.filter(p => !["published", "rejected"].includes(p.status));
  return html`<section class="tab">
    <div class="card"><h2>Approvals</h2>
      <p class="muted small">The agent can only draft posts. Approving opens the platform's composer, pre-filled, in your live browser; you tap Post there (or let the agent press it).</p>
      <button onClick=${refresh}>Refresh</button></div>
    ${pending.length === 0 && html`<p class="muted center">Nothing waiting for approval.</p>`}
    ${posts.map(p => html`<${PostCard} key=${p.id} p=${p} busy=${busy === p.id} act=${act} />`)}
  </section>`;
}
function PostCard({ p, busy, act }) {
  const [text, setText] = useState(p.text);
  const [auto, setAuto] = useState(false);
  const done = ["published", "rejected"].includes(p.status);
  return html`<div class=${"card post " + p.status}>
    <div class="row"><span class="pill">${p.platform}</span><span class=${"pill status " + p.status}>${p.status.replace("_", " ")}</span>
      <span class="grow"></span><span class="muted small">${p.source}</span></div>
    ${p.reason && html`<p class="muted small">${p.reason}</p>`}
    <textarea rows="4" value=${text} disabled=${done} onInput=${e => setText(e.target.value)} aria-label="Post text"></textarea>
    ${p.history?.length > 0 && html`<p class="muted small">${p.history[p.history.length - 1].note || ""}</p>`}
    ${!done && html`<div>
      <label class="check"><input type="checkbox" checked=${auto} onChange=${e => setAuto(e.target.checked)} /> Let the agent press Post</label>
      <div class="row">
        <button class="primary" disabled=${busy} onClick=${() => act(p, "approve", { text, auto_submit: auto })}>${busy ? "Opening…" : p.status === "ready" ? "Re-open composer" : "Approve & open"}</button>
        ${p.status === "ready" && html`<button disabled=${busy} onClick=${() => act(p, "published")}>I posted it</button>`}
        <button class="ghost" disabled=${busy} onClick=${() => act(p, "reject")}>Reject</button>
      </div></div>`}
  </div>`;
}

/* ------------------------------------------------------------------ settings tab */
function SettingsTab({ settings, setSettings, notify, serverInfo }) {
  const [f, setF] = useState({ apiBase: load("apiBase"), bbKey: load("bbKey"), llmKey: load("llmKey"),
    redditCreds: load("redditCreds"), profile: load("profile"), remember: remember() });
  const set = (k) => (e) => setF({ ...f, [k]: e.target.type === "checkbox" ? e.target.checked : e.target.value });
  const submit = (e) => {
    e.preventDefault();
    setRemember(f.remember);
    for (const k of ["apiBase", "bbKey", "llmKey", "redditCreds", "profile"]) save(k, (f[k] || "").trim());
    save("provider", settings.provider); save("model", settings.model);
    notify("Saved");
  };
  const forget = () => { for (const k of SECRET_KEYS) save(k, ""); setF({ ...f, bbKey: "", llmKey: "", redditCreds: "" }); notify("Keys removed from this device"); };
  const secretProps = { type: "text", class: "secret", autocomplete: "off", autocapitalize: "off", spellcheck: false, "data-1p-ignore": true, "data-lpignore": "true" };
  return html`<section class="tab"><form class="card" onSubmit=${submit} autocomplete="off">
    <h2>Settings</h2>
    <p class="muted small">Keys stay in this browser (${f.remember ? "remembered on this device" : "cleared when the tab closes"}) and are sent only as request headers. The server never stores them.</p>
    <label>Browserbase API key <input ...${secretProps} name="bb-key" value=${f.bbKey} onInput=${set("bbKey")} placeholder="bb_live_…" /></label>
    <label>LLM provider<select value=${settings.provider} onChange=${e => setSettings({ ...settings, provider: e.target.value })}>
      <option value="gemini">Google Gemini</option><option value="claude">Anthropic Claude</option><option value="offline">Offline commands (no LLM)</option></select></label>
    <label>${settings.provider === "claude" ? "Claude" : "Gemini"} API key <input ...${secretProps} name="llm-key" value=${f.llmKey} onInput=${set("llmKey")} placeholder=${settings.provider === "claude" ? "sk-ant-…" : "AIza…"} /></label>
    <label>Model id <span class="muted small">(blank = server default)</span><input ...${secretProps} class="" name="model-id" value=${settings.model} onInput=${e => setSettings({ ...settings, model: e.target.value })} placeholder="e.g. gemini-3.7-flash" /></label>
    <label>Reddit app credentials <span class="muted small">(optional, client_id:secret)</span><input ...${secretProps} name="reddit" value=${f.redditCreds} onInput=${set("redditCreds")} /></label>
    <label>My profile <span class="muted small">(used to fill forms and job applications; no passwords)</span>
      <textarea rows="6" value=${f.profile} onInput=${set("profile")} placeholder=${"Name, email, phone, city, current role, years of experience, notice period, salary expectation, LinkedIn, portfolio…"}></textarea></label>
    <label class="check"><input type="checkbox" checked=${f.remember} onChange=${set("remember")} /> Remember keys on this device</label>
    <details><summary class="small">Advanced</summary>
      <label>API server URL <input value=${f.apiBase} onInput=${set("apiBase")} placeholder=${window.BRAND_PULSE_API || "same origin"} inputmode="url" /></label></details>
    <div class="row"><button class="primary">Save</button><button type="button" class="ghost" onClick=${forget}>Forget keys</button></div>
  </form>
  <div class="card small">
    <b>History storage:</b> ${serverInfo ? (serverInfo.history === "postgres" ? "Postgres (chats, reports and posts are saved)" :
      serverInfo.history_problem ? html`<span class="neg">database unavailable, using temporary memory</span>` : "temporary memory (no database configured)") : "…"}
  </div>
  <p class="muted small center">Brand Pulse · <a href="https://github.com/salimkt/brand-pulse" target="_blank" rel="noopener">source</a></p>
  </section>`;
}

/* ------------------------------------------------------------------ app shell */
const TABS = [["agent", "Agent"], ["insights", "Insights"], ["data", "Data"], ["approvals", "Approvals"], ["settings", "Settings"]];
function App() {
  const [tab, setTab] = useState(() => qs.get("tab") || (load("bbKey") || load("llmKey") ? "agent" : "settings"));
  const [browser, setBrowser] = useState({ running: false, live_url: null });
  const [toast, setToast] = useState(null);
  const [settings, setSettingsRaw] = useState({ provider: load("provider") || "gemini", model: load("model") });
  const setSettings = (s) => { setSettingsRaw(s); save("provider", s.provider); save("model", s.model); };
  const timer = useRef(null);
  const notify = (text, error = false) => { setToast({ text, error }); clearTimeout(timer.current); timer.current = setTimeout(() => setToast(null), 3500); };
  const [serverKey, setServerKey] = useState(false);
  const [serverInfo, setServerInfo] = useState(null);
  useEffect(() => {
    api("/api/config").then(c => {
      setServerKey(!!c.server_browser_key); setServerInfo(c);
      if (load("bbKey") || c.server_browser_key) api("/api/browser").then(setBrowser).catch(() => {});
    }).catch(e => notify("Can't reach the API server: " + e.message, true));
  }, []);
  useEffect(() => { safe(() => history.replaceState(null, "", "?" + new URLSearchParams({ ...Object.fromEntries(qs), tab }))); }, [tab]);
  return html`<div class="app">
    <header class="top"><span class="logo">◉</span> Brand Pulse
      ${browser.running && html`<button class="chip live-pill" onClick=${() => setTab("agent")}><span class="dot"></span>browser live</button>`}</header>
    <main>
      <div hidden=${tab !== "agent"}><${AgentTab} browser=${browser} setBrowser=${setBrowser} notify=${notify} settings=${settings} serverKey=${serverKey} /></div>
      <div hidden=${tab !== "insights"}><${InsightsTab} notify=${notify} goApprovals=${() => setTab("approvals")} /></div>
      <div hidden=${tab !== "data"}><${DataTab} notify=${notify} /></div>
      <div hidden=${tab !== "approvals"}><${ApprovalsTab} notify=${notify} setBrowser=${setBrowser} active=${tab === "approvals"} /></div>
      <div hidden=${tab !== "settings"}><${SettingsTab} settings=${settings} setSettings=${setSettings} notify=${notify} serverInfo=${serverInfo} /></div>
    </main>
    <nav class="tabs">${TABS.map(([id, label]) => html`<button key=${id} class=${tab === id ? "on" : ""} aria-current=${tab === id ? "page" : null} onClick=${() => setTab(id)}>
      <${Icon} d=${ICONS[id]} /><span>${label}</span></button>`)}</nav>
    <${Toast} toast=${toast} />
  </div>`;
}

ReactDOM.createRoot(document.getElementById("root")).render(html`<${App} />`);
if ("serviceWorker" in navigator && location.protocol === "https:") navigator.serviceWorker.register("sw.js").catch(() => {});
