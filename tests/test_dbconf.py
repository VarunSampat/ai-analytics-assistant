"""The app database settings (app/dbconf.py): DB_* first, SUPABASE_DB_* as the
fallback, and an optional schema so the app can share a database."""
import re
from pathlib import Path

import pytest

from app import dbconf

ROOT = Path(__file__).resolve().parents[1]
NAMES = ("HOST", "PORT", "NAME", "USER", "PASSWORD", "SSLMODE", "SSLROOTCERT", "SCHEMA")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for n in NAMES:
        monkeypatch.delenv(f"DB_{n}", raising=False)
        monkeypatch.delenv(f"SUPABASE_DB_{n}", raising=False)
    monkeypatch.delenv("DB_LOG_TABLE", raising=False)
    monkeypatch.delenv("SUPABASE_LOG_TABLE", raising=False)


def test_supabase_names_still_work(monkeypatch):
    monkeypatch.setenv("SUPABASE_DB_HOST", "aws-0.pooler.supabase.com")
    monkeypatch.setenv("SUPABASE_DB_PASSWORD", "p%ss?word#1")
    monkeypatch.setenv("SUPABASE_DB_USER", "postgres.ref")
    kw = dbconf.conn_kwargs()
    assert kw["host"] == "aws-0.pooler.supabase.com" and kw["password"] == "p%ss?word#1" and kw["user"] == "postgres.ref"
    assert kw["dbname"] == "postgres" and kw["port"] == "5432" and kw["sslmode"] == "require"
    assert "options" not in kw and dbconf.schema() == "public" and dbconf.configured()


def test_db_names_win_and_set_the_schema(monkeypatch):
    monkeypatch.setenv("SUPABASE_DB_HOST", "old.supabase.com")
    monkeypatch.setenv("SUPABASE_DB_PASSWORD", "old")
    monkeypatch.setenv("DB_HOST", "pg.example.azure.com")
    monkeypatch.setenv("DB_PASSWORD", "new")
    monkeypatch.setenv("DB_NAME", "cpc")
    monkeypatch.setenv("DB_USER", "sandbox")
    monkeypatch.setenv("DB_SCHEMA", "ai_assistant")
    kw = dbconf.conn_kwargs()
    assert (kw["host"], kw["password"], kw["dbname"], kw["user"]) == ("pg.example.azure.com", "new", "cpc", "sandbox")
    # Tables are created and found in the app's schema; extensions in public still resolve.
    assert kw["options"] == "-c search_path=ai_assistant,public"


def test_a_blank_db_host_turns_the_database_off(monkeypatch):
    monkeypatch.setenv("SUPABASE_DB_HOST", "old.supabase.com")
    monkeypatch.setenv("SUPABASE_DB_PASSWORD", "old")
    monkeypatch.setenv("DB_HOST", "")
    assert not dbconf.configured()


@pytest.mark.parametrize("bad", ["AIA", "ai-assistant", "aia;drop", "x,public"])
def test_a_schema_name_goes_into_search_path_only_when_plain(monkeypatch, bad):
    monkeypatch.setenv("DB_SCHEMA", bad)
    with pytest.raises(RuntimeError):
        dbconf.conn_kwargs()


def test_the_log_table(monkeypatch):
    assert dbconf.log_table() == "question_logs"
    monkeypatch.setenv("SUPABASE_LOG_TABLE", "old_logs")
    assert dbconf.log_table() == "old_logs"
    monkeypatch.setenv("DB_LOG_TABLE", "new_logs")
    assert dbconf.log_table() == "new_logs"


def test_the_apps_sql_names_no_schema():
    """A table written as public.x would miss DB_SCHEMA: the app's SQL leaves
    the schema to search_path. (sql_guard.py reads the model's SQL, not ours.)"""
    hits = []
    for p in (ROOT / "app").glob("*.py"):
        if p.name in ("sql_guard.py", "dbconf.py"):
            continue
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"\bpublic\.[A-Za-z_{]", line):
                hits.append(f"{p.name}:{i}")
    assert not hits, hits
