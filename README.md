# Brand Pulse

**A mobile-first browser agent. From your phone you can drive a real Chrome in the cloud, apply for jobs, summarise email, search the news, track how a product is talked about, approve posts, and clean up sales data.**

![CI](https://github.com/salimkt/brand-pulse/actions/workflows/ci.yml/badge.svg)

- **Live app:** https://salimkt.github.io/brand-pulse/ (open it on your phone; *Add to Home Screen* installs it). Bring your own Browserbase and Gemini keys in Settings.
- **API:** https://brand-pulse-api-lqys.onrender.com/docs (Render free tier: the first request after it has been idle takes about 50 s)

- **Stack:** React 18 (no build step, PWA) · FastAPI · LangGraph agent · Gemini (or Claude) · Browserbase + Playwright over CDP · pytest · GitHub Actions
- **Runs on:** any phone browser (Android or iOS) and can be installed to the home screen. You don't need a native app.

| Agent + live browser | Product insights | Human approval | Data fixes |
|---|---|---|---|
| ![agent](docs/screenshots/1-agent-live-browser.jpg) | ![insights](docs/screenshots/2-insights.jpg) | ![approvals](docs/screenshots/3-approvals.jpg) | ![data](docs/screenshots/4-data-fix.jpg) |

---

## Why the browser isn't on the phone

A web page on a phone **cannot control other sites or tabs**. The browser sandbox blocks it, social sites refuse to load in iframes, and mobile Chrome has no extensions. Brand Pulse therefore splits the work:

```mermaid
flowchart LR
    P["Phone: React PWA<br/>chat · live view · insights · approvals · data"] -- "HTTPS + keys in headers<br/>X-BB-API-Key, X-LLM-API-Key" --> A["FastAPI on Render (free)"]
    A --> G["LangGraph agent<br/>Gemini tool-calling loop"]
    G -- "Playwright over CDP" --> B[("Browserbase<br/>real Chrome in the cloud")]
    B -. "interactive live view (iframe)" .-> P
    G --> S["Google News · Hacker News<br/>Reddit (OAuth) · YouTube (API)"]
    G -- "draft only" --> Q["Approval queue"]
    Q -- "person approves on phone" --> B
```

- **The agent drives a real Chrome at Browserbase.** The phone shows Browserbase's live view, so you can watch the agent, take over, or **sign in yourself**. Sign-ins to Gmail, LinkedIn and job sites persist through a Browserbase *context*.
- **The Render server needs no Chromium.** Playwright only connects over CDP, which is why the free 512 MB tier is enough.

## What it does

| Tab | What it does |
|---|---|
| **Agent** | Chat with a Gemini agent that opens links, searches, reads pages, clicks, types, fills forms (`form_fields`, select, checkbox, CV upload), summarises email (Gmail in the live browser, or uploaded `.eml`/`.mbox`) and finds jobs. A **profile** you write once fills application forms. |
| **Insights** | Product "buzz" over 7–90 days: mentions, sentiment, weekly trend, share of voice against competitors, top mentions, and **gaps**. Gaps are channels with no presence or unanswered negative threads, each with a suggested post. |
| **Approvals** | The agent can only **draft** posts. Approving one opens the platform's composer, pre-filled, in your live browser. You tap Post, or let the agent press it. |
| **Data** | Upload a leads, accounts or listings CSV. It finds missing values, duplicates, invalid or typo emails (`gmial.com`), phone/date/number formats, URLs and capitalisation. Accept fixes one by one, then download or share the fixed CSV. |
| **History** | Chats (Agent → *History*), past Insights reports and the approval queue are saved in **Postgres**. The agent's memory (LangGraph checkpoints) is saved there too, so a conversation continues after a server restart. |
| **Accounts** | Optional sign-in. A signed-in user's keys, model choices and profile are saved **encrypted** (Fernet, `APP_SECRET`) in Postgres and work on any device. The API only ever returns the last 4 characters. Passwords are scrypt-hashed; sessions are random bearer tokens stored as SHA-256. |
| **Resilient models** | Each request retries transient errors (503 overload, 429). It then tries other Gemini models (`GEMINI_FALLBACK_MODELS`), then a **free backup model** (Groq, OpenRouter `:free` or Cerebras). **List models** in Settings asks each provider which models your key can call. Replies show which model answered. |
| **Settings** | Keys, model, profile. Keys are kept in the browser's **sessionStorage** (or localStorage if you tick *Remember*). |

## Safety design

- **Bring your own keys:**
  - The phone sends the Browserbase and Gemini keys as headers on each request.
  - The server keeps them in memory only for the request or live session, and never logs or stores them.
  - On disk it keeps only a SHA-256 fingerprint mapped to the Browserbase context id. `test_keys_are_never_written_to_disk` checks this.
- **Final actions need consent:**
  - `click` refuses Submit, Apply, Send, Post, Pay, Buy or Delete unless the agent passes `confirmed=true`.
  - The system prompt allows that only after the user agrees in chat. `test_submit_click_is_gated_until_confirmed` checks this.
- **No passwords, codes or CAPTCHAs:**
  - `type_text` refuses password fields.
  - The agent asks you to sign in through the live view instead.
- **Posting always goes through a person:**
  - Publishing isn't an agent tool. The agent can only draft.
  - Prefer official APIs for anything at volume: LinkedIn and Instagram ban automated accounts.
- **Uploaded files** (CV, email exports) stay in server memory only and are dropped on restart.

## Run locally

```bash
make setup   # Python 3.12 venv
make run     # http://localhost:8000
```

Open the app, go to **Settings** and paste:
- a **Browserbase API key** (browserbase.com, free plan)
- a **Gemini API key** (aistudio.google.com). Without it, the agent runs *offline commands*: `open example.com`, `search …`, `news …`, `analyze Figma vs Canva`, `read`, `click …`, `fields`, `files`.

Optional sources:
- **Reddit:** a free "script" app's `client_id:secret` in Settings. Reddit blocks anonymous API calls.
- **YouTube:** set `YOUTUBE_API_KEY` on the server.

## History database

Set `DATABASE_URL` to any Postgres database. Tables (`bp_*`) and LangGraph checkpoint tables are created on startup. Without a database, or while it's asleep, the app runs on in-memory history. It retries every minute and switches over once the database answers, and Settings shows which storage is in use. Only key **fingerprints** are stored, never the keys themselves.

Free Postgres hosts that need no card:

| Provider | Free tier | Catch |
|---|---|---|
| **Neon** (recommended) | Free with no time limit; about 0.5–1 GB per project | Scales to zero and wakes in about a second, automatically. Compute pauses if you hit the monthly limits. |
| Supabase | 500 MB, 2 projects | Pauses after 1 week of inactivity, and you restore it by hand |
| Aiven | 1 CPU, 1 GB RAM, 1 GB storage | Powered off when inactive, and you power it on again by hand |

## Deploy (free)

- **API on Render:** New → Blueprint → this repo, which uses [`render.yaml`](render.yaml). Don't set any keys on the server. The free tier sleeps after 15 minutes, so the first request takes about 50 s.
- **Frontend on GitHub Pages:** set Settings → Pages → Source to *GitHub Actions*. [`pages.yml`](.github/workflows/pages.yml) writes `config.js` from the repo variable `BRAND_PULSE_API` (the Render URL). Render may add a suffix to the service name, so copy the exact URL from the dashboard.
- **Browser:** the Browserbase free plan gives limited browser minutes. Press **Stop** in the live view when you're done.

## Tests

```bash
make test   # 25 tests: analytics, data fixes, approvals, key handling, submit gate, agent loop, API, history
# Postgres tests use TEST_DATABASE_URL, or an embedded server: pip install -r requirements-dev.txt
```

## Project layout

```
app/
  api.py        FastAPI: browser, chat, insights, posts, files, data
  agent.py      LangGraph tool-calling agent + offline command mode + submit gate
  browser.py    Browserbase REST + Playwright CDP actions (open, search, click, type, forms, upload)
  sources.py    Google News RSS, Hacker News, Reddit OAuth, YouTube API
  analytics.py  sentiment, trend, share of voice, gaps -> suggested posts
  posts.py      approval queue + pre-filled composers (X, LinkedIn, Reddit)
  datafix.py    CSV checks and fixes
  files.py      in-memory uploads (PDF/DOCX/EML/MBOX text extraction)
  llm.py        Gemini / Claude / offline switch
  db.py         history store (Postgres or memory) + LangGraph Postgres checkpointer
web/            React PWA (index.html, app.js, style.css, manifest, service worker)
```

## Limitations

- Sentiment uses a lexicon over the sentences that mention the product. It's fast and transparent, but it isn't a trained model.
- X/Twitter and Instagram have no free search API, so they appear only as posting targets. You can also browse them in the live browser.
- Gemini model ids change often. If the default doesn't work, set *Model id* in Settings.

## License

MIT
