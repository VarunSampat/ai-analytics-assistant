"""Keep only the whitelisted tables in schema.json.

The app reads schema.json (Metabase metadata, GET /api/database/:id/metadata)
for the tables in app/catalog.py TABLE_WHITELIST only. A full pull describes
every table in the production database (13 MB, 442 tables); the slim file is
faster to load at startup and does not publish the rest of the schema.

After adding a table to TABLE_WHITELIST, re-pull the full metadata from
Metabase and slim it again:

    python scripts/slim_schema.py full-metadata.json schema.json
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.catalog import TABLE_WHITELIST  # noqa: E402

# Database-level keys worth keeping; the rest (sync schedules, settings,
# feature lists) is not used by the app.
KEEP = ("id", "name", "engine", "dbms_version", "timezone", "updated_at")


def main(src, dst):
    meta = json.loads(Path(src).read_text(encoding="utf-8"))
    wanted = {t.lower() for t in TABLE_WHITELIST}
    tables = [t for t in meta.get("tables", []) if (t.get("name") or "").lower() in wanted]
    missing = wanted - {(t.get("name") or "").lower() for t in tables}
    if missing:
        sys.exit(f"Not in {src}: {', '.join(sorted(missing))}. Pull fresh metadata from Metabase.")
    slim = {k: meta[k] for k in KEEP if k in meta}
    slim["tables"] = sorted(tables, key=lambda t: t["name"])
    Path(dst).write_text(json.dumps(slim, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{len(tables)} of {len(meta.get('tables', []))} tables kept -> {dst} "
          f"({Path(dst).stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
