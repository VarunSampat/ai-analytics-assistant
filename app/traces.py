"""
Chat trace: how each answer was built, one row per question, for the admin
portal ("Chat: how answers are built", "Questions asked", the CSV).

  path    which step answered: dashboard, id-funnel, instant, drr,
          saved-answer, guardrail-blocked, not-available, rate-limited,
          refused, ai, ai-clarification, error
  model   the AI model, or empty when no AI was used
  ms      how long the answer took
  sql     the query behind it (capped), cards / tables the AI was given,
          tokens (in / out / cached)

Stored in Supabase answer_traces (created on first use, RLS on);
without a database, the last MEMORY_KEEP traces in memory. Written on a
daemon thread, so tracing never slows or fails an answer.

Every question is also in question_logs (written by the live app as
well); the CSV joins each logged question to its trace, so older questions,
asked before traces existed, are still in it.
"""
import collections
import csv
import datetime as dt
import io
import threading
import time

SQL_MAX = 20_000
MEMORY_KEEP = 2000

DDL = """
CREATE TABLE IF NOT EXISTS answer_traces (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    created_at     timestamptz NOT NULL DEFAULT now(),
    username       text,
    role           text,
    question       text,
    path           text,
    model          text,
    ms             integer,
    rows           integer,
    sql            text,
    cards          text[],
    tables         text[],
    tokens_in      integer,
    tokens_out     integer,
    tokens_cached  integer,
    error          text
);
CREATE INDEX IF NOT EXISTS answer_traces_created_idx ON answer_traces (created_at DESC);
CREATE INDEX IF NOT EXISTS answer_traces_user_created_idx ON answer_traces (username, created_at);
ALTER TABLE answer_traces ENABLE ROW LEVEL SECURITY;
"""

# The answer's mode -> the step that answered.
PATHS = {"Dashboard": "dashboard", "ID Funnel": "id-funnel", "Instant answer": "instant",
         "DRR Bulletin": "drr", "Reused query": "saved-answer", "Off topic": "guardrail-blocked",
         "Not available": "not-available", "Rate Limited": "rate-limited", "Error": "error",
         "Agent Error": "error", "Clarification": "ai-clarification", "Database Query Engine": "ai",
         "Standard Conversational Chat": "ai", "Chart update": "ai"}

# The steps, in the order /api/ask tries them (the admin portal draws this).
PIPELINE = [
    ("log", "Log the question", "Every question goes to the app database (question_logs) first, even refused ones.", None),
    ("dashboard", "Open a dashboard", "'Open the city dashboard': a link to the fixed dashboard. No AI, no query.", "fixed"),
    ("id-funnel", "Express Discharge funnel", "ID funnel questions answered from the ID dashboard's data. No AI, no query.", "fixed"),
    ("instant", "Instant answers (PF)", "QEC / DO / settlements, target vs achievement, lender RAG and lender outcome "
                                         "from the dashboards' data. No AI, no query.", "fixed"),
    ("rate-limited", "Daily question cap", "Per login and overall limits (admin portal: Seats & limits).", "settings"),
    ("drr", "DRR bulletin", "The daily run-rate bulletin, from its own fixed query. No AI.", "drr"),
    ("saved-answer", "Saved answers", "A question asked before in a fresh chat reruns its saved SQL. No AI.", "saved"),
    ("guardrail-blocked", "Topic guardrail", "Personal or off-topic questions are refused (a small model judges unclear ones).", "settings"),
    ("ai", "The AI agent", "Picks a model, retrieves the knowledge cards and tables for the question, writes SQL, "
                            "checks it with the SQL guard and runs it on Metabase, in a loop.", "cards"),
]


class _Deps:
    pool = None


DEPS = _Deps()
_ready = False
_memory = collections.deque(maxlen=MEMORY_KEEP)
_lock = threading.Lock()


def configure(*, pool):
    DEPS.pool = pool


def _run(sql: str, params=(), fetch: bool = False):
    global _ready
    conn = DEPS.pool.getconn()
    try:
        with conn.cursor() as cur:
            if not _ready:
                cur.execute(DDL)
                _ready = True
            cur.execute(sql, params)
            rows = cur.fetchall() if fetch else None
            cols = [c[0] for c in cur.description] if fetch and cur.description else None
        conn.commit()
        return rows, cols
    except Exception:
        conn.rollback()
        raise
    finally:
        DEPS.pool.putconn(conn)


def build(question: str, caller: dict, response: dict, ms: int, private: dict = None, error: str = None) -> dict:
    """The trace row for one answer (private: what the step reported about itself)."""
    private = private or {}
    tokens = private.get("tokens") or {}
    rows = response.get("raw_data") if isinstance(response, dict) else None
    mode = (response or {}).get("mode") if isinstance(response, dict) else None
    sql = private.get("sql")
    return {
        "created_at": time.time(), "username": (caller or {}).get("username"), "role": (caller or {}).get("role"),
        "question": (question or "")[:4000], "path": private.get("path") or PATHS.get(mode, "error" if error else "other"),
        "model": (response or {}).get("model") if isinstance(response, dict) else None, "ms": int(ms),
        "rows": len(rows) if isinstance(rows, list) else None,
        "sql": sql[:SQL_MAX] if sql else None,
        "cards": list(private.get("cards") or []), "tables": list(private.get("tables") or []),
        "tokens_in": tokens.get("in"), "tokens_out": tokens.get("out"), "tokens_cached": tokens.get("cached"),
        "error": (error or "")[:500] or None,
    }


def record(trace: dict):
    """Keep one trace. Never raises, never blocks the answer."""
    with _lock:
        _memory.append(trace)
    if DEPS.pool is None:
        return

    def write():
        try:
            _run("""INSERT INTO answer_traces
                        (username, role, question, path, model, ms, rows, sql, cards, tables,
                         tokens_in, tokens_out, tokens_cached, error)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                 (trace["username"], trace["role"], trace["question"], trace["path"], trace["model"], trace["ms"],
                  trace["rows"], trace["sql"], trace["cards"], trace["tables"], trace["tokens_in"],
                  trace["tokens_out"], trace["tokens_cached"], trace["error"]))
        except Exception as e:
            print(f"[TRACE][WARNING] not stored: {str(e)[:160]}")
    try:
        threading.Thread(target=write, daemon=True).start()
    except Exception as e:
        print(f"[TRACE][WARNING] could not start the writer: {str(e)[:120]}")


# ── reading (admin portal) ──────────────────────────────────────────────
def _bounds(date_from: str = None, date_to: str = None):
    ist = dt.timezone(dt.timedelta(hours=5, minutes=30))
    today = dt.datetime.now(ist).date()
    a = dt.date.fromisoformat(date_from) if date_from else today - dt.timedelta(days=6)
    b = dt.date.fromisoformat(date_to) if date_to else today
    if a > b:
        a, b = b, a
    lo = dt.datetime.combine(a, dt.time(), ist)
    hi = dt.datetime.combine(b + dt.timedelta(days=1), dt.time(), ist)
    return lo, hi


def _matches(t: dict, user, path, q) -> bool:
    if user and (t.get("username") or "") != user:
        return False
    if path and (t.get("path") or "") != path:
        return False
    if q:
        words = q.lower().split()
        hay = f"{t.get('question') or ''} {t.get('sql') or ''}".lower()
        if not all(w in hay for w in words):
            return False
    return True


def recent(date_from=None, date_to=None, user=None, path=None, q=None, limit: int = 200) -> list:
    """Traces, newest first."""
    lo, hi = _bounds(date_from, date_to)
    if DEPS.pool is None:
        with _lock:
            got = [t for t in reversed(_memory)
                   if lo.timestamp() <= t["created_at"] < hi.timestamp() and _matches(t, user, path, q)]
        return [dict(t) for t in got[:limit]]
    where, params = ["created_at >= %s", "created_at < %s"], [lo, hi]
    if user:
        where.append("username = %s"); params.append(user)
    if path:
        where.append("path = %s"); params.append(path)
    for w in (q or "").split():
        where.append("(question ILIKE %s OR sql ILIKE %s)"); params += [f"%{w}%", f"%{w}%"]
    rows, cols = _run("SELECT EXTRACT(EPOCH FROM created_at) AS created_at, username, role, question, path, model, ms, "
                      "rows, sql, cards, tables, tokens_in, tokens_out, tokens_cached, error FROM answer_traces "
                      f"WHERE {' AND '.join(where)} ORDER BY created_at DESC LIMIT %s", (*params, limit), fetch=True)
    return [dict(zip(cols, r)) | {"created_at": float(r[0])} for r in rows]


def summary(date_from=None, date_to=None) -> dict:
    """Per path: how many questions and the average time, for the pipeline."""
    lo, hi = _bounds(date_from, date_to)
    if DEPS.pool is None:
        with _lock:
            got = [t for t in _memory if lo.timestamp() <= t["created_at"] < hi.timestamp()]
        out = {}
        for t in got:
            s = out.setdefault(t["path"], {"n": 0, "ms": 0})
            s["n"] += 1; s["ms"] += t["ms"] or 0
        return {k: {"n": v["n"], "avg_ms": round(v["ms"] / v["n"]) if v["n"] else None} for k, v in out.items()}
    rows, _ = _run("SELECT path, COUNT(*), AVG(ms) FROM answer_traces WHERE created_at >= %s AND created_at < %s "
                   "GROUP BY path", (lo, hi), fetch=True)
    return {p: {"n": int(n), "avg_ms": round(float(a)) if a is not None else None} for p, n, a in rows}


CSV_COLUMNS = ["asked_at_ist", "username", "role", "question", "path", "model", "ms", "rows",
               "tokens_in", "tokens_out", "tokens_cached", "cards", "tables", "error", "sql"]


def _ist(epoch) -> str:
    return dt.datetime.fromtimestamp(float(epoch), dt.timezone(dt.timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d %H:%M:%S")


def export_csv(log_table: str, date_from=None, date_to=None, user=None, path=None, q=None) -> str:
    """Every logged question in the range (question_logs, the live app's too),
    with its trace where there is one."""
    lo, hi = _bounds(date_from, date_to)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(CSV_COLUMNS)
    if DEPS.pool is None:
        for t in reversed(recent(date_from, date_to, user, path, q, limit=MEMORY_KEEP)):
            w.writerow([_ist(t["created_at"]), t["username"], t["role"], t["question"], t["path"], t["model"], t["ms"],
                        t["rows"], t["tokens_in"], t["tokens_out"], t["tokens_cached"], ";".join(t["cards"] or []),
                        ";".join(t["tables"] or []), t["error"], t["sql"]])
        return out.getvalue()
    if not log_table.replace("_", "").isalnum():
        raise ValueError("bad log table name")
    where, params = ["q.created_at >= %s", "q.created_at < %s"], [lo, hi]
    if user:
        where.append("q.username = %s"); params.append(user)
    if path:
        where.append("t.path = %s"); params.append(path)
    for word in (q or "").split():
        where.append("q.question ILIKE %s"); params.append(f"%{word}%")
    rows, _ = _run(f"""
        SELECT EXTRACT(EPOCH FROM q.created_at), q.username, q.role, q.question, t.path, t.model, t.ms, t.rows,
               t.tokens_in, t.tokens_out, t.tokens_cached, t.cards, t.tables, t.error, t.sql
        FROM {log_table} q
        LEFT JOIN LATERAL (
            SELECT * FROM answer_traces t
            WHERE t.username IS NOT DISTINCT FROM q.username AND t.question = q.question
              AND t.created_at >= q.created_at - INTERVAL '5 seconds'
              AND t.created_at <= q.created_at + INTERVAL '3 minutes'
            ORDER BY t.created_at LIMIT 1
        ) t ON TRUE
        WHERE {' AND '.join(where)}
        ORDER BY q.created_at DESC
        LIMIT 100000""", tuple(params), fetch=True)
    for r in rows:
        w.writerow([_ist(r[0]), *r[1:11], ";".join(r[11] or []), ";".join(r[12] or []), r[13], r[14]])
    return out.getvalue()


def pipeline(date_from=None, date_to=None) -> list:
    counts = summary(date_from, date_to)
    total = sum(v["n"] for v in counts.values()) or 0
    out = []
    for key, title, what, logic_key in PIPELINE:
        c = counts.get(key, {"n": 0, "avg_ms": None})
        if key == "ai":
            extra = [counts.get(k) for k in ("ai-clarification",) if counts.get(k)]
            n = c["n"] + sum(x["n"] for x in extra)
        else:
            n = c["n"]
        out.append({"key": key, "title": title, "what": what, "logic": logic_key, "n": n,
                    "share": round(100.0 * n / total) if total else None, "avg_ms": c["avg_ms"]})
    return out
