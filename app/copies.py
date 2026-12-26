"""
Your own copy of a fixed dashboard's table (flag TABLE_COPIES).

On any fixed dashboard (app/explore.py) the "✎ Edit" button lets a login
choose, order and rename the table's columns, set its sort and period, and
keep the page's filters and level, then save that as its own copy. A copy is
only a view: it opens the same hourly snapshot as the standard dashboard, so
its numbers are always the standard numbers, and the standard table never
changes. Copies are listed on the landing page (Saved dashboards, badge
"My copy") and open at /explore/<slug>?copy=<id>.

Per login (the token's username), in Supabase dashboard_copies (in
memory without a database). A login only sees, changes or deletes its own
copies, and only of dashboards its role can still open.

What is stored is the page's view state (the JSON the page keeps in its
link), checked here for type and size only: the page re-checks every field
when it opens a copy, and shows the names as text.
"""
import datetime as dt
import json
import re
import threading
import uuid
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app import explore, flags

FLAG = flags.register("TABLE_COPIES",
                      "Edit a fixed dashboard's table (columns, names, sort, period, filters) and save it "
                      "as your own copy; the standard table never changes")

MAX_COPIES = 50                 # per login
MAX_NAME = 80
MAX_STATE_BYTES = 8000          # a view state is well under 2 KB
_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

DDL = """
CREATE TABLE IF NOT EXISTS dashboard_copies (
    id          uuid PRIMARY KEY,
    owner       text NOT NULL,
    slug        text NOT NULL,
    name        text NOT NULL,
    state       jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS dashboard_copies_owner_idx ON dashboard_copies (owner, updated_at DESC);
ALTER TABLE dashboard_copies ENABLE ROW LEVEL SECURITY;
"""


class _Deps:
    pool = None


DEPS = _Deps()
_lock = threading.Lock()
_ready = False
_mem = {}                       # id -> row (no database: local runs, tests)


def configure(*, pool):
    DEPS.pool = pool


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


def _row(r) -> dict:
    state = r[4] if isinstance(r[4], dict) else json.loads(r[4] or "{}")
    return {"id": str(r[0]), "owner": r[1], "slug": r[2], "name": r[3], "state": state, "updated_at": r[5]}


_COLS = "id, owner, slug, name, state, updated_at"


def _list(owner: str) -> list:
    if DEPS.pool is None:
        with _lock:
            mine = [dict(r) for r in _mem.values() if r["owner"] == owner]
        return sorted(mine, key=lambda r: r["updated_at"], reverse=True)
    rows = _run(f"SELECT {_COLS} FROM dashboard_copies WHERE owner = %s ORDER BY updated_at DESC",
                (owner,), fetch=True)
    return [_row(r) for r in rows]


def _get(owner: str, copy_id: str) -> Optional[dict]:
    if DEPS.pool is None:
        with _lock:
            r = _mem.get(copy_id)
            return dict(r) if r and r["owner"] == owner else None
    rows = _run(f"SELECT {_COLS} FROM dashboard_copies WHERE id = %s AND owner = %s",
                (copy_id, owner), fetch=True)
    return _row(rows[0]) if rows else None


def _insert(row: dict):
    if DEPS.pool is None:
        with _lock:
            _mem[row["id"]] = dict(row)
        return
    _run("INSERT INTO dashboard_copies (id, owner, slug, name, state) VALUES (%s, %s, %s, %s, %s::jsonb)",
         (row["id"], row["owner"], row["slug"], row["name"], json.dumps(row["state"])))


def _update(owner: str, copy_id: str, name: str, state: dict):
    if DEPS.pool is None:
        with _lock:
            r = _mem.get(copy_id)
            if r and r["owner"] == owner:
                r.update(name=name, state=state, updated_at=_now())
        return
    _run("UPDATE dashboard_copies SET name = %s, state = %s::jsonb, updated_at = now() "
         "WHERE id = %s AND owner = %s", (name, json.dumps(state), copy_id, owner))


def _delete(owner: str, copy_id: str):
    if DEPS.pool is None:
        with _lock:
            r = _mem.get(copy_id)
            if r and r["owner"] == owner:
                del _mem[copy_id]
        return
    _run("DELETE FROM dashboard_copies WHERE id = %s AND owner = %s", (copy_id, owner))


def _now():
    return dt.datetime.now(dt.timezone.utc)


# ── checks ──────────────────────────────────────────────────────────────
def _openable(slug: str, role: str) -> bool:
    """A dashboard page (not a group) this role can open now."""
    return slug in explore.DASHBOARDS and slug not in explore.GROUPS and explore.visible(slug, role)


def _clean_name(name) -> str:
    name = " ".join(str(name or "").split())
    if not name:
        raise HTTPException(400, "Give it a name.")
    if len(name) > MAX_NAME:
        raise HTTPException(400, f"Keep the name under {MAX_NAME} characters.")
    return name


def _clean_state(state) -> dict:
    if not isinstance(state, dict):
        raise HTTPException(400, "The table's settings could not be read.")
    if len(json.dumps(state)) > MAX_STATE_BYTES:
        raise HTTPException(400, "The table's settings are too large to save.")
    return state


def _id_or_404(copy_id: str) -> str:
    if not _ID.match(copy_id or ""):
        raise HTTPException(404, "Not found.")
    return copy_id


def base_of(slug: str, role: str) -> dict:
    """What a copy is a copy of: its title (group · tab) and landing-page bucket."""
    d = explore.DASHBOARDS[slug]
    gs = explore.group_of(slug, role)
    if gs:
        g = explore.GROUPS[gs]
        return {"title": f"{g['title']} · {d.get('tab') or d['title']}", "product": g.get("product", "pf")}
    return {"title": d["title"], "product": d.get("product", "pf")}


def _out(r: dict, role: str) -> dict:
    base = base_of(r["slug"], role)
    when = r["updated_at"]
    return {"id": r["id"], "slug": r["slug"], "name": r["name"], "base": base["title"], "product": base["product"],
            "url": f"/explore/{r['slug']}?copy={r['id']}",
            "updated_at": when.isoformat() if hasattr(when, "isoformat") else when}


def list_for(auth: dict) -> list:
    """This login's copies of dashboards its role can still open, newest first."""
    role = auth.get("role")
    return [_out(r, role) for r in _list(auth["username"]) if _openable(r["slug"], role)]


def _mine_or_404(auth: dict, copy_id: str) -> dict:
    r = _get(auth["username"], _id_or_404(copy_id))
    if not r or not _openable(r["slug"], auth.get("role")):
        raise HTTPException(404, "Not found.")
    return r


# ── API ─────────────────────────────────────────────────────────────────
router = APIRouter(tags=["copies"])


class CopyIn(BaseModel):
    slug: str
    name: str
    state: Dict[str, Any]


class CopyEdit(BaseModel):
    name: Optional[str] = None
    state: Optional[Dict[str, Any]] = None


@router.get("")
def my_copies(caller: dict = Depends(flags.required(FLAG))):
    return {"copies": list_for(caller), "persistent": DEPS.pool is not None}


@router.post("")
def save_copy(data: CopyIn, caller: dict = Depends(flags.required(FLAG))):
    if not _openable(data.slug, caller.get("role")):
        raise HTTPException(404, "No such dashboard.")
    name, state = _clean_name(data.name), _clean_state(data.state)
    if len(_list(caller["username"])) >= MAX_COPIES:
        raise HTTPException(400, f"You can keep up to {MAX_COPIES}. Delete one to save another.")
    row = {"id": str(uuid.uuid4()), "owner": caller["username"], "slug": data.slug, "name": name,
           "state": state, "updated_at": _now()}
    _insert(row)
    return _out(row, caller.get("role"))


@router.get("/{copy_id}")
def open_copy(copy_id: str, caller: dict = Depends(flags.required(FLAG))):
    r = _mine_or_404(caller, copy_id)
    return {**_out(r, caller.get("role")), "state": r["state"]}


@router.put("/{copy_id}")
def change_copy(copy_id: str, data: CopyEdit, caller: dict = Depends(flags.required(FLAG))):
    r = _mine_or_404(caller, copy_id)
    name = _clean_name(data.name) if data.name is not None else r["name"]
    state = _clean_state(data.state) if data.state is not None else r["state"]
    _update(caller["username"], r["id"], name, state)
    return _out({**r, "name": name, "state": state, "updated_at": _now()}, caller.get("role"))


@router.delete("/{copy_id}")
def delete_copy(copy_id: str, caller: dict = Depends(flags.required(FLAG))):
    r = _mine_or_404(caller, copy_id)
    _delete(caller["username"], r["id"])
    return {"ok": True}
