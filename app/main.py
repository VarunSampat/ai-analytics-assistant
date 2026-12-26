"""FastAPI app: the pages, the chat API and the dashboard routers.

Run (one worker: sessions, caches and the daily cap live in process memory):
    uvicorn app.main:app --host 0.0.0.0 --port $PORT

Endpoints that touch the network or the database are plain `def`, so
FastAPI runs them in its thread pool and one slow Metabase query never
blocks the event loop.
"""
import logging
import secrets
import time
from pathlib import Path

import jinja2
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import Response, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from starlette.datastructures import MutableHeaders
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app import admin, answers, auth, config, copies, dash_editor, dash_edits, dashboards, explore, flags, guardrail, home, idl, reuse, settings, traces
from app import lender_outcome  # noqa: F401  (registers the hidden PF lender outcome snapshot)
from app import lenders  # noqa: F401  (registers the Lenders group and its QuickSight tabs)
from app import weekly_review  # noqa: F401  (registers the Weekly Review 2.0 group and its tabs)
from app import gtm  # noqa: F401  (registers the GTM Summary group and its tabs)
from app import home_summary  # noqa: F401  (Home's "This month" tiles, /api/home/summary)
from app.agent import ask_agent
from app.db import _log_question, _pg_pool
from app.drr import ask_drr, is_drr_question
from app.fastjson import FastJSONResponse
from app.limits import _check_and_increment_rate, limit_message
from app.memory import (_find_result, _get_session, _remember, _sessions, _sessions_lock, _store_result,
                        previous_question, session_key)
from app.metabase import _fetch_rows, _metabase_query, _metabase_query_all
from app.sql_guard import _validate_sql
from app.workdays import working_calendar

config.enforce_secret_key()
log = logging.getLogger("aia.api")

ROOT = Path(__file__).resolve().parent.parent
# keep_trailing_newline: pages render byte-for-byte as they did under Django.
templates = Jinja2Templates(env=jinja2.Environment(
    loader=jinja2.FileSystemLoader(str(ROOT / "templates")),
    autoescape=jinja2.select_autoescape(), keep_trailing_newline=True))

app = FastAPI(
    title="AI Assistant",
    # The API description is not published outside DEBUG.
    docs_url="/api/docs" if config.DEBUG else None,
    redoc_url=None,
    openapi_url="/api/openapi.json" if config.DEBUG else None,
)


class SecurityHeaders:
    """Headers every response carries. HSTS only when the request came over
    HTTPS (Render terminates TLS and says so in X-Forwarded-Proto)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        proto = dict(scope.get("headers") or []).get(b"x-forwarded-proto", b"").split(b",")[0].strip()
        https = scope.get("scheme") == "https" or proto == b"https"

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault("X-Content-Type-Options", "nosniff")
                # SAMEORIGIN: the home page shows the chat in a panel (an iframe of /);
                # no other site may frame any page.
                headers.setdefault("X-Frame-Options", "SAMEORIGIN")
                headers.setdefault("Referrer-Policy", "same-origin")
                headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
                headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
                if https:
                    headers.setdefault("Strict-Transport-Security", "max-age=31536000")
            await send(message)

        await self.app(scope, receive, send_with_headers)


# Compresses responses (a 50,000-row answer is ~10x smaller). Responses that
# are already compressed, like dashboard snapshots, are left alone.
app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=6)   # level 9 costs ~60% more CPU for ~2% smaller
app.add_middleware(SecurityHeaders)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=config.ALLOWED_HOSTS)


# --- API ENDPOINTS ---------------------------------------------------------
class QuestionIn(BaseModel):
    question: str
    session_id: Optional[str] = None  # per-tab id from the frontend; keys conversation memory
    # Older clients still send these; they are ignored. Who is asking always
    # comes from the token (or the service token), never from the body.
    role: Optional[str] = None
    username: Optional[str] = None
    # The dashboard page the chat is open on (its floating chat), so "add a %
    # column" needs no dashboard name. Only a hint: access is checked again.
    dashboard: Optional[str] = None
    view: Optional[dict] = None     # that page's own columns now (a My view), which a change adds to


class LoginIn(BaseModel):
    username: str
    password: str


class ResetIn(BaseModel):
    session_id: Optional[str] = None


@app.post("/api/login")
def pilot_login(data: LoginIn, request: Request):
    """PILOT login against the shared credentials in the environment. Repeated
    failures from one client (or for one username) are refused for a while."""
    client = auth.client_address(request)
    if auth.login_throttle.blocked(client, data.username):
        log.warning("login throttled for %r from %s", (data.username or "")[:40], client)
        raise HTTPException(429, "Too many failed sign-ins. Wait 15 minutes and try again.")
    user = auth.verify_password(data.username, data.password)
    if user:
        auth.login_throttle.succeeded(client, data.username)
        return {"ok": True, "role": user["role"], "username": user["username"],
                "token": auth.issue_token(user["username"], user["role"], user["password"])}
    auth.login_throttle.failed(client, data.username)
    log.info("failed login for %r from %s", (data.username or "")[:40], client)
    return {"ok": False, "error": "Invalid username or password."}


@app.post("/api/demo-login")
def demo_login():
    """One-click sign-in for the public demo (DEMO_LOGIN=true): a token for
    the built-in demo login. 404 when the demo is off."""
    user = auth.USERS.get("demo")
    if not config.DEMO_LOGIN or not user:
        raise HTTPException(404, "Not found.")
    return {"ok": True, "role": user["role"], "username": "demo",
            "token": auth.issue_token("demo", user["role"], user["password"])}


# "Data as of" under every answer: the newest change Metabase can see in the
# two tables most answers come from. It is looked up at most every few minutes
# (one small query), and a failed lookup keeps the last good value.
_DATA_AS_OF_SQL = """
SELECT GREATEST((SELECT MAX(updated_at) FROM lending_case),
                (SELECT MAX(updated_at) FROM payout_event)) AS as_of
"""
_DATA_AS_OF_TTL = 600
_data_as_of_cache = {"value": None, "checked": 0.0}


def _data_as_of():
    now = time.time()
    if now - _data_as_of_cache["checked"] < _DATA_AS_OF_TTL:
        return _data_as_of_cache["value"]
    _data_as_of_cache["checked"] = now   # also backs off after a failure
    result = _metabase_query(_DATA_AS_OF_SQL, timeout=10)
    rows = result.get("rows") or []
    if rows and rows[0].get("as_of"):
        _data_as_of_cache["value"] = rows[0]["as_of"]
    else:
        print(f"[AS_OF] lookup failed: {result.get('error') or 'no rows'}")
    return _data_as_of_cache["value"]


def _with_data_as_of(response: dict) -> dict:
    if response.get("raw_data"):
        response["data_as_of"] = _data_as_of()
    return response


@app.post("/api/ask")
def ask_database(data: QuestionIn, caller: dict = Depends(auth.user_or_service)):
    # Answers can carry 50,000 rows: encode them directly (see app/fastjson.py).
    return FastJSONResponse(_answer(data, caller))


def _answer(data: QuestionIn, caller: dict) -> dict:
    """Answer one question and keep its trace (which step answered, how long,
    the SQL, cards, tables and tokens) for the admin portal. The private
    "_trace" a step reports never reaches the caller."""
    started = time.time()
    try:
        out = _route(data, caller)
    except HTTPException as e:
        traces.record(traces.build(data.question, caller, {}, (time.time() - started) * 1000,
                                   {"path": "refused"}, error=str(e.detail)))
        raise
    private = out.pop("_trace", None) if isinstance(out, dict) else None
    traces.record(traces.build(data.question, caller, out, (time.time() - started) * 1000, private,
                               error=out.get("error") if isinstance(out, dict) else None))
    return out


def _route(data: QuestionIn, caller: dict) -> dict:
    # Log EVERY question first (text + who + when), before anything else — so
    # off-topic and rate-limited questions are logged too. Best-effort; never breaks.
    _log_question(data.question, role=caller["role"], username=caller["username"])

    # The service token (n8n) is for the DRR bulletin only.
    if caller["role"] == auth.SERVICE_ROLE and not is_drr_question(data.question):
        raise HTTPException(403, "The service token can only ask for the DRR bulletin.")
    sid = session_key(caller["username"], data.session_id)

    # Changing a dashboard's columns (DASHBOARD_EDITS): "add DO / QEC % to
    # City Wise", "hide TvA %". Before "open the dashboard", which would
    # otherwise take "add a column to the city dashboard". Counted against the
    # daily cap (one model call, maybe the loan agent for a database column),
    # once: a message that turns out not to be an edit is not counted again.
    counted = False
    if (caller["role"] != auth.SERVICE_ROLE and flags.enabled(dash_edits.FLAG, caller["role"])
            and dash_editor.looks_like_edit(data.question, data.dashboard)):
        if not _check_and_increment_rate(caller["username"]):
            return {"mode": "Rate Limited", "ai_response": limit_message(caller["username"]),
                    "raw_data": None, "rate_limited": True}
        counted = True
        edited = _dashboard_edit(data, caller, sid)
        if edited is not None:
            return edited

    # "Open the city dashboard": a fixed dashboard needs no AI and no query,
    # so it is answered before the daily cap is counted.
    slug = explore.match_dashboard_question(data.question)
    if slug and explore.visible(slug, caller["role"]):
        d = explore.describe(slug)
        return {"mode": "Dashboard", "model": None, "generated_sql": None, "raw_data": None,
                "ai_response": f"Here is the {d['title']} dashboard. {d['description']} "
                               "Filters and drill-downs there are instant.",
                "dashboard": {"slug": slug, "title": d["title"], "url": d["url"]}}

    # Express Discharge (EXPRESS_DISCHARGE flag). Off for this role: one line,
    # no AI. On: a plain funnel question is answered from the ID dashboard's
    # stored data (no query, no AI), so it is answered before the daily cap.
    if idl.is_id_question(data.question):
        if not flags.enabled(idl.FLAG, caller["role"]):
            return {"mode": "Not available", "model": None, "generated_sql": None, "raw_data": None,
                    "ai_response": "Express Discharge (ID) isn't available for your login yet. "
                                   "Ask about medical loans, or ask an admin to turn it on."}
        answer = _id_funnel_answer(data.question, sid)
        if answer:
            return answer

    # Instant answers (INSTANT_ANSWERS): QEC / DO / settlements, target vs
    # achievement, lender RAG and lender outcome from the dashboards' stored
    # data. No query, no AI, so before the daily cap like the dashboards.
    instant = answers.try_answer(data.question, caller["role"])
    if instant:
        sess = _get_session(sid)
        _store_result(sess, data.question, None, instant["rows"])   # for "make it a pie"; no SQL, so no pin
        did_summarize = _remember(sess, data.question, instant["text"], rows=instant["rows"])
        print(f"[ANSWERS] answered from {instant['slug']} with no AI ({len(instant['rows'])} rows).")
        return {"mode": "Instant answer", "model": None, "generated_sql": None, "ai_response": instant["text"],
                "raw_data": instant["rows"], "chart": instant["chart"], "summarized": did_summarize,
                "data_as_of": instant.get("data_as_of"), "dashboard": instant.get("dashboard"),
                "_trace": {"path": "instant", "tables": [instant["slug"]]}}

    # PILOT: enforce the daily caps before doing any work.
    if not counted and not _check_and_increment_rate(caller["username"]):
        return {
            "mode": "Rate Limited",
            "ai_response": limit_message(caller["username"]),
            "raw_data": None,
            "rate_limited": True,
        }
    try:
        if is_drr_question(data.question):
            return _with_data_as_of(ask_drr(data.question, session_id=sid))
        # Saved answers (ANSWER_REUSE): in a fresh chat, a question asked before
        # reruns its saved query instead of the AI, and skips the guardrail
        # (it was allowed the first time). Follow-ups always go to the AI.
        reuse_for = (caller["username"] if flags.enabled(reuse.FLAG, caller["role"])
                     and not previous_question(sid) else None)
        if reuse_for:
            saved = reuse.answer(data.question, sid)
            if saved:
                return _with_data_as_of(saved)
        # Personal-use guardrail (TOPIC_GUARDRAIL): after the cap, so blocked
        # attempts still use up the seat's allowance; before the agent, so they
        # cost one small classifier call at most.
        if flags.enabled(guardrail.FLAG, caller["role"]):
            verdict = guardrail.check(data.question, previous_question(sid))
            if not verdict["on_topic"]:
                guardrail.note(data.question, caller["username"], caller["role"], verdict)
            if not verdict["allowed"]:
                return {"mode": "Off topic", "model": None, "generated_sql": None, "raw_data": None,
                        "ai_response": guardrail.REFUSAL, "blocked": True}
        return _with_data_as_of(ask_agent(data.question, session_id=sid, save_for_reuse=reuse_for))
    except Exception:
        # The details go to the server log; the caller gets a plain message in
        # the usual shape (the chat shows ai_response with a Try again button).
        log.exception("/api/ask failed")
        return {"mode": "Error", "model": None, "generated_sql": None, "raw_data": None,
                "error": "internal_error",
                "ai_response": "Sorry, something went wrong while answering that. Please try again."}


def _dashboard_edit(data: QuestionIn, caller: dict, sid: str):
    """The chat's answer to a dashboard change, or None when the message is
    not one after all (the usual path answers it)."""
    sess = _get_session(sid)
    try:
        out = dash_editor.edit(data.question, caller, sess, dashboard=data.dashboard, view=data.view)
    except HTTPException:
        raise
    except Exception:
        log.exception("dashboard edit failed")
        return {"mode": "Error", "model": None, "generated_sql": None, "raw_data": None,
                "error": "internal_error",
                "ai_response": "Sorry, I couldn't make that dashboard change. Please try again."}
    if out is None:
        return None
    out["summarized"] = _remember(sess, data.question, out["ai_response"])
    return out


def _id_funnel_answer(question: str, sid: str):
    """The answer to a plain ID funnel question from the dashboard snapshot,
    or None to let the AI answer it."""
    try:
        snap = explore.snapshot_data(idl.SLUG)
    except HTTPException as e:
        print(f"[IDL] snapshot unavailable ({e.detail}); the AI answers instead.")
        return None
    ask = idl.match_funnel_question(question, snap)
    if ask is None:
        return None
    out = idl.answer_funnel(question, snap, ask)
    sess = _get_session(sid)
    # Kept for follow-ups ("make it a pie"); no result id is returned, because
    # an answer without SQL cannot be pinned to a dashboard.
    _store_result(sess, question, None, out["rows"])
    did_summarize = _remember(sess, question, out["text"], rows=out["rows"])
    d = explore.DASHBOARDS[idl.SLUG]
    print(f"[IDL] answered from the snapshot: {ask['view']} view, {ask['period'].label}.")
    return {"mode": "ID Funnel", "model": None, "generated_sql": None,
            "ai_response": out["text"], "raw_data": out["rows"], "chart": {"type": "table"},
            "summarized": did_summarize, "data_as_of": snap.get("data_as_of"),
            "dashboard": {"slug": idl.SLUG, "title": d["title"], "url": f"/explore/{idl.SLUG}"}}


@app.get("/api/me")
def who_am_i(user: dict = Depends(auth.current_user)):
    """The signed-in user for a stored token; 401 when it is missing or expired."""
    return user


@app.post("/api/reset")
def reset_conversation(data: Optional[ResetIn] = None, user: dict = Depends(auth.current_user)):
    """Clear the conversation history for ONE session of the signed-in login,
    so a user's 'New chat' never wipes anyone else's context."""
    sid = session_key(user["username"], data.session_id if data else None)
    with _sessions_lock:
        existed = _sessions.pop(sid, None) is not None
    print(f"[MEMORY] reset session {sid[:8]}… (existed={existed}); "
          f"{len(_sessions)} active.")
    return {"status": "ok", "message": "Conversation memory cleared."}


# --- PAGES -----------------------------------------------------------------
# The pages carry their own scripts and styles inline, so a browser's saved
# copy goes stale on every deploy. no-store makes it fetch the current page
# each time, Back button included, so nobody needs a hard refresh after a
# release. (The brand images below keep a normal cache.)
_NO_CACHE = "max-age=0, no-cache, no-store, must-revalidate, private"

# Scripts run only from this app (inline blocks carry a per-response nonce),
# the Tailwind CDN and cdnjs (pinned with integrity hashes). Styles may be
# inline: the pages and Tailwind use them heavily, and style injection is not
# script execution. Answers fetched by the pages go to this origin only.
_CSP = ("default-src 'self'; "
        "script-src 'self' 'nonce-{nonce}' https://cdn.tailwindcss.com https://cdnjs.cloudflare.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com data:; "
        "img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; "
        "base-uri 'none'; frame-ancestors 'self'; form-action 'self'")


def _page(request: Request, name: str, context: dict = None):
    nonce = secrets.token_urlsafe(18)
    resp = templates.TemplateResponse(request, name, {**(context or {}), "csp_nonce": nonce})
    resp.headers["Cache-Control"] = _NO_CACHE
    if config.CSP_MODE != "off":
        header = ("Content-Security-Policy" if config.CSP_MODE == "enforce"
                  else "Content-Security-Policy-Report-Only")
        resp.headers[header] = _CSP.format(nonce=nonce)
    return resp


@app.get("/", include_in_schema=False)
def chat_home(request: Request):
    return _page(request, "chat.html", {"demo_login": config.DEMO_LOGIN})


@app.get("/home", include_in_schema=False)
def home_page(request: Request):
    # A shell: what it lists comes from /api/home (404 unless HOME_LANDING is
    # on for the caller, and the page then sends them to the chat).
    return _page(request, "home.html")


@app.get("/dashboard", include_in_schema=False)
def dashboard_page(request: Request):
    return _page(request, "dashboard.html")


@app.get("/admin", include_in_schema=False)
def admin_page(request: Request):
    # The page is only a shell: everything on it comes from /api/admin, which
    # answers 404 unless the caller is ADMIN and ADMIN_PORTAL is on for ADMIN.
    return _page(request, "admin.html")


@app.get("/explore/{slug}", include_in_schema=False)
def explore_page(request: Request, slug: str):
    # A group opens on its first tab. Who may see what is checked by the data
    # API (the page itself has no login): a hidden dashboard is a page only
    # as a tab of a group.
    if slug in explore.GROUPS:
        return RedirectResponse(f"/explore/{explore.GROUPS[slug]['tabs'][0]}", status_code=302)
    d = explore.DASHBOARDS.get(slug)
    if not d or (d.get("hidden") and not any(slug in g["tabs"] for g in explore.GROUPS.values())):
        raise HTTPException(404, "Not found.")
    return _page(request, "explore.html", {"slug": slug, "title": d["title"]})


# Brand images, served by the app so pages never depend on another site being
# up. Only the files listed here can be fetched.
#   acme-logo.svg: from (placeholder logo)
#   favicon.svg: the logo's mark, cropped square from the same image
_BRAND_DIR = Path(__file__).resolve().parent / "brand"
_BRAND_FILES = {name: (_BRAND_DIR / name).read_bytes()
                for name in ("acme-logo.svg", "favicon.svg")}


@app.get("/brand/{name}", include_in_schema=False)
def brand_asset(name: str):
    body = _BRAND_FILES.get(name)
    if body is None:
        raise HTTPException(404, "Not found.")
    return Response(content=body, media_type="image/svg+xml",
                    headers={"Cache-Control": "public, max-age=86400"})


dashboards.configure(pool=_pg_pool, validate_sql=_validate_sql, run_query=_fetch_rows,
                     find_result=lambda username, session_id, result_id:
                         _find_result(session_key(username, session_id), result_id))
app.include_router(dashboards.router, prefix="/api/dash")
if config.DEMO_LOGIN:
    try:
        if dashboards.seed_demo():
            print("[DASH] added the sample team pinboard for the demo.")
    except Exception as e:      # the demo still works without it
        print(f"[DASH][WARNING] sample pinboard not added: {str(e)[:200]}")
explore.configure(pool=_pg_pool, validate_sql=_validate_sql, run_query=_metabase_query_all,
                  data_as_of=_data_as_of, calendar=working_calendar)
app.include_router(explore.router, prefix="/api/explore")
flags.configure(pool=_pg_pool)
app.include_router(flags.router, prefix="/api/flags")
settings.configure(pool=_pg_pool)
traces.configure(pool=_pg_pool)
home.configure(pool=_pg_pool)
copies.configure(pool=_pg_pool)
dash_edits.configure(pool=_pg_pool)
reuse.configure(pool=_pg_pool)
app.include_router(admin.router, prefix="/api/admin")
app.include_router(home.router, prefix="/api/home")
app.include_router(copies.router, prefix="/api/copies")
app.include_router(dash_edits.router, prefix="/api/edits")
