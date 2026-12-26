"""
Weekly Review 2.0 (flag WEEKLY_REVIEW): QuickSight's "Weekly Review 2.0" as
one fixed dashboard with a tab per sheet (explore.GROUPS), QuickSight's names:

  Existing Partnerships    hospital wise performance, M1-M6 and M7 onwards
                           (hospital tenure)
  BD Tenure wise           BD performance, M0-M2, M3-M5 and M6 onwards (BD tenure)
  Lender Wise Do & Amount  unique DO and DO amount per lender

The rules are QuickSight's dataset SQL (shared by the user on 24 Nov 2026)
and what its exports of 1-24 Nov 2026 show, counted in IST everywhere (the
user's choice; QuickSight counts in UTC, so a QEC between midnight and 05:30
IST, or a tenure that turns on such a day, can differ by one):

  QEC      the first eligibility check of each borrower mobile in each
           calendar month, on an application of the Acme anchor, no
           channel, a medical loan, past counselling, with a lender row and a
           BD assignment. Hospital: the application's; BD: the assigned user.
  DO       every valid disbursal (Loan Availed / Settled / Disbursed, not
           cancelled or duplicate/test) of a Acme medical loan, any channel,
           on its disbursal date. DO count = unique borrower mobiles (per
           lender on the lender tab, so its total is the lenders' sum); DO
           amount = the sum. Lender: payout_event.lender.
  Targets  active monthly targets per hospital and target user (qec,
           disbursal_count, disbursal_gmv), pro-rated by working days.
  LMTD     the same dates one month earlier.
  3M Avg   the same dates in each of the three months before, added up (unique
           DO across the three together) and divided by how many of those
           months are on or after the start month: the hospital's agreement
           month, or the BD's joining month (a group: its earliest).
  Tenure   whole 30-day periods since provider_site.agreement_date (a
           hospital) or the login's date_joined (a BD), as of today.
  Rows     Existing Partnerships lists every hospital that ever had a target
           or activity, at any dates (dormant ones show zeros). BD Tenure wise
           is one row per BD per hospital city; QuickSight lists only BD rows
           with a target in the dates, and BD rows with activity but no target
           are shown under their own heading so that no DO goes missing.
  'System Account' is left out everywhere.

Each application takes its latest assignment once; QuickSight joins every
assignment and co-borrower, which would count an application twice. None of
the QEC applications since Oct 2026 has two (checked 24 Nov 2026).

No personal data leaves the database: borrowers are anonymous numbers, used
only to count unique DO.
"""
import datetime as dt
import threading
import time

from app import explore, flags, periods

FLAG = flags.register("WEEKLY_REVIEW",
                      "Weekly Review 2.0: QuickSight's weekly review (existing partnerships, BD tenure wise, "
                      "lender wise DO & amount) as one dashboard with tabs")

GROUP = "weekly-review"
HOSPITALS, BDS, LENDERS = "weekly-review-hospitals", "weekly-review-bds", "weekly-review-lenders"
START = explore.HISTORY_START               # the first date the page offers (FY26)
DATA_FROM = dt.date(2025, 1, 1)             # three months earlier, for the 3M average of April 2025
TZ = "Asia/Kolkata"
_OFFSETS = {"Asia/Kolkata": "+05:30", "UTC": "+00"}

ANCHOR = "aa.tenant_id = '3f2c9a71-5b8e-4d2a-9c61-7e0b4a2d1f58'"
MEDICAL = "aa.case_purpose = 'medical_loan'"
VALID_DO = ("ld.status IN ('Loan Availed', 'Settled', 'Disbursed') "
            "AND (ld.ops_status NOT IN ('loan_cancelled', 'duplicate/test') "
            "OR ld.ops_status IS NULL)")
NOT_SYSTEM = "TRIM(CONCAT(au.first_name, ' ', au.last_name)) <> 'System Account'"
# Each application's latest assignment: its BD.
ASSIGNED = """assigned AS (
  SELECT DISTINCT ON (application_id) application_id, user_id
  FROM case_owner
  ORDER BY application_id, created_at DESC
)"""
# agreement_date and date_joined are timestamps: their day in the time zone counted in.
_WHO = """hh.id AS provider_id, hh.name AS hospital, UPPER(TRIM(hh.city)) AS city,
       (hh.agreement_date AT TIME ZONE '{tz}')::date AS agreement_date,
       au.id AS bd_id, TRIM(CONCAT(au.first_name, ' ', au.last_name)) AS bd,
       (au.date_joined AT TIME ZONE '{tz}')::date AS date_joined"""


def _since(tz: str) -> str:
    return f"TIMESTAMPTZ '{DATA_FROM} 00:00:00{_OFFSETS[tz]}'"


def qec_sql(tz: str = TZ) -> str:
    """One row per QEC: each borrower mobile's first eligibility check of
    each calendar month (QuickSight's latest_eligibilitycheck)."""
    return f"""
WITH has_lender AS (
  SELECT DISTINCT application_id FROM case_lender_link
),
{ASSIGNED},
first_qec AS (
  SELECT DISTINCT ON (bb.mobile, date_trunc('month', ae.created_at AT TIME ZONE '{tz}'))
         ae.application_id, ae.created_at
  FROM case_precheck ae
  JOIN lending_case aa ON aa.id = ae.application_id
  JOIN client_profile bb ON bb.id = aa.client_id
  JOIN has_lender hl ON hl.application_id = aa.id
  JOIN assigned asg ON asg.application_id = aa.id
  JOIN staff_user au ON au.id = asg.user_id
  WHERE {ANCHOR} AND aa.source_channel_id IS NULL AND {MEDICAL}
    AND aa.status NOT IN ('new', 'counselled')
    AND ae.created_at >= {_since(tz)}
  ORDER BY bb.mobile, date_trunc('month', ae.created_at AT TIME ZONE '{tz}'), ae.created_at ASC
)
SELECT (fq.created_at AT TIME ZONE '{tz}')::date AS day,
       {_WHO.format(tz=tz)}
FROM first_qec fq
JOIN case_bill ala ON ala.application_id = fq.application_id
JOIN provider_site hh ON hh.id = ala.provider_id
JOIN assigned asg ON asg.application_id = fq.application_id
JOIN staff_user au ON au.id = asg.user_id
WHERE {NOT_SYSTEM}
"""


def do_sql(tz: str = TZ) -> str:
    """One row per valid disbursal, with an anonymous borrower number for
    unique DO."""
    return f"""
WITH {ASSIGNED}
SELECT (ld.payout_date AT TIME ZONE '{tz}')::date AS day,
       ld.payout_amount AS amount, UPPER(TRIM(ld.lender)) AS lender,
       {_WHO.format(tz=tz)},
       CASE WHEN bb.mobile IS NULL THEN NULL ELSE DENSE_RANK() OVER (ORDER BY bb.mobile) END AS borrower
FROM payout_event ld
JOIN lending_case aa ON aa.case_ref = ld.case_ref
JOIN client_profile bb ON bb.id = aa.client_id
JOIN case_bill ala ON ala.application_id = aa.id
JOIN provider_site hh ON hh.id = ala.provider_id
JOIN assigned asg ON asg.application_id = aa.id
JOIN staff_user au ON au.id = asg.user_id
WHERE {ANCHOR} AND {MEDICAL} AND {VALID_DO} AND {NOT_SYSTEM}
  AND ld.payout_date >= {_since(tz)}
"""


def target_sql(tz: str = TZ) -> str:
    """Active monthly targets per hospital and target user."""
    return f"""
SELECT ue.year, ue.month,
       {_WHO.format(tz=tz)},
       SUM(CASE WHEN LOWER(ue.type) = 'qec' THEN ue.value ELSE 0 END) AS qec_t,
       SUM(CASE WHEN LOWER(ue.type) = 'disbursal_count' THEN ue.value ELSE 0 END) AS do_t,
       SUM(CASE WHEN LOWER(ue.type) = 'disbursal_gmv' THEN ue.value ELSE 0 END) AS amt_t
FROM staff_target ue
JOIN provider_site hh ON hh.id = ue.provider_id
JOIN staff_user au ON au.id = ue.user_id
WHERE ue.active = 'true' AND {NOT_SYSTEM}
  AND (ue.year * 100 + ue.month) >= {DATA_FROM.year * 100 + DATA_FROM.month}
GROUP BY ue.year, ue.month, hh.id, hh.name, hh.city, hh.agreement_date, au.id, au.first_name, au.last_name, au.date_joined
"""


def partners_sql(tz: str = TZ) -> str:
    """Every hospital that ever had a target or activity (QuickSight's
    master list, all dates): Existing Partnerships lists them all."""
    return f"""
WITH {ASSIGNED}
SELECT hh.id AS provider_id, hh.name AS hospital, UPPER(TRIM(hh.city)) AS city,
       (hh.agreement_date AT TIME ZONE '{tz}')::date AS agreement_date
FROM provider_site hh
WHERE hh.id IN (
        SELECT ue.provider_id FROM staff_target ue
        JOIN staff_user au ON au.id = ue.user_id
        WHERE ue.active = 'true' AND {NOT_SYSTEM})
   OR hh.id IN (
        SELECT ala.provider_id FROM case_bill ala
        JOIN lending_case aa ON aa.id = ala.application_id
        JOIN assigned asg ON asg.application_id = aa.id
        JOIN staff_user au ON au.id = asg.user_id
        LEFT JOIN payout_event ld ON ld.case_ref = aa.case_ref AND {VALID_DO}
        WHERE {ANCHOR} AND {MEDICAL} AND {NOT_SYSTEM}
          AND ((aa.source_channel_id IS NULL AND aa.status <> 'new') OR ld.id IS NOT NULL))
"""


# ── the snapshot ────────────────────────────────────────────────────────
def _iso(v):
    d = explore._day(v)
    return d.isoformat() if d else None


def collect(tz: str = TZ) -> dict:
    """Everything the three tabs add up, column-wise; days counted from START
    (records before it, from DATA_FROM, have negative days).
      qec       d day, h hospital, b BD
      do        d day, h, b, l lender, a amount, k borrower (anonymous)
      targets   m month, h, b, q / c / g the QEC, DO count and DO amount targets
      partners  h: every hospital Existing Partnerships lists
    h_agreed / b_joined: each hospital's agreement date / each BD login's
    joining date (tenure, and the start month of the 3M average)."""
    t0 = time.time()
    names = explore._Names()
    agreed, joined = {}, {}
    months = explore._Lookup()

    def hosp(r):
        h = names.hospital(r)
        agreed.setdefault(h, _iso(r.get("agreement_date")))
        return h

    def who(r):
        b = names.bd(r)
        joined.setdefault(b, _iso(r.get("date_joined")))
        return hosp(r), b

    qec = {"d": [], "h": [], "b": []}
    for r in explore._run(qec_sql(tz)):
        day = explore._day(r["day"])
        if day is None or day < DATA_FROM:
            continue
        h, b = who(r)
        qec["d"].append((day - START).days); qec["h"].append(h); qec["b"].append(b)

    dos = {"d": [], "h": [], "b": [], "l": [], "a": [], "k": []}
    for r in explore._run(do_sql(tz)):
        day = explore._day(r["day"])
        if day is None or day < DATA_FROM:
            continue
        h, b = who(r)
        dos["d"].append((day - START).days); dos["h"].append(h); dos["b"].append(b)
        dos["l"].append(names.lender(r.get("lender"))); dos["a"].append(round(explore._num(r.get("amount")), 2))
        dos["k"].append(explore._int_or_none(r.get("borrower")))

    tgt = {"m": [], "h": [], "b": [], "q": [], "c": [], "g": []}
    for r in explore._run(target_sql(tz)):
        key = f"{int(float(r['year'])):04d}-{int(float(r['month'])):02d}"
        h, b = who(r)
        tgt["m"].append(months.add(key, key)); tgt["h"].append(h); tgt["b"].append(b)
        tgt["q"].append(explore._num(r.get("qec_t"))); tgt["c"].append(explore._num(r.get("do_t")))
        tgt["g"].append(explore._num(r.get("amt_t")))

    partners = {"h": sorted({hosp(r) for r in explore._run(partners_sql(tz))})}
    lists = names.lists()
    print(f"[WEEKLY] collected in {time.time() - t0:.1f}s: {len(qec['d'])} QEC, {len(dos['d'])} DO, "
          f"{len(tgt['m'])} target rows, {len(partners['h'])} partner hospitals.")
    return {"version": 1, "start": START.isoformat(), "today": periods.today_ist().isoformat(), "tz": tz,
            **lists, "months": months.items,
            "h_agreed": [agreed.get(i) for i in range(len(lists["hospitals"]))],
            "b_joined": [joined.get(i) for i in range(len(lists["bds"]))],
            "qec": qec, "do": dos, "targets": tgt, "partners": partners}


# The three tabs rebuild one after another from the same rows: one
# collection serves them all for a few minutes.
_SHARED_SECONDS = 600
_shared = {}
_shared_lock = threading.Lock()


def _collected() -> dict:
    with _shared_lock:
        hit = _shared.get(TZ)
        if hit and time.time() - hit[0] < _SHARED_SECONDS:
            return hit[1]
        data = collect(TZ)
        _shared[TZ] = (time.time(), data)
        return data


def build_performance() -> dict:
    """Existing Partnerships and BD Tenure wise: everything, with the
    working-day calendar for pro-rating targets."""
    return {**_collected(), "calendar": explore._calendar_json()}


def build_lenders() -> dict:
    """Lender Wise Do & Amount: disbursals only."""
    data = _collected()
    return {k: v for k, v in data.items() if k not in ("qec", "targets", "partners", "months")}


# ── registration ────────────────────────────────────────────────────────
_NOTE = "QuickSight's Weekly Review 2.0 rules, in IST."
explore.DASHBOARDS[HOSPITALS] = {
    "product": "pf", "flag": FLAG, "tab": "Existing Partnerships",
    "title": "Existing Partnerships",
    "summary": "Hospital wise QEC, DO count and DO amount against target, 3M average and LMTD, by hospital tenure.",
    "description": "Hospital wise performance (M1-M6 and M7 onwards): QEC, DO count and DO amount MTD against "
                   "target, the 3M average and LMTD. " + _NOTE,
    "build": build_performance,
}
explore.DASHBOARDS[BDS] = {
    "product": "pf", "flag": FLAG, "tab": "BD Tenure wise",
    "title": "BD Tenure wise",
    "summary": "BD wise QEC, DO count and DO amount against target, 3M average and LMTD, by BD tenure.",
    "description": "BD performance (M0-M2, M3-M5 and M6 onwards): QEC, DO count and DO amount MTD against target, "
                   "the 3M average and LMTD. " + _NOTE,
    "build": build_performance,
}
explore.DASHBOARDS[LENDERS] = {
    "product": "pf", "flag": FLAG, "tab": "Lender Wise Do & Amount",
    "title": "Lender Wise Do & Amount",
    "summary": "Unique DO and DO amount per lender, share of total, vs LMTD and ATS.",
    "description": "Per lender: unique DO count and DO amount MTD, % of total, vs LMTD and ATS. " + _NOTE,
    "build": build_lenders,
}
explore.GROUPS[GROUP] = {
    "title": "Weekly Review 2.0",
    "product": "pf",
    "flag": FLAG,
    "summary": "Hospital, BD and lender wise vs target.",
    "description": "QuickSight's Weekly Review 2.0: hospital wise performance by hospital tenure, BD performance by "
                   "BD tenure, and lender wise DO & amount, against target with the 3M average and LMTD.",
    "tabs": [HOSPITALS, BDS, LENDERS],
}
explore.ALIASES[GROUP] = ("weekly review", "weekly review dashboard", "weekly review 2.0", "weekly dashboard")
explore.ALIASES[HOSPITALS] = ("existing partnerships", "existing partnership dashboard", "hospital wise performance",
                              "hospital tenure dashboard")
explore.ALIASES[BDS] = ("bd tenure wise", "bd tenure dashboard", "bd performance dashboard", "bd tenure")
explore.ALIASES[LENDERS] = ("lender wise do", "lender wise do & amount", "lender wise do and amount",
                            "lender do amount dashboard")
