"""Where the app keeps its own data (dashboards, pins, flags, settings, edits,
traces, the question log and the knowledge-base vectors): one Postgres
database. Only settings here, no connection, so scripts can import it.

    DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD, DB_SSLMODE, DB_SSLROOTCERT
    DB_SCHEMA     the schema the app's tables live in (default public)
    DB_LOG_TABLE  the question log table (default question_logs)

Each DB_* setting falls back to the older SUPABASE_DB_* name (and
SUPABASE_LOG_TABLE), so a Supabase .env keeps working. A DB_* setting that is
present but blank wins over its SUPABASE_DB_* fallback: DB_HOST= turns the
database off.

The app's SQL names its tables without a schema. With DB_SCHEMA set, every
connection starts with search_path = <schema>, public: the app's tables are
created and found in <schema>, and extensions installed in public (pgvector,
pgcrypto) still resolve. That lets the app share a database with other
systems (the Azure "cpc" database) without touching their tables.
"""
import os
import re

_SCHEMA_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def _get(name: str, default: str = "") -> str:
    value = os.getenv(f"DB_{name}")
    if value is None:
        value = os.getenv(f"SUPABASE_DB_{name}", default)
    return value.strip()


def schema() -> str:
    """The app's schema; 'public' when unset. A name that is not a plain
    lower-case identifier stops the start, as it goes into search_path."""
    name = _get("SCHEMA", "public") or "public"
    if not _SCHEMA_NAME.match(name):
        raise RuntimeError(f"DB_SCHEMA={name!r} is not a plain lower-case identifier (letters, digits, _).")
    return name


def log_table() -> str:
    return (os.getenv("DB_LOG_TABLE") or os.getenv("SUPABASE_LOG_TABLE") or "question_logs").strip()


def conn_kwargs() -> dict:
    """psycopg2.connect() keyword arguments. Discrete fields, never a URL, so
    any password works without escaping."""
    kw = {
        "host": _get("HOST"),
        "port": _get("PORT", "5432") or "5432",
        "dbname": _get("NAME", "postgres") or "postgres",
        "user": _get("USER", "postgres") or "postgres",
        "password": os.getenv("DB_PASSWORD") if os.getenv("DB_PASSWORD") is not None
        else os.getenv("SUPABASE_DB_PASSWORD", ""),
        # require = encrypted; verify-full also checks the certificate (DB_SSLROOTCERT).
        "sslmode": _get("SSLMODE", "require") or "require",
    }
    if _get("SSLROOTCERT"):
        kw["sslrootcert"] = _get("SSLROOTCERT")
    s = schema()
    if s != "public":
        kw["options"] = f"-c search_path={s},public"
    return kw


def configured() -> bool:
    kw = conn_kwargs()
    return bool(kw["host"] and kw["password"])
