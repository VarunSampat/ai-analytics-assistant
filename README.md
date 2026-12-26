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
| `app/metabase.py` | Query client for the data source |
| `app/memory.py` | Conversation memory and stored answers |
| `app/dashboards.py`, `app/explore.py`, `app/flags.py` | Saved dashboards, fixed reports, feature flags |
| `knowledge/cards.json` | Business rules and glossary for the agent |
| `schema.json` | Sample database schema |
| `templates/` | Pages (Jinja2) and the shared chart toolkit |
| `tests/` | pytest suite |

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

Run one worker process: conversation memory and the daily cap live in memory.
