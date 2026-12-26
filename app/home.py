"""
The landing page (flag HOME_LANDING): every dashboard a login can open, in
two buckets, Patient Financing and Express Discharge, plus Favourites,
Frequently used and Recommended for that login. Chat sits on the page as a
floating panel (templates/home.html).

Which bucket:
  - fixed dashboards say it themselves (explore.DASHBOARDS[...]["product"]);
  - saved dashboards (pinned from chat) go by their name: one that says ID,
    IDL, IDO, FDO or Express Discharge is Express Discharge, every other one
    Patient Financing (the user's rule, 23 Nov 2026). Renaming moves it.

Per login, kept in Supabase (in memory without a database):
  dashboard_favourites  the starred dashboards
  dashboard_usage       how often each one was opened, and when last
Recommended = the team's default dashboards, plus the fixed dashboards this
login has never opened, without the ones already starred.

An item is "fixed:<slug>", "saved:<dashboard id>" or "copy:<copy id>" (a
login's own copy of a fixed dashboard's table, app/copies.py, listed under
Saved dashboards in its dashboard's bucket while TABLE_COPIES is on).
"""
import re
import threading
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app import copies, dashboards, explore, flags

FLAG = flags.register("HOME_LANDING",
                      "Landing page: dashboards by product (Patient Financing / Express Discharge), "
                      "favourites, frequently used and a chat panel")
# The same floating chat (templates/viz/chat_widget.html) on every other page:
# the dashboards, saved dashboards and the admin portal. Home always has it.
WIDGET_FLAG = flags.register("CHAT_WIDGET",
                             "The floating chat (Ask AI) on every page: dashboards, saved dashboards and the "
                             "admin portal, not only Home")
# Simpler names for sales users (templates/viz/words.js has the page words):
# built-in dashboards carry a "✓ Verified" badge, pinned chat answers live on
# Pinboards (Team pinboards / My pinboards), a saved table layout is "My view".
NAMES_FLAG = flags.register("PINBOARD_NAMES",
                            "Simpler names: Dashboards with a ✓ Verified badge, Pinboards (team and mine) for "
                            "pinned chat answers, My view for a saved table layout")


def _words(role: str) -> dict:
    """The badges and descriptions of the landing page's cards for this role."""
    if flags.enabled(NAMES_FLAG, role):
        return {"fixed": "✓ Verified", "team": "Team pinboard", "mine": "My pinboard", "copy": "My view",
                "count": lambda n: f"{n} pinned answer{'' if n == 1 else 's'}", "copy_of": "My view of",
                "down": "Pinboards can't be shown on this server right now; the verified dashboards below work as usual.",
                "failed": "Pinboards could not be loaded right now."}
    return {"fixed": "Standard", "team": "Team", "mine": "Mine", "copy": "My copy",
            "count": lambda n: f"{n} widget{'' if n == 1 else 's'}", "copy_of": "My copy of",
            "down": "Saved dashboards can't be shown on this server right now; the standard ones below work as usual.",
            "failed": "Saved dashboards could not be loaded right now."}

BUCKETS = [
    {"key": "pf", "title": "Patient Financing", "icon": "💳",
     "blurb": "Medical loans: QEC, disbursals (DO), settlements, lenders, RAG and targets."},
    {"key": "id", "title": "Express Discharge", "icon": "⚡",
     "blurb": "ID: leads to IDO (interim DO) and FDO (final DO) at ID-active hospitals."},
]
FREQUENT_DAYS = 30
FREQUENT_MAX = 6
RECOMMENDED_MAX = 8

_ITEM = re.compile(r"^(fixed:[a-z0-9-]{1,60}|saved:[0-9a-f-]{32,36}|copy:[0-9a-f-]{36})$")
_ID_NAME = re.compile(r"\b(id|idl|ido|idos|fdo|fdos)\b|express[\s-]*discharge", re.I)

DDL = """
CREATE TABLE IF NOT EXISTS dashboard_favourites (
    username    text NOT NULL,
    item        text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (username, item)
);
CREATE TABLE IF NOT EXISTS dashboard_usage (
    username     text NOT NULL,
    item         text NOT NULL,
    opens        integer NOT NULL DEFAULT 0,
    last_opened  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (username, item)
);
ALTER TABLE dashboard_favourites ENABLE ROW LEVEL SECURITY;
ALTER TABLE dashboard_usage ENABLE ROW LEVEL SECURITY;
"""


class _Deps:
    pool = None


DEPS = _Deps()
_lock = threading.Lock()
_ready = False
_mem_favourites = {}        # username -> {item: starred at}
_mem_usage = {}             # username -> {item: [opens, last opened]}


def configure(*, pool):
    DEPS.pool = pool


def bucket_of_name(name: str) -> str:
    return "id" if _ID_NAME.search(name or "") else "pf"


def _valid(item: str) -> str:
    if not _ITEM.match(item or ""):
        raise HTTPException(400, "Unknown dashboard.")
    return item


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


def favourites(username: str) -> list:
    """Starred items, newest first."""
    if DEPS.pool is None:
        with _lock:
            got = _mem_favourites.get(username, {})
            return [k for k, _ in sorted(got.items(), key=lambda kv: -kv[1])]
    rows = _run("SELECT item FROM dashboard_favourites WHERE username = %s ORDER BY created_at DESC",
                (username,), fetch=True)
    return [r[0] for r in rows]


def set_favourite(username: str, item: str, on: bool):
    if DEPS.pool is None:
        with _lock:
            mine = _mem_favourites.setdefault(username, {})
            if on:
                mine.setdefault(item, time.time())
            else:
                mine.pop(item, None)
        return
    if on:
        _run("INSERT INTO dashboard_favourites (username, item) VALUES (%s, %s) "
             "ON CONFLICT (username, item) DO NOTHING", (username, item))
    else:
        _run("DELETE FROM dashboard_favourites WHERE username = %s AND item = %s", (username, item))


def record_open(username: str, item: str):
    if DEPS.pool is None:
        with _lock:
            u = _mem_usage.setdefault(username, {}).setdefault(item, [0, 0.0])
            u[0] += 1
            u[1] = time.time()
        return
    _run("""INSERT INTO dashboard_usage (username, item, opens, last_opened) VALUES (%s, %s, 1, now())
            ON CONFLICT (username, item) DO UPDATE
              SET opens = dashboard_usage.opens + 1, last_opened = now()""", (username, item))


def usage(username: str) -> dict:
    """{item: (opens, last opened as epoch seconds)}."""
    if DEPS.pool is None:
        with _lock:
            return {k: (v[0], v[1]) for k, v in _mem_usage.get(username, {}).items()}
    rows = _run("SELECT item, opens, EXTRACT(EPOCH FROM last_opened) FROM dashboard_usage "
                "WHERE username = %s", (username,), fetch=True)
    return {k: (int(n), float(t)) for k, n, t in rows}


# ── what a login can open ───────────────────────────────────────────────
def items_for(auth: dict):
    """(items, note): every dashboard this login can open, each with its
    bucket; note says why saved dashboards are missing, if they are."""
    items = []
    words = _words(auth.get("role"))
    for d in explore.listing(auth.get("role")):     # a group stands in for its tabs
        item = {"key": f"fixed:{d['slug']}", "kind": "fixed", "bucket": d.get("product", "pf"),
                "title": d["title"], "description": d.get("summary") or d["description"],
                "url": f"/explore/{d['slug']}", "badge": words["fixed"]}
        if d.get("tabs"):
            item["tabs"] = d["tabs"]
            item["members"] = [f"fixed:{m}" for m in d["members"]]
        items.append(item)
    note = None
    try:
        saved = dashboards.list_dashboards(auth)["dashboards"]
    except HTTPException as e:
        print(f"[HOME] saved dashboards not listed: {e.detail}")
        saved, note = [], words["down"]
    except Exception as e:
        print(f"[HOME][WARNING] saved dashboards not listed: {str(e)[:160]}")
        saved, note = [], words["failed"]
    for d in saved:
        n = d.get("widgets") or 0
        items.append({"key": f"saved:{d['id']}", "kind": "saved", "bucket": bucket_of_name(d["name"]),
                      "title": d["name"], "description": words["count"](n),
                      "url": f"/dashboard?d={d['id']}", "badge": words["team"] if d.get("shared") else words["mine"],
                      "shared": bool(d.get("shared"))})
    if flags.enabled(copies.FLAG, auth.get("role")):
        try:
            mine = copies.list_for(auth)
        except Exception as e:
            print(f"[HOME][WARNING] table copies not listed: {str(e)[:160]}")
            mine = []
        for c in mine:
            items.append({"key": f"copy:{c['id']}", "kind": "saved", "bucket": c["product"],
                          "title": c["name"], "description": f"{words['copy_of']} {c['base']}",
                          "url": c["url"], "badge": words["copy"]})
    return items, note


# ── API ─────────────────────────────────────────────────────────────────
router = APIRouter(tags=["home"])


class OpenedIn(BaseModel):
    item: str


@router.get("")
def overview(caller: dict = Depends(flags.required(FLAG))):
    user = caller["username"]
    items, note = items_for(caller)
    keys = {i["key"] for i in items}
    # A dashboard that is now a tab of a group counts for the group.
    group_of = {m: i["key"] for i in items for m in i.get("members", ())}
    starred = list(dict.fromkeys(group_of.get(k, k) for k in favourites(user) if group_of.get(k, k) in keys))
    used = {}
    for k, (n, last) in usage(user).items():
        k = group_of.get(k, k)
        was = used.get(k, (0, 0.0))
        used[k] = (was[0] + n, max(was[1], last))
    since = time.time() - FREQUENT_DAYS * 86400
    frequent = sorted((k for k, (n, last) in used.items() if k in keys and last >= since),
                      key=lambda k: (-used[k][0], -used[k][1]))[:FREQUENT_MAX]
    recommended = [i["key"] for i in items
                   if ((i["kind"] == "saved" and i.get("shared")) or (i["kind"] == "fixed" and i["key"] not in used))
                   and i["key"] not in starred][:RECOMMENDED_MAX]
    return {
        "buckets": [{**b, "items": [i for i in items if i["bucket"] == b["key"]]} for b in BUCKETS],
        "favourites": starred,
        "frequent": [{"key": k, "opens": used[k][0]} for k in frequent],
        "recommended": recommended,
        "saved_note": note,
        "persistent": DEPS.pool is not None,
    }


@router.put("/favourites/{item}")
def star(item: str, caller: dict = Depends(flags.required(FLAG))):
    set_favourite(caller["username"], _valid(item), True)
    return {"item": item, "favourite": True}


@router.delete("/favourites/{item}")
def unstar(item: str, caller: dict = Depends(flags.required(FLAG))):
    set_favourite(caller["username"], _valid(item), False)
    return {"item": item, "favourite": False}


@router.post("/opened")
def opened(data: OpenedIn, caller: dict = Depends(flags.required(FLAG))):
    """A dashboard page was opened (Frequently used). Never fails the page."""
    try:
        record_open(caller["username"], _valid(data.item))
    except HTTPException:
        raise
    except Exception as e:
        print(f"[HOME][WARNING] open not recorded: {str(e)[:160]}")
    return {"ok": True}
