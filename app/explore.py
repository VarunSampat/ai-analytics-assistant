"""
Fixed dashboards: a few predefined dashboards that are explored in the
browser, with filters and drill-downs that never run a query.

How it works
  - Each dashboard has fixed, reviewed SQL (no AI). It runs through Metabase
    at most once per REFRESH_SECONDS, and the result is stored as one
    compressed "snapshot" in Supabase (dashboard_snapshots), so every
    server worker and every viewer reuses it.
  - The snapshot holds one row per record (QEC application, disbursal) plus
    monthly targets, with names stored once in lookup lists. The browser
    filters, drills and adds up from it, so a click costs no query.
  - Unique counts stay exact under any filter: each borrower gets an
    anonymous number (renumbered on every refresh), counted as distinct in
    the browser. Mobile numbers never leave the database.
  - Refresh: opening a dashboard returns the stored snapshot at once; if it
    is older than REFRESH_SECONDS, one background rebuild starts (a lease row
    stops two workers rebuilding together). Admins can rebuild on demand.

Definitions follow the knowledge cards: 'medical loan base conditions',
'disbursal and settlement validity', 'qec count' (first eligibility check
per application, dated by its created_at in IST), 'disbursal count' and
'settlement count' (one per ld.id, dated by payout_date / settled_on),
'hospital wise, city wise and BD user wise disbursal and settlement', 'user
wise qec' and the target cards (four target types; city = UPPER(hh.city)).
"""
import datetime as dt
import gzip
import hashlib
import json
import threading
import time
from contextlib import contextmanager

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from app import flags
from app.auth import current_user, is_admin

WIDE_FLAG = flags.register("WIDE_DASHBOARDS",
                           "Fixed dashboards: the table first, full screen width, fewer sideways scroll bars")
COMPACT_FLAG = flags.register("COMPACT_DASHBOARDS",
                              "Fixed dashboards: tighter cards, one header row per table, one line per row")

REFRESH_SECONDS = 3600                  # rebuild a snapshot at most once an hour
LEASE_SECONDS = 600                     # a rebuild that has not finished by then may be retried
MEMORY_RECHECK_SECONDS = 60             # how long a worker trusts its in-memory copy
HISTORY_START = dt.date(2025, 4, 1)     # FY26 onwards
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

# 'medical loan base conditions' (card rule_medical_loan_base).
BASE = ("aa.tenant_id = '3f2c9a71-5b8e-4d2a-9c61-7e0b4a2d1f58' "
        "AND aa.source_channel_id IS NULL AND aa.case_purpose = 'medical_loan'")
# 'disbursal and settlement validity' (card rule_disbursal_validity).
VALID_DO = ("ld.status IN ('Loan Availed','Settled','Disbursed') "
            "AND (ld.ops_status NOT IN ('loan_cancelled','duplicate/test') "
            "OR ld.ops_status IS NULL)")

DDL = """
CREATE TABLE IF NOT EXISTS dashboard_snapshots (
    id               text PRIMARY KEY,
    built_at         timestamptz,
    etag             text,
    payload          bytea,
    refreshing_until timestamptz
);
ALTER TABLE dashboard_snapshots ENABLE ROW LEVEL SECURITY;
"""


class _Deps:
    """Filled by configure() from urls.py."""
    pool = None
    validate_sql = None
    run_query = None
    data_as_of = None
    calendar = None


DEPS = _Deps()


def configure(*, pool, validate_sql, run_query, data_as_of, calendar):
    """calendar: () -> {date: is_working}, the dates ref_working_days lists."""
    DEPS.pool, DEPS.validate_sql, DEPS.run_query = pool, validate_sql, run_query
    DEPS.data_as_of, DEPS.calendar = data_as_of, calendar


# ── the queries ─────────────────────────────────────────────────────────
def _qec_sql(start: dt.date) -> str:
    """One row per QEC application: its first eligibility check (IST day),
    hospital and city via ala, the assigned BD, and an anonymous borrower
    number for unique counts."""
    return f"""
WITH qec_first AS (
  SELECT DISTINCT ON (application_id) application_id, created_at
  FROM case_precheck
  ORDER BY application_id, created_at ASC
)
SELECT (qf.created_at AT TIME ZONE 'Asia/Kolkata')::date AS day,
       hh.id AS provider_id, hh.name AS hospital, UPPER(TRIM(hh.city)) AS city,
       au.id AS bd_id, TRIM(CONCAT(au.first_name, ' ', au.last_name)) AS bd,
       CASE WHEN bb.mobile IS NULL THEN NULL ELSE DENSE_RANK() OVER (ORDER BY bb.mobile) END AS borrower
FROM qec_first qf
JOIN lending_case aa ON aa.id = qf.application_id
LEFT JOIN client_profile bb ON bb.id = aa.client_id
LEFT JOIN case_bill ala ON ala.application_id = aa.id
LEFT JOIN provider_site hh ON hh.id = ala.provider_id
LEFT JOIN case_owner aas ON aas.application_id = aa.id
LEFT JOIN staff_user au ON au.id = aas.user_id
WHERE {BASE}
  AND aa.status NOT IN ('new','counselled')
  AND qf.created_at >= TIMESTAMPTZ '{start} 00:00:00+05:30'
"""


def _do_sql(start: dt.date) -> str:
    """One row per valid disbursal: disbursal and settlement day, amount,
    lender, hospital and city via ala, the BD via owner_username, and an
    anonymous borrower number. Dates are stored as midnight UTC."""
    return f"""
SELECT (ld.payout_date AT TIME ZONE 'UTC')::date AS day,
       (ld.settled_on AT TIME ZONE 'UTC')::date AS settled_day,
       ld.payout_amount AS amount, ld.lender AS lender,
       hh.id AS provider_id, hh.name AS hospital, UPPER(TRIM(hh.city)) AS city,
       au.id AS bd_id, TRIM(CONCAT(au.first_name, ' ', au.last_name)) AS bd,
       CASE WHEN ld.mobile IS NULL THEN NULL ELSE DENSE_RANK() OVER (ORDER BY ld.mobile::bigint) END AS borrower
FROM payout_event ld
JOIN lending_case aa ON aa.case_ref = ld.case_ref
LEFT JOIN case_bill ala ON ala.application_id = aa.id
LEFT JOIN provider_site hh ON hh.id = ala.provider_id
LEFT JOIN staff_user au ON au.username = ld.owner_username
WHERE {BASE} AND {VALID_DO}
  AND (ld.payout_date >= TIMESTAMPTZ '{start} 00:00:00+00'
       OR ld.settled_on >= TIMESTAMPTZ '{start} 00:00:00+00')
"""


def _target_sql(start: dt.date) -> str:
    """Monthly targets per hospital and BD for the four target types the
    cards define; only QEC, DO count and DO amount are used here."""
    return f"""
SELECT ue.year, ue.month,
       hh.id AS provider_id, hh.name AS hospital, UPPER(TRIM(hh.city)) AS city,
       au.id AS bd_id, TRIM(CONCAT(au.first_name, ' ', au.last_name)) AS bd,
       SUM(CASE WHEN LOWER(ue.type) = 'qec' THEN ue.value ELSE 0 END) AS qec_t,
       SUM(CASE WHEN LOWER(ue.type) = 'disbursal_count' THEN ue.value ELSE 0 END) AS do_t,
       SUM(CASE WHEN LOWER(ue.type) = 'disbursal_gmv' THEN ue.value ELSE 0 END) AS amt_t
FROM staff_target ue
JOIN provider_site hh ON hh.id = ue.provider_id
LEFT JOIN staff_user au ON au.id = ue.user_id
WHERE ue.active = 'true' AND (ue.year * 100 + ue.month) >= {start.year * 100 + start.month}
GROUP BY 1, 2, 3, 4, 5, 6, 7
"""


def _run(sql: str) -> list:
    """Rows from Metabase. The fixed SQL still goes through the same safety
    check as everything else."""
    problem = DEPS.validate_sql(sql)
    if problem:
        raise RuntimeError(f"fixed dashboard query rejected: {problem}")
    result = DEPS.run_query(sql, timeout=180)
    if "error" in result:
        raise RuntimeError(str(result["error"])[:300])
    return result["rows"]


# ── the snapshot ────────────────────────────────────────────────────────
IDS_KEY = "_ids"        # server-only part of a built payload (see _Names.lists)


class _Lookup:
    """Each name stored once; records point at it by position."""

    def __init__(self):
        self.items, self.index = [], {}

    def add(self, key, item) -> int:
        if key not in self.index:
            self.index[key] = len(self.items)
            self.items.append(item)
        return self.index[key]

    def keys(self) -> list:
        """The keys in position order (what record i's position stands for)."""
        out = [None] * len(self.items)
        for k, i in self.index.items():
            out[i] = k
        return out


def _day(v):
    return dt.date.fromisoformat(str(v)[:10]) if v not in (None, "") else None


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _int_or_none(v):
    return int(float(v)) if v not in (None, "") else None


class _Names:
    """The name lists every snapshot carries (cities, hospitals with their
    city, BDs, lenders), filled from query rows that have city, provider_id,
    hospital, bd_id and bd columns."""
    UNKNOWN = "UNKNOWN"

    def __init__(self):
        self.cities, self.hospitals, self.bds, self.lenders = _Lookup(), _Lookup(), _Lookup(), _Lookup()

    def city(self, row) -> int:
        c = row.get("city") or self.UNKNOWN
        return self.cities.add(c, c)

    def hospital(self, row) -> int:
        if not row.get("provider_id"):
            return self.hospitals.add(None, ["Unknown hospital", self.cities.add(self.UNKNOWN, self.UNKNOWN)])
        return self.hospitals.add(row["provider_id"], [row.get("hospital") or "Unnamed hospital", self.city(row)])

    def bd(self, row) -> int:
        if not row.get("bd_id"):
            return self.bds.add(None, "Unassigned")
        return self.bds.add(row["bd_id"], row.get("bd") or "Unnamed BD")

    def lender(self, name) -> int:
        name = (name or "").strip().upper() or "UNKNOWN LENDER"
        return self.lenders.add(name, name)

    def lists(self) -> dict:
        # "_ids": hospital and BD ids by position, for columns an admin adds from
        # the database (app/dash_edits.py). rebuild() keeps them on the server;
        # they never reach the page.
        return {"cities": self.cities.items, "hospitals": self.hospitals.items,
                "bds": self.bds.items, "lenders": self.lenders.items,
                IDS_KEY: {"hospitals": [str(k) if k is not None else None for k in self.hospitals.keys()],
                          "bds": [str(k) if k is not None else None for k in self.bds.keys()]}}


def _calendar_json() -> dict:
    """Working days: a listed date follows this; any other date is a working
    day unless it is a Sunday (same rule as the DRR bulletin)."""
    return {d.isoformat(): w for d, w in sorted((DEPS.calendar() if DEPS.calendar else {}).items())}


def build_city_performance(start: dt.date = HISTORY_START) -> dict:
    """The City performance snapshot. Arrays are column-wise (one list per
    field) and days are counted from `start`, which keeps it small."""
    t0 = time.time()
    names = _Names()
    hospital_of, bd_of = names.hospital, names.bd

    qec = {"d": [], "h": [], "b": [], "k": []}
    for r in _run(_qec_sql(start)):
        day = _day(r["day"])
        if day is None or day < start:
            continue
        qec["d"].append((day - start).days)
        qec["h"].append(hospital_of(r))
        qec["b"].append(bd_of(r))
        qec["k"].append(_int_or_none(r.get("borrower")))

    dos = {"d": [], "s": [], "h": [], "b": [], "l": [], "a": [], "k": []}
    for r in _run(_do_sql(start)):
        day, sday = _day(r["day"]), _day(r.get("settled_day"))
        dos["d"].append((day - start).days if day and day >= start else None)
        dos["s"].append((sday - start).days if sday and sday >= start else None)
        dos["h"].append(hospital_of(r))
        dos["b"].append(bd_of(r))
        dos["l"].append(names.lender(r.get("lender")))
        dos["a"].append(round(_num(r.get("amount")), 2))
        dos["k"].append(_int_or_none(r.get("borrower")))

    months = _Lookup()
    tgt = {"m": [], "h": [], "b": [], "q": [], "c": [], "g": []}
    for r in _run(_target_sql(start)):
        q, c, g = _num(r.get("qec_t")), _num(r.get("do_t")), _num(r.get("amt_t"))
        if not (q or c or g):
            continue
        key = f"{int(float(r['year'])):04d}-{int(float(r['month'])):02d}"
        tgt["m"].append(months.add(key, key))
        tgt["h"].append(hospital_of(r))
        tgt["b"].append(bd_of(r))
        tgt["q"].append(q)
        tgt["c"].append(c)
        tgt["g"].append(g)

    print(f"[EXPLORE] city-performance built in {time.time() - t0:.1f}s: "
          f"{len(qec['d'])} QEC, {len(dos['d'])} DO, {len(tgt['m'])} target rows.")
    return {
        "version": 2,
        "start": start.isoformat(),
        "today": dt.datetime.now(IST).date().isoformat(),
        "calendar": _calendar_json(),
        **names.lists(), "months": months.items,
        "qec": qec, "do": dos, "targets": tgt,
    }


# ── Lender RAG funnel ───────────────────────────────────────────────────
# Each lender's own response (case_lender_link) gives the
# status: GREEN, AMBER, RED, everything else OTHERS ('lender profile status').
# Some applications have more than one response row for the same lender (and
# a few lender codes have two ids). The Green / Amber / Red row is the
# lender's decision; rows added after it are workflow follow-ups (blank,
# SANCTIONED, REJECT, NOT_SENT_YET), often created around disbursal. So per
# application and lender code the latest Green / Amber / Red row is used, and
# only when there is none, the latest row (OTHERS). One status per pair, so a
# QEC or a disbursal is never counted twice.
# FNDA (decided 23 Nov 2026, card 'lender profile status'): its RT1 offer
# colour where it has one (blue, green or yellow = GREEN, red = AMBER),
# otherwise its profile status like every lender. No QEC is dropped.
STATUSES = ["GREEN", "AMBER", "RED", "OTHERS"]
_STATUS_SQL = ("CASE WHEN LOWER(TRIM(aer.case_ref)) IN ('blue','green','yellow') THEN 'GREEN' "
               "WHEN LOWER(TRIM(aer.case_ref)) = 'red' THEN 'AMBER' "
               "WHEN UPPER(alr.funder_risk_band) IN ('RED','AMBER','GREEN') "
               "THEN UPPER(alr.funder_risk_band) ELSE 'OTHERS' END")
_LATEST_RESPONSE_CTE = f"""
latest_response AS (
  SELECT DISTINCT ON (alr.application_id, UPPER(ll.code))
         alr.application_id, UPPER(ll.code) AS lender, {_STATUS_SQL} AS status
  FROM case_lender_link alr
  JOIN funder ll ON ll.id = alr.funder_id
  LEFT JOIN ref_partner ut ON ut.code = 'fnda_rt1_offer_type'
  LEFT JOIN case_partner_ref aer
         ON aer.application_id = alr.application_id AND aer.third_party_id = ut.id AND UPPER(ll.code) = 'FNDA'
  ORDER BY alr.application_id, UPPER(ll.code),
           (UPPER(alr.funder_risk_band) IN ('RED','AMBER','GREEN')) DESC NULLS LAST,
           alr.created_at DESC
)"""


# Lead source and department ('lead source and department' card), both
# from case_bill (ala).
_LEAD_SOURCE_SQL = ("CASE WHEN ala.lead_source IS NULL OR ala.lead_source = '' "
                    "THEN 'no source captured' ELSE ala.lead_source END")
_DEPARTMENT_SQL = """CASE ala.speciality
         WHEN 's' THEN 'Surgery' WHEN 'm' THEN 'Medicine' WHEN 'og' THEN 'Obstetrics and Gynecology'
         WHEN 'or' THEN 'Orthopedic' WHEN 'op' THEN 'Ophthalmology' WHEN 'et' THEN 'ENT'
         WHEN 'on' THEN 'Oncology' WHEN 'ur' THEN 'Urology' WHEN 'de' THEN 'Dermatology'
         WHEN 'ca' THEN 'Cardiology' WHEN 'ne' THEN 'Neurology' WHEN 'dt' THEN 'Dental'
         WHEN 'ph' THEN 'Physiotherapy' WHEN 'di' THEN 'Diagnostics' WHEN 'o' THEN 'Others'
         ELSE 'Lead_sourced_from_lender' END"""


def _lender_qec_sql(start: dt.date) -> str:
    """One row per QEC application x lender it was sent to ('qec lender
    wise'), with that lender's response, hospital, city and assigned BD."""
    return f"""
WITH qec_first AS (
  SELECT DISTINCT ON (application_id) application_id, created_at
  FROM case_precheck
  ORDER BY application_id, created_at ASC
),
{_LATEST_RESPONSE_CTE}
SELECT (qf.created_at AT TIME ZONE 'Asia/Kolkata')::date AS day, aa.id AS application_id,
       lr.lender, lr.status,
       {_LEAD_SOURCE_SQL} AS lead_source, {_DEPARTMENT_SQL} AS department,
       hh.id AS provider_id, hh.name AS hospital, UPPER(TRIM(hh.city)) AS city,
       au.id AS bd_id, TRIM(CONCAT(au.first_name, ' ', au.last_name)) AS bd
FROM qec_first qf
JOIN lending_case aa ON aa.id = qf.application_id
JOIN latest_response lr ON lr.application_id = aa.id
LEFT JOIN case_bill ala ON ala.application_id = aa.id
LEFT JOIN provider_site hh ON hh.id = ala.provider_id
LEFT JOIN case_owner aas ON aas.application_id = aa.id
LEFT JOIN staff_user au ON au.id = aas.user_id
WHERE {BASE}
  AND aa.status NOT IN ('new','counselled')
  AND qf.created_at >= TIMESTAMPTZ '{start} 00:00:00+05:30'
"""


def _lender_do_sql(start: dt.date) -> str:
    """One row per valid disbursal with the response of the lender that
    disbursed ('disbursal and settlement by lender profile status'): the
    same application and the same lender code. No response -> OTHERS. Its
    settlement day too, so settlements are counted on their own date."""
    return f"""
WITH {_LATEST_RESPONSE_CTE.strip()}
SELECT (ld.payout_date AT TIME ZONE 'UTC')::date AS day,
       (ld.settled_on AT TIME ZONE 'UTC')::date AS settled_day,
       ld.payout_amount AS amount, ld.lender AS lender, COALESCE(lr.status, 'OTHERS') AS status,
       {_LEAD_SOURCE_SQL} AS lead_source, {_DEPARTMENT_SQL} AS department,
       hh.id AS provider_id, hh.name AS hospital, UPPER(TRIM(hh.city)) AS city,
       au.id AS bd_id, TRIM(CONCAT(au.first_name, ' ', au.last_name)) AS bd,
       CASE WHEN ld.mobile IS NULL THEN NULL ELSE DENSE_RANK() OVER (ORDER BY ld.mobile::bigint) END AS borrower
FROM payout_event ld
JOIN lending_case aa ON aa.case_ref = ld.case_ref
LEFT JOIN latest_response lr ON lr.application_id = aa.id AND lr.lender = UPPER(ld.lender)
LEFT JOIN case_bill ala ON ala.application_id = aa.id
LEFT JOIN provider_site hh ON hh.id = ala.provider_id
LEFT JOIN staff_user au ON au.username = ld.owner_username
WHERE {BASE} AND {VALID_DO}
  AND (ld.payout_date >= TIMESTAMPTZ '{start} 00:00:00+00'
       OR ld.settled_on >= TIMESTAMPTZ '{start} 00:00:00+00')
"""


def build_lender_funnel(start: dt.date = HISTORY_START) -> dict:
    """The Lender RAG funnel snapshot: QEC responses (one per application x
    lender) and disbursals, each with its status index into STATUSES."""
    t0 = time.time()
    names = _Names()
    apps, leads, depts = _Lookup(), _Lookup(), _Lookup()
    status_ix = {s: i for i, s in enumerate(STATUSES)}
    lead_of = lambda r: leads.add(r.get("lead_source") or "no source captured", r.get("lead_source") or "no source captured")
    dept_of = lambda r: depts.add(r.get("department") or "Lead_sourced_from_lender", r.get("department") or "Lead_sourced_from_lender")

    qec = {"d": [], "p": [], "l": [], "s": [], "h": [], "b": [], "ls": [], "dp": []}
    for r in _run(_lender_qec_sql(start)):
        day = _day(r["day"])
        if day is None or day < start:
            continue
        qec["d"].append((day - start).days)
        qec["p"].append(apps.add(r["application_id"], None))     # application, for distinct counts
        qec["l"].append(names.lender(r.get("lender")))
        qec["s"].append(status_ix.get(r.get("status"), 3))
        qec["h"].append(names.hospital(r))
        qec["b"].append(names.bd(r))
        qec["ls"].append(lead_of(r))
        qec["dp"].append(dept_of(r))

    # One row per disbursal: d = disbursal day, sd = settlement day (either
    # can be before the history start, then null).
    dos = {"d": [], "sd": [], "l": [], "s": [], "h": [], "b": [], "a": [], "k": [], "ls": [], "dp": []}
    for r in _run(_lender_do_sql(start)):
        day, sday = _day(r["day"]), _day(r.get("settled_day"))
        day = day if day and day >= start else None
        sday = sday if sday and sday >= start else None
        if day is None and sday is None:
            continue
        dos["d"].append((day - start).days if day else None)
        dos["sd"].append((sday - start).days if sday else None)
        dos["l"].append(names.lender(r.get("lender")))
        dos["s"].append(status_ix.get(r.get("status"), 3))
        dos["h"].append(names.hospital(r))
        dos["b"].append(names.bd(r))
        dos["a"].append(round(_num(r.get("amount")), 2))
        dos["k"].append(_int_or_none(r.get("borrower")))
        dos["ls"].append(lead_of(r))
        dos["dp"].append(dept_of(r))

    print(f"[EXPLORE] lender-funnel built in {time.time() - t0:.1f}s: "
          f"{len(qec['d'])} QEC responses ({len(apps.items)} applications), "
          f"{sum(d is not None for d in dos['d'])} DO, {sum(d is not None for d in dos['sd'])} settled.")
    return {
        "version": 2,
        "start": start.isoformat(),
        "today": dt.datetime.now(IST).date().isoformat(),
        "calendar": _calendar_json(),
        "statuses": STATUSES,
        **names.lists(), "leads": leads.items, "departments": depts.items,
        "qec": qec, "do": dos,
    }


DASHBOARDS = {
    "city-performance": {
        "product": "pf",                # the landing page's Patient Financing bucket
        "summary": "QEC, DO and settlements vs target.",
        "title": "City performance",
        "description": "Unique QEC, DO and settlements by city, hospital and BD, with targets.",
        "build": build_city_performance,
    },
    "lender-funnel": {
        "product": "pf",                # the landing page's Patient Financing bucket
        "summary": "QEC to DO conversion by each lender's RAG response.",
        "title": "Lender RAG funnel",
        "description": "QEC and DO by each lender's Green / Amber / Red / Others response, with conversion.",
        "build": build_lender_funnel,
    },
}

# Groups: several fixed dashboards shown as one, with a tab each (like
# QuickSight's sheets). slug -> {title, description, summary, product, flag,
# tabs: [dashboard slugs]}. Filled by the modules that define them
# (app/lenders.py). A group with its flag off leaves its dashboards as they were.
# A dashboard with "data": <slug> reads that (hidden) dashboard's snapshot, so
# tabs that add up the same rows store and refresh them once (app/gtm.py).
GROUPS = {}


# ── storage and refresh ─────────────────────────────────────────────────
_ready = False
_ready_lock = threading.Lock()
_memory = {}            # slug -> {"etag", "built_at", "body", "checked"}
_building = set()       # slugs this worker is rebuilding right now
_building_lock = threading.Lock()


@contextmanager
def _db():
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


def _take_lease(slug: str) -> bool:
    """True when this worker may rebuild now; no other worker will until the
    lease ends or the rebuild finishes. Without a database (local runs,
    tests) snapshots live in this process only, so there is no one to share
    the lease with."""
    if DEPS.pool is None:
        return True
    with _db() as cur:
        cur.execute("""INSERT INTO dashboard_snapshots (id, refreshing_until)
                       VALUES (%s, now() + make_interval(secs => %s))
                       ON CONFLICT (id) DO UPDATE SET refreshing_until = EXCLUDED.refreshing_until
                       WHERE dashboard_snapshots.refreshing_until IS NULL
                          OR dashboard_snapshots.refreshing_until < now()
                       RETURNING id""", (slug, LEASE_SECONDS))
        return cur.fetchone() is not None


def _release_lease(slug: str):
    if DEPS.pool is None:
        return
    with _db() as cur:
        cur.execute("UPDATE dashboard_snapshots SET refreshing_until = NULL WHERE id = %s", (slug,))


# Columns an admin added from the database (app/dash_edits.py): called with
# (data slug, payload, ids) while a snapshot is built; returns {column id:
# records} for payload["extras"]. None until that module configures it.
EXTRAS_HOOK = None
IDS_SUFFIX = "#ids"
_ids_memory = {}        # slug -> {"etag", "ids"}: hospital / BD ids by position, server only


def ids_of(slug: str) -> dict:
    """{"hospitals": [id by position], "bds": [...]} of the snapshot stored now
    for this data slug, or {} when they are not known (a snapshot built before
    ids were kept: the next rebuild adds them)."""
    entry = _current(slug)
    mem = _ids_memory.get(slug)
    if mem and mem["etag"] == entry["etag"]:
        return mem["ids"]
    if DEPS.pool is None:
        return {}
    with _db() as cur:
        cur.execute("SELECT payload FROM dashboard_snapshots WHERE id = %s", (slug + IDS_SUFFIX,))
        row = cur.fetchone()
    if not row or row[0] is None:
        return {}
    data = json.loads(gzip.decompress(bytes(row[0])))
    if data.get("etag") != entry["etag"]:
        return {}
    _ids_memory[slug] = data
    return data["ids"]


def rebuild(slug: str) -> dict:
    """Build, compress and store one snapshot. Returns its memory entry."""
    spec = DASHBOARDS[slug]
    built = spec["build"]()
    # A new dict: a build may hand back rows it shares with other tabs (Weekly Review).
    ids = built.get(IDS_KEY) or {}
    payload = {k: v for k, v in built.items() if k != IDS_KEY}
    if EXTRAS_HOOK is not None:
        try:
            extras = EXTRAS_HOOK(slug, payload, ids)
            if extras:
                payload["extras"] = extras
        except Exception as e:          # an added column never stops the dashboard
            print(f"[EXPLORE][WARNING] {slug} added columns skipped: {str(e)[:300]}")
    payload["slug"], payload["title"] = slug, spec["title"]
    payload["built_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    try:
        payload["data_as_of"] = DEPS.data_as_of() if DEPS.data_as_of else None
    except Exception:
        payload["data_as_of"] = None
    body = gzip.compress(json.dumps(payload, separators=(",", ":")).encode(), 6)
    etag = hashlib.sha256(body).hexdigest()[:20]
    # The ids sit beside the snapshot in a row of their own (id "<slug>#ids",
    # which no page can ask for), tagged with the snapshot they belong to.
    ids_body = gzip.compress(json.dumps({"etag": etag, "ids": ids}, separators=(",", ":")).encode(), 6)
    if DEPS.pool is None:
        built = time.time()
    else:
        with _db() as cur:
            cur.execute("""INSERT INTO dashboard_snapshots (id, built_at, etag, payload, refreshing_until)
                           VALUES (%s, now(), %s, %s, NULL)
                           ON CONFLICT (id) DO UPDATE SET built_at = now(), etag = EXCLUDED.etag,
                               payload = EXCLUDED.payload, refreshing_until = NULL
                           RETURNING built_at""", (slug, etag, body))
            built = cur.fetchone()[0].timestamp()
            cur.execute("""INSERT INTO dashboard_snapshots (id, built_at, etag, payload)
                           VALUES (%s, now(), %s, %s)
                           ON CONFLICT (id) DO UPDATE SET built_at = now(), etag = EXCLUDED.etag,
                               payload = EXCLUDED.payload""", (slug + IDS_SUFFIX, etag, ids_body))
    entry = {"etag": etag, "built_at": built, "body": body, "checked": time.time()}
    _memory[slug] = entry
    _ids_memory[slug] = {"etag": etag, "ids": ids}
    print(f"[EXPLORE] {slug} stored: {len(body) / 1024:.0f} KB compressed.")
    return entry


def _rebuild_in_background(slug: str):
    with _building_lock:
        if slug in _building:
            return
        _building.add(slug)

    def work():
        try:
            if _take_lease(slug):
                try:
                    rebuild(slug)
                except Exception as e:
                    print(f"[EXPLORE][WARNING] {slug} rebuild failed: {str(e)[:300]}")
                    _release_lease(slug)
        except Exception as e:
            print(f"[EXPLORE][WARNING] {slug} refresh skipped: {str(e)[:200]}")
        finally:
            with _building_lock:
                _building.discard(slug)

    threading.Thread(target=work, name=f"explore-{slug}", daemon=True).start()


def _stored(slug: str):
    """The current snapshot: this worker's copy when recently checked,
    otherwise Supabase's. None when there is none yet."""
    entry = _memory.get(slug)
    if DEPS.pool is None:
        return entry
    if entry and time.time() - entry["checked"] < MEMORY_RECHECK_SECONDS:
        return entry
    with _db() as cur:
        if entry:
            cur.execute("SELECT etag, built_at FROM dashboard_snapshots WHERE id = %s", (slug,))
            row = cur.fetchone()
            if row and row[0] == entry["etag"]:
                entry["checked"] = time.time()
                return entry
        cur.execute("SELECT etag, built_at, payload FROM dashboard_snapshots "
                    "WHERE id = %s AND payload IS NOT NULL", (slug,))
        row = cur.fetchone()
    if not row:
        return None
    entry = {"etag": row[0], "built_at": row[1].timestamp(), "body": bytes(row[2]), "checked": time.time()}
    _memory[slug] = entry
    return entry


def _current(slug: str) -> dict:
    """The stored snapshot entry; with none yet, the first one is built while
    the caller waits. A stale one is returned at once and rebuilt in the
    background."""
    entry = _stored(slug)
    if entry is None:
        if not _take_lease(slug):
            raise HTTPException(503, "This dashboard is being prepared. Try again in a minute.")
        try:
            entry = rebuild(slug)
        except Exception as e:
            _release_lease(slug)
            print(f"[EXPLORE][WARNING] {slug} first build failed: {str(e)[:300]}")
            raise HTTPException(502, "The dashboard data could not be loaded right now. Try again shortly.")
    elif time.time() - entry["built_at"] > REFRESH_SECONDS:
        _rebuild_in_background(slug)
    return entry


_parsed = {}            # slug -> (etag, snapshot dict), for answers worked out on the server


def data_slug(slug: str) -> str:
    """The snapshot a dashboard reads: its own, or the one its group's tabs
    share ("data": several tabs adding up the same rows store them once)."""
    return DASHBOARDS.get(slug, {}).get("data", slug)


def snapshot_data(slug: str) -> dict:
    """The snapshot as a dict (chat answers add it up without a query).
    Raises HTTPException 503/502 like the page when it cannot be had."""
    slug = data_slug(slug)
    entry = _current(slug)
    cached = _parsed.get(slug)
    if cached and cached[0] == entry["etag"]:
        return cached[1]
    data = json.loads(gzip.decompress(entry["body"]))
    _parsed[slug] = (entry["etag"], data)
    return data


# ── API ─────────────────────────────────────────────────────────────────
router = APIRouter(tags=["explore"])


def _group_on(group: dict, role: str) -> bool:
    return not group.get("flag") or flags.enabled(group["flag"], role)


def group_of(slug: str, role: str):
    """The group (its slug) whose tabs hold this dashboard, while that group
    is on for the role; else None."""
    for gs, g in GROUPS.items():
        if slug in g["tabs"] and _group_on(g, role):
            return gs
    return None


def visible(slug: str, role: str) -> bool:
    """Is this dashboard (or group of dashboards) there for this role? One
    with a "flag" is shown only while that feature flag is on for the role.
    A hidden one (data for chat answers) becomes a page only as a tab of a
    group that is on."""
    g = GROUPS.get(slug)
    if g is not None:
        return _group_on(g, role) and any(visible(t, role) for t in g["tabs"] if t in DASHBOARDS)
    d = DASHBOARDS.get(slug)
    if not d:
        return False
    if d.get("flag") and not flags.enabled(d["flag"], role):
        return False
    return not d.get("hidden") or group_of(slug, role) is not None


def tabs_of(slug: str, role: str):
    """The group a dashboard page sits in, with the tabs this role can open,
    or None when it stands alone."""
    gs = slug if slug in GROUPS else group_of(slug, role)
    if gs is None or not visible(gs, role):
        return None
    g = GROUPS[gs]
    return {"group": gs, "title": g["title"],
            "tabs": [{"slug": t, "title": DASHBOARDS[t].get("tab") or DASHBOARDS[t]["title"]}
                     for t in g["tabs"] if t in DASHBOARDS and visible(t, role)]}


def describe(slug: str) -> dict:
    """Title, description and link of a dashboard or a group."""
    d = GROUPS.get(slug) or DASHBOARDS[slug]
    return {"slug": slug, "title": d["title"], "description": d["description"], "url": f"/explore/{slug}"}


def listing(role: str) -> list:
    """What a role can open, in order: a group stands in for its tabs (at
    the place of its first tab), the rest one by one."""
    out, done = [], set()
    for slug, d in DASHBOARDS.items():
        gs = group_of(slug, role)
        if gs and visible(gs, role):
            if gs not in done:
                done.add(gs)
                g = GROUPS[gs]
                tabs = tabs_of(gs, role)["tabs"]
                out.append({"slug": gs, "title": g["title"], "description": g["description"],
                            "summary": g.get("summary"), "product": g.get("product", "pf"),
                            "tabs": [t["title"] for t in tabs], "members": [t["slug"] for t in tabs]})
            continue
        if visible(slug, role):
            out.append({"slug": slug, "title": d["title"], "description": d["description"],
                        "summary": d.get("summary"), "product": d.get("product", "pf")})
    return out


def _visible_or_404(slug: str, auth: dict, group_ok: bool = False):
    if (slug in GROUPS and not group_ok) or not visible(slug, (auth or {}).get("role")):
        raise HTTPException(404, "No such dashboard.")


@router.get("")
def list_fixed(auth: dict = Depends(current_user)):
    return {"dashboards": [{"slug": d["slug"], "title": d["title"], "description": d["description"],
                            **({"tabs": d["tabs"]} if d.get("tabs") else {})}
                           for d in listing(auth.get("role"))]}


@router.get("/regions")
def region_map(auth: dict = Depends(current_user)):
    """The admin's regions (app/regions.py): names in order and each city's
    region, so every dashboard's Region level follows the latest change."""
    from app import regions
    return regions.payload()


@router.get("/{slug}/tabs")
def page_tabs(slug: str, auth: dict = Depends(current_user)):
    """The group this page sits in and its tabs (none when it stands alone)."""
    _visible_or_404(slug, auth, group_ok=True)
    return tabs_of(slug, auth.get("role")) or {"group": None, "tabs": []}


@router.get("/{slug}")
def snapshot(slug: str, request: Request, auth: dict = Depends(current_user)):
    """The stored snapshot, gzip-compressed JSON. A stale one is still
    returned at once and a background rebuild starts; with no snapshot yet,
    the first one is built while the caller waits."""
    _visible_or_404(slug, auth)
    entry = _current(data_slug(slug))

    if request.headers.get("If-None-Match") == f'"{entry["etag"]}"':
        resp = Response(status_code=304)
    else:
        resp = Response(content=entry["body"], media_type="application/json")
        resp.headers["Content-Encoding"] = "gzip"
    resp.headers["ETag"] = f'"{entry["etag"]}"'
    resp.headers["Cache-Control"] = "private, no-cache"
    return resp


@router.post("/{slug}/refresh")
def refresh_now(slug: str, auth: dict = Depends(current_user)):
    """Admins: rebuild now, while the caller waits."""
    _visible_or_404(slug, auth)
    if not is_admin(auth):
        raise HTTPException(403, "Only an admin can refresh a dashboard.")
    slug = data_slug(slug)
    if not _take_lease(slug):
        raise HTTPException(409, "A refresh is already running. Try again in a minute.")
    try:
        entry = rebuild(slug)
    except Exception as e:
        _release_lease(slug)
        print(f"[EXPLORE][WARNING] {slug} refresh failed: {str(e)[:300]}")
        raise HTTPException(502, "The refresh failed. Try again shortly.")
    return {"ok": True, "built_at": entry["built_at"]}


# ── chat: "open the city dashboard" ─────────────────────────────────────
ALIASES = {
    "city-performance": ("city performance", "city dashboard", "city wise dashboard",
                         "performance dashboard", "city-wise dashboard", "fixed dashboard",
                         "default dashboard"),
    "lender-funnel": ("lender funnel", "lender rag", "lender dashboard", "lender wise dashboard",
                      "lender-wise dashboard", "rag funnel", "rag dashboard", "funnel dashboard",
                      "conversion dashboard"),
}


def match_dashboard_question(question: str):
    """The fixed dashboard a chat question asks to open, or None. Only
    clear requests match ("open the city dashboard"), so a question that
    merely mentions dashboards still goes to the AI."""
    q = " ".join((question or "").lower().split())
    if "dashboard" not in q or "pin" in q:
        return None
    # The most specific name wins: "id funnel dashboard" is the ID funnel,
    # not the lender funnel's "funnel dashboard".
    best, best_len = None, 0
    for slug, words in ALIASES.items():
        for w in words:
            if w in q and len(w) > best_len:
                best, best_len = slug, len(w)
    return best
