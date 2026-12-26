"""
Dashboards: users pin chat answers as widgets, then name, arrange, resize and
restyle them. Each widget re-runs its query when it refreshes.

Two kinds
  - My dashboards (shared = false): private to the login that made them.
  - Default dashboards (shared = true): shown to every login. Only ADMIN can
    create, change or delete them; everyone else sees them read-only and can
    copy one into My dashboards to change it.

Security
  - Login returns a signed token (app/auth.py). Every dashboard call must
    send it as "Authorization: Bearer <token>"; the owner comes from the
    token, never from the request body. Changing a pilot password signs
    everyone on that login out.
  - A widget's SQL never reaches the browser. Pinning names an answer by its
    session and result id; the server looks the SQL up in that session's
    memory (only among the signed-in login's own sessions), and every refresh runs it through the same validator as the agent.

Storage: dashboards and dashboard_widgets in Supabase, created
on first use over the app's existing Postgres pool.
"""
import hashlib
import json
import threading
import time
import uuid
from contextlib import contextmanager
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.auth import ADMIN_ROLE, current_user
from app.fastjson import FastJSONResponse

MAX_DASHBOARDS = 50                 # per login for My dashboards; in total for defaults
DATA_CACHE_SECONDS = 120            # widgets opened together share one query run
SIZES = ("sm", "md", "lg")
SPEC_KEYS = {"type", "x", "y", "series", "sort", "top", "labels", "short", "stacked",
             "zoom", "exclude", "grain", "range"}

DDL = """
CREATE TABLE IF NOT EXISTS dashboards (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner       text NOT NULL,
    name        text NOT NULL,
    position    int  NOT NULL DEFAULT 0,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS dashboards_owner_idx ON dashboards (owner, position);
CREATE TABLE IF NOT EXISTS dashboard_widgets (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    dashboard_id  uuid NOT NULL REFERENCES dashboards(id) ON DELETE CASCADE,
    title         text NOT NULL,
    question      text,
    sql           text NOT NULL,
    spec          jsonb NOT NULL DEFAULT '{}'::jsonb,
    size          text NOT NULL DEFAULT 'md',
    position      int  NOT NULL DEFAULT 0,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS dashboard_widgets_dash_idx ON dashboard_widgets (dashboard_id, position);
ALTER TABLE dashboards ADD COLUMN IF NOT EXISTS shared boolean NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS dashboards_shared_idx ON dashboards (position) WHERE shared;
ALTER TABLE dashboards ENABLE ROW LEVEL SECURITY;
ALTER TABLE dashboard_widgets ENABLE ROW LEVEL SECURITY;
"""


class _Deps:
    """Filled by configure() from urls.py, so this module needs no import of it."""
    pool = None
    validate_sql = None
    run_query = None
    find_result = None


DEPS = _Deps()


def configure(*, pool, validate_sql, run_query, find_result):
    DEPS.pool, DEPS.validate_sql, DEPS.run_query = pool, validate_sql, run_query
    DEPS.find_result = find_result


router = APIRouter(tags=["dashboards"])


# ── database ────────────────────────────────────────────────────────────
_ready = False
_ready_lock = threading.Lock()


@contextmanager
def _db():
    """A cursor in one transaction: committed on success, rolled back on error."""
    global _ready
    if DEPS.pool is None:
        raise HTTPException(503, "Dashboards need the app database, which is not configured.")
    conn = DEPS.pool.getconn()
    if conn.closed:
        DEPS.pool.putconn(conn, close=True)
        conn = DEPS.pool.getconn()
    try:
        if not _ready:
            with _ready_lock:
                if not _ready:
                    with conn.cursor() as cur:
                        cur.execute(DDL)
                    conn.commit()
                    _ready = True
        with conn.cursor() as cur:
            yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        DEPS.pool.putconn(conn)


def _uuid(value: str) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        raise HTTPException(404, "Not found.")


def _clean_name(name: str, what: str = "Name") -> str:
    name = " ".join((name or "").split())
    if not name:
        raise HTTPException(400, f"{what} cannot be empty.")
    return name[:80]


def _clean_spec(spec) -> dict:
    if not isinstance(spec, dict):
        return {}
    out = {k: v for k, v in spec.items() if k in SPEC_KEYS}
    if len(json.dumps(out)) > 4000:
        raise HTTPException(400, "Chart settings are too large.")
    return out


def _is_admin(auth) -> bool:
    return auth.get("role") == ADMIN_ROLE


def _can_edit(auth, owner: str, shared: bool) -> bool:
    return _is_admin(auth) if shared else owner == auth["username"]


def _check_access(auth, owner: str, shared: bool, write: bool, what: str):
    """Someone else's private dashboard is "not found"; a default one is
    readable by all and writable by admins only."""
    if not shared and owner != auth["username"]:
        raise HTTPException(404, f"{what} not found.")
    if write and not _can_edit(auth, owner, shared):
        raise HTTPException(403, "Only an admin can change default dashboards. "
                             "Copy it to My dashboards to make your own version.")


def _dashboard(cur, auth, dash_id: str, write: bool = False):
    """(id, name, shared) of a dashboard this login may see (and, with write,
    change)."""
    cur.execute("SELECT id, name, owner, shared FROM dashboards WHERE id = %s",
                (_uuid(dash_id),))
    row = cur.fetchone()
    if not row:
        raise HTTPException(404, "Dashboard not found.")
    d_id, name, owner, shared = row
    _check_access(auth, owner, shared, write, "Dashboard")
    return d_id, name, shared


def _widget(cur, auth, widget_id: str, write: bool = False):
    """(id, dashboard id, sql) of a widget on a dashboard this login may see."""
    cur.execute("""SELECT w.id, w.dashboard_id, w.sql, d.owner, d.shared
                   FROM dashboard_widgets w
                   JOIN dashboards d ON d.id = w.dashboard_id
                   WHERE w.id = %s""", (_uuid(widget_id),))
    row = cur.fetchone()
    if not row:
        raise HTTPException(404, "Widget not found.")
    w_id, d_id, sql, owner, shared = row
    _check_access(auth, owner, shared, write, "Widget")
    return w_id, d_id, sql


def _new_dashboard(cur, auth, name: str, shared: bool):
    """Inserts an empty dashboard at the end of its list and returns its id."""
    owner = auth["username"]
    scope, params = ("shared", ()) if shared else ("owner = %s AND NOT shared", (owner,))
    cur.execute(f"SELECT COUNT(*) FROM dashboards WHERE {scope}", params)
    if cur.fetchone()[0] >= MAX_DASHBOARDS:
        raise HTTPException(400, f"There are already {MAX_DASHBOARDS} "
                             f"{'default dashboards' if shared else 'dashboards in My dashboards'}. "
                             "Delete one to add another.")
    cur.execute(f"""INSERT INTO dashboards (owner, name, shared, position)
                    VALUES (%s, %s, %s, (SELECT COALESCE(MAX(position), -1) + 1
                                         FROM dashboards WHERE {scope}))
                    RETURNING id""", (owner, name, shared, *params))
    return cur.fetchone()[0]


def _touch(cur, dash_id):
    cur.execute("UPDATE dashboards SET updated_at = now() WHERE id = %s", (dash_id,))


def _iso(ts):
    return ts.isoformat() if ts else None


# ── schemas ─────────────────────────────────────────────────────────────
class NameIn(BaseModel):
    name: str


class NewDashIn(BaseModel):
    name: str
    shared: bool = False


class SharedIn(BaseModel):
    shared: bool


class PinIn(BaseModel):
    session_id: str
    result_id: str
    title: str
    spec: dict = {}
    size: str = "md"


class WidgetPatch(BaseModel):
    title: Optional[str] = None
    spec: Optional[dict] = None
    size: Optional[str] = None


class SourceIn(BaseModel):
    session_id: str
    result_id: str
    spec: dict = {}


class OrderIn(BaseModel):
    widget_ids: List[str]


class DataIn(BaseModel):
    force: bool = False


# ── dashboards ──────────────────────────────────────────────────────────
@router.get("")
def list_dashboards(auth: dict = Depends(current_user)):
    """Default dashboards first, then this login's own. Each says whether this
    login may change it."""
    with _db() as cur:
        cur.execute("""SELECT d.id, d.name, d.updated_at, d.owner, d.shared, COUNT(w.id)
                       FROM dashboards d
                       LEFT JOIN dashboard_widgets w ON w.dashboard_id = d.id
                       WHERE d.shared OR d.owner = %s GROUP BY d.id
                       ORDER BY d.shared DESC, d.position, d.created_at""", (auth["username"],))
        rows = cur.fetchall()
    return {"dashboards": [{"id": str(i), "name": n, "updated_at": _iso(u), "widgets": c,
                            "shared": sh, "editable": _can_edit(auth, o, sh)}
                           for i, n, u, o, sh, c in rows],
            "can_manage_defaults": _is_admin(auth)}


@router.post("")
def create_dashboard(data: NewDashIn, auth: dict = Depends(current_user)):
    if data.shared and not _is_admin(auth):
        raise HTTPException(403, "Only an admin can create default dashboards.")
    name = _clean_name(data.name, "Dashboard name")
    with _db() as cur:
        new_id = _new_dashboard(cur, auth, name, data.shared)
    return {"id": str(new_id), "name": name, "shared": data.shared}


@router.get("/{dash_id}")
def get_dashboard(dash_id: str, auth: dict = Depends(current_user)):
    with _db() as cur:
        d_id, name, shared = _dashboard(cur, auth, dash_id)
        cur.execute("""SELECT id, title, question, spec, size, position, updated_at
                       FROM dashboard_widgets WHERE dashboard_id = %s
                       ORDER BY position, created_at""", (d_id,))
        widgets = [{"id": str(i), "title": t, "question": q, "spec": s or {}, "size": z,
                    "position": p, "updated_at": _iso(u)}
                   for i, t, q, s, z, p, u in cur.fetchall()]
    return {"id": str(d_id), "name": name, "widgets": widgets, "shared": shared,
            "editable": not shared or _is_admin(auth)}


@router.patch("/{dash_id}")
def rename_dashboard(dash_id: str, data: NameIn, auth: dict = Depends(current_user)):
    name = _clean_name(data.name, "Dashboard name")
    with _db() as cur:
        d_id, _, _ = _dashboard(cur, auth, dash_id, write=True)
        cur.execute("UPDATE dashboards SET name = %s, updated_at = now() WHERE id = %s",
                    (name, d_id))
    return {"id": str(d_id), "name": name}


@router.delete("/{dash_id}")
def delete_dashboard(dash_id: str, auth: dict = Depends(current_user)):
    with _db() as cur:
        d_id, _, _ = _dashboard(cur, auth, dash_id, write=True)
        cur.execute("DELETE FROM dashboards WHERE id = %s", (d_id,))
    return {"ok": True}


@router.put("/{dash_id}/shared")
def set_shared(dash_id: str, data: SharedIn, auth: dict = Depends(current_user)):
    """Admin only: publish one of their own dashboards as a default, or take a
    default back into their own My dashboards."""
    if not _is_admin(auth):
        raise HTTPException(403, "Only an admin can change default dashboards.")
    with _db() as cur:
        d_id, name, shared = _dashboard(cur, auth, dash_id, write=True)
        if shared != data.shared:
            scope, params = ("shared", ()) if data.shared else ("owner = %s AND NOT shared", (auth["username"],))
            cur.execute(f"""UPDATE dashboards
                            SET shared = %s, owner = %s, updated_at = now(),
                                position = (SELECT COALESCE(MAX(position), -1) + 1
                                            FROM dashboards WHERE {scope})
                            WHERE id = %s""", (data.shared, auth["username"], *params, d_id))
    print(f"[DASH] {auth['username']} {'published' if data.shared else 'unpublished'} '{name}'.")
    return {"id": str(d_id), "shared": data.shared}


@router.post("/{dash_id}/copy")
def copy_dashboard(dash_id: str, auth: dict = Depends(current_user)):
    """A copy of any dashboard this login can see, in its own My dashboards,
    widgets and chart settings included."""
    with _db() as cur:
        d_id, name, _ = _dashboard(cur, auth, dash_id)
        new_id = _new_dashboard(cur, auth, _clean_name(f"{name} (copy)"), False)
        cur.execute("""INSERT INTO dashboard_widgets
                           (dashboard_id, title, question, sql, spec, size, position)
                       SELECT %s, title, question, sql, spec, size, position
                       FROM dashboard_widgets WHERE dashboard_id = %s""", (new_id, d_id))
    return {"id": str(new_id), "name": _clean_name(f"{name} (copy)")}


@router.put("/{dash_id}/order")
def reorder_widgets(dash_id: str, data: OrderIn, auth: dict = Depends(current_user)):
    with _db() as cur:
        d_id, _, _ = _dashboard(cur, auth, dash_id, write=True)
        for pos, wid in enumerate(data.widget_ids):
            cur.execute("""UPDATE dashboard_widgets SET position = %s
                           WHERE id = %s AND dashboard_id = %s""", (pos, _uuid(wid), d_id))
        _touch(cur, d_id)
    return {"ok": True}


# ── widgets ─────────────────────────────────────────────────────────────
@router.post("/{dash_id}/widgets")
def pin_widget(dash_id: str, data: PinIn, auth: dict = Depends(current_user)):
    found = DEPS.find_result(auth["username"], data.session_id, data.result_id)
    if not found or not found.get("sql"):
        raise HTTPException(410, "That answer is no longer in memory. Ask the question again, then pin it.")
    if DEPS.validate_sql(found["sql"].strip().rstrip(";").strip()):
        raise HTTPException(400, "That answer's query cannot be pinned.")
    size = data.size if data.size in SIZES else "md"
    with _db() as cur:
        d_id, name, _ = _dashboard(cur, auth, dash_id, write=True)
        cur.execute("SELECT COUNT(*) FROM dashboard_widgets WHERE dashboard_id = %s", (d_id,))
        if cur.fetchone()[0] >= 40:
            raise HTTPException(400, "This dashboard already has 40 widgets.")
        cur.execute("""INSERT INTO dashboard_widgets
                           (dashboard_id, title, question, sql, spec, size, position)
                       VALUES (%s, %s, %s, %s, %s::jsonb, %s,
                               (SELECT COALESCE(MAX(position), -1) + 1
                                FROM dashboard_widgets WHERE dashboard_id = %s))
                       RETURNING id""",
                    (d_id, _clean_name(data.title, "Widget name"), found.get("question"),
                     found["sql"], json.dumps(_clean_spec(data.spec)), size, d_id))
        w_id = cur.fetchone()[0]
        _touch(cur, d_id)
    print(f"[DASH] {auth['username']} pinned a widget to '{name}'.")
    return {"id": str(w_id), "dashboard_id": str(d_id), "dashboard_name": name}


@router.patch("/widgets/{widget_id}")
def update_widget(widget_id: str, data: WidgetPatch, auth: dict = Depends(current_user)):
    sets, params = [], []
    if data.title is not None:
        sets.append("title = %s"); params.append(_clean_name(data.title, "Widget name"))
    if data.spec is not None:
        sets.append("spec = %s::jsonb"); params.append(json.dumps(_clean_spec(data.spec)))
    if data.size is not None:
        if data.size not in SIZES:
            raise HTTPException(400, "Size must be sm, md or lg.")
        sets.append("size = %s"); params.append(data.size)
    if not sets:
        return {"ok": True}
    with _db() as cur:
        w_id, d_id, _ = _widget(cur, auth, widget_id, write=True)
        cur.execute(f"UPDATE dashboard_widgets SET {', '.join(sets)}, updated_at = now() "
                    f"WHERE id = %s", (*params, w_id))
        _touch(cur, d_id)
    return {"ok": True}


@router.put("/widgets/{widget_id}/source")
def replace_widget_source(widget_id: str, data: SourceIn, auth: dict = Depends(current_user)):
    """Points a widget at a new chat answer ("Ask again in chat" then Update):
    its query, question and chart settings change; its name, size and place
    stay. The SQL is looked up server side, as for a pin."""
    found = DEPS.find_result(auth["username"], data.session_id, data.result_id)
    if not found or not found.get("sql"):
        raise HTTPException(410, "That answer is no longer in memory. Ask the question again, then update.")
    if DEPS.validate_sql(found["sql"].strip().rstrip(";").strip()):
        raise HTTPException(400, "That answer's query cannot be used on a dashboard.")
    with _db() as cur:
        w_id, d_id, _ = _widget(cur, auth, widget_id, write=True)
        cur.execute("""UPDATE dashboard_widgets
                       SET sql = %s, question = %s, spec = %s::jsonb, updated_at = now()
                       WHERE id = %s RETURNING title""",
                    (found["sql"], found.get("question"), json.dumps(_clean_spec(data.spec)), w_id))
        title = cur.fetchone()[0]
        cur.execute("SELECT name FROM dashboards WHERE id = %s", (d_id,))
        name = cur.fetchone()[0]
        _touch(cur, d_id)
    with _cache_lock:
        _cache.pop(str(w_id), None)
    print(f"[DASH] {auth['username']} updated widget '{title}' on '{name}'.")
    return {"id": str(w_id), "dashboard_id": str(d_id), "dashboard_name": name, "title": title}


@router.delete("/widgets/{widget_id}")
def delete_widget(widget_id: str, auth: dict = Depends(current_user)):
    with _db() as cur:
        w_id, d_id, _ = _widget(cur, auth, widget_id, write=True)
        cur.execute("DELETE FROM dashboard_widgets WHERE id = %s", (w_id,))
        _touch(cur, d_id)
    return {"ok": True}


_cache = {}                 # widget id -> (sql hash, fetched at, rows)
_cache_lock = threading.Lock()


@router.post("/widgets/{widget_id}/data")
def widget_data(widget_id: str, data: DataIn, auth: dict = Depends(current_user)):
    """Fresh rows for one widget. The stored SQL is validated again on every run."""
    with _db() as cur:
        w_id, _, sql = _widget(cur, auth, widget_id)
    sql = sql.strip().rstrip(";").strip()
    key, digest, now = str(w_id), hashlib.sha256(sql.encode()).hexdigest(), time.time()
    with _cache_lock:
        hit = _cache.get(key)
    if hit and not data.force and hit[0] == digest and now - hit[1] < DATA_CACHE_SECONDS:
        return FastJSONResponse({"rows": hit[2], "refreshed_at": hit[1], "cached": True})
    violation = DEPS.validate_sql(sql)
    if violation:
        print(f"[DASH] widget {key[:8]} rejected: {violation}")
        return {"error": "This widget's query is no longer allowed. Remove it and pin it again."}
    result = DEPS.run_query(sql, timeout=60)
    if "error" in result:
        print(f"[DASH] widget {key[:8]} failed: {str(result['error'])[:200]}")
        return {"error": "The data could not be loaded right now. Try refreshing in a moment."}
    with _cache_lock:
        _cache[key] = (digest, now, result["rows"])
        if len(_cache) > 500:
            for k, _ in sorted(_cache.items(), key=lambda kv: kv[1][1])[:100]:
                _cache.pop(k, None)
    return FastJSONResponse({"rows": result["rows"], "refreshed_at": now, "cached": False})


# ── demo ────────────────────────────────────────────────────────────────
_BASE = ("aa.tenant_id = '3f2c9a71-5b8e-4d2a-9c61-7e0b4a2d1f58' AND aa.source_channel_id IS NULL "
         "AND aa.case_purpose = 'medical_loan'")
_VALID = ("ld.status IN ('Loan Availed', 'Settled', 'Disbursed') "
          "AND (ld.ops_status NOT IN ('loan_cancelled', 'duplicate/test') OR ld.ops_status IS NULL)")
DEMO_BOARDS = [
    ("Sales overview (sample)", [
        ("Disbursal amount by month", "Disbursal amount month wise for the last 12 months",
         {"type": "line", "x": "month", "y": ["disbursal_amount"]}, "lg",
         f"""SELECT TO_CHAR(DATE_TRUNC('month', ld.payout_date AT TIME ZONE 'Asia/Kolkata'), 'YYYY-MM') AS month,
                    SUM(ld.payout_amount) AS disbursal_amount
             FROM payout_event ld JOIN lending_case aa ON aa.case_ref = ld.case_ref
             WHERE {_BASE} AND {_VALID}
               AND ld.payout_date >= DATE_TRUNC('month', CURRENT_DATE) - INTERVAL '11 months'
             GROUP BY 1 ORDER BY 1"""),
        ("Disbursals by lender, this month", "Lender wise disbursal count this month",
         {"type": "doughnut", "x": "lender", "y": ["disbursals"]}, "md",
         f"""SELECT ld.lender, COUNT(*) AS disbursals
             FROM payout_event ld JOIN lending_case aa ON aa.case_ref = ld.case_ref
             WHERE {_BASE} AND {_VALID} AND ld.payout_date >= DATE_TRUNC('month', CURRENT_DATE)
             GROUP BY 1 ORDER BY 2 DESC"""),
        ("Top 10 hospitals by disbursal amount, this month", "Top 10 hospitals by disbursal amount this month",
         {"type": "hbar", "x": "hospital", "y": ["disbursal_amount"]}, "md",
         f"""SELECT ld.provider_name AS hospital, SUM(ld.payout_amount) AS disbursal_amount
             FROM payout_event ld JOIN lending_case aa ON aa.case_ref = ld.case_ref
             WHERE {_BASE} AND {_VALID} AND ld.payout_date >= DATE_TRUNC('month', CURRENT_DATE)
             GROUP BY 1 ORDER BY 2 DESC LIMIT 10"""),
        ("Lender response (RAG) by month", "Lender wise RAG split of QEC month wise",
         {"type": "bar", "x": "month", "y": ["applications"], "series": "rag", "stacked": True}, "lg",
         f"""SELECT TO_CHAR(DATE_TRUNC('month', alr.created_at AT TIME ZONE 'Asia/Kolkata'), 'YYYY-MM') AS month,
                    CASE WHEN UPPER(alr.funder_risk_band) IN ('RED', 'AMBER', 'GREEN') THEN UPPER(alr.funder_risk_band)
                         ELSE 'OTHERS' END AS rag,
                    COUNT(DISTINCT alr.application_id) AS applications
             FROM case_lender_link alr JOIN lending_case aa ON aa.id = alr.application_id
             WHERE {_BASE} AND alr.created_at >= DATE_TRUNC('month', CURRENT_DATE) - INTERVAL '5 months'
             GROUP BY 1, 2 ORDER BY 1, 2"""),
    ]),
]


def seed_demo() -> int:
    """The public demo starts with a team pinboard to look at. Adds the sample
    pinboards only when there is no team pinboard yet; returns how many."""
    if DEPS.pool is None:
        return 0
    made = 0
    with _db() as cur:
        cur.execute("SELECT COUNT(*) FROM dashboards WHERE shared")
        if cur.fetchone()[0]:
            return 0
        for name, widgets in DEMO_BOARDS:
            d_id = _new_dashboard(cur, {"username": "admin"}, name, True)
            for pos, (title, question, spec, size, sql) in enumerate(widgets):
                sql = " ".join(sql.split())
                problem = DEPS.validate_sql(sql)
                if problem:
                    print(f"[DASH][WARNING] demo widget '{title}' skipped: {problem[:200]}")
                    continue
                cur.execute("""INSERT INTO dashboard_widgets (dashboard_id, title, question, sql, spec, size, position)
                               VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s)""",
                            (d_id, title, question, sql, json.dumps(_clean_spec(spec)), size, pos))
            made += 1
    return made
