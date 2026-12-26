# AI Assistant

A chat assistant for analytics over a lending database. Users ask questions in
plain English; an LLM agent writes the SQL, every query is validated before it
runs, and answers come back as text, charts and tables that can be pinned to
dashboards.

> **Sample project.** The company name ("Acme Lending"), database schema,
> lender codes, hospitals, people and figures in this repository are all
> invented for demonstration.

## Features

- **Natural-language questions to SQL** with an LLM agent (OpenAI Agents SDK,
  optional Claude for complex questions through LiteLLM).
- **SQL guard**: model-written SQL is checked with text rules and a sqlglot
  parse, and may only touch whitelisted tables and columns.
- **Knowledge cards**: business rules and glossary terms the agent follows,
  with optional retrieval (RAG, pgvector).
- **Charts, tables and dashboards**: pin any answer, build saved dashboards,
  and browse fixed reports with filters and drill-downs.
- **Conversation memory** per user and per tab, daily usage limits, and
  feature flags that roll out to testers first.
- **Token-based login** with roles and login throttling.

## Tech stack

FastAPI · Jinja2 · PostgreSQL (pgvector) · sqlglot · OpenAI Agents SDK ·
Docker · GitHub Actions · pytest

## Layout

| Path | What it is |
|---|---|
| `app/main.py` | FastAPI app: pages, login, `/api/ask` and the routers |
| `app/agent.py` | The agent's tools, model routing and `ask_agent()` |
| `app/prompt.py` | Instructions, knowledge cards, optional RAG |
| `app/catalog.py` | Tables and columns the agent may use; schema text from `schema.json` |
| `app/sql_guard.py` | Validation of model-written SQL |
| `app/metabase.py` | Query client: direct read-only Postgres, or Metabase |
| `app/memory.py` | Conversation memory and stored answers |
| `app/dashboards.py`, `app/explore.py`, `app/flags.py` | Saved dashboards, fixed reports, feature flags |
| `knowledge/cards.json` | Business rules and glossary for the agent |
| `schema.json` | Sample database schema |
| `scripts/seed_demo_db.py` | Builds and fills the demo database |
| `render.yaml` | One-click Render deployment |
| `templates/` | Pages (Jinja2) and the shared chart toolkit |
| `tests/` | pytest suite |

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
