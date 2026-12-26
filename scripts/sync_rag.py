"""
Store the RAG documents in the app database's rag_documents table (pgvector):
  kind 'card'   — every card in knowledge/cards.json
  kind 'schema' — one document per whitelisted table (description + columns)

    python scripts/sync_rag.py --dry-run    # show what would change; writes nothing
    python scripts/sync_rag.py              # create the table if needed, then sync

Run it after every edit to cards.json, TABLE_DESCRIPTIONS or the table and
column lists. Only new or changed documents are embedded; removed ones are
deleted from the table. The app reads these vectors once at startup. Uses the same
DB_* (or SUPABASE_DB_*) and OPENAI_API_KEY settings as the app.
"""
import argparse
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from app.rag import (  # noqa: E402  (app/__init__ loads .env first)
    RAG_TABLE, card_rows, load_cards, openai_embedder, schema_rows, sync_documents,
)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("--dry-run", action="store_true",
                        help="Report what would change without writing or embedding.")
    parser.add_argument("--cards", default=str(PROJECT_ROOT / "knowledge" / "cards.json"),
                        help="Path to the cards file.")
    opts = parser.parse_args(argv)

    import psycopg2
    from app.catalog import SCHEMA_DOCUMENTS   # schema text only: no agents, no pool

    batches = [("card", card_rows(load_cards(opts.cards))),
               ("schema", schema_rows(SCHEMA_DOCUMENTS))]
    from app import dbconf
    if not dbconf.configured():
        sys.exit("DB_HOST and DB_PASSWORD (or SUPABASE_DB_HOST / SUPABASE_DB_PASSWORD) must be set.")
    if not opts.dry_run and not os.getenv("OPENAI_API_KEY"):
        sys.exit("OPENAI_API_KEY must be set to embed the cards.")

    conn = psycopg2.connect(**dbconf.conn_kwargs(), connect_timeout=10, application_name="aia-sync-rag")
    try:
        embed = None if opts.dry_run else openai_embedder(timeout=60)
        summaries = [sync_documents(conn, kind, docs, embed, dry_run=opts.dry_run)
                     for kind, docs in batches]
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    for summary in summaries:
        print(f"[{summary['kind']}] {summary['total']} document(s), {summary['unchanged']} unchanged.")
        print(f"  {'Would upsert' if opts.dry_run else 'Upserted'} {len(summary['upserted'])}: "
              f"{', '.join(summary['upserted']) or '-'}")
        print(f"  {'Would delete' if opts.dry_run else 'Deleted'} {len(summary['deleted'])}: "
              f"{', '.join(summary['deleted']) or '-'}")
    if not opts.dry_run:
        print(f"public.{RAG_TABLE} is in sync.")


if __name__ == "__main__":
    main()
