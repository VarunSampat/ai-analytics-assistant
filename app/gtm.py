"""
GTM Summary (flag GTM_SUMMARY): QuickSight's "GTM Dashboard - Lending" as one
fixed dashboard with a tab per QuickSight sheet (explore.GROUPS), with
QuickSight's names. Every tab adds up the same rows, so they share one stored
snapshot (DATA): opening any tab costs no query.

The rows follow QuickSight's dataset, which is Metabase question 1159 "TARGET
DUMMY" (the user pointed at it on 25 Nov 2026), counted in IST like Weekly
Review 2.0 (QuickSight counts in UTC, so a QEC between midnight and 05:30 IST
can land on the next day here):

  QEC      the first eligibility check of each borrower mobile in each
           calendar month, on an application of the Acme anchor, no
           channel, a medical loan, past counselling, with a BD assignment.
           Applications with no lender row count too, as in question 1159
           (its LEFT JOIN): the hospital had no active lender at QEC time, so
           the application went to none (42 of QuickSight's 1,800 QEC in Nov
           2026). Weekly Review 2.0 leaves them out, as its own QuickSight
           source does.
  QEC RAG  one colour per application from every lender's
           funder_risk_band. Question 1159 says Green wins over Amber;
           QuickSight's exports of 25 Nov 2026 only fit Amber first (Green
           480 / Amber 439 vs 468 / 410 Amber first and 569 / 309 Green
           first, the rest being statuses that changed since), so RAG_ORDER is
           Amber, Green, Red; anything else is Others. An application with no
           lender row is NO_LENDER: part of Others (no lender ever answered),
           never Green / Amber / Red, and the page also counts it on its own
           ("No active lender").
  Patient  the co-borrower's mobile (Unq Patient), as an anonymous number.
  DO       every valid disbursal (Loan Availed / Settled / Disbursed, not
           cancelled or duplicate/test) of a Acme medical loan, any
           channel, on its disbursal date; DO Cnt = disbursals, Unq DO Cnt =
           unique borrower mobiles. DO RAG = payout_event.rules_status.
  Settled  the same disbursals on their settlement date.
  Targets  active monthly targets per hospital and target user (qec,
           disbursal_count, disbursal_gmv); settled targets are 90% of the DO
           ones (QuickSight's Settled Cnt T and Settled Amnt T).
  BD       the user the application is assigned to (latest assignment).
  'System Account' is left out everywhere.

City group (QuickSight's City_Group) puts Amritsar under Delhi; the RH region
(QuickSight's Region_Grouped) folds every non-South region into North; Region
is the admin's region map, as on every dashboard. The page works out
everything else (MTD, LMTD, projections, DRR, zero days): see the GTM
definitions in templates/explore.html.

No personal data leaves the database: borrowers and patients are anonymous
numbers, used only to count unique ones.
"""
import datetime as dt
import re
import time

from app import explore, flags, periods
from app.weekly_review import ANCHOR, ASSIGNED, MEDICAL, NOT_SYSTEM, VALID_DO

FLAG = flags.register("GTM_SUMMARY",
                      "GTM Summary: QuickSight's GTM dashboard (city, hospital, BD, MTD/LMTD, DRR, KRA sheets) "
                      "as one dashboard with tabs")

GROUP = "gtm-summary"
DATA = "gtm-summary-data"                   # the one snapshot every tab reads
START = dt.date(2024, 4, 1)                 # QuickSight's month-on-month charts go back to 2024
TZ = "Asia/Kolkata"
_OFFSETS = {"Asia/Kolkata": "+05:30", "UTC": "+00"}
STATUSES = ["GREEN", "AMBER", "RED", "OTHERS", "NO_LENDER"]
RAG_ORDER = ("AMBER", "GREEN", "RED")       # see the module note
NO_LENDER = "NO_LENDER"                     # a QEC whose application has no lender row
CITY_GROUPS = {"AMRITSAR": "DELHI"}         # QuickSight's City_Group

_DEPARTMENT = explore._DEPARTMENT_SQL
_INVISIBLE = re.compile(r"[​-‏⁠﻿]")
_WHO = """hh.id AS provider_id, hh.name AS hospital, UPPER(TRIM(hh.city)) AS city,
       hh.category AS category, hh.provider_type AS provider_type,
       au.id AS bd_id, TRIM(CONCAT(au.first_name, ' ', au.last_name)) AS bd"""


def _since(tz: str) -> str:
    return f"TIMESTAMPTZ '{START} 00:00:00{_OFFSETS[tz]}'"


def _rag(col: str) -> str:
    whens = " ".join(f"WHEN bool_or(UPPER({col}) = '{s}') THEN '{s}'" for s in RAG_ORDER)
    return f"CASE {whens} ELSE 'OTHERS' END"


def qec_sql(tz: str = TZ) -> str:
    """One row per QEC with the application's RAG (NO_LENDER when it went to
    no lender), lead source, department and an anonymous patient (co-borrower)
    number."""
    return f"""
WITH app_rag AS (
  SELECT application_id, {_rag('funder_risk_band')} AS rag
  FROM case_lender_link
  GROUP BY application_id
),
{ASSIGNED},
first_qec AS (
  SELECT DISTINCT ON (bb.mobile, date_trunc('month', ae.created_at AT TIME ZONE '{tz}'))
         ae.application_id, ae.created_at, COALESCE(r.rag, '{NO_LENDER}') AS rag
  FROM case_precheck ae
  JOIN lending_case aa ON aa.id = ae.application_id
  JOIN client_profile bb ON bb.id = aa.client_id
  LEFT JOIN app_rag r ON r.application_id = aa.id
  JOIN assigned asg ON asg.application_id = aa.id
  JOIN staff_user au ON au.id = asg.user_id
  WHERE {ANCHOR} AND aa.source_channel_id IS NULL AND {MEDICAL}
    AND aa.status NOT IN ('new', 'counselled')
    AND ae.created_at >= {_since(tz)}
  ORDER BY bb.mobile, date_trunc('month', ae.created_at AT TIME ZONE '{tz}'), ae.created_at ASC
)
SELECT (fq.created_at AT TIME ZONE '{tz}')::date AS day, fq.rag AS status,
       ala.lead_source AS lead_source, {_DEPARTMENT} AS department,
       {_WHO},
       CASE WHEN bcb.mobile IS NULL THEN NULL ELSE DENSE_RANK() OVER (ORDER BY bcb.mobile) END AS patient
FROM first_qec fq
JOIN case_bill ala ON ala.application_id = fq.application_id
JOIN provider_site hh ON hh.id = ala.provider_id
JOIN assigned asg ON asg.application_id = fq.application_id
JOIN staff_user au ON au.id = asg.user_id
LEFT JOIN client_cosigner bcb ON bcb.application_id = fq.application_id
WHERE {NOT_SYSTEM}
"""


def do_sql(tz: str = TZ) -> str:
    """One row per valid disbursal: disbursal and settlement day, amount,
    lender, rules_status, lead source, department and an anonymous borrower."""
    return f"""
WITH {ASSIGNED}
SELECT (ld.payout_date AT TIME ZONE '{tz}')::date AS day,
       (ld.settled_on AT TIME ZONE '{tz}')::date AS settled_day,
       ld.payout_amount AS amount, UPPER(TRIM(ld.lender)) AS lender, UPPER(TRIM(ld.rules_status)) AS status,
       ala.lead_source AS lead_source, {_DEPARTMENT} AS department,
       {_WHO},
       CASE WHEN bb.mobile IS NULL THEN NULL ELSE DENSE_RANK() OVER (ORDER BY bb.mobile) END AS borrower
FROM payout_event ld
JOIN lending_case aa ON aa.case_ref = ld.case_ref
JOIN client_profile bb ON bb.id = aa.client_id
JOIN case_bill ala ON ala.application_id = aa.id
JOIN provider_site hh ON hh.id = ala.provider_id
JOIN assigned asg ON asg.application_id = aa.id
JOIN staff_user au ON au.id = asg.user_id
WHERE {ANCHOR} AND {MEDICAL} AND {VALID_DO} AND {NOT_SYSTEM}
  AND (ld.payout_date >= {_since(tz)} OR ld.settled_on >= {_since(tz)})
"""


def target_sql(tz: str = TZ) -> str:
    """Active monthly targets per hospital and target user."""
    return f"""
SELECT ue.year, ue.month,
       {_WHO},
       SUM(CASE WHEN LOWER(ue.type) = 'qec' THEN ue.value ELSE 0 END) AS qec_t,
       SUM(CASE WHEN LOWER(ue.type) = 'disbursal_count' THEN ue.value ELSE 0 END) AS do_t,
       SUM(CASE WHEN LOWER(ue.type) = 'disbursal_gmv' THEN ue.value ELSE 0 END) AS amt_t
FROM staff_target ue
JOIN provider_site hh ON hh.id = ue.provider_id
JOIN staff_user au ON au.id = ue.user_id
WHERE ue.active = 'true' AND {NOT_SYSTEM}
  AND (ue.year * 100 + ue.month) >= {START.year * 100 + START.month}
GROUP BY ue.year, ue.month, hh.id, hh.name, hh.city, hh.category, hh.provider_type,
         au.id, au.first_name, au.last_name
"""


# ── the snapshot ────────────────────────────────────────────────────────
def _clean(v, blank: str) -> str:
    s = " ".join(_INVISIBLE.sub("", str(v or "")).split())
    return s or blank


def collect(tz: str = TZ) -> dict:
    """Everything the tabs add up, column-wise; days counted from START.
      qec      d day, h hospital, b BD, s status (index into statuses, NO_LENDER
               included), p patient, ls lead source, dp department
      do       d disbursal day, sd settlement day (either may be null), h, b, a amount,
               k borrower, s rules_status (Green, Amber, Red or Others), l lender, ls, dp
      targets  m month, h, b, q / c / g the QEC, DO count and DO amount targets
    h_cat / h_type: each hospital's category and type (indexes into cats / types);
    city_cgroup: each city's City_Group (index into cgroups)."""
    t0 = time.time()
    names = explore._Names()
    months, cats, types, leads, depts = (explore._Lookup() for _ in range(5))
    status_ix = {s: i for i, s in enumerate(STATUSES)}
    bre_ix = {s: i for s, i in status_ix.items() if s != NO_LENDER}    # a disbursal always has a lender
    h_cat, h_type = {}, {}

    def hosp(r):
        h = names.hospital(r)
        if h not in h_cat:
            c, t = _clean(r.get("category"), "no category"), _clean(r.get("provider_type"), "no type")
            h_cat[h], h_type[h] = cats.add(c, c), types.add(t, t)
        return h

    def lead(r):
        v = _clean(r.get("lead_source"), "no source captured")
        return leads.add(v.lower(), v)

    def dept(r):
        v = _clean(r.get("department"), "Lead_sourced_from_lender")
        return depts.add(v, v)

    def days(v):
        d = explore._day(v)
        return (d - START).days if d and d >= START else None

    qec = {"d": [], "h": [], "b": [], "s": [], "p": [], "ls": [], "dp": []}
    for r in explore._run(qec_sql(tz)):
        d = days(r["day"])
        if d is None:
            continue
        qec["d"].append(d); qec["h"].append(hosp(r)); qec["b"].append(names.bd(r))
        qec["s"].append(status_ix.get(r.get("status"), 3)); qec["p"].append(explore._int_or_none(r.get("patient")))
        qec["ls"].append(lead(r)); qec["dp"].append(dept(r))

    dos = {"d": [], "sd": [], "h": [], "b": [], "a": [], "k": [], "s": [], "l": [], "ls": [], "dp": []}
    for r in explore._run(do_sql(tz)):
        d, sd = days(r["day"]), days(r.get("settled_day"))
        if d is None and sd is None:
            continue
        dos["d"].append(d); dos["sd"].append(sd); dos["h"].append(hosp(r)); dos["b"].append(names.bd(r))
        dos["a"].append(round(explore._num(r.get("amount")), 2)); dos["k"].append(explore._int_or_none(r.get("borrower")))
        dos["s"].append(bre_ix.get(r.get("status"), 3)); dos["l"].append(names.lender(r.get("lender")))
        dos["ls"].append(lead(r)); dos["dp"].append(dept(r))

    tgt = {"m": [], "h": [], "b": [], "q": [], "c": [], "g": []}
    for r in explore._run(target_sql(tz)):
        q, c, g = explore._num(r.get("qec_t")), explore._num(r.get("do_t")), explore._num(r.get("amt_t"))
        if not (q or c or g):
            continue
        key = f"{int(float(r['year'])):04d}-{int(float(r['month'])):02d}"
        tgt["m"].append(months.add(key, key)); tgt["h"].append(hosp(r)); tgt["b"].append(names.bd(r))
        tgt["q"].append(q); tgt["c"].append(c); tgt["g"].append(g)

    lists = names.lists()
    cgroups = explore._Lookup()
    city_cgroup = [cgroups.add(CITY_GROUPS.get(c, c), CITY_GROUPS.get(c, c)) for c in lists["cities"]]
    n = len(lists["hospitals"])
    print(f"[GTM] collected in {time.time() - t0:.1f}s: {len(qec['d'])} QEC, {len(dos['d'])} DO, "
          f"{len(tgt['m'])} target rows.")
    return {"version": 1, "start": START.isoformat(), "today": periods.today_ist().isoformat(), "tz": tz,
            **lists, "months": months.items, "statuses": STATUSES,
            "cats": cats.items, "types": types.items, "leads": leads.items, "departments": depts.items,
            "h_cat": [h_cat.get(i) for i in range(n)], "h_type": [h_type.get(i) for i in range(n)],
            "cgroups": cgroups.items, "city_cgroup": city_cgroup,
            "qec": qec, "do": dos, "targets": tgt, "calendar": explore._calendar_json()}


def build() -> dict:
    return collect(TZ)


# ── registration ────────────────────────────────────────────────────────
# (slug, tab name as QuickSight's sheet, summary, chat names)
TABS = [
    ("gtm-summary-current", "GTM Summary",
     "Region and city: QEC, unique patients, DO, DO amount and settlements against target, MTD and projected; month on month.",
     ("gtm summary", "gtm summary current month", "gtm summary month on month")),
    ("gtm-summary-report", "GTM Summary Current Report",
     "Region and city: DO count and DO amount against target, MTD, projected and ATS.",
     ("gtm summary current report", "gtm current report")),
    ("gtm-city-wise", "City Wise",
     "City wise QEC, Green and Amber, DO, DO amount and settlements against target.",
     ("gtm city wise", "city wise gtm")),
    ("gtm-city-data", "City Data",
     "One city at a glance: DO amount, settlements, DO by colour and month-on-month trends.",
     ("gtm city data", "city data dashboard")),
    ("gtm-hospital-wise", "Account wise",
     "Hospital wise achievement: QEC, RAG, DO, DO amount and settlements against target.",
     ("hospital wise achievement", "account wise", "gtm account wise", "gtm hospital wise")),
    ("gtm-summit-mom", "Summit & Non Summit MoM",
     "Region, city, Summit / non-Summit and hospital, month on month: QEC, DO, DO amount and ATS.",
     ("summit and non summit summary", "summit non summit dashboard", "summit & non summit")),
    ("gtm-account-mom", "City & Account MoM",
     "City and hospital, month on month: QEC, DO, DO amount and ATS.",
     ("city and account wise", "city & account wise mom", "account wise mom")),
    ("gtm-bd-wise", "BD Wise Performance",
     "BD wise QEC, DO, DO amount, ATS and settlements against target.",
     ("bd wise performance", "gtm bd wise")),
    ("gtm-bd-mtd-lmtd", "BD wise MTD/LMTD",
     "City and BD: QEC, DO, DO amount and settlements, MTD against LMTD.",
     ("bd wise mtd lmtd", "bd wise mtd/lmtd")),
    ("gtm-mtd-lmtd", "MTD/LMTD Growth",
     "Region and city: QEC, unique DO, DO amount and settlements, MTD against LMTD.",
     ("mtd lmtd growth", "mtd/lmtd growth", "growth de growth", "mtd lmtd dashboard")),
    ("gtm-per-bd", "Per BD wise MTD & LMTD",
     "Region and city: BDs with a target and QEC, DO, DO amount and settlements per BD, MTD against LMTD.",
     ("per bd wise", "per bd wise mtd")),
    ("gtm-daily", "Daily QEC & DISB",
     "BD wise QEC and DO each day, and days with none.",
     ("daily qec and disb", "daily qec & disb", "daily qec dashboard")),
    ("gtm-top", "Metric by Dynamic Dimension",
     "The top 10 hospitals, cities or BDs by the measure you pick.",
     ("metric by dynamic dimension", "top 10 hospitals dashboard")),
    ("gtm-drr", "DRR",
     "QEC, DO count, DO amount, settlement count and settled amount: MTD achievement and the daily run rate needed.",
     ("drr dashboard", "drr report", "gtm drr")),
    ("gtm-lead-dept", "Lead source & Department wise QEC",
     "QEC by lead source and by department: yesterday, MTD, share and vs LMTD.",
     ("lead source wise qec", "department wise qec", "lead source dashboard")),
    ("gtm-cl-kra", "CL KRA Metrics",
     "City lead KRA: QEC, Green, DO Green and settlement achievement, and BDs at 80% of their settlement target.",
     ("cl kra", "cl kra metrics", "cl kra dashboard")),
    ("gtm-rh-kra", "RH KRA",
     "Regional head KRA: settlement achievement, non-Summit share, DO amount and cities at 80%.",
     ("rh kra", "rh kra dashboard")),
]

_NOTE = "QuickSight's GTM dashboard rules (Metabase question 1159), in IST."
explore.DASHBOARDS[DATA] = {
    "product": "pf", "flag": FLAG, "hidden": True, "title": "GTM Summary",
    "summary": "The rows every GTM Summary tab adds up.", "description": "GTM Summary data. " + _NOTE,
    "build": build,
}
for _slug, _tab, _summary, _aliases in TABS:
    explore.DASHBOARDS[_slug] = {
        "product": "pf", "flag": FLAG, "tab": _tab, "title": _tab, "data": DATA,
        "summary": _summary, "description": f"{_summary} {_NOTE}", "build": build,
    }
    explore.ALIASES[_slug] = _aliases
explore.GROUPS[GROUP] = {
    "title": "GTM Summary",
    "product": "pf",
    "flag": FLAG,
    "summary": "City, hospital and BD performance, DRR and KRAs.",
    "description": "QuickSight's GTM dashboard: QEC, DO, DO amount and settlements against target by region, city, "
                   "hospital and BD, month on month, MTD vs LMTD, daily run rate, and the CL and RH KRA sheets.",
    "tabs": [t[0] for t in TABS],
}
explore.ALIASES[GROUP] = ("gtm summary dashboard", "gtm dashboard", "go to market dashboard")
