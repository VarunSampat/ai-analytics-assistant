"""
Changing a Verified (fixed) dashboard's columns from the chat (flag DASHBOARD_EDITS).

A change is an "edit spec" laid over the dashboard's own columns (the page's
DEF.columns(), listed in app/dashboard_columns.json):

    {"hide":  [column ids],            columns not shown
     "show":  [column ids],            shown again (one an admin's version hid)
     "order": [column ids],            the order (ids not listed keep theirs, at the end)
     "names": {column id: text},       new headings
     "calc":  [{"id", "label", "expr", "kind"}],          worked out from other columns
     "data":  [{"id", "label", "kind", "agg", "sql"}],    added from the database (admins)
     "charts": {"trend": {...}, "bar": {...}}}            the two charts' settings (CHARTS)

calc "expr" is a small formula over column ids, written {id}: + - * / ( ),
numbers, pct(a, b) = 100 * a / b and share(a) = a as a % of the dashboard's total.
The page works it out per row (never eval). kind: n (count), ₹ (amount), pct
(a percentage), dec (a ratio, two decimals).

A data column is a reviewed SELECT returning records at day x hospital x BD x
lender grain: day, provider_id, bd_id, lender (each where it applies) and value
(agg "sum") or item (agg "distinct"); agg "count" counts rows. Its records are
built into the dashboard's hourly snapshot (explore.EXTRAS_HOOK), keyed by the
snapshot's own hospital / BD positions, so every filter and drill applies.

Who changes what
  - An admin's change, after a preview, becomes the dashboard's standard for
    everyone: a new numbered version. Every version is kept; an admin can go
    back to any of them (or to the dashboard as built, version 0).
  - Anyone else (with the flag) gets the same preview and can keep it as their
    own My view (app/copies.py); the standard is unchanged. Only admins add
    columns from the database.
The chat makes a "proposal" (app/dash_editor.py); the page opens it at
/explore/<slug>?edit=<id>, previews it, and saves or discards it. The charts'
settings can also be changed on the page itself (its ⚙ Chart button): an admin
saves them for everyone (POST /charts/<slug>, a new version like any other).

Published versions apply to everyone who opens the dashboard, whatever their
flag: they are the standard now. Storage: Supabase dashboard_edits (in
memory without a database).
"""
import datetime as dt
import json
import re
import secrets
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app import explore, flags
from app.auth import current_user, is_admin

FLAG = flags.register("DASHBOARD_EDITS",
                      "Change a Verified dashboard's columns from the chat (add, hide, rename, %, "
                      "from the database): admins for everyone, with history; others as My view")

CATALOGUE = json.loads((Path(__file__).resolve().parent / "dashboard_columns.json").read_text(encoding="utf-8"))

KINDS = ("n", "₹", "pct", "dec")
AGGS = ("sum", "count", "distinct")
MAX_CALC = 20
MAX_DATA = 5
MAX_LABEL = 60
MAX_EXPR = 300
MAX_SQL = 8000
MAX_RECORDS = 300_000
_ID = re.compile(r"^[A-Za-z0-9_:.\-]{1,60}$")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

DDL = """
CREATE TABLE IF NOT EXISTS dashboard_edits (
    id            uuid PRIMARY KEY,
    slug          text NOT NULL,
    kind          text NOT NULL,              -- 'proposal' or 'version'
    version       integer,                    -- versions: 1, 2, ... per dashboard
    base_version  integer,                    -- proposals: the version they change
    owner         text NOT NULL,
    role          text,
    summary       text NOT NULL DEFAULT '',
    spec          jsonb NOT NULL DEFAULT '{}'::jsonb,
    delta         jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS dashboard_edits_version_idx ON dashboard_edits (slug, version)
    WHERE kind = 'version';
ALTER TABLE dashboard_edits ENABLE ROW LEVEL SECURITY;
"""


class _Deps:
    pool = None


DEPS = _Deps()
_lock = threading.Lock()
_ready = False
_mem = {}                       # id -> row (no database: local runs, tests)
_preview = {}                   # proposal id -> {"etag", "extras", "stats"}: its data columns, built once
_closed = set()                 # proposals saved, published or discarded: the chat starts afresh after them


def configure(*, pool):
    DEPS.pool = pool
    explore.EXTRAS_HOOK = extras_for


# ── storage ─────────────────────────────────────────────────────────────
_COLS = "id, slug, kind, version, base_version, owner, role, summary, spec, delta, created_at"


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
    load = lambda v: v if isinstance(v, dict) else json.loads(v or "{}")      # noqa: E731
    return {"id": str(r[0]), "slug": r[1], "kind": r[2], "version": r[3], "base_version": r[4],
            "owner": r[5], "role": r[6], "summary": r[7], "spec": load(r[8]), "delta": load(r[9]),
            "created_at": r[10]}


def _insert(row: dict):
    if DEPS.pool is None:
        with _lock:
            if row["kind"] == "version" and any(r["kind"] == "version" and r["slug"] == row["slug"]
                                                and r["version"] == row["version"] for r in _mem.values()):
                raise HTTPException(409, "Someone saved a change to this dashboard a moment ago. Open it again.")
            _mem[row["id"]] = dict(row)
        return
    try:
        _run(f"INSERT INTO dashboard_edits ({_COLS}) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s)",
             (row["id"], row["slug"], row["kind"], row["version"], row["base_version"], row["owner"], row["role"],
              row["summary"], json.dumps(row["spec"]), json.dumps(row["delta"]), row["created_at"]))
    except Exception as e:
        if "dashboard_edits_version_idx" in str(e):
            raise HTTPException(409, "Someone saved a change to this dashboard a moment ago. Open it again.")
        raise


def _get(edit_id: str) -> Optional[dict]:
    if DEPS.pool is None:
        with _lock:
            r = _mem.get(edit_id)
            return dict(r) if r else None
    rows = _run(f"SELECT {_COLS} FROM dashboard_edits WHERE id = %s", (edit_id,), fetch=True)
    return _row(rows[0]) if rows else None


def versions(slug: str) -> list:
    """Every saved version of a dashboard, newest first."""
    if DEPS.pool is None:
        with _lock:
            out = [dict(r) for r in _mem.values() if r["kind"] == "version" and r["slug"] == slug]
        return sorted(out, key=lambda r: r["version"], reverse=True)
    rows = _run(f"SELECT {_COLS} FROM dashboard_edits WHERE kind = 'version' AND slug = %s "
                "ORDER BY version DESC", (slug,), fetch=True)
    return [_row(r) for r in rows]


def current(slug: str) -> dict:
    """The version in use: {"version": n, "spec": {...}, ...}; version 0 (no
    changes) when none was ever saved."""
    if DEPS.pool is None:
        vs = versions(slug)
    else:
        rows = _run(f"SELECT {_COLS} FROM dashboard_edits WHERE kind = 'version' AND slug = %s "
                    "ORDER BY version DESC LIMIT 1", (slug,), fetch=True)
        vs = [_row(r) for r in rows]
    return vs[0] if vs else {"version": 0, "spec": {}, "summary": "As built", "owner": None, "created_at": None}


def _now():
    return dt.datetime.now(dt.timezone.utc)


# ── the formula language (the page has the same parser) ────────────────
_TOKEN = re.compile(r"\s*(?:(\d+(?:\.\d+)?)|\{([^{}]{1,60})\}|([A-Za-z_]+)|(.))")
FUNCS = {"pct": 2, "share": 1}


def parse_expr(expr: str) -> list:
    """Check a formula; returns the column ids it uses. ValueError says what is wrong."""
    if not isinstance(expr, str) or not expr.strip():
        raise ValueError("the formula is empty")
    if len(expr) > MAX_EXPR:
        raise ValueError(f"the formula is longer than {MAX_EXPR} characters")
    toks = []
    for num, ref, word, other in _TOKEN.findall(expr):
        if num:
            toks.append(("num", num))
        elif ref:
            if not _ID.match(ref):
                raise ValueError(f"{{{ref}}} is not a column id")
            toks.append(("ref", ref))
        elif word:
            if word not in FUNCS:
                raise ValueError(f"unknown function {word}")
            toks.append(("fn", word))
        elif other.strip():
            if other not in "+-*/(),":
                raise ValueError(f"unexpected '{other}'")
            toks.append(("op", other))
    refs, pos = [], [0]

    def peek():
        return toks[pos[0]] if pos[0] < len(toks) else ("end", "")

    def take(kind, val=None):
        t = peek()
        if t[0] != kind or (val is not None and t[1] != val):
            raise ValueError(f"expected {val or kind} at token {pos[0] + 1}")
        pos[0] += 1
        return t

    def expr_(depth):
        if depth > 20:
            raise ValueError("the formula is nested too deeply")
        term(depth)
        while peek() in (("op", "+"), ("op", "-")):
            pos[0] += 1
            term(depth)

    def term(depth):
        factor(depth)
        while peek() in (("op", "*"), ("op", "/")):
            pos[0] += 1
            factor(depth)

    def factor(depth):
        t = peek()
        if t == ("op", "-"):
            pos[0] += 1
            return factor(depth + 1)
        if t[0] == "num":
            pos[0] += 1
            return
        if t[0] == "ref":
            pos[0] += 1
            refs.append(t[1])
            return
        if t[0] == "fn":
            pos[0] += 1
            take("op", "(")
            n = 1
            expr_(depth + 1)
            while peek() == ("op", ","):
                pos[0] += 1
                n += 1
                expr_(depth + 1)
            take("op", ")")
            if n != FUNCS[t[1]]:
                raise ValueError(f"{t[1]}() takes {FUNCS[t[1]]} value{'s' if FUNCS[t[1]] > 1 else ''}")
            return
        if t == ("op", "("):
            pos[0] += 1
            expr_(depth + 1)
            take("op", ")")
            return
        raise ValueError(f"expected a number, a {{column}} or ( at token {pos[0] + 1}")

    expr_(0)
    if pos[0] != len(toks):
        raise ValueError(f"unexpected '{peek()[1]}' at token {pos[0] + 1}")
    return refs


# ── specs ───────────────────────────────────────────────────────────────
def columns_of(slug: str) -> list:
    """The dashboard's own columns (app/dashboard_columns.json)."""
    return CATALOGUE.get(slug, [])


def known_ids(slug: str, spec: dict) -> set:
    return ({c["id"] for c in columns_of(slug)} | {c["id"] for c in spec.get("calc", [])}
            | {c["id"] for c in spec.get("data", [])})


def _ids(v, what) -> list:
    if v is None:
        return []
    if not isinstance(v, list) or len(v) > 200 or not all(isinstance(x, str) and _ID.match(x) for x in v):
        raise ValueError(f"{what}: a list of column ids")
    return list(dict.fromkeys(v))


def _label(v, what) -> str:
    v = " ".join(str(v or "").split())
    if not v:
        raise ValueError(f"{what}: give it a heading")
    if len(v) > MAX_LABEL:
        raise ValueError(f"{what}: keep the heading under {MAX_LABEL} characters")
    return v


def clean_spec(spec: Any, *, allow_data: bool) -> dict:
    """A checked copy of an edit spec; ValueError says what is wrong. SQL is
    only checked for shape here: check_data_sql() runs the safety check."""
    if not isinstance(spec, dict):
        raise ValueError("the change could not be read")
    out = {"hide": _ids(spec.get("hide"), "hide"), "show": _ids(spec.get("show"), "show"),
           "order": _ids(spec.get("order"), "order"), "names": {}, "calc": [], "data": []}
    names = spec.get("names") or {}
    if not isinstance(names, dict) or len(names) > 200:
        raise ValueError("names: column id -> heading")
    for k, v in names.items():
        if not _ID.match(str(k)):
            raise ValueError(f"names: {k} is not a column id")
        out["names"][k] = _label(v, f"heading for {k}")
    calc = spec.get("calc") or []
    if not isinstance(calc, list) or len(calc) > MAX_CALC:
        raise ValueError(f"calc: at most {MAX_CALC} worked-out columns")
    for c in calc:
        if not isinstance(c, dict) or not _ID.match(str(c.get("id", ""))) or not str(c["id"]).startswith("calc:"):
            raise ValueError("calc: each needs an id starting calc:")
        kind = c.get("kind") or "n"
        if kind not in KINDS:
            raise ValueError(f"calc {c['id']}: kind is one of {', '.join(KINDS)}")
        parse_expr(c.get("expr"))
        out["calc"].append({"id": c["id"], "label": _label(c.get("label"), c["id"]), "expr": c["expr"].strip(), "kind": kind})
    data = spec.get("data") or []
    if data and not allow_data:
        raise ValueError("only an admin can add columns from the database")
    if not isinstance(data, list) or len(data) > MAX_DATA:
        raise ValueError(f"data: at most {MAX_DATA} columns from the database")
    for c in data:
        if not isinstance(c, dict) or not _ID.match(str(c.get("id", ""))) or not str(c["id"]).startswith("data:"):
            raise ValueError("data: each needs an id starting data:")
        kind, agg, sql = c.get("kind") or "n", c.get("agg") or "sum", str(c.get("sql") or "").strip().rstrip(";").strip()
        if kind not in KINDS or agg not in AGGS:
            raise ValueError(f"data {c['id']}: kind is one of {', '.join(KINDS)}; agg one of {', '.join(AGGS)}")
        if not sql or len(sql) > MAX_SQL:
            raise ValueError(f"data {c['id']}: the query is missing or too long")
        out["data"].append({"id": c["id"], "label": _label(c.get("label"), c["id"]), "kind": kind, "agg": agg, "sql": sql})
    ids = [c["id"] for c in out["calc"] + out["data"]]
    if len(ids) != len(set(ids)):
        raise ValueError("two added columns have the same id")
    out["charts"] = clean_charts(spec.get("charts"))
    return {k: v for k, v in out.items() if v}


# Every chart setting and the values it takes (templates/explore.html CHART_OPTS
# keeps the same list; a setting left out is the chart as built).
CHARTS = {
    "trend": {
        "labels": (True, False, "inside"),          # numbers above each point / bar, or inside the bars
        "type": ("bar", "line", "area"),
        "trendline": ("none", "linear", "moving"),   # a straight trend, or a moving average (7 days / 3 months)
        "average": (True, False),                    # a dashed line at the average
        "minmax": (True, False),                     # the highest and lowest points marked
        "cumulative": (True, False),                 # a running total (counts and amounts only)
        "smooth": (True, False),                     # a line's curve
    },
    "bar": {
        "labels": (True, False, "inside"),          # numbers at the end of each bar, or inside it
        "top": (5, 10, 15, 20, 25, 50),              # how many bars
        "order": ("high", "low"),                    # highest or lowest first
        "average": (True, False),
        "share": (True, False),                      # each bar as a % of the total (counts and amounts only)
    },
}
_CHART_WORDS = {
    ("trend", "labels"): {True: "numbers on each bar / point", False: "no numbers", "inside": "numbers inside the bars"},
    ("trend", "type"): {"bar": "as bars", "line": "as a line", "area": "as an area"},
    ("trend", "trendline"): {"none": "no trendline", "linear": "a straight trendline",
                             "moving": "a moving-average trendline"},
    ("trend", "average"): {True: "an average line", False: "no average line"},
    ("trend", "minmax"): {True: "highest and lowest marked", False: "highest and lowest not marked"},
    ("trend", "cumulative"): {True: "a running total", False: "each day / month on its own"},
    ("trend", "smooth"): {True: "a smooth line", False: "straight lines between points"},
    ("bar", "labels"): {True: "numbers at the end of each bar", False: "no numbers", "inside": "numbers inside the bars"},
    ("bar", "order"): {"high": "highest first", "low": "lowest first"},
    ("bar", "average"): {True: "an average line", False: "no average line"},
    ("bar", "share"): {True: "each bar as a % of the total", False: "the numbers themselves"},
}


def chart_lines(charts: dict) -> list:
    """Chart settings in words, one line per setting ("Trend chart: as bars")."""
    out = []
    for name, title in (("trend", "Trend chart"), ("bar", "Bar chart")):
        for k, v in (charts or {}).get(name, {}).items():
            words = f"top {v} bars" if k == "top" else _CHART_WORDS.get((name, k), {}).get(v)
            if words:
                out.append(f"{title}: {words}")
    return out


def clean_charts(v) -> dict:
    """A dashboard's chart settings: {"trend": {...}, "bar": {...}}, each setting one of CHARTS."""
    if not v:
        return {}
    if not isinstance(v, dict):
        raise ValueError("charts: settings per chart (trend, bar)")
    out = {}
    for name, opts in v.items():
        if name not in CHARTS or not isinstance(opts, dict):
            raise ValueError(f"charts: no chart {name} (only trend and bar)")
        for k, val in opts.items():
            allowed = CHARTS[name].get(k)
            if allowed is None or not any(val is a if isinstance(a, bool) else (val == a and not isinstance(val, bool))
                                          for a in allowed):
                raise ValueError(f"charts {name}: {k} cannot be {val!r}")
        if opts:
            out[name] = dict(opts)
    return out


def check_refs(slug: str, spec: dict, extra=()) -> list:
    """Problems with the columns a spec's formulas use (unknown ids, a formula
    using itself or a later worked-out column). extra: other ids that exist
    (a My view's own columns)."""
    problems, ok = [], {c["id"] for c in columns_of(slug)} | {c["id"] for c in spec.get("data", [])} | set(extra)
    for c in spec.get("calc", []):
        for ref in parse_expr(c["expr"]):
            if ref not in ok:
                problems.append(f"{c['label']}: no column {{{ref}}} on this dashboard (or it comes later)")
        ok.add(c["id"])
    return problems


def merge(base: dict, delta: dict) -> dict:
    """base with delta laid over it (both specs). delta "remove": added
    columns to take out."""
    removed = set(delta.get("remove") or [])
    hide = (set(base.get("hide", [])) | set(delta.get("hide", []))) - set(delta.get("show", [])) - removed
    names = {k: v for k, v in {**base.get("names", {}), **delta.get("names", {})}.items() if k not in removed}
    out = {"hide": sorted(hide), "names": names, "order": [i for i in (delta.get("order") or base.get("order") or []) if i not in removed]}
    for key in ("calc", "data"):
        new = {c["id"]: c for c in delta.get(key, [])}
        kept = [new.pop(c["id"], c) for c in base.get(key, []) if c["id"] not in removed]
        out[key] = kept + list(new.values())
    charts = {}
    for name in set(base.get("charts", {})) | set(delta.get("charts", {})):
        merged = {**base.get("charts", {}).get(name, {}), **delta.get("charts", {}).get(name, {})}
        if merged:
            charts[name] = merged
    out["charts"] = charts
    return {k: v for k, v in out.items() if v}


def default_order(slug: str, spec: dict) -> list:
    return ([c["id"] for c in columns_of(slug) if not c.get("csv_only")]
            + [c["id"] for c in spec.get("calc", []) + spec.get("data", [])])


def place(order: list, new_id: str, after: Optional[str]) -> list:
    """order with new_id moved to just after `after` (at the end without one)."""
    order = [i for i in order if i != new_id]
    if after and after in order:
        k = order.index(after) + 1
        return order[:k] + [new_id] + order[k:]
    return order + [new_id]


def public(spec: dict, admin: bool) -> dict:
    """A spec for the page: the SQL of data columns only for admins."""
    if admin or not spec.get("data"):
        return spec
    return {**spec, "data": [{k: v for k, v in c.items() if k != "sql"} for c in spec["data"]]}


def new_id(prefix: str) -> str:
    return f"{prefix}:{secrets.token_hex(3)}"


# ── columns from the database ───────────────────────────────────────────
def check_data_sql(sql: str) -> Optional[str]:
    """The chat's own safety check (read-only, allowed tables, no PII columns)."""
    return explore.DEPS.validate_sql(sql) if explore.DEPS.validate_sql else "no SQL checker configured"


def shape(rows: list, payload: dict, ids: dict, col: dict) -> tuple:
    """Query rows -> records in the snapshot's own positions, like its other
    tables: d (day from start), h (hospital), b (BD), l (lender), v (value),
    k (distinct item, renumbered). Returns (records, stats)."""
    start = dt.date.fromisoformat(payload["start"])
    dated = not payload.get("no_dates")
    hosp = {k: i for i, k in enumerate(ids.get("hospitals") or [])}
    bds = {k: i for i, k in enumerate(ids.get("bds") or [])}
    lenders = {str(n).upper(): i for i, n in enumerate(payload.get("lenders") or [])}
    cols = set(rows[0].keys()) if rows else set()
    has = {f: f in cols for f in ("day", "provider_id", "bd_id", "lender", "value", "item")}
    if dated and rows and not has["day"]:
        raise ValueError("the query must return a day column (the date each record counts on)")
    if rows and not (has["provider_id"] or has["bd_id"] or has["lender"]):
        raise ValueError("the query must return provider_id, bd_id or lender, so the rows can be split")
    if col["agg"] == "sum" and rows and not has["value"]:
        raise ValueError("a sum column needs a value column")
    if col["agg"] == "distinct" and rows and not has["item"]:
        raise ValueError("a unique count needs an item column (what to count once)")
    if len(rows) > MAX_RECORDS:
        raise ValueError(f"the query returned {len(rows):,} rows; add them up per day, hospital and BD "
                         f"(at most {MAX_RECORDS:,})")
    rec = {"d": [], "h": [], "b": [], "l": [], "v": [], "k": []}
    items = explore._Lookup()
    stats = {"rows": len(rows), "kept": 0, "before_start": 0, "unknown_hospital": 0, "unknown_bd": 0, "total": 0.0}
    for r in rows:
        if dated:
            day = explore._day(r.get("day"))
            if day is None or day < start:
                stats["before_start"] += 1
                continue
            rec["d"].append((day - start).days)
        if has["provider_id"]:
            h = hosp.get(str(r["provider_id"]) if r.get("provider_id") not in (None, "") else None)
            if h is None:
                stats["unknown_hospital"] += 1
                if dated:
                    rec["d"].pop()
                continue
            rec["h"].append(h)
        if has["bd_id"]:
            b = bds.get(str(r["bd_id"]) if r.get("bd_id") not in (None, "") else None)
            if b is None:
                stats["unknown_bd"] += 1
                b = -1                   # counts for its hospital and city, under no BD
            rec["b"].append(b)
        if has["lender"]:
            rec["l"].append(lenders.get(str(r.get("lender") or "").strip().upper(), -1))
        v = explore._num(r.get("value")) if has["value"] else 1.0
        rec["v"].append(round(v, 2))
        if has["item"]:
            rec["k"].append(items.add(r.get("item"), 0) if r.get("item") not in (None, "") else None)
        stats["kept"] += 1
        stats["total"] += v
    stats["total"] = round(stats["total"], 2)
    return {k: v for k, v in rec.items() if v or (k == "d" and dated)}, stats


def build_data(slug: str, col: dict, payload: dict = None, ids: dict = None) -> tuple:
    """Run a data column's query and shape it for the dashboard's snapshot (the
    one stored now, unless given). Returns (records, stats); raises ValueError."""
    problem = check_data_sql(col["sql"])
    if problem:
        raise ValueError(f"the query was refused: {problem}")
    ds = explore.data_slug(slug)
    if payload is None:
        payload = explore.snapshot_data(ds)
        ids = explore.ids_of(ds)
    if not ids or not ids.get("hospitals"):
        raise ValueError("this dashboard's data is from before columns could be added; "
                         "press Refresh data (admins) and try again")
    try:
        rows = explore._run(col["sql"])
    except RuntimeError as e:
        raise ValueError(f"the query failed: {str(e)[:300]}")
    return shape(rows, payload, ids, col)


def extras_for(data_slug: str, payload: dict, ids: dict) -> dict:
    """explore.EXTRAS_HOOK: the saved data columns of every page that reads
    this snapshot, built with it."""
    out = {}
    for slug, d in explore.DASHBOARDS.items():
        if explore.data_slug(slug) != data_slug:
            continue
        for col in current(slug)["spec"].get("data", []):
            try:
                out[col["id"]], stats = build_data(slug, col, payload, ids)
                print(f"[EDITS] {slug} {col['id']} ({col['label']}): {stats['kept']} records.")
            except ValueError as e:
                print(f"[EDITS][WARNING] {slug} {col['id']} ({col['label']}) skipped: {str(e)[:300]}")
    return out


# ── proposals (made by the chat, app/dash_editor.py) ────────────────────
def propose(slug: str, caller: dict, delta: dict, summary: str, own_ids=()) -> dict:
    """Store a proposal for `caller`. An admin's carries the whole new version
    (spec); anyone else's only their delta, for a My view (own_ids: that view's
    own columns, which its formulas may use). Data columns are built now for
    the preview. Raises ValueError."""
    admin = is_admin(caller)
    base = current(slug)
    delta_clean = clean_spec({k: v for k, v in delta.items() if k != "remove"}, allow_data=admin)
    if delta.get("remove"):
        gone = _ids(delta.get("remove"), "remove")
        if admin:
            delta_clean["remove"] = gone
        else:                           # a My view cannot take out the standard's columns: it hides them
            delta_clean["hide"] = sorted(set(delta_clean.get("hide", [])) | set(gone))
    spec = merge(base["spec"], delta_clean) if admin else base["spec"]
    problems = check_refs(slug, merge(base["spec"], delta_clean), () if admin else own_ids)
    if problems:
        raise ValueError("; ".join(problems))
    row = {"id": str(uuid.uuid4()), "slug": slug, "kind": "proposal", "version": None,
           "base_version": base["version"], "owner": caller["username"], "role": caller.get("role"),
           "summary": summary[:300], "spec": spec, "delta": delta_clean, "created_at": _now()}
    stats = {}
    if admin:
        old = {c["id"] for c in base["spec"].get("data", [])}
        extras = {}
        for col in spec.get("data", []):
            if col["id"] in old:
                continue
            extras[col["id"]], stats[col["id"]] = build_data(slug, col)
        _preview[row["id"]] = {"extras": extras, "stats": stats}
    _insert(row)
    return {**row, "stats": stats}


def _proposal_for(caller: dict, edit_id: str) -> dict:
    r = _get(edit_id) if _UUID.match(edit_id or "") else None
    if not r or r["kind"] != "proposal" or r["owner"] != caller["username"] \
            or not explore.visible(r["slug"], caller.get("role")):
        raise HTTPException(404, "This change is no longer available. Ask for it again in the chat.")
    return r


def _preview_extras(r: dict) -> dict:
    hit = _preview.get(r["id"])
    if hit is not None:
        return hit
    old = {c["id"] for c in current(r["slug"])["spec"].get("data", [])}
    extras, stats = {}, {}
    for col in r["spec"].get("data", []):
        if col["id"] not in old:
            try:
                extras[col["id"]], stats[col["id"]] = build_data(r["slug"], col)
            except ValueError as e:
                stats[col["id"]] = {"error": str(e)}
    _preview[r["id"]] = {"extras": extras, "stats": stats}
    return _preview[r["id"]]


def describe_layer(v: dict, admin: bool) -> dict:
    when = v.get("created_at")
    return {"version": v["version"], "summary": v.get("summary") or "", "by": v.get("owner"),
            "at": when.isoformat() if hasattr(when, "isoformat") else when, "spec": public(v.get("spec") or {}, admin)}


def publish(slug: str, caller: dict, spec: dict, summary: str, base_version: int) -> dict:
    """Save `spec` as the dashboard's next version (admins). 409 when the
    standard changed since base_version."""
    now = current(slug)
    if now["version"] != base_version:
        raise HTTPException(409, f"This dashboard was changed (version {now['version']}) since this preview was "
                                 "made. Ask again in the chat to build on the latest version.")
    row = {"id": str(uuid.uuid4()), "slug": slug, "kind": "version", "version": now["version"] + 1,
           "base_version": now["version"], "owner": caller["username"], "role": caller.get("role"),
           "summary": summary[:300], "spec": spec, "delta": {}, "created_at": _now()}
    _insert(row)
    # Added (or removed) database columns: the snapshot is rebuilt with them now.
    if {c["id"] for c in spec.get("data", [])} != {c["id"] for c in now["spec"].get("data", [])}:
        explore._rebuild_in_background(explore.data_slug(slug))
    print(f"[EDITS] {slug} version {row['version']} by {caller['username']}: {summary[:120]}")
    return row


# ── API ─────────────────────────────────────────────────────────────────
router = APIRouter(tags=["dashboard edits"])


def _admin_with_flag(caller: dict = Depends(flags.required(FLAG))) -> dict:
    if not is_admin(caller):
        raise HTTPException(403, "Only an admin can change a dashboard for everyone.")
    return caller


def _page_or_404(slug: str, caller: dict):
    if slug not in explore.DASHBOARDS or slug in explore.GROUPS or not explore.visible(slug, caller.get("role")):
        raise HTTPException(404, "No such dashboard.")


@router.get("/layer/{slug}")
def layer(slug: str, caller: dict = Depends(current_user)):
    """The standard version of a dashboard's columns, for everyone who can open it."""
    _page_or_404(slug, caller)
    return describe_layer(current(slug), is_admin(caller))


@router.get("/history/{slug}")
def history(slug: str, caller: dict = Depends(_admin_with_flag)):
    _page_or_404(slug, caller)
    out = [describe_layer(v, True) for v in versions(slug)]
    return {"versions": out + [{"version": 0, "summary": "As built (no changes)", "by": None, "at": None, "spec": {}}]}


class RestoreIn(BaseModel):
    version: int
    current: int                # the version the admin was looking at


@router.post("/restore/{slug}")
def restore(slug: str, data: RestoreIn, caller: dict = Depends(_admin_with_flag)):
    _page_or_404(slug, caller)
    if data.version == 0:
        spec, summary = {}, "Back to the dashboard as built"
    else:
        old = next((v for v in versions(slug) if v["version"] == data.version), None)
        if old is None:
            raise HTTPException(404, "No such version.")
        spec, summary = old["spec"], f"Back to version {data.version}: {old['summary']}"
    row = publish(slug, caller, spec, summary, data.current)
    return describe_layer(row, True)


class ChartsIn(BaseModel):
    chart: str                  # trend or bar
    settings: Dict[str, Any]    # the chart's whole settings now ({} = as built)
    current: int                # the version the admin was looking at


@router.post("/charts/{slug}")
def save_charts(slug: str, data: ChartsIn, caller: dict = Depends(_admin_with_flag)):
    """An admin's chart settings from the page's ⚙ Chart, for everyone: the
    standard's settings of that chart are replaced (a new version)."""
    _page_or_404(slug, caller)
    if data.chart not in CHARTS:
        raise HTTPException(400, "No such chart.")
    try:
        settings = clean_charts({data.chart: data.settings}).get(data.chart, {})
    except ValueError as e:
        raise HTTPException(400, str(e))
    now = current(slug)
    if now["version"] != data.current:
        raise HTTPException(409, f"This dashboard was changed (version {now['version']}) since the page was opened. "
                                 "Reload it and set the chart again.")
    spec = {**now["spec"], "charts": {**now["spec"].get("charts", {}), data.chart: settings}}
    spec["charts"] = {k: v for k, v in spec["charts"].items() if v}
    if not spec["charts"]:
        del spec["charts"]
    if spec == now["spec"]:
        raise HTTPException(400, "Nothing to save: the chart is already like this for everyone.")
    title = "Trend chart" if data.chart == "trend" else "Bar chart"
    words = [line.split(": ", 1)[1] for line in chart_lines({data.chart: settings})]
    summary = f"{title}: {', '.join(words)}" if words else f"{title} as built"
    row = publish(slug, caller, spec, summary, data.current)
    return describe_layer(row, True)


@router.get("/proposal/{edit_id}")
def open_proposal(edit_id: str, caller: dict = Depends(flags.required(FLAG))):
    r = _proposal_for(caller, edit_id)
    admin = is_admin(caller)
    out = {"id": r["id"], "slug": r["slug"], "summary": r["summary"], "base_version": r["base_version"],
           "for_everyone": admin, "current_version": current(r["slug"])["version"]}
    if admin:
        pre = _preview_extras(r)
        out.update(layer=r["spec"], mine=None, extras=pre["extras"], stats=pre["stats"])
    else:
        out.update(layer=public(current(r["slug"])["spec"], False), mine=r["delta"], extras={}, stats={})
    return out


@router.post("/proposal/{edit_id}/publish")
def publish_proposal(edit_id: str, caller: dict = Depends(_admin_with_flag)):
    r = _proposal_for(caller, edit_id)
    row = publish(r["slug"], caller, r["spec"], r["summary"], r["base_version"])
    close(r["id"])
    return describe_layer(row, True)


def close(edit_id: str):
    with _lock:
        _closed.add(edit_id)
        _preview.pop(edit_id, None)


def is_closed(edit_id: str) -> bool:
    with _lock:
        return edit_id in _closed


@router.post("/proposal/{edit_id}/close")
def close_proposal(edit_id: str, caller: dict = Depends(flags.required(FLAG))):
    """The preview was discarded, or kept as My view: the next change asked
    for in the chat starts from the dashboard again, not from this one."""
    close(_proposal_for(caller, edit_id)["id"])
    return {"ok": True}
