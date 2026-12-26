# AI Assistant: ask your lending data anything

An analytics assistant for a lending business. Sales and operations teams ask
questions in plain English ("lender wise RAG split of QEC this month") and get
an answer in seconds, as a table and a chart they can filter, drill into and
pin to a shared pinboard.

**Live demo:** _add your Render link here_ → click **Try the live demo**, no sign-up.

> Everything in this repository and the demo is sample data: the company
> ("Acme Lending"), lenders, hospitals, people and numbers are invented.

![Home](docs/screenshots/2-home.png)

## The problem

In a lending business that works through hospitals, every team runs on the
same handful of numbers: qualified leads (QEC), disbursals (DO), settlements,
and how each city, hospital, salesperson and lender is doing against target.

Before this tool, getting one of those numbers meant asking the data team or
waiting for a scheduled dashboard. Questions came in all day from sales heads,
regional managers and leadership, each slightly different ("same, but only
for Pune", "and versus last month?"). Answers were slow, and two people often
got two different numbers for the "same" metric.

## Who it is for

| User | What they need |
|---|---|
| Salespeople (BDs) | Their own hospitals vs target, today, on a phone |
| Regional and city heads | Their region at a glance, who is behind, where to push |
| Leadership | One trusted number per metric, trend over time |
| Data team | Fewer ad-hoc requests, and one place that defines each metric |

## What I built

- **Chat that answers with data.** An LLM agent turns the question into SQL,
  runs it, and explains the result. Every answer comes with a table and a
  chart that can be switched, filtered, drilled into, downloaded and pinned.
- **Verified dashboards.** The numbers people check every day (city
  performance, lender funnel, GTM summary, weekly review, Express Discharge
  funnel) are fixed, reviewed reports with filters and drill-downs, marked
  ✓ Verified, so the most important numbers never depend on an AI guess.
- **Instant answers.** Common questions are answered straight from those
  verified dashboards, in under a second, with no AI involved and the same
  numbers as the dashboard.
- **Pinboards.** Any answer can be pinned; team pinboards are shared and
  refresh themselves.
- **A daily bulletin.** A daily run-rate (DRR) message lists the cities and
  salespeople below 80% of target, ready to post to the team.
- **An admin portal.** Region maps, feature flags, usage limits, models and
  saved answers, all changeable without a deploy.

![Chat answer](docs/screenshots/3-chat-answer.png)

## Key product decisions

1. **Trust before magic.** A wrong number is worse than a slow one. The most
   used metrics come from verified, rule-checked reports; the AI handles the
   long tail. Every answer says where its numbers came from and when the data
   was last updated, and instant answers say "no AI was used".
2. **One definition per metric.** Business rules (what counts as a QEC, which
   disbursals are valid, how targets are pro-rated by working days) live in
   one set of knowledge cards that the AI, the dashboards and the bulletin all
   follow, so the chat and the dashboard never disagree.
3. **Safety by design.** The AI can only read, and only from an approved list
   of tables and columns. Every query it writes is checked before it runs,
   personal data columns are blocked, and off-topic questions are refused.
4. **Roll out to testers first.** Every new feature ships behind a flag,
   goes to a tester login first, and reaches everyone once it has proved
   itself, with no redeploy needed.
5. **Keep costs predictable.** Repeated questions rerun their saved query
   instead of calling the AI again, simple questions go to a cheaper model,
   and daily caps stop runaway usage.
6. **Speak the user's language.** Suggested questions use the team's own
   words, and a glossary explains every term (QEC, DO, TvA, DRR...) right
   where it appears.

![Pinboard](docs/screenshots/4-pinboard.png)

## How I would measure success

| Goal | Metric |
|---|---|
| Faster answers | Median time from question to answer; share of ad-hoc requests to the data team that went away |
| Adoption | Weekly active users by role; questions per user per week; pinboards created |
| Trust | Share of answers from verified data; "wrong number" reports; repeat questions after an answer |
| Cost | AI cost per answered question; share of questions answered without AI |

## More screens

| | |
|---|---|
| ![City performance](docs/screenshots/5-city-performance.png) | ![GTM summary](docs/screenshots/7-gtm-summary.png) |
| ![Glossary](docs/screenshots/6-glossary.png) | ![Express Discharge funnel](docs/screenshots/8-express-discharge-funnel.png) |
| ![Sign-in](docs/screenshots/1-sign-in.png) | ![Mobile](docs/screenshots/9-mobile-home.png) |

## Tech stack

FastAPI · Jinja2 · PostgreSQL (pgvector) · sqlglot · OpenAI Agents SDK ·
ECharts · Docker · GitHub Actions · pytest (460+ tests)

## Layout

| Path | What it is |
|---|---|
| `app/main.py` | FastAPI app: pages, login, `/api/ask` and the routers |
| `app/agent.py` | The agent's tools, model routing and `ask_agent()` |
| `app/prompt.py`, `knowledge/cards.json` | Instructions and the business rules the agent follows |
| `app/catalog.py`, `schema.json` | The tables and columns the agent may use |
| `app/sql_guard.py` | Validation of model-written SQL |
| `app/answers.py` | Instant answers from the verified dashboards |
| `app/explore.py` and friends | The verified dashboards |
| `app/dashboards.py` | Pinboards |
| `app/flags.py` | Feature flags |
| `templates/` | Pages and the shared chart toolkit |
| `scripts/seed_demo_db.py` | Builds the demo database |
| `render.yaml` | One-click Render deployment |

## Demo data

`scripts/seed_demo_db.py` builds the whole loan database from `schema.json`
and fills it with invented, internally consistent data: about 15,000
applications since April 2024 across 34 hospitals in 12 cities, 30 sales
staff with monthly targets, four lenders with their responses, payouts,
settlements, cross-sells and Express Discharge stages. It is random but
repeatable, and every phone number starts with 90000.

```bash
DATA_DATABASE_URL=postgresql://user:pass@localhost:5432/demo python scripts/seed_demo_db.py --yes
```

With `DATA_DATABASE_URL` set the app queries that database directly, in
read-only transactions, instead of going through Metabase.

## Deploy on Render

1. In Render: **New > Blueprint**, pick this repository. `render.yaml` creates
   a free Postgres and the web service, wired together.
2. Fill in the three secrets it asks for: `OPENAI_API_KEY`, `ADMIN_USERNAME`,
   `ADMIN_PASSWORD`.
3. On first start the container seeds the demo data (about a minute), then
   serves the app at `https://<service>.onrender.com`. It reseeds by itself
   when the data is more than three days old, so "this month" always has data.

Free instances sleep when idle (the first request wakes them in about a
minute) and forget chat memory on restart. Render's free Postgres expires
after 30 days; create a new one and redeploy, and the data seeds again.

## Run locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env          # fill it in; APP_DEBUG=true for a throwaway key
uvicorn app.main:app --reload
pytest
```

## Run with Docker

```bash
docker build -t ai-assistant .
docker run --env-file .env -p 8000:8000 ai-assistant
```

`scripts/start.sh` is the entry point: it seeds the demo data when
`SEED_DEMO_DATA=true`, then starts uvicorn on `$PORT` (default 8000).

Run one worker process: conversation memory and the daily cap live in memory.
