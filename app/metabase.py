"""Metabase API client: every query to the loan database goes through here."""
import json
import os

import requests

# ----------------------------------------------------------------------
#  METABASE CONFIG (read from environment — nothing hardcoded).
# ----------------------------------------------------------------------
METABASE_URL = os.getenv("METABASE_URL", "").rstrip("/")
METABASE_API_KEY = os.getenv("METABASE_API_KEY", "")
# Database id is an integer in Metabase; default to 0 if unset (will error clearly).
try:
    METABASE_DATABASE_ID = int(os.getenv("METABASE_DATABASE_ID", "0"))
except ValueError:
    METABASE_DATABASE_ID = 0


def _metabase_query(sql: str, timeout: int = 30) -> dict:
    """Run one native SQL query through the Metabase API. Returns {"rows": [...]}
    (each row a dict of column -> str/None) or {"error": "..."}; never raises.
    No validation happens here — callers that run model-written SQL must call
    _validate_sql first."""
    # Config sanity check — fail with a clear message rather than a cryptic HTTP error.
    if not METABASE_URL or not METABASE_API_KEY or not METABASE_DATABASE_ID:
        print(f"[TOOL] config missing -> URL={bool(METABASE_URL)} "
              f"KEY={bool(METABASE_API_KEY)} DBID={METABASE_DATABASE_ID}")
        return {"error": "Metabase is not configured. Set METABASE_URL, "
                         "METABASE_API_KEY, and METABASE_DATABASE_ID."}

    try:
        # Metabase wants the SQL WITHOUT a trailing semicolon in native.query.
        sql_for_metabase = sql

        resp = requests.post(
            f"{METABASE_URL}/api/dataset",
            headers={
                "Content-Type": "application/json",
                "X-API-KEY": METABASE_API_KEY,
            },
            json={
                "database": METABASE_DATABASE_ID,
                "type": "native",
                "native": {"query": sql_for_metabase, "template-tags": {}},
                "parameters": [],
            },
            timeout=timeout,
        )

        print(f"[TOOL] Metabase responded HTTP {resp.status_code}")

        # Metabase returns 200 OR 202 for successful query results (202 is used
        # when results are delivered). Treat both as success; anything else is a
        # real HTTP failure (bad auth, bad URL, etc.).
        if resp.status_code not in (200, 202):
            # Not a SQL error (those come back as 202 with an error in the
            # body, below): auth, URL or server trouble. Details stay in the log.
            print(f"[TOOL] Metabase HTTP error body: {resp.text[:300]}")
            return {"error": f"The database service returned HTTP {resp.status_code}. Try again shortly."}

        payload = resp.json()

        # Metabase signals SQL errors inside the body. It returns HTTP 202 with BOTH
        # an "error" string AND a data object ({"rows": [], "cols": []}) — that data
        # object is truthy, so a `not payload.get("data")` guard let every SQL error
        # through as a silent empty result and the agent reported it as "no records
        # found". Check for actual ROWS instead: an error with no rows IS an error,
        # while an error alongside real rows still never discards them.
        _payload_rows = (payload.get("data") or {}).get("rows") if isinstance(payload, dict) else None
        if isinstance(payload, dict) and payload.get("error") and not _payload_rows:
            print(f"[TOOL] Metabase in-body error: {str(payload.get('error'))[:300]}")
            return {"error": f"Metabase query error: {payload.get('error')}"}

        data = payload.get("data", {}) if isinstance(payload, dict) else {}
        raw_rows = data.get("rows", [])          # list of row arrays
        cols_meta = data.get("cols", [])         # list of column metadata dicts

        # Build clean, unique column names from the cols metadata.
        raw_columns = [c.get("display_name") or c.get("name") or "" for c in cols_meta]
        columns, seen = [], {}
        for idx, name in enumerate(raw_columns):
            clean = name if name else f"result_{idx + 1}"
            if clean in seen:
                seen[clean] += 1
                clean = f"{clean}_{seen[clean]}"
            else:
                seen[clean] = 1
            columns.append(clean)

        # Metabase returns rows as arrays aligned to cols; zip into dicts to match
        # the shape the frontend table + CSV/XLSX export expect.
        rows = []
        for row in raw_rows:
            row_data = {}
            for col_name, value in zip(columns, row):
                if value is None:
                    row_data[col_name] = None
                elif isinstance(value, (dict, list)):
                    row_data[col_name] = json.dumps(value)  # flatten nested JSON cells
                else:
                    row_data[col_name] = str(value)
            rows.append(row_data)

        # /api/dataset stops at 2,000 rows and says so in rows_truncated.
        truncated = bool(data.get("rows_truncated")) or len(raw_rows) >= _METABASE_PAGE_ROWS
        return {"rows": rows, "truncated": truncated}

    except requests.exceptions.RequestException as net_err:
        # Network/timeout problems reaching Metabase.
        print(f"[TOOL] Metabase connection error: {net_err}")
        return {"error": "Could not reach the database service. Try again shortly."}
    except Exception as err:
        # Returning (not raising) lets the agent SEE the error and self-correct.
        print(f"[TOOL] query error: {err}")
        return {"error": str(err)}


def _metabase_query_all(sql: str, timeout: int = 180) -> dict:
    """Like _metabase_query, but returns EVERY row. /api/dataset stops at
    2,000 rows; the export endpoint /api/dataset/json does not. It takes the
    query as a JSON body (the form-encoded version is blocked in front of
    Metabase) and gives rows as dicts with real numbers and dates. Used by the
    fixed dashboards, whose fixed SQL is validated by the caller."""
    if not METABASE_URL or not METABASE_API_KEY or not METABASE_DATABASE_ID:
        return {"error": "Metabase is not configured."}
    try:
        resp = requests.post(
            f"{METABASE_URL}/api/dataset/json",
            headers={"X-API-KEY": METABASE_API_KEY},
            json={"query": {"database": METABASE_DATABASE_ID, "type": "native",
                            "native": {"query": sql, "template-tags": {}}, "parameters": []}},
            timeout=timeout,
        )
        if resp.status_code != 200:
            print(f"[TOOL] Metabase export HTTP {resp.status_code}: {resp.text[:300]}")
            return {"error": f"The database service returned HTTP {resp.status_code}."}
        payload = resp.json()
        # A failed query comes back as HTTP 200 with a status object, not a list.
        if not isinstance(payload, list):
            return {"error": f"Metabase query error: {str(payload.get('error') or payload)[:300]}"}
        return {"rows": payload}
    except requests.exceptions.RequestException as net_err:
        print(f"[TOOL] Metabase export connection error: {net_err}")
        return {"error": "Could not reach the database service."}
    except Exception as err:
        return {"error": str(err)}


# Metabase's /api/dataset returns at most this many rows.
_METABASE_PAGE_ROWS = 2000
# Most rows one answer brings back. Bigger results are cut here, and the user
# is told. The browser draws the first TABLE rows and downloads have them all.
_ROW_CAP = 50_000
# Rows the AI is shown from a result; it gets the true count too. It needs a
# sample to describe the answer, not every row (cost, and its input limit).
_AI_SAMPLE_ROWS = 200


def _fetch_rows(sql: str, timeout: int = 60) -> dict:
    """Every row of a query, up to _ROW_CAP: {"rows", "capped"} or {"error"}.

    The normal endpoint runs first, so answers under Metabase's 2,000-row
    limit behave exactly as before (it also keeps duplicate column names
    apart). When that limit cut the result, the same query runs again through
    the export endpoint, which has no limit, wrapped in LIMIT _ROW_CAP + 1.
    "capped" means the result was cut and is partial."""
    first = _metabase_query(sql, timeout=timeout)
    if "error" in first:
        return first
    if not first.get("truncated"):
        return {"rows": first["rows"], "capped": False}
    full = _metabase_query_all(f"SELECT * FROM ({sql}) AS full_result LIMIT {_ROW_CAP + 1}",
                               timeout=max(timeout, 180))
    cols = list(first["rows"][0].keys()) if first["rows"] else []
    if "error" in full or (full["rows"] and len(full["rows"][0]) < len(cols)):
        # Export failed, or it merged two columns with the same name: keep
        # the 2,000 rows and say the answer is partial.
        print(f"[TOOL] full fetch not used: {full.get('error') or 'duplicate column names'}")
        return {"rows": first["rows"], "capped": True}
    rows = [{k: (None if v is None else json.dumps(v) if isinstance(v, (dict, list)) else str(v))
             for k, v in r.items()} for r in full["rows"]]
    capped = len(rows) > _ROW_CAP
    print(f"[TOOL] result over {_METABASE_PAGE_ROWS} rows: fetched {min(len(rows), _ROW_CAP)} in full"
          + (f" (cut at {_ROW_CAP})" if capped else ""))
    return {"rows": rows[:_ROW_CAP], "capped": capped}
