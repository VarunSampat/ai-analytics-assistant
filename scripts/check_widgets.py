"""Dry run: which pinned dashboard widgets would the current SQL guard refuse?

Widgets re-run their stored SQL through the guard on every refresh, so a
stricter guard can turn an existing widget into "This widget's query is no
longer allowed". Run this BEFORE deploying a guard change:

    python scripts/check_widgets.py

Read-only: one SELECT on dashboard_widgets / dashboards over the app's
DB_* (or SUPABASE_DB_*) settings. Nothing is changed and no query is sent
to Metabase. Exit code 1 when any widget would be refused.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.sql_guard import _validate_sql  # noqa: E402  (app/__init__ loads .env first)


def main():
    import psycopg2
    from app import dbconf
    if not dbconf.configured():
        sys.exit("DB_HOST and DB_PASSWORD (or SUPABASE_DB_HOST / SUPABASE_DB_PASSWORD) must be set.")
    conn = psycopg2.connect(**dbconf.conn_kwargs(), connect_timeout=10, application_name="aia-check-widgets")
    try:
        conn.set_session(readonly=True)
        with conn.cursor() as cur:
            cur.execute("""SELECT w.id, w.title, d.name, d.shared, w.sql
                           FROM dashboard_widgets w
                           JOIN dashboards d ON d.id = w.dashboard_id
                           ORDER BY d.shared DESC, d.name, w.position""")
            rows = cur.fetchall()
    finally:
        conn.close()

    refused = 0
    for wid, title, dash, shared, sql in rows:
        problem = _validate_sql((sql or "").strip().rstrip(";").strip())
        if problem:
            refused += 1
            where = "Default" if shared else "My"
            print(f"REFUSED  [{where}] {dash} / {title} ({wid})\n         {problem}")
    print(f"\n{len(rows)} widget(s) checked, {refused} would be refused.")
    sys.exit(1 if refused else 0)


if __name__ == "__main__":
    main()
