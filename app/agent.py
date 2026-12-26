"""The loan-query agent: its tools, the model router and ask_agent()."""
import json
import os
import re
import time
from typing import List, Optional

from agents import Agent, function_tool

from app.catalog import _SCHEMA_BLOCKS
from app import reuse, settings
from app.llm import (
    CLAUDE_MODEL, COMPLEX_MODEL, FALLBACK_MODEL, SIMPLE_MODEL, USE_CLAUDE, _LITELLM_AVAILABLE,
    _run_agent,
)
try:
    from app.llm import LitellmModel       # only when openai-agents[litellm] is installed
except ImportError:
    LitellmModel = None
from app.memory import (
    _build_input_with_history, _get_session, _latest_result, _remember, _store_result,
)
from app.metabase import _AI_SAMPLE_ROWS, _fetch_rows
from app.prompt import SCHEMA_RAG, _agent_instructions, _retrieve_context
from app.sql_guard import _validate_sql

# ======================================================================
#  THE TOOL — the agent's only way to touch the database.
#  @function_tool exposes this Python function to the model. The docstring is
#  read by the SDK and shown to the model, so it doubles as the tool spec.
# ======================================================================
# Capture store for the last successful query's rows + SQL. The tool writes here;
# ask_agent() reads it after the run, so we never depend on the SDK's internal
# result-object shape (which varies by version).
#
# PER-REQUEST ISOLATION: this used to be one module-level dict, which meant two
# users querying at the same time could receive each other's result table and
# SQL. It is now a contextvars.ContextVar holding a fresh dict per run. Context
# is copied into asyncio tasks and into threads the SDK spawns for sync tools,
# so the tool writes into the dict belonging to ITS OWN request — no crossing.
import threading
import contextvars

_capture_var = contextvars.ContextVar("loan_capture", default=None)

_capture_lock = threading.Lock()


def _capture_target():
    """Return the dict this run should write its capture into. If the context
    did not reach the tool, the capture goes to a throwaway dict: that answer
    shows without its table, but one user's rows can never reach another's
    response (the old shared fallback slot could, under concurrency). The
    SDK runs sync tools with asyncio.to_thread, which copies the context."""
    cap = _capture_var.get()
    if cap is None:
        print("[TOOL][WARNING] capture context missing; this result will not be shown as a table.")
        return {}
    return cap


@function_tool
def ask_clarification(question: str, options: List[str]) -> str:
    """Ask the user a clarifying question when their request is genuinely
    ambiguous, INSTEAD of running a query. Use this ONLY when you cannot safely
    proceed without knowing more — e.g. a person's name matches many people, the
    metric/period/filter is unspecified, or a hospital name is not unique.

    Do NOT use this for clear requests. When you have enough to answer, call
    run_loan_sql instead.

    Args:
        question: The single clarifying question to show the user.
        options: A short list (2-6) of concrete choices the user can click. Keep
                 each option brief. The user may also type a custom answer.

    Returns:
        A confirmation string. The app shows the question + options to the user
        and waits for their reply.
    """
    opts = [str(o) for o in (options or [])][:6]
    with _capture_lock:
        _capture_target()["clarify"] = {"question": str(question), "options": opts}
    print(f"[TOOL] ask_clarification: {question} | options={opts}")
    return json.dumps({"status": "asked", "question": str(question), "options": opts})


CHART_TYPES = ("bar", "hbar", "line", "area", "pie", "doughnut", "funnel", "heatmap", "cards", "table")


@function_tool
def set_chart(chart_type: str, x: Optional[str] = None, y: Optional[List[str]] = None,
              series: Optional[str] = None, sort: Optional[str] = None,
              top: Optional[int] = None, stacked: Optional[bool] = None,
              labels: Optional[bool] = None) -> str:
    """Choose how the app draws the result. Call it in the SAME turn as
    run_loan_sql, or on its own to restyle the last result without re-querying.

    Args:
        chart_type: One of bar, hbar (horizontal bars), line, area, pie,
            doughnut, funnel, heatmap, cards, table.
        x: The category or period column, exactly as aliased in the SQL.
        y: The numeric column(s) to plot, exactly as aliased in the SQL.
        series: A second text column to split by (stacked bars, heatmap rows).
        sort: none, desc (highest first), asc (lowest first) or az.
        top: Show only the first N categories after sorting (0 = all).
        stacked: Stack the series instead of placing them side by side.
        labels: Print the values on the chart.

    Returns:
        A confirmation string.
    """
    if chart_type not in CHART_TYPES:
        return json.dumps({"error": f"chart_type must be one of {', '.join(CHART_TYPES)}"})
    spec = {"type": chart_type, "x": x, "y": y, "series": series, "sort": sort,
            "top": top, "stacked": stacked, "labels": labels}
    spec = {k: v for k, v in spec.items() if v is not None}
    if spec.get("sort") not in (None, "none", "desc", "asc", "az"):
        spec.pop("sort")
    with _capture_lock:
        _capture_target()["chart"] = spec
    print(f"[TOOL] set_chart: {spec}")
    return json.dumps({"status": "ok"})


# ----------------------------------------------------------------------
#  SALVAGE: a clarifying question the model TYPED OUT instead of calling
#  ask_clarification with.
# ----------------------------------------------------------------------
#  The tool above is the intended path and gives the UI clickable chips. But a
#  model sometimes ignores the tool and just writes the question plus the
#  options as prose, e.g.
#
#      Which hospital-wise comparison would you like?
#      Target vs achievement
#      Disbursal count and GMV
#      QEC
#
#  The frontend then shows plain text and the user has to TYPE an option back.
#  Rather than trust the prompt alone, we parse that shape out of the final
#  answer and hand the frontend the same {question, options} payload the tool
#  would have produced. Deliberately conservative: it only fires when no query
#  ran, the reply is short, the first line is a question, and 2-6 short option
#  lines follow. Anything else is left as ordinary text.

# Leading bullet / numbering to strip off an option line: "- ", "* ", "• ",
# "1. ", "1) ", "a) ", "(a) ".
_OPT_PREFIX_RE = re.compile(r"^\s*(?:[-*\u2022\u2013\u2014]|\(?[a-zA-Z0-9]{1,2}[.)])\s+")

# Trailing chatter that is not an option, e.g. "Let me know which one."
_NOT_AN_OPTION_RE = re.compile(
    r"^(let me know|tell me|please|just say|reply|or type|you can|i can|if you)\b",
    re.IGNORECASE,
)

_MAX_OPTION_LEN = 80      # an option is a short phrase, not a sentence
_MAX_SALVAGE_LEN = 1200   # a clarifying turn is short; long prose is a real answer


def _clean_option(line: str) -> str:
    """Strip bullet/number decoration and trailing punctuation off an option."""
    return _OPT_PREFIX_RE.sub("", line).strip().strip(",;").strip()


def _is_option_line(line: str) -> bool:
    """A plausible option: short, not a sentence, not a question, not chatter."""
    if not line or len(line) > _MAX_OPTION_LEN:
        return False
    if line.endswith("?") or line.endswith(":"):
        return False
    if _NOT_AN_OPTION_RE.match(line):
        return False
    # A sentence ending in a full stop is prose, not a choice. (Abbreviations
    # like "Rs." would end mid-line, so only a terminal "." counts.)
    if line.endswith(".") and " " in line:
        return False
    return True


def _split_inline_options(question: str):
    """Pull options out of a one-line question that lists them after a colon,
    e.g. "Which metric do you mean: counselling, QEC, or GMV?" Returns
    (question, options) or None. Requires the colon form so we never chop up an
    ordinary sentence that happens to contain commas."""
    if ":" not in question:
        return None
    head, _, tail = question.partition(":")
    head = head.strip()
    tail = tail.strip().rstrip("?").strip()
    if not head or not tail or len(tail) > 200:
        return None
    parts = [p.strip() for p in re.split(r",|\bor\b", tail) if p.strip()]
    parts = [p for p in parts if 0 < len(p) <= _MAX_OPTION_LEN]
    if not 2 <= len(parts) <= 6:
        return None
    return (head if head.endswith("?") else head + "?"), parts


def salvage_clarification(text: str):
    """Best-effort {question, options} from a clarifying question the model
    wrote as plain text. Returns None when the text isn't that shape."""
    if not text or len(text) > _MAX_SALVAGE_LEN:
        return None

    lines = [ln.strip() for ln in str(text).splitlines()]
    lines = [ln for ln in lines if ln]
    if not lines:
        return None

    # The question must be the opening line — a clarification leads with it.
    question = lines[0]
    if not question.endswith("?"):
        return None

    options = []
    for raw in lines[1:]:
        opt = _clean_option(raw)
        if not _is_option_line(opt):
            break                      # first non-option ends the list
        options.append(opt)
        if len(options) == 6:
            break

    # De-duplicate while keeping order (a model sometimes repeats an option).
    seen = set()
    options = [o for o in options if not (o.lower() in seen or seen.add(o.lower()))]

    if 2 <= len(options) <= 6:
        return {"question": question, "options": options}

    # No listed options — try the inline "…: a, b or c?" form on a lone question.
    if len(lines) == 1:
        inline = _split_inline_options(question)
        if inline:
            return {"question": inline[0], "options": inline[1]}
    return None


@function_tool
def run_loan_sql(query: str) -> str:
    """Execute a single read-only PostgreSQL SELECT query against the loan
    database and return the matching rows as JSON.

    Use this whenever the user asks to find, list, filter, count, or search
    loans, applications, or disbursals. Only SELECT statements are allowed.

    Args:
        query: A complete PostgreSQL SELECT statement ending in a semicolon.

    Returns:
        A JSON string: {"rows": [...], "row_count": N} on success,
        or {"error": "..."} if the query failed (read the error and try a
        corrected query).
    """
    # Security: enforce single safe read over allowed tables, block PII columns.
    stripped = query.strip().rstrip(";").strip()
    print(f"[TOOL] called with query:\n{stripped}\n")
    violation = _validate_sql(stripped)
    if violation:
        print(f"[TOOL] SECURITY REJECT: {violation}")
        return json.dumps({"error": violation})

    result = _fetch_rows(stripped)
    if "error" in result:
        return json.dumps(result)
    rows, capped = result["rows"], result["capped"]

    # Capture for the frontend table + CSV/XLSX download. Last successful
    # query wins (if the agent retried, we keep the one that worked).
    with _capture_lock:
        cap = _capture_target()
        cap["rows"] = rows
        cap["sql"] = query.strip()
        cap["capped"] = capped
        cap["queries"] = cap.get("queries", 0) + 1     # an answer from one query can be reused
    print(f"[TOOL] captured {len(rows)} rows from Metabase. Full SQL:\n{query.strip()}\n")

    out = {"rows": rows[:_AI_SAMPLE_ROWS], "row_count": len(rows)}
    notes = []
    if len(rows) > _AI_SAMPLE_ROWS:
        notes.append(f"You are shown the first {_AI_SAMPLE_ROWS} of {len(rows)} rows; the user sees all "
                     f"of them in the table and downloads. Do not total, rank or count from these "
                     f"sample rows: use SQL aggregation for anything over the whole result.")
    if capped:
        notes.append(f"The result was cut at {len(rows)} rows, so it is partial. Say so, and suggest "
                     f"a shorter period, a filter, or a summary (grouped) view.")
    if notes:
        out["note"] = " ".join(notes)
    return json.dumps(out)


@function_tool
def describe_tables(table_names: List[str]) -> str:
    """Return the columns of database tables whose columns are not shown in
    your instructions. Call this before querying such a table.

    Args:
        table_names: Table names exactly as listed under AVAILABLE TABLES.

    Returns:
        The column listing for each known table, and a note for any name that
        is not an available table.
    """
    out = []
    for name in table_names:
        block = _SCHEMA_BLOCKS.get((name or "").strip().lower())
        out.append(block if block else f"{name}: not an available table.")
    print(f"[RAG] describe_tables({', '.join(table_names)})")
    return "\n\n".join(out)


# Always a function, so the working-days rule is current on every run.
_INSTRUCTIONS = _agent_instructions
_TOOLS = [run_loan_sql, ask_clarification, set_chart] + ([describe_tables] if SCHEMA_RAG else [])


# The simple agent uses the cheap OpenAI tier.
agent_simple = Agent(
    name="Loan Query Assistant (fast)",
    instructions=_INSTRUCTIONS,
    model=SIMPLE_MODEL,
    tools=_TOOLS,
)

# The complex agent: by default a stronger OpenAI tier (Terra). Optionally Claude
# via LiteLLM if USE_CLAUDE=true and the key + adapter are present.
if USE_CLAUDE and _LITELLM_AVAILABLE and os.getenv("ANTHROPIC_API_KEY"):
    _complex_model = LitellmModel(model=f"anthropic/{CLAUDE_MODEL}",
                                  api_key=os.getenv("ANTHROPIC_API_KEY"))
    _complex_label_default = "Claude"
    print(f"[ROUTER] Complex -> Claude ({CLAUDE_MODEL}); simple -> {SIMPLE_MODEL}.")
elif USE_CLAUDE:
    # User asked for Claude but it's not usable — fall back to OpenAI complex tier.
    _complex_model = COMPLEX_MODEL
    _complex_label_default = COMPLEX_MODEL
    print(f"[ROUTER][WARNING] USE_CLAUDE set but Claude unavailable "
          f"(need ANTHROPIC_API_KEY + openai-agents[litellm]). "
          f"Complex -> {COMPLEX_MODEL}; simple -> {SIMPLE_MODEL}.")
else:
    _complex_model = COMPLEX_MODEL
    _complex_label_default = COMPLEX_MODEL
    print(f"[ROUTER] OpenAI-only. Complex -> {COMPLEX_MODEL}; simple -> {SIMPLE_MODEL}.")

agent_complex = Agent(
    name="Loan Query Assistant (deep)",
    instructions=_INSTRUCTIONS,
    model=_complex_model,
    tools=_TOOLS,
)


# Signals that a question is COMPLEX -> route to Claude.
_COMPLEX_SIGNALS = [
    # business metrics with special logic
    "unique qec", "unique do", "qec count", "eligibility check",
    "mtd", "lmtd", "ats", "ticket size", "conversion", "settlement", "settled",
    "target", "achieved", "achievement", "goal", "vs actual",
    "tgt", " ach", "city wise", "city-wise", "hospital wise", "hospital-wise",
    "attachment", "cross sell", "cross-sell", "crosssell",
    # aggregation / analytics language
    "sum", "total", "average", "avg", "count", "how many", "number of",
    "trend", "compare", "comparison", "versus", " vs ", "growth", "rate",
    "over time", "chart", "graph", "plot", "trends",
    "per month", "by month", "monthly", "per hospital", "by hospital",
    "region", "region wise", "region-wise", "north", "south", "roi", "rest of india",
    "group by", "breakdown", "distribution", "top ", "ranking", "rank",
    # multi-condition / relational hints
    " and ", " join", "between", "for each", "along with",
]

# Signals that strongly suggest a SIMPLE single-table lookup -> mini is fine.
# (Used only to keep obvious lookups cheap; uncertainty still goes to Claude.)
_SIMPLE_HINTS = ["show", "list", "give me", "find", "get", "display"]


def _tier_model(agent):
    """The model the admin portal has set for this agent's tier (the env value
    when nobody changed it), or None to keep the agent's own model (Claude, or
    any other agent)."""
    if agent is agent_simple:
        return settings.get("models.simple", SIMPLE_MODEL)
    if agent is agent_complex and _complex_label_default != "Claude":
        return settings.get("models.complex", COMPLEX_MODEL)
    return None


def _route_model(question: str, has_history: bool = False):
    """Pick which agent handles this question. No LLM call — pure heuristic.
    Returns (agent, model_label).

    Rule: any complex signal -> complex agent (Claude). Otherwise, only treat it
    as simple if it's short, looks like a plain lookup, AND there's no active
    conversation context (a short follow-up like "what about June?" may depend on
    complex prior context, so with history we bias to Claude). When in doubt,
    prefer the complex agent (bias toward correctness).
    """
    q = question.lower()

    complex_label = _tier_model(agent_complex) or _complex_label_default
    simple_label = _tier_model(agent_simple)

    if any(sig in q for sig in _COMPLEX_SIGNALS):
        print(f"[ROUTER] complex signal -> {complex_label}")
        return agent_complex, complex_label

    # Follow-ups in an ongoing conversation can be short but context-dependent;
    # route those to the stronger model so continuity isn't lost.
    if has_history:
        print(f"[ROUTER] follow-up with history -> {complex_label}")
        return agent_complex, complex_label

    word_count = len(q.split())
    looks_simple = any(h in q for h in _SIMPLE_HINTS) and word_count <= 16
    if looks_simple:
        print(f"[ROUTER] simple lookup ({word_count} words) -> {simple_label}")
        return agent_simple, simple_label

    print(f"[ROUTER] uncertain -> {complex_label} (bias to correctness)")
    return agent_complex, complex_label


def _log_token_usage(result, model_label: str):
    """Print token usage for the run to the console, for cost visibility.
    Probes several places the Agents SDK / LiteLLM may store usage; if none is
    found (common for Claude via LiteLLM), says so instead of crashing.
    """
    inp = out = total = None
    try:
        # 1) result.context_wrapper.usage (common in the Agents SDK)
        usage = None
        ctx = getattr(result, "context_wrapper", None)
        if ctx is not None:
            usage = getattr(ctx, "usage", None)
        # 2) result.usage (fallback)
        if usage is None:
            usage = getattr(result, "usage", None)

        if usage is not None:
            inp = getattr(usage, "input_tokens", None) or getattr(usage, "prompt_tokens", None)
            out = getattr(usage, "output_tokens", None) or getattr(usage, "completion_tokens", None)
            total = getattr(usage, "total_tokens", None)

        # 3) sum per-response usage from raw_responses if present
        if inp is None and out is None:
            responses = getattr(result, "raw_responses", None) or []
            ti = to = 0
            found = False
            for r in responses:
                ru = getattr(r, "usage", None)
                if ru is not None:
                    found = True
                    ti += getattr(ru, "input_tokens", 0) or getattr(ru, "prompt_tokens", 0) or 0
                    to += getattr(ru, "output_tokens", 0) or getattr(ru, "completion_tokens", 0) or 0
            if found:
                inp, out = ti, to
    except Exception as e:
        print(f"[TOKENS] could not read usage: {e}")
        return {}

    if inp is None and out is None and total is None:
        print(f"[TOKENS] usage not reported for {model_label} "
              f"(expected for Claude via LiteLLM).")
        return {}

    if total is None and (inp is not None or out is not None):
        total = (inp or 0) + (out or 0)
    cached = None
    try:
        details = getattr(usage, "input_tokens_details", None) if usage is not None else None
        cached = getattr(details, "cached_tokens", None) if details is not None else None
    except Exception:
        cached = None
    print(f"[TOKENS] {model_label}: input={inp} output={out} total={total} cached={cached}")
    return {"in": inp, "out": out, "cached": cached}


def ask_agent(user_question: str, session_id: str = None, save_for_reuse: str = None):
    """Run the routed agent on one question and return a dict shaped like the old
    pipeline's response, so the existing frontend keeps working.

    Everything mutable here is scoped to THIS request: the conversation memory
    comes from the caller's session, and the tool's result capture lives in a
    contextvar created below. Two users querying simultaneously cannot see each
    other's history or results.

    _run_agent runs the whole tool-loop and blocks until done, which fits a normal
    Django view.

    save_for_reuse: the caller's username when ANSWER_REUSE is on for them and
    this is a fresh chat; an answer from exactly one query is then saved so the
    same question later reruns it without the AI (app/reuse.py).
    """
    sess = _get_session(session_id)

    # Fresh capture for this run; the tool writes into it via the contextvar.
    capture = {"rows": None, "sql": None, "clarify": None, "chart": None, "capped": False, "queries": 0}
    token = _capture_var.set(capture)

    try:
        with sess["lock"]:
            has_history = len(sess["history"]) > 0 or bool(sess["summary"])

        agent, model_label = _route_model(user_question, has_history=has_history)

        # Build input including THIS session's recent turns for context.
        agent_input = _build_input_with_history(sess, user_question)

        # Cards and tables for this question (None = full prompt, the default).
        run_ctx = _retrieve_context(sess, user_question)

        # Run with resilience: transient "overloaded" errors from the model provider
        # (common on Anthropic under load) are retried briefly; if the complex agent
        # stays unavailable, fall back to the GPT agent so the user still gets an
        # answer instead of a raw error.
        def _is_transient(err_text: str) -> bool:
            t = err_text.lower()
            return any(s in t for s in ("overloaded", "rate limit", "429", "529",
                                        "internalservererror", "timeout", "temporarily"))

        result = None
        last_err = None
        for attempt in range(3):  # up to 3 tries with short backoff
            try:
                result = _run_agent(agent, agent_input, context=run_ctx, model=_tier_model(agent))
                break
            except Exception as e:
                last_err = str(e)
                print(f"[ASK_AGENT] attempt {attempt + 1} failed: {last_err[:160]}")
                if _is_transient(last_err) and attempt < 2:
                    time.sleep(1.5 * (attempt + 1))  # 1.5s, then 3s
                    continue
                break

        # If the complex agent kept failing on a transient error, fall back to a
        # different model so the user still gets an answer. Normally the complex tier
        # is Luna; on transient failure we try Terra as a backup (a different model,
        # so the fallback is meaningful). If Claude was in use, fall back to COMPLEX_MODEL.
        if result is None and agent is agent_complex and _is_transient(last_err or ""):
            _fb_model = (settings.get("models.complex", COMPLEX_MODEL) if _complex_label_default == "Claude"
                         else settings.get("models.fallback", FALLBACK_MODEL))
            print(f"[ASK_AGENT] complex tier unavailable — falling back to {_fb_model}.")
            try:
                _fallback = Agent(name="Loan Query Assistant (fallback)",
                                  instructions=_INSTRUCTIONS, model=_fb_model,
                                  tools=_TOOLS)
                result = _run_agent(_fallback, agent_input, context=run_ctx)
                model_label = f"{_fb_model} (fallback)"
            except Exception as e:
                last_err = str(e)
                print(f"[ASK_AGENT] fallback also failed: {last_err[:160]}")

        if result is None:
            # Friendlier message for the common overload case. The provider's
            # own error text stays in the server log, never in the response.
            transient = _is_transient(last_err or "")
            print(f"[ASK_AGENT] giving up: {str(last_err)[:500]}")
            friendly = ("The AI service is briefly overloaded. Please try again in a few seconds."
                        if transient
                        else "Sorry, something went wrong while processing that. Please try again.")
            return {
                "mode": "Agent Error",
                "model": model_label,
                "generated_sql": None,
                "ai_response": friendly,
                "raw_data": None,
                "error": "model_unavailable" if transient else "agent_failed",
            }

        # Read what the tool captured for THIS run. If the agent never queried
        # (pure chat), these stay None and the UI shows the text reply alone.
        raw_data = capture["rows"]
        rows_capped = capture["capped"]
        generated_sql = capture["sql"]
        clarify = capture["clarify"]
        chart = capture["chart"]
        queries = capture["queries"]
    finally:
        _capture_var.reset(token)

    # Extract token usage for cost visibility in the console. The Agents SDK
    # records usage on the run; the exact shape varies by version, and for Claude
    # via LiteLLM it may be absent — so we probe defensively and print what we find.
    usage = _log_token_usage(result, model_label) or {}
    # For the chat trace (main removes it before answering): how this answer was built.
    trace = {"sql": generated_sql, "queries": queries, "tokens": usage,
             "cards": [c["id"] for c in ((run_ctx or {}).get("cards") or [])],
             "tables": list((run_ctx or {}).get("schema_tables") or [])}
    used_tool = generated_sql is not None

    # The model sometimes writes a clarifying question as prose instead of
    # calling ask_clarification, which left the user TYPING an option back
    # instead of clicking one. If nothing was queried and the reply looks like
    # "question + short list", rebuild the tool's payload from the text so the
    # UI still renders chips.
    if clarify is None and not used_tool:
        salvaged = salvage_clarification(result.final_output or "")
        if salvaged is not None:
            print(f"[ASK_AGENT] salvaged a typed-out clarification: "
                  f"{salvaged['question']} | options={salvaged['options']}")
            clarify = salvaged

    # If the agent asked for clarification instead of querying, return that as a
    # distinct response type so the frontend can render clickable options.
    if clarify is not None:
        print(f"[ASK_AGENT] clarification requested: {clarify['question']}")
        did_summarize = _remember(sess, user_question,
                                  result.final_output or clarify["question"])
        return {
            "mode": "Clarification",
            "model": model_label,
            "generated_sql": None,
            "ai_response": clarify["question"],
            "raw_data": None,
            "clarify": clarify,  # {"question": ..., "options": [...]}
            "summarized": did_summarize,
            "_trace": trace,
        }

    print(f"[ASK_AGENT] used_tool={used_tool}, rows={len(raw_data) if raw_data else 0}")

    # set_chart without a query restyles the newest result ("make it a pie"):
    # the same rows come back with the new chart, and nothing is re-run.
    if chart is not None and not used_tool:
        rid, last = _latest_result(sess)
        if last is not None:
            print(f"[ASK_AGENT] restyled the last result: {chart}")
            did_summarize = _remember(sess, user_question, result.final_output or "",
                                      sql=last["sql"], rows=last["rows"])
            return {"mode": "Chart update", "model": model_label, "generated_sql": None,
                    "ai_response": result.final_output, "raw_data": last["rows"],
                    "chart": chart, "result_id": rid, "summarized": did_summarize, "_trace": trace}
        chart = None

    result_id = (_store_result(sess, user_question, generated_sql, raw_data)
                 if used_tool and raw_data else None)

    # Save this turn to THIS session's memory for follow-ups.
    did_summarize = _remember(sess, user_question, result.final_output or "",
                              sql=generated_sql, rows=raw_data)

    # A fresh-chat answer from exactly one query can answer the same question
    # next time without the AI. has_history was read before this turn.
    if save_for_reuse and used_tool and queries == 1 and not has_history:
        reuse.save(user_question, generated_sql, chart, result.final_output or "", raw_data, save_for_reuse)

    return {
        "mode": "Database Query Engine" if used_tool else "Standard Conversational Chat",
        "model": model_label,
        # PILOT: the generated SQL is no longer sent to the browser, so it can't
        # be read from the Network tab. It is still captured and printed to the
        # server console by run_loan_sql, which is where you debug a bad query.
        # The key is kept (as None) so the frontend contract is unchanged.
        # To re-enable, restore the commented line and remove the None line.
        # "generated_sql": generated_sql,
        "generated_sql": None,
        "ai_response": result.final_output,
        "raw_data": raw_data,
        # True when the result was cut at _ROW_CAP rows (the answer is partial).
        "rows_capped": bool(rows_capped) if used_tool else False,
        "chart": chart if used_tool else None,
        "result_id": result_id,
        "summarized": did_summarize,
        "_trace": trace,
    }
