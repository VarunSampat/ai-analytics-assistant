"""Per-session conversation memory and stored answers."""
import datetime as _dt
import threading

from agents import Agent

from app import settings
from app.llm import SIMPLE_MODEL, _run_agent

# ======================================================================
#  CONVERSATION MEMORY — PER SESSION (no cross-user mixing)
# ----------------------------------------------------------------------
#  Each browser tab generates a session id at login and sends it with every
#  question. Memory is stored per session id, so two people using the app at
#  the same time never see each other's context: a follow-up like "what about
#  June?" resolves only against that person's own previous turns.
#
#  Within one session:
#   - The most recent _MAX_TURNS exchanges are kept VERBATIM (full precision) so
#     immediate follow-ups have exact context.
#   - Older turns are folded into a running text summary (via the cheap
#     SIMPLE_MODEL) instead of being dropped, so long threads keep earlier
#     context. Summaries are lossy by nature; the recent-turn window stays
#     verbatim precisely so the last few exchanges never are.
#
#  Sessions live in memory and are pruned after _SESSION_IDLE_HOURS of
#  inactivity, so the dict can't grow without bound. All memory is lost on
#  restart — acceptable for the pilot; move to Redis or a table if you need it
#  to survive deploys or to run more than one worker process. (Note: with
#  multiple gunicorn WORKERS, each process has its own registry, so a user's
#  follow-up could land on a worker that doesn't know them. Use one worker with
#  threads for the pilot, or sticky sessions, or a shared store.)
# ======================================================================
from collections import OrderedDict, deque
import uuid

_MAX_TURNS = 4              # recent exchanges kept verbatim before summarization
_SESSION_IDLE_HOURS = 6     # prune sessions untouched for this long
_MAX_SESSIONS = 500         # hard cap, oldest-idle evicted first

_sessions = {}              # sid -> {"history": deque, "summary": str, "lock": Lock, "last_seen": dt}
_sessions_lock = threading.Lock()   # guards the registry itself, not session contents


def _prune_sessions_locked(now):
    """Drop idle sessions. Caller must hold _sessions_lock."""
    cutoff = now - _dt.timedelta(hours=_SESSION_IDLE_HOURS)
    stale = [k for k, v in _sessions.items() if v["last_seen"] < cutoff]
    for k in stale:
        _sessions.pop(k, None)
    if stale:
        print(f"[MEMORY] pruned {len(stale)} idle session(s); {len(_sessions)} active.")
    # Hard cap as a backstop against a flood of one-off ids.
    if len(_sessions) > _MAX_SESSIONS:
        for k, _ in sorted(_sessions.items(), key=lambda kv: kv[1]["last_seen"])[
                :len(_sessions) - _MAX_SESSIONS]:
            _sessions.pop(k, None)


def session_key(username: str, session_id: str) -> str:
    """The memory key for one login's browser tab. Memory, stored answers and
    pins are all looked up under it, so one login can never reach another
    login's conversation by sending its session id, and a missing id falls
    back to that login's own bucket, never a shared one."""
    sid = (session_id or "").strip()[:100] or "default"
    return f"{username}|{sid}"


def _get_session(session_id: str):
    """Fetch (or create) the memory for one conversation. A missing/blank id
    falls back to a shared '__default__' bucket so an older frontend still
    works — but that bucket CAN mix users, so the frontend should always send
    a real id."""
    sid = (session_id or "").strip() or "__default__"
    now = _dt.datetime.now()
    with _sessions_lock:
        sess = _sessions.get(sid)
        if sess is None:
            _prune_sessions_locked(now)
            sess = {
                "history": deque(),
                "summary": "",
                "lock": threading.Lock(),
                "last_seen": now,
            }
            _sessions[sid] = sess
            print(f"[MEMORY] new session {sid[:8]}… ({len(_sessions)} active).")
        sess["last_seen"] = now
    return sess


def previous_question(session_id: str) -> str:
    """The last question asked in this conversation ('' when none). Does not
    create a session."""
    sid = (session_id or "").strip() or "__default__"
    with _sessions_lock:
        sess = _sessions.get(sid)
    if sess is None:
        return ""
    with sess["lock"]:
        return sess["history"][-1]["user"] if sess["history"] else ""


# Answers a user can pin to a dashboard or restyle ("make it a pie"). Only the
# server holds their SQL; the browser gets an opaque result id. The newest few
# keep their rows too, so a restyle can redraw them without re-running the query.
_RESULTS_KEEP = 12
_RESULTS_KEEP_ROWS = 3


# Biggest result whose rows stay in server memory (for "make it a pie" without
# a new query). Larger ones keep only their SQL: with up to 50,000 rows per
# answer and hundreds of sessions, holding them all would exhaust the server.
_RESULT_ROWS_IN_MEMORY = 5000


def _store_result(sess, question: str, sql: str, rows) -> str:
    rid = uuid.uuid4().hex[:16]
    if rows and len(rows) > _RESULT_ROWS_IN_MEMORY:
        rows = None
    with sess["lock"]:
        res = sess.setdefault("results", OrderedDict())
        res[rid] = {"question": question, "sql": sql, "rows": rows}
        while len(res) > _RESULTS_KEEP:
            res.popitem(last=False)
        for old in list(res)[:-_RESULTS_KEEP_ROWS]:
            res[old]["rows"] = None
    return rid


def _find_result(session_id: str, result_id: str):
    """One stored answer of a session ({question, sql, rows}), or None."""
    sid = (session_id or "").strip() or "__default__"
    with _sessions_lock:
        sess = _sessions.get(sid)
    if sess is None:
        return None
    with sess["lock"]:
        found = (sess.get("results") or {}).get(result_id)
        return dict(found) if found else None


def _latest_result(sess):
    """(result id, result) of the newest answer that still has its rows."""
    with sess["lock"]:
        for rid in reversed(list(sess.get("results") or {})):
            if sess["results"][rid].get("rows"):
                return rid, dict(sess["results"][rid])
    return None, None


# How much of a result table to carry forward as context. A follow-up like
# "which of those was highest?" needs the actual numbers, but the whole table
# would blow up the prompt on a 500-row answer — so we keep a bounded preview
# and tell the model plainly when it is looking at a partial one.
#
# COST: this rides along on every call, so it is kept deliberately lean.
#   - Only the MOST RECENT data turn is rendered in full. Follow-ups almost
#     always point at the last table ("which of those…", "now break that down");
#     older turns keep a thin stub that says what was asked and shows a couple
#     of rows, which is enough for the model to know the thread and re-query if
#     it actually needs those numbers again.
#   - The SQL is stripped of comments and indentation before storage.
#   - The explanatory header is emitted ONCE per prompt, not once per turn.
_MEM_MAX_ROWS = 25          # rows kept for the newest result
_MEM_STUB_ROWS = 3          # rows kept for older results
_MEM_MAX_CHARS = 2000       # ceiling on a rendered row preview
_MEM_MAX_SQL_CHARS = 700    # ceiling on the stored (compacted) SQL

# Emitted once per prompt instead of once per turn — it used to repeat ~250
# chars for every remembered result.
_MEM_PREAMBLE = ("[The DATA blocks below are results already shown to the user as "
                 "tables. Use them to answer follow-ups about those results. Do NOT "
                 "repeat a table back verbatim, and never show or mention SQL.]")


def _compact_sql(sql: str) -> str:
    """Strip comments and collapse whitespace so a remembered query costs a
    fraction of what the model's nicely-indented original does.

    Quote-aware: a '--' or '/*' inside a string literal is data, not a comment,
    and collapsing whitespace inside a literal would corrupt it.
    """
    if not sql:
        return ""
    s, out, i, n = str(sql), [], 0, len(str(sql))
    quote = None
    while i < n:
        ch = s[i]
        if quote:
            out.append(ch)
            if ch == quote:
                # Doubled quote ('' or "") is an escaped quote, not a close.
                if i + 1 < n and s[i + 1] == quote:
                    out.append(s[i + 1])
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "-" and s.startswith("--", i):
            j = s.find("\n", i)
            i = n if j == -1 else j + 1
            out.append(" ")
            continue
        if ch == "/" and s.startswith("/*", i):
            j = s.find("*/", i)
            i = n if j == -1 else j + 2
            out.append(" ")
            continue
        out.append(ch)
        i += 1

    # Collapse runs of whitespace OUTSIDE literals only. Re-scan the rebuilt
    # string the same way so a literal's internal spacing survives.
    text, res, i, n = "".join(out), [], 0, len("".join(out))
    quote = None
    while i < n:
        ch = text[i]
        if quote:
            res.append(ch)
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            res.append(ch)
            i += 1
            continue
        if ch.isspace():
            res.append(" ")
            while i < n and text[i].isspace():
                i += 1
            continue
        res.append(ch)
        i += 1

    compact = "".join(res).strip()
    if len(compact) > _MEM_MAX_SQL_CHARS:
        compact = compact[:_MEM_MAX_SQL_CHARS] + " …(truncated)"
    return compact


def _capture_turn_data(sql: str, rows):
    """Keep what a turn's answer was based on, in a form cheap to re-render at
    different levels of detail. Returns None when there is nothing to carry."""
    if not sql and not rows:
        return None
    kept = list(rows[:_MEM_MAX_ROWS]) if rows else []
    return {
        "sql": _compact_sql(sql),
        "rows": kept,
        "total": len(rows) if rows else 0,
    }


def _render_data_note(data, full: bool = True) -> str:
    """Render a stored turn's data for the prompt.

    full=True  -> the newest result: compacted SQL + up to _MEM_MAX_ROWS rows.
    full=False -> an older result: columns, row count and a couple of sample
                  rows. Enough to recognise the thread; cheap enough to keep.
    """
    if not data:
        return ""
    rows, total, sql = data.get("rows") or [], data.get("total") or 0, data.get("sql") or ""
    cols = list(rows[0].keys()) if rows and isinstance(rows[0], dict) else []

    def _table(sample):
        lines = ["|".join(cols)]
        for r in sample:
            lines.append("|".join("" if r.get(c) is None else str(r.get(c))
                                  for c in cols))
        t = "\n".join(lines)
        return t if len(t) <= _MEM_MAX_CHARS else t[:_MEM_MAX_CHARS] + "\n…(cut)"

    if not full:
        if not cols:
            return "[DATA: earlier query, no rows]"
        head = f"[DATA (earlier, abridged) — {total} rows]"
        return head + "\n" + _table(rows[:_MEM_STUB_ROWS]) + (
            "\n…(only the first rows are kept for older results; re-query for the rest)"
            if total > _MEM_STUB_ROWS else "")

    parts = ["[DATA]"]
    if sql:
        parts.append("SQL: " + sql)
    if cols:
        shown = len(rows)
        parts.append(f"Rows ({total} total"
                     + (f", first {shown} shown" if total > shown else "") + "):")
        parts.append(_table(rows))
        if total > shown:
            parts.append("PARTIAL preview — for anything needing rows beyond these, "
                         "or a total/ranking over the full set, run a new query.")
    return "\n".join(parts)


def _summarize_older(prev_summary: str, turn: dict) -> str:
    """Fold one old turn into the running summary using the cheap model.
    Returns the updated summary. On any failure, degrades gracefully by appending
    a truncated plain-text note (memory must never break the main flow).
    """
    user_msg = (turn.get("user") or "").strip()
    asst_msg = (turn.get("assistant") or "").strip()
    # Keep the raw material bounded so the summarizer call stays cheap.
    raw = f"User asked: {user_msg[:500]}\nAssistant answered: {asst_msg[:800]}"
    # The prose answer deliberately omits the rows (they are rendered as a table),
    # so without this the summary of a data turn would carry no data at all.
    data_note = _render_data_note(turn.get("data"), full=False)
    if data_note:
        raw += f"\nData behind that answer:\n{data_note[:800]}"

    prompt = (
        "You are maintaining a running summary of a conversation between a user and "
        "a loan-data assistant. Update the summary to incorporate the new exchange. "
        "Keep it concise but PRESERVE specific, reusable details the user may refer "
        "back to: names, hospitals, lenders, months/periods, metrics requested, and "
        "any specific filters or definitions established. When the exchange "
        "included DATA, preserve the headline figures and the notable rows (the "
        "top few, and any the user singled out) so a later follow-up about those "
        "results can still be answered. Drop pleasantries and "
        "one-off phrasing. Return ONLY the updated summary text.\n\n"
        f"CURRENT SUMMARY:\n{prev_summary or '(none yet)'}\n\n"
        f"NEW EXCHANGE:\n{raw}\n\nUPDATED SUMMARY:"
    )
    try:
        # Use the cheap tier directly for summarization (no tools needed).
        summ_agent = Agent(
            name="Memory Summarizer",
            instructions="You write concise, faithful running summaries. Return only the summary.",
            model=settings.get("models.simple", SIMPLE_MODEL),
        )
        result = _run_agent(summ_agent, prompt)
        text = (result.final_output or "").strip()
        if text:
            print(f"[MEMORY] summarized 1 old turn (summary now {len(text)} chars).")
            return text
    except Exception as e:
        print(f"[MEMORY] summarization failed ({str(e)[:100]}); appending truncated note.")
    # Fallback: crude append so we still retain *something* without an LLM.
    note = f"Earlier, {user_msg[:120]}."
    return (prev_summary + " " + note).strip() if prev_summary else note


def _build_input_with_history(sess, user_question: str):
    """Return the SDK input for ONE session: [optional summary] + that session's
    recent verbatim turns + the new question."""
    with sess["lock"]:
        summary = sess["summary"]
        turns = list(sess["history"])
    items = []
    if summary:
        # Prepend the compressed memory as context. Marked clearly so the model
        # treats it as background, not as the user's current ask.
        items.append({
            "role": "user",
            "content": f"[Summary of earlier conversation for context]\n{summary}",
        })
        items.append({
            "role": "assistant",
            "content": "Understood, I have that earlier context.",
        })
    # Re-attach the data each answer was based on. The prose alone says "here
    # are the hospital-wise disbursals" without a single number, so a follow-up
    # about those numbers used to arrive with nothing to work from. Only the
    # newest result is carried in full — see the cost note above.
    newest_data_idx = max((i for i, t in enumerate(turns) if t.get("data")),
                          default=-1)
    if newest_data_idx >= 0:
        items.append({"role": "user", "content": _MEM_PREAMBLE})
        items.append({"role": "assistant", "content": "Understood."})
    for i, t in enumerate(turns):
        items.append({"role": "user", "content": t["user"]})
        assistant_text = t["assistant"]
        note = _render_data_note(t.get("data"), full=(i == newest_data_idx))
        if note:
            assistant_text = f"{assistant_text}\n{note}" if assistant_text else note
        items.append({"role": "assistant", "content": assistant_text})
    items.append({"role": "user", "content": user_question})
    return items


def _remember(sess, user_question: str, assistant_text: str,
              sql: str = None, rows=None) -> bool:
    """Append the new turn to THIS session. If it now exceeds the verbatim
    window, fold the oldest turn(s) into that session's rolling summary.
    Returns True if any summarization happened on this turn (for a UI hint).

    sql/rows are the data that backed this answer; they are stored alongside the
    prose so follow-ups about the result can see the actual figures."""
    data = _capture_turn_data(sql, rows)
    with sess["lock"]:
        sess["history"].append({"user": user_question, "assistant": assistant_text,
                                "data": data})
        # Older turns are only ever rendered abridged, so there is no point
        # holding their full row preview in memory. Trim everything but the
        # turn just added: 500 sessions x 4 turns x 25 rows adds up.
        for old_turn in list(sess["history"])[:-1]:
            od = old_turn.get("data")
            if od and len(od.get("rows") or []) > _MEM_STUB_ROWS:
                od["rows"] = od["rows"][:_MEM_STUB_ROWS]
                od["sql"] = ""          # only the newest turn's SQL is rendered
        overflow = []
        while len(sess["history"]) > _MAX_TURNS:
            overflow.append(sess["history"].popleft())
        current_summary = sess["summary"]
    # Do the (potentially slow) summarization OUTSIDE the lock so we don't block
    # this session's next request while an LLM call runs.
    for old in overflow:
        current_summary = _summarize_older(current_summary, old)
    if overflow:
        with sess["lock"]:
            sess["summary"] = current_summary
    return len(overflow) > 0
