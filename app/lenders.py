"""
The Lenders dashboard (flag LENDER_DASHBOARDS): QuickSight's lender sheets as
fixed dashboards, shown together with the Lender RAG funnel and the PF lender
outcome as one dashboard with a tab each (explore.GROUPS).

The three new tabs follow QuickSight's rules exactly (the user's choice,
23 Nov 2026), from the Metabase cards behind its datasets:

  Lender view        card 1173. Lender rows (case_lender_link,
                     not 'assigned') of FNDB, FNDC, FNDD and FNDA on the day
                     they were created; Green / Amber / Red from the lender
                     profile status, FNDA's from its RT1 offer segment (blue,
                     green or yellow = Green, red = Amber, none and a RED status
                     = Red; any other FNDA row is not counted). Total cases =
                     Green + Amber + Red; Others = every other status. DO on the
                     disbursal date and settlements on the settlement date
                     (payout_event status Loan Availed / Settled / Disbursed,
                     not cancelled or duplicate/test). ATS = DO amount / DO count.
                     No medical-loan filter. Checked against QuickSight's export
                     for 16 to 21 Nov 2026: every number equal.
  Lender onboarding  card 1397. A hospital is onboarded with a lender when it
                     has a loan scheme of that lender. All active hospitals
                     (the user's choice). Region: the admin's map (app/regions.py),
                     applied by the page, so a change shows without a rebuild.
  FNDA view          card 1237. FNDA lender rows since 23 May 2026 by their live
                     status ('Please share more details' failures apart), with
                     FNDA DO and settlements since then.

They differ on purpose from the knowledge cards (QEC once per application and lender, medical loans
only), which the Lender RAG funnel and chat follow; each page says so.
No personal data: hospital, city, lender and amounts only.
"""
import datetime as dt
import time

from app import explore, flags, periods
from app import lender_outcome  # noqa: F401  (the PF lender outcome tab must be registered first)

FLAG = flags.register("LENDER_DASHBOARDS",
                      "Lenders dashboard: QuickSight's lender view, onboarding and FNDA tabs, grouped with "
                      "the Lender RAG funnel and the PF lender outcome")

GROUP = "lenders"
VIEW, ONBOARDING, FNDA = "lender-view", "lender-onboarding", "lender-fnda"
START = explore.HISTORY_START                  # FY26 onwards, like the other lender data
FNDA_START = dt.date(2026, 5, 23)              # card 1237
LENDERS = ["FNDC", "FNDB", "FNDA", "FNDD"]     # card 1173's four lenders
ONBOARDING_LENDERS = ["FNDA", "FNDD", "FNDC", "FNDB"]      # the lender order used on every Lenders tab
RAG = ["GREEN", "AMBER", "RED", "OTHERS"]
VALID_DO = ("ld.status IN ('Loan Availed', 'Settled', 'Disbursed') "
            "AND (ld.ops_status NOT IN ('loan_cancelled', 'duplicate/test') "
            "OR ld.ops_status IS NULL)")

NO_CITY = "NO CITY"          # a hospital with no city (its region is "No city")


def _codes(codes) -> str:
    return ", ".join(f"'{c}'" for c in codes)


def view_sql(start: dt.date = START) -> str:
    """Card 1173: one row per lender row (kind 'rag') and one per valid
    disbursal (kind 'do', with its settlement day), with hospital and city."""
    return f"""
SELECT 'rag' AS kind,
       (alr.created_at AT TIME ZONE 'Asia/Kolkata')::date AS day,
       NULL::date AS settled_day,
       ll.code AS lender,
       CASE
         WHEN ll.code = 'FNDA' THEN
           CASE WHEN LOWER(TRIM(aer.case_ref)) IN ('blue', 'green', 'yellow') THEN 'GREEN'
                WHEN LOWER(TRIM(aer.case_ref)) = 'red' THEN 'AMBER'
                WHEN (aer.case_ref IS NULL OR TRIM(aer.case_ref) = '')
                     AND UPPER(TRIM(alr.funder_risk_band)) = 'RED' THEN 'RED'
                ELSE 'FNDA_OTHER' END
         WHEN alr.funder_risk_band IN ('sanctioned', 'GREEN') THEN 'GREEN'
         WHEN alr.funder_risk_band IN ('new', 'AMBER') THEN 'AMBER'
         WHEN alr.funder_risk_band IN ('rejected', 'RED') THEN 'RED'
         ELSE 'OTHERS'
       END AS stage,
       0::float8 AS amount,
       alr.application_id::text AS application_id,
       hh.id AS provider_id, hh.name AS hospital, UPPER(TRIM(hh.city)) AS provider_city,
       UPPER(TRIM(hh.city)) AS city
FROM case_lender_link alr
JOIN funder ll ON ll.id = alr.funder_id
LEFT JOIN case_bill ala ON ala.application_id = alr.application_id
LEFT JOIN provider_site hh ON hh.id = ala.provider_id
LEFT JOIN ref_partner ut ON ut.code = 'fnda_rt1_offer_type'
LEFT JOIN case_partner_ref aer ON aer.application_id = alr.application_id AND aer.third_party_id = ut.id
WHERE ll.code IN ({_codes(LENDERS)})
  AND alr.status <> 'assigned'
  AND alr.created_at >= TIMESTAMPTZ '{start} 00:00:00+05:30'
UNION ALL
SELECT 'do' AS kind,
       (ld.payout_date AT TIME ZONE 'Asia/Kolkata')::date AS day,
       (ld.settled_on AT TIME ZONE 'Asia/Kolkata')::date AS settled_day,
       UPPER(ld.lender) AS lender,
       'DISBURSED' AS stage,
       ld.payout_amount::float8 AS amount,
       aa.id::text AS application_id,
       hh.id AS provider_id, hh.name AS hospital, UPPER(TRIM(hh.city)) AS provider_city,
       UPPER(TRIM(ld.provider_city)) AS city
FROM payout_event ld
JOIN lending_case aa ON aa.case_ref = ld.case_ref
LEFT JOIN case_bill ala ON ala.application_id = aa.id
LEFT JOIN provider_site hh ON hh.id = ala.provider_id
WHERE {VALID_DO}
  AND UPPER(ld.lender) IN ({_codes(LENDERS)})
  AND (ld.payout_date >= TIMESTAMPTZ '{start} 00:00:00+05:30'
       OR ld.settled_on >= TIMESTAMPTZ '{start} 00:00:00+05:30')
"""


def onboarding_sql() -> str:
    """Card 1397: every active hospital and the lenders it has a loan scheme with."""
    has = ",\n       ".join(f"BOOL_OR(ll.code = '{c}') AS {c.lower()}" for c in ONBOARDING_LENDERS)
    return f"""
SELECT hh.id AS provider_id, hh.name AS hospital, UPPER(TRIM(hh.city)) AS city,
       {has}
FROM provider_site hh
LEFT JOIN plan_template_link lsr ON lsr.object_id = hh.id
LEFT JOIN plan_template ls ON ls.id = lsr.plan_template_id
LEFT JOIN funder ll ON ll.id = ls.funder_id
WHERE hh.active
GROUP BY hh.id, hh.name, hh.city
"""


def fnda_sql(start: dt.date = FNDA_START) -> str:
    """Card 1237: FNDA lender rows by live status, and FNDA disbursals."""
    return f"""
SELECT 'app' AS kind,
       (alr.created_at AT TIME ZONE 'Asia/Kolkata')::date AS day,
       NULL::date AS settled_day,
       CASE WHEN alr.funder_risk_band = 'EXT_FAILURE'
                 AND alr.funder_response::text ILIKE '%Please share more details%' THEN 'EXT_FAILURE_MATCH'
            ELSE alr.live_status END AS status,
       0::float8 AS amount,
       hh.id AS provider_id, hh.name AS hospital, UPPER(TRIM(hh.city)) AS city
FROM case_lender_link alr
JOIN funder ll ON ll.id = alr.funder_id
LEFT JOIN case_bill ala ON ala.application_id = alr.application_id
LEFT JOIN provider_site hh ON hh.id = ala.provider_id
WHERE ll.code = 'FNDA'
  AND alr.status <> 'assigned'
  AND alr.created_at >= TIMESTAMPTZ '{start} 00:00:00+05:30'
UNION ALL
SELECT 'do' AS kind,
       (ld.payout_date AT TIME ZONE 'Asia/Kolkata')::date AS day,
       (ld.settled_on AT TIME ZONE 'Asia/Kolkata')::date AS settled_day,
       NULL AS status,
       ld.payout_amount::float8 AS amount,
       hh.id AS provider_id, hh.name AS hospital, UPPER(TRIM(hh.city)) AS city
FROM payout_event ld
JOIN lending_case aa ON aa.case_ref = ld.case_ref
LEFT JOIN case_bill ala ON ala.application_id = aa.id
LEFT JOIN provider_site hh ON hh.id = ala.provider_id
WHERE {VALID_DO}
  AND UPPER(ld.lender) = 'FNDA'
  AND (ld.payout_date >= TIMESTAMPTZ '{start} 00:00:00+05:30'
       OR ld.settled_on >= TIMESTAMPTZ '{start} 00:00:00+05:30')
"""


# ── building the snapshots ──────────────────────────────────────────────
def _offset(day, start):
    return (day - start).days if day and day >= start else None


def build_view(start: dt.date = START) -> dict:
    """rag: one record per counted lender row (d day, h hospital, rc its own
    city, l lender, s index into RAG); do: one per disbursal (d disbursal day,
    sd settlement day, h, rc, l, a amount). rc: the city QuickSight uses (the
    hospital's for lender rows, payout_event.provider_city for disbursals)."""
    t0 = time.time()
    names = explore._Names()
    for code in LENDERS:
        names.lender(code)
    rag = {"d": [], "h": [], "rc": [], "l": [], "s": [], "p": []}
    apps = explore._Lookup()            # p: the application, so a total counts it once across lenders
    dos = {"d": [], "sd": [], "h": [], "rc": [], "l": [], "a": []}
    stage_ix = {s: i for i, s in enumerate(RAG)}
    for r in explore._run(view_sql(start)):
        hosp = names.hospital({**r, "city": r.get("provider_city")})
        city = names.city({"city": r.get("city")})
        if r["kind"] == "rag":
            day = explore._day(r["day"])
            if r["stage"] not in stage_ix or _offset(day, start) is None:
                continue                                    # FNDA rows with no RT1 outcome are not counted
            rag["d"].append(_offset(day, start)); rag["h"].append(hosp); rag["rc"].append(city)
            rag["p"].append(apps.add(r.get("application_id"), None))
            rag["l"].append(names.lender(r["lender"])); rag["s"].append(stage_ix[r["stage"]])
        else:
            d, sd = _offset(explore._day(r["day"]), start), _offset(explore._day(r.get("settled_day")), start)
            if d is None and sd is None:
                continue
            dos["d"].append(d); dos["sd"].append(sd); dos["h"].append(hosp); dos["rc"].append(city)
            dos["l"].append(names.lender(r["lender"])); dos["a"].append(round(explore._num(r.get("amount")), 2))
    print(f"[LENDERS] lender-view built in {time.time() - t0:.1f}s: {len(rag['d'])} lender rows, {len(dos['d'])} disbursals.")
    return {"version": 1, "start": start.isoformat(), "today": periods.today_ist().isoformat(),
            **names.lists(), "statuses": RAG, "rag": rag, "do": dos}


def build_onboarding() -> dict:
    """hosp: one record per active hospital (h), with l = a bit per lender of
    ONBOARDING_LENDERS it has a loan scheme with. No dates."""
    t0 = time.time()
    names = explore._Names()
    hosp = {"h": [], "l": []}
    for r in explore._run(onboarding_sql()):
        h = names.hospital({**r, "city": r.get("city") or NO_CITY})
        bits = 0
        for i, code in enumerate(ONBOARDING_LENDERS):
            if str(r.get(code.lower())).lower() in ("true", "t", "1"):
                bits |= 1 << i
        hosp["h"].append(h); hosp["l"].append(bits)
    lists = names.lists()
    lists["lenders"] = ONBOARDING_LENDERS
    today = periods.today_ist().isoformat()
    print(f"[LENDERS] lender-onboarding built in {time.time() - t0:.1f}s: {len(hosp['h'])} hospitals.")
    return {"version": 1, "start": today, "today": today, "no_dates": True,
            **lists, "hosp": hosp}


def _status_name(s) -> str:
    s = (s or "").replace("_", " ").strip()
    return (s[:1].upper() + s[1:].lower()) if s else "No status"


def build_fnda(start: dt.date = FNDA_START) -> dict:
    """rows: one per FNDA lender row (d, h, s = index into statuses); do: one
    per FNDA disbursal (d, sd, h, a). top: the five most common statuses."""
    t0 = time.time()
    names = explore._Names()
    statuses = explore._Lookup()
    rows = {"d": [], "h": [], "s": []}
    dos = {"d": [], "sd": [], "h": [], "a": []}
    for r in explore._run(fnda_sql(start)):
        hosp = names.hospital(r)
        if r["kind"] == "app":
            d = _offset(explore._day(r["day"]), start)
            if d is None:
                continue
            name = _status_name(r.get("status"))
            rows["d"].append(d); rows["h"].append(hosp); rows["s"].append(statuses.add(name, name))
        else:
            d, sd = _offset(explore._day(r["day"]), start), _offset(explore._day(r.get("settled_day")), start)
            if d is None and sd is None:
                continue
            dos["d"].append(d); dos["sd"].append(sd); dos["h"].append(hosp)
            dos["a"].append(round(explore._num(r.get("amount")), 2))
    counts = [0] * len(statuses.items)
    for s in rows["s"]:
        counts[s] += 1
    top = sorted(range(len(counts)), key=lambda i: -counts[i])[:5]
    print(f"[LENDERS] lender-fnda built in {time.time() - t0:.1f}s: {len(rows['d'])} FNDA rows, {len(dos['d'])} disbursals.")
    return {"version": 1, "start": start.isoformat(), "today": periods.today_ist().isoformat(),
            **names.lists(), "statuses": statuses.items, "top": top, "rows": rows, "do": dos}


# ── registration ────────────────────────────────────────────────────────
explore.DASHBOARDS[VIEW] = {
    "product": "pf", "flag": FLAG, "tab": "Lender view",
    "title": "Lender view",
    "summary": "Cases, RAG, DO, ATS and settlements per lender (QuickSight's Lender View).",
    "description": "Per lender: total cases, Green / Amber / Red / Others, DO, ATS and settlements, "
                   "with QuickSight's rules (Lender View).",
    "build": build_view,
}
explore.DASHBOARDS[ONBOARDING] = {
    "product": "pf", "flag": FLAG, "tab": "Lender onboarding",
    "title": "Lender onboarding",
    "summary": "Which hospitals each lender is live at.",
    "description": "Hospital vs lender: which active hospitals have a loan scheme with each lender, by region and city.",
    "build": build_onboarding,
}
explore.DASHBOARDS[FNDA] = {
    "product": "pf", "flag": FLAG, "tab": "FNDA view",
    "title": "FNDA view",
    "summary": "FNDA (Alpha) applications by live status, with DO and settlements.",
    "description": "FNDA (Alpha Finance) lender rows since 23 May 2026 by live status, with DO and settlements by hospital.",
    "build": build_fnda,
}
explore.DASHBOARDS["lender-funnel"]["tab"] = "Lender RAG funnel"
explore.DASHBOARDS[lender_outcome.SLUG]["tab"] = "Lender outcome"
explore.DASHBOARDS[lender_outcome.SLUG]["summary"] = "Per lender: sent, approved, bank statement, rejected, disbursed."
explore.GROUPS[GROUP] = {
    "title": "Lenders",
    "product": "pf",
    "flag": FLAG,
    "summary": "Lender wise RAG, DO and settlements.",
    "description": "Everything per lender in one place: QuickSight's lender view, onboarding and FNDA sheets, "
                   "the Lender RAG funnel and the PF lender outcome.",
    "tabs": [VIEW, ONBOARDING, FNDA, "lender-funnel", "pf-lender-outcome"],
}
explore.ALIASES[GROUP] = ("lenders dashboard", "lender dashboards", "all lender dashboards", "lenders group")
explore.ALIASES[VIEW] = ("lender view", "lender view dashboard", "lender performance dashboard")
explore.ALIASES[ONBOARDING] = ("lender onboarding", "onboarding dashboard", "hospital vs lender",
                               "hospital lender dashboard", "lender coverage")
explore.ALIASES[FNDA] = ("fnda view", "fnda dashboard", "alpha dashboard", "afl dashboard", "lender view fnda")
explore.ALIASES[lender_outcome.SLUG] = ("lender outcome", "lender outcome dashboard", "approval rate dashboard",
                                        "lender approval dashboard")
