"""
Saved answers: a question asked again reruns the SQL saved the first time,
instead of asking the AI (flag ANSWER_REUSE).

Saved when the AI answers a question in a fresh chat (no earlier turns, so
the question means the same on its own) with exactly one query and no
clarification. Stored: the SQL, the chart, the answer text and a hash of the
rows, in Supabase answer_reuse (in memory without a database).

Reused when the same question (same words, ignoring case, spacing and
punctuation) is asked in a fresh chat:
  - the saved SQL runs again through the SQL guard and Metabase, so the
    numbers are always today's; no OpenAI call, no guardrail classifier
    (the question was allowed the first time);
  - rows unchanged: the saved answer text is shown again;
  - rows changed: the table and chart, with a short note, because the old
    text would quote old numbers.

How long a saved query is good for:
  - The instructions tell the AI to write relative periods (this month,
    MTD, last 7 days) with CURRENT_DATE, so such SQL stays right on later
    days and is reused for up to reuse.max_age_days (admin setting).
  - SQL with fixed dates the user did not type (no year or full date in the
    question) is reused on the same IST day only: the AI may have turned
    "this month" into dates.
  - Every saved query belongs to one version of the definitions (a hash of
    the AI's instructions, which hold the cards and the schema): editing a
    card or the prompt retires them all.
"""
import datetime as dt
import hashlib
import json
import re
import threading

from app import flags, settings
from app.memory import _get_session, _remember, _store_result
from app.metabase import _fetch_rows
from app.periods import today_ist
from app.sql_guard import _validate_sql

FLAG = flags.register("ANSWER_REUSE", "Repeated questions rerun the saved query instead of asking the AI")
MAX_AGE = settings.register(
    "reuse.max_age_days", default=30, kind="int", group="Saved answers",
    label="Reuse a saved query for up to (days)", minimum=0, maximum=365,
    help="A repeated question reruns its saved SQL on today's data. 0 turns reuse off. "
         "Queries with fixed dates the user did not type are reused on the same day only.")

CHANGED_NOTE = ("I ran the saved query for this question again, so the table below has today's numbers. "
                "Ask a follow-up if you want them explained.")

DDL = """
CREATE TABLE IF NOT EXISTS answer_reuse (
    key          text PRIMARY KEY,
    question     text NOT NULL,
    sql          text NOT NULL,
    chart        jsonb,
    answer       text,
    rows_hash    text,
    same_day     boolean NOT NULL DEFAULT false,
    saved_day    date NOT NULL,
    saved_by     text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    hits         integer NOT NULL DEFAULT 0,
    last_hit_at  timestamptz
);
ALTER TABLE answer_reuse ENABLE ROW LEVEL SECURITY;
"""

# A literal date in SQL ('2026-10-01'), and an explicit one in a question.
_SQL_DATE = re.compile(r"'\d{4}-\d{2}-\d{2}")
_QUESTION_DATE = re.compile(r"\b(19|20)\d{2}\b|\bfy\s*'?\d{2}\b|\b\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}\b", re.I)


class _Deps:
    pool = None


DEPS = _Deps()
_memory = {}                    # key -> entry, without a database
_lock = threading.Lock()
_ready = False
_today = {"day": None, "hits": 0}


def configure(*, pool):
    DEPS.pool = pool


# ── keys ────────────────────────────────────────────────────────────────
def normalise(question: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9%]+", " ", (question or "").lower()).split())


_version = {"value": None}


def version() -> str:
    """The definitions in force: a hash of the AI's full instructions, plus the
    admin's regions (they are filled into the instructions per question), so a
    region change retires the saved answers too."""
    if _version["value"] is None:
        from app.prompt import AGENT_INSTRUCTIONS
        _version["value"] = hashlib.sha256(AGENT_INSTRUCTIONS.encode("utf-8")).hexdigest()[:16]
    from app import regions
    return f"{_version['value']}-{regions.version()}"


def key_of(question: str) -> str:
    return hashlib.sha256(f"{version()}\n{normalise(question)}".encode("utf-8")).hexdigest()


def rows_hash(rows) -> str:
    return hashlib.sha256(json.dumps(rows, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:32]


def same_day_only(question: str, sql: str) -> bool:
    """Fixed dates in the SQL that the question did not name: good for today only."""
    return bool(_SQL_DATE.search(sql or "")) and not _QUESTION_DATE.search(question or "")


def still_good(entry: dict, today: dt.date = None) -> bool:
    max_days = settings.get(MAX_AGE)
    if not max_days:
        return False
    age = ((today or today_ist()) - entry["saved_day"]).days
    return 0 <= age <= (0 if entry["same_day"] else max_days)


# ── storage ─────────────────────────────────────────────────────────────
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
        conn.commit()
        return rows
    except Exception:
        conn.rollback()
        raise
    finally:
        DEPS.pool.putconn(conn)


def _get(key: str):
    if DEPS.pool is None:
        with _lock:
            e = _memory.get(key)
            return dict(e) if e else None
    rows = _run("SELECT question, sql, chart, answer, rows_hash, same_day, saved_day "
                "FROM answer_reuse WHERE key = %s", (key,), fetch=True)
    if not rows:
        return None
    q, sql, chart, answer, rh, same, day = rows[0]
    return {"key": key, "question": q, "sql": sql, "chart": chart, "answer": answer,
            "rows_hash": rh, "same_day": same, "saved_day": day}


def _put(entry: dict):
    if DEPS.pool is None:
        with _lock:
            _memory[entry["key"]] = dict(entry, hits=0)
        return
    _run("""INSERT INTO answer_reuse
                (key, question, sql, chart, answer, rows_hash, same_day, saved_day, saved_by)
            VALUES (%s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s)
            ON CONFLICT (key) DO UPDATE SET
                question = EXCLUDED.question, sql = EXCLUDED.sql, chart = EXCLUDED.chart,
                answer = EXCLUDED.answer, rows_hash = EXCLUDED.rows_hash, same_day = EXCLUDED.same_day,
                saved_day = EXCLUDED.saved_day, saved_by = EXCLUDED.saved_by, created_at = now()""",
         (entry["key"], entry["question"], entry["sql"], json.dumps(entry["chart"]) if entry["chart"] else None,
          entry["answer"], entry["rows_hash"], entry["same_day"], entry["saved_day"], entry["saved_by"]))


def _drop(key: str):
    if DEPS.pool is None:
        with _lock:
            _memory.pop(key, None)
        return
    _run("DELETE FROM answer_reuse WHERE key = %s", (key,))


def _hit(key: str):
    with _lock:
        day = today_ist()
        if _today["day"] != day:
            _today.update(day=day, hits=0)
        _today["hits"] += 1
        if DEPS.pool is None and key in _memory:
            _memory[key]["hits"] = _memory[key].get("hits", 0) + 1
    if DEPS.pool is not None:
        try:
            _run("UPDATE answer_reuse SET hits = hits + 1, last_hit_at = now() WHERE key = %s", (key,))
        except Exception as e:
            print(f"[REUSE][WARNING] hit not recorded: {str(e)[:160]}")


# ── the two moments: after the AI answers, and before it would ──────────
def save(question: str, sql: str, chart, answer: str, rows, username: str):
    """Keep a fresh-chat answer that used exactly one query. Never raises."""
    try:
        if not sql or not settings.get(MAX_AGE):
            return
        stripped = sql.strip().rstrip(";").strip()
        _put({"key": key_of(question), "question": (question or "")[:2000], "sql": stripped,
              "chart": chart, "answer": answer or "", "rows_hash": rows_hash(rows or []),
              "same_day": same_day_only(question, stripped), "saved_day": today_ist(),
              "saved_by": username})
        print(f"[REUSE] saved the query for: {(question or '')[:80]}")
    except Exception as e:
        print(f"[REUSE][WARNING] not saved: {type(e).__name__}: {str(e)[:160]}")


def answer(question: str, session_id: str):
    """The answer from a saved query, in /ask's shape, or None (then the AI
    answers). Never raises."""
    try:
        if not settings.get(MAX_AGE):
            return None
        key = key_of(question)
        entry = _get(key)
        if entry is None:
            return None
        if not still_good(entry):
            _drop(key)
            return None
        if _validate_sql(entry["sql"]):         # the guard got stricter since: retire it
            _drop(key)
            return None
        result = _fetch_rows(entry["sql"])
        if "error" in result:
            print(f"[REUSE] the saved query failed now; asking the AI: {str(result['error'])[:160]}")
            return None
        rows, capped = result["rows"], result["capped"]
        unchanged = rows_hash(rows) == entry["rows_hash"]
        text = entry["answer"] if unchanged and entry["answer"] else CHANGED_NOTE
        sess = _get_session(session_id)
        rid = _store_result(sess, question, entry["sql"], rows) if rows else None
        did_summarize = _remember(sess, question, text, sql=entry["sql"], rows=rows)
        _hit(key)
        print(f"[REUSE] answered from the saved query ({'same rows' if unchanged else 'rows changed'}), "
              f"{len(rows)} rows, no AI.")
        return {"mode": "Reused query", "model": None, "generated_sql": None,
                "ai_response": text, "raw_data": rows, "rows_capped": bool(capped),
                "chart": entry["chart"], "result_id": rid, "summarized": did_summarize, "reused": True,
                "_trace": {"path": "saved-answer", "sql": entry["sql"]}}
    except Exception as e:
        print(f"[REUSE][WARNING] lookup failed, asking the AI: {type(e).__name__}: {str(e)[:160]}")
        return None


# ── admin ───────────────────────────────────────────────────────────────
def stats() -> dict:
    with _lock:
        hits_today = _today["hits"] if _today["day"] == today_ist() else 0
        if DEPS.pool is None:
            return {"saved": len(_memory), "reused_today": hits_today,
                    "reused_total": sum(e.get("hits", 0) for e in _memory.values())}
    try:
        n, total = _run("SELECT count(*), COALESCE(sum(hits), 0) FROM answer_reuse", fetch=True)[0]
        return {"saved": int(n), "reused_today": hits_today, "reused_total": int(total)}
    except Exception as e:
        print(f"[REUSE][WARNING] stats unavailable: {str(e)[:160]}")
        return {"saved": None, "reused_today": hits_today, "reused_total": None}


def saved_list(limit: int = 200) -> list:
    """The saved queries, most reused first (the admin portal shows them)."""
    if DEPS.pool is None:
        with _lock:
            rows = [dict(e) for e in _memory.values()]
        rows.sort(key=lambda e: -e.get("hits", 0))
        return [{"question": e["question"], "sql": e["sql"], "saved_day": str(e["saved_day"]),
                 "hits": e.get("hits", 0), "same_day": e["same_day"]} for e in rows[:limit]]
    try:
        rows = _run("SELECT question, sql, saved_day, hits, same_day FROM answer_reuse "
                    "ORDER BY hits DESC, created_at DESC LIMIT %s", (limit,), fetch=True)
    except Exception as e:
        print(f"[REUSE][WARNING] list unavailable: {str(e)[:160]}")
        return []
    return [{"question": q, "sql": sql, "saved_day": str(day), "hits": int(h), "same_day": bool(sd)}
            for q, sql, day, h, sd in rows]


def forget_all() -> int:
    """Delete every saved query; returns how many there were."""
    if DEPS.pool is None:
        with _lock:
            n = len(_memory)
            _memory.clear()
        return n
    before = stats()["saved"] or 0
    _run("DELETE FROM answer_reuse")
    return before
