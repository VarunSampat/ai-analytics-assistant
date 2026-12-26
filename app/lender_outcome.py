"""
Patient Financing lender outcome: for every medical-loan application, what
each lender (FNDA, FNDC, FNDB, FNDD) did with it: sent, approved, needed a
bank statement, rejected, statement submitted, disbursed.

Source: Metabase card 1396 ("pf_lender_outcome_v6", Preetham's v8 SQL of
2 Nov 2026). The user chose to use it as chat knowledge only (no dashboard),
with the knowledge cards winning where its rules differ (23 Nov 2026):
  - medical loans only ('medical loan base conditions'), where v8 takes
    every product;
  - a disbursal is valid by 'disbursal and settlement validity' only; v8 also
    counts ops_status = 'disbursed' with a UTR and a settlement
    date, which no other number in the app does;
  - no personal data: v8's names, mobile, PAN, date of birth, address, email,
    income and employment columns are not read at all.
Everything else is v8's rule, lender by lender: FNDA from its RT1 webhook
segments (policy from 3 Sep 2026), FNDC / FNDB / FNDD from the lender row's
profile status, bank statements from the lender-row history and the FNDA AA
and Bravo webhooks.

It runs as a hidden snapshot (no page, not listed), refreshed hourly like the
fixed dashboards, so chat can answer "Bravo approval rate last month" at once.
It reads event_webhook, which the AI may never query, so this fixed,
reviewed SQL runs outside the SQL guard, as the DRR bulletin does.
"""
import datetime as dt
import re
import time

from app import explore, periods

SLUG = "pf-lender-outcome"
START = dt.date(2025, 9, 1)
LENDERS = ["FNDA", "FNDC", "FNDB", "FNDD"]
FNDA_POLICY_FROM = "2026-09-03"          # AFL policy change: FNDA rows before it are not counted
# One bit per step, per lender (the snapshot carries the list).
STEPS = ["sent", "approved", "needs_statement", "rejected", "statement_requested",
         "statement_submitted", "disbursed"]
BIT = {s: 1 << i for i, s in enumerate(STEPS)}

# Borrower and patient tables / columns that must never be in this query
# (personal data). The BD's name is an employee's, from staff_user.
PERSONAL = re.compile(r"\b(client_profile|client_cosigner|client_employment|postal_address|"
                      r"mobile|pan_number|date_of_birth|email|monthly_income|patient_name)\b", re.I)


def outcome_sql(start: dt.date = START) -> str:
    base = explore.BASE
    valid = explore.VALID_DO
    def bits(lender: str) -> str:
        lo = lender.lower()
        parts = [
            f"(CASE WHEN COALESCE(lf.{lo}_is_sent, 0) = 1 THEN {BIT['sent']} ELSE 0 END)",
            f"(CASE WHEN COALESCE(lf.{lo}_is_approved, 0) = 1 THEN {BIT['approved']} ELSE 0 END)",
            f"(CASE WHEN COALESCE(lf.{lo}_requires_statement, 0) = 1 THEN {BIT['needs_statement']} ELSE 0 END)",
            f"(CASE WHEN COALESCE(lf.{lo}_is_rejected, 0) = 1 THEN {BIT['rejected']} ELSE 0 END)",
            f"(CASE WHEN COALESCE(disb.{lo}_is_disbursed, 0) = 1 THEN {BIT['disbursed']} ELSE 0 END)",
        ]
        if lender != "FNDC":       # FNDC has no bank-statement step
            parts += [f"(CASE WHEN COALESCE(st.{lo}_statement_requested, 0) = 1 THEN {BIT['statement_requested']} ELSE 0 END)",
                      f"(CASE WHEN COALESCE(st.{lo}_statement_submitted, 0) = 1 THEN {BIT['statement_submitted']} ELSE 0 END)"]
        return " + ".join(parts)

    return f"""
WITH
lenders AS (
    SELECT id, code FROM funder WHERE code IN ('FNDA', 'FNDC', 'FNDB', 'FNDD')
),
apps AS (
    SELECT aa.id AS application_id, aa.case_ref, aa.created_at, ala.provider_id
    FROM lending_case aa
    JOIN case_bill ala ON ala.application_id = aa.id
    WHERE {base}
      AND aa.created_at >= TIMESTAMPTZ '{start} 00:00+05:30'
),
alr_all AS (
    SELECT alr.application_id, alr.funder_id, l.code, alr.created_at, alr.live_status, alr.reason,
           alr.funder_risk_band, alr.approved_limit, alr.funder_response, alr.status, alr.funder_case_ref
    FROM case_lender_link alr
    JOIN lenders l ON l.id = alr.funder_id
    WHERE alr.application_id IN (SELECT application_id FROM apps)
),
alr_latest AS (
    SELECT DISTINCT ON (application_id, funder_id) *
    FROM alr_all
    ORDER BY application_id, funder_id, created_at DESC
),
wh AS (
    SELECT w.service, w.created_at,
           w.data->>'Activity_ID'                               AS activity_id,
           w.data->>'segments'                                  AS segments,
           w.data->'offer'->'Personal Loan'->>'offer_eligibile' AS offer_eligible,
           NULLIF(w.data->'offer'->'Personal Loan'->>'loan_amount', '')::numeric AS loan_amount,
           w.data->>'reference_id'                              AS reference_id,
           w.data->>'status'                                    AS aa_status,
           w.data->>'customerRefId'                             AS customer_ref_id,
           w.data->>'customerStatus'                            AS customer_status,
           w.data->>'customerSubStatus'                         AS customer_sub_status
    FROM event_webhook w
    WHERE w.service IN ('FNDA_RT1_OFFER', 'FNDA_AA')
       OR (w.service = 'FNDB' AND w.created_at >= TIMESTAMPTZ '{start} 00:00+05:30')
),
fnda_rows AS (
    SELECT * FROM alr_latest
    WHERE code = 'FNDA' AND created_at >= TIMESTAMPTZ '{FNDA_POLICY_FROM} 00:00+05:30'
),
fnda_rt1 AS (
    SELECT DISTINCT ON (activity_id) activity_id, segments, offer_eligible, loan_amount
    FROM wh
    WHERE service = 'FNDA_RT1_OFFER' AND activity_id IN (SELECT funder_case_ref FROM fnda_rows)
    ORDER BY activity_id, created_at DESC
),
lender_flags AS (
    SELECT x.application_id,
        MAX(x.fnda_sent)                    AS fnda_is_sent,
        MAX(x.fnda_sent * x.fnda_red)       AS fnda_requires_statement,
        MAX(x.fnda_sent * x.fnda_approved)  AS fnda_is_approved,
        MAX(x.fnda_sent * x.fnda_rejected)  AS fnda_is_rejected,
        MAX(CASE WHEN x.code = 'FNDC' THEN
            CASE WHEN TRIM(x.reason) IN ('patient relation not found', 'fathers name required', 'residence type required') THEN 0
                 WHEN x.lps IN ('RED', 'AMBER', 'GREEN', 'EXT_FAILURE', 'SANCTIONED', 'REJECTED', 'NEW', 'FAILURE', 'APPROVED', 'PENDING') THEN 1
                 WHEN UPPER(TRIM(x.reason)) IN ('DUPLICATE APPLICATION', 'DUPLICATE_APPLICATION') THEN 1
                 WHEN x.funder_response IS NOT NULL AND TRIM(x.funder_response::text) NOT IN ('', '{{}}', '[]', 'null') THEN 1
                 ELSE 0 END END)            AS fndc_is_sent,
        MAX(CASE WHEN x.code = 'FNDC' THEN
            CASE WHEN x.lps IN ('APPROVED', 'SANCTIONED', 'GREEN') OR COALESCE(x.approved_limit, 0) > 0 THEN 1 ELSE 0 END END) AS fndc_is_approved,
        MAX(CASE WHEN x.code = 'FNDC' THEN CASE WHEN x.lps = 'AMBER' THEN 1 ELSE 0 END END) AS fndc_requires_statement,
        MAX(CASE WHEN x.code = 'FNDC' THEN
            CASE WHEN x.lps IN ('REJECTED', 'REJECT', 'RED')
                  AND COALESCE(TRIM(x.reason), '') NOT IN ('patient relation not found', 'fathers name required', 'residence type required')
                 THEN 1 ELSE 0 END END)      AS fndc_is_rejected,
        MAX(CASE WHEN x.code = 'FNDB' THEN
            CASE WHEN x.lps IN ('RED', 'AMBER', 'GREEN', 'APPROVED', 'REJECTED', 'PENDING', 'IN_PROGRESS', 'NA',
                                'EXT_FAILURE', 'FAILURE', 'FAILED') THEN 1 ELSE 0 END END) AS fndb_is_sent,
        MAX(CASE WHEN x.code = 'FNDB' THEN CASE WHEN x.lps IN ('APPROVED', 'SANCTIONED', 'GREEN') THEN 1 ELSE 0 END END) AS fndb_is_approved,
        MAX(CASE WHEN x.code = 'FNDB' THEN CASE WHEN x.lps = 'AMBER' THEN 1 ELSE 0 END END) AS fndb_requires_statement,
        MAX(CASE WHEN x.code = 'FNDB' THEN CASE WHEN x.lps IN ('REJECTED', 'REJECT', 'RED') THEN 1 ELSE 0 END END) AS fndb_is_rejected,
        MAX(CASE WHEN x.code = 'FNDD' THEN
            CASE WHEN x.lps IN ('RED', 'AMBER', 'GREEN', 'EXT_FAILURE', 'REJECT', 'FAILURE')
                   OR (x.funder_response IS NOT NULL AND x.funder_response::text <> '{{}}') THEN 1 ELSE 0 END END) AS fndd_is_sent,
        MAX(CASE WHEN x.code = 'FNDD' THEN
            CASE WHEN x.lps IN ('APPROVED', 'SANCTIONED', 'GREEN') AND x.status <> 'f' THEN 1 ELSE 0 END END) AS fndd_is_approved,
        MAX(CASE WHEN x.code = 'FNDD' THEN CASE WHEN x.lps = 'AMBER' AND x.status <> 'f' THEN 1 ELSE 0 END END) AS fndd_requires_statement,
        MAX(CASE WHEN x.code = 'FNDD' THEN CASE WHEN x.lps IN ('RED', 'REJECT') THEN 1 ELSE 0 END END) AS fndd_is_rejected
    FROM (
        SELECT l.application_id, l.code, l.reason, l.funder_response, l.approved_limit, l.status,
               UPPER(TRIM(l.funder_risk_band)) AS lps,
               CASE WHEN p.application_id IS NULL THEN NULL
                    WHEN l.live_status NOT IN ('eligibility_done', 'assigned')
                     AND COALESCE(l.reason, '') <> 'Not Eligible for loan, low credit score'
                     AND COALESCE(l.funder_risk_band, '') <> 'EXT_FAILURE' THEN 1 ELSE 0 END AS fnda_sent,
               CASE WHEN LOWER(r.segments) = 'red' THEN 1 ELSE 0 END AS fnda_red,
               CASE WHEN LOWER(r.segments) IN ('green', 'yellow', 'blue') AND UPPER(COALESCE(r.offer_eligible, '')) = 'YES'
                     AND r.loan_amount > 0 THEN 1 ELSE 0 END AS fnda_approved,
               CASE WHEN r.segments IS NULL OR LOWER(r.segments) = 'red' OR UPPER(COALESCE(r.offer_eligible, '')) <> 'YES'
                      OR l.reason = 'Declined due to Internal Policy' THEN 1 ELSE 0 END AS fnda_rejected
        FROM alr_latest l
        LEFT JOIN fnda_rows p ON p.application_id = l.application_id AND p.funder_id = l.funder_id
        LEFT JOIN fnda_rt1 r  ON r.activity_id = p.funder_case_ref
    ) x
    GROUP BY x.application_id
),
disbursal_lender AS (
    SELECT ld.case_ref, UPPER(TRIM(ld.lender)) AS lender, SUM(ld.payout_amount) AS payout_amount
    FROM payout_event ld
    WHERE ld.case_ref IN (SELECT case_ref FROM apps) AND {valid}
    GROUP BY 1, 2
),
disbursal_summary AS (
    SELECT case_ref,
        MAX(CASE WHEN lender = 'FNDA' THEN 1 ELSE 0 END) AS fnda_is_disbursed,
        MAX(CASE WHEN lender = 'FNDC' THEN 1 ELSE 0 END) AS fndc_is_disbursed,
        MAX(CASE WHEN lender = 'FNDB' THEN 1 ELSE 0 END) AS fndb_is_disbursed,
        MAX(CASE WHEN lender = 'FNDD' THEN 1 ELSE 0 END) AS fndd_is_disbursed,
        COALESCE(SUM(payout_amount) FILTER (WHERE lender = 'FNDA'), 0) AS fnda_amount,
        COALESCE(SUM(payout_amount) FILTER (WHERE lender = 'FNDC'), 0) AS fndc_amount,
        COALESCE(SUM(payout_amount) FILTER (WHERE lender = 'FNDB'), 0) AS fndb_amount,
        COALESCE(SUM(payout_amount) FILTER (WHERE lender = 'FNDD'), 0) AS fndd_amount
    FROM disbursal_lender
    GROUP BY case_ref
),
stmt_history AS (
    SELECT h.application_id, l.code AS lender, h.history_date, h.history_id, h.live_status,
           LAG(h.live_status) OVER (PARTITION BY h.id ORDER BY h.history_date, h.history_id) AS prev_live_status,
           MIN(h.history_date) FILTER (WHERE h.live_status = 'bank_statement_pending')
               OVER (PARTITION BY h.application_id, l.code) AS requested_at,
           CASE WHEN h.live_status IS NULL
                  OR UPPER(h.live_status) IN ('NEED_BANK_STATEMENT', 'BANK_STATEMENT_PENDING', 'ELIGIBILITY_DONE', 'RESET', 'ASSIGNED') THEN 5
                WHEN UPPER(h.live_status) IN ('UNDER_REVIEW', 'OFFER_PENDING', 'PENDING_RT1_OFFER') THEN 4
                WHEN UPPER(h.live_status) IN ('SUSPENDED', 'BS_SUSPENDED', 'DROPPED') THEN 3
                WHEN UPPER(h.live_status) IN ('REJECTED', 'BLOCKED') THEN 2
                ELSE 1 END AS status_rank
    FROM case_lender_link_history h
    JOIN lenders l ON l.id = h.funder_id AND l.code IN ('FNDA', 'FNDB', 'FNDD')
    WHERE h.application_id IN (SELECT application_id FROM apps)
      AND h.history_date >= TIMESTAMPTZ '{start} 00:00+05:30'
      AND (l.code <> 'FNDA' OR h.created_at >= TIMESTAMPTZ '{FNDA_POLICY_FROM} 00:00+05:30')
),
stmt_history_summary AS (
    SELECT application_id, lender,
        CASE WHEN MIN(status_rank) FILTER (WHERE history_date >= requested_at) <= 3 THEN 1
             WHEN (ARRAY_AGG(live_status ORDER BY history_date, history_id)
                      FILTER (WHERE prev_live_status = 'bank_statement_pending'
                                AND live_status IS DISTINCT FROM 'bank_statement_pending'))[1]
                  NOT IN ('eligibility_done', 'reset') THEN 1
             ELSE 0 END AS submitted
    FROM stmt_history
    WHERE requested_at IS NOT NULL
    GROUP BY application_id, lender
),
fnda_aa AS (
    SELECT p.application_id, COUNT(*) AS aa_fetches
    FROM wh JOIN fnda_rows p ON p.funder_case_ref = wh.reference_id
    WHERE wh.service = 'FNDA_AA' AND wh.aa_status = 'completed'
    GROUP BY p.application_id
),
fndb_refs AS (
    SELECT DISTINCT application_id, funder_case_ref FROM alr_all
    WHERE code = 'FNDB' AND funder_case_ref IS NOT NULL
),
fndb_webhooks AS (
    SELECT f.application_id, wh.created_at, wh.customer_status, wh.customer_sub_status,
           LAG(wh.customer_sub_status) OVER (PARTITION BY f.application_id ORDER BY wh.created_at) AS prev_sub_status
    FROM wh JOIN fndb_refs f ON f.funder_case_ref = wh.customer_ref_id
    WHERE wh.service = 'FNDB'
),
fndb_stmt_webhook AS (
    SELECT w.application_id,
        COUNT(*) FILTER (WHERE w.customer_sub_status = 'BANK_STATEMENT_FAILED'
                           AND w.prev_sub_status IS DISTINCT FROM 'BANK_STATEMENT_FAILED') AS failed_uploads,
        BOOL_OR(w.customer_status IN ('UNDER_REVIEW', 'KYC_PENDING', 'KYC_SUSPENDED', 'APPROVED',
                                      'READY_TO_DISBURSE', 'LOAN_TAKEN', 'REJECTED', 'BLOCKED')) AS processed
    FROM fndb_webhooks w
    JOIN (SELECT application_id, MIN(created_at) AS requested_at
          FROM fndb_webhooks WHERE customer_status = 'NEED_BANK_STATEMENT' GROUP BY application_id) r
      ON r.application_id = w.application_id AND w.created_at >= r.requested_at
    GROUP BY w.application_id
),
stmt_per_lender AS (
    SELECT application_id, 'FNDA' AS lender,
           CASE WHEN aa.aa_fetches > 0 OR hs.submitted = 1 THEN 1 ELSE 0 END AS submitted
    FROM (SELECT * FROM stmt_history_summary WHERE lender = 'FNDA') hs
    FULL JOIN fnda_aa aa USING (application_id)
    UNION ALL
    SELECT application_id, 'FNDB',
           CASE WHEN fw.application_id IS NOT NULL
                THEN CASE WHEN fw.processed OR fw.failed_uploads > 0 THEN 1 ELSE 0 END
                ELSE hs.submitted END
    FROM fndb_stmt_webhook fw
    FULL JOIN (SELECT * FROM stmt_history_summary WHERE lender = 'FNDB') hs USING (application_id)
    UNION ALL
    SELECT application_id, 'FNDD', submitted FROM stmt_history_summary WHERE lender = 'FNDD'
),
stmt_summary AS (
    SELECT application_id,
        MAX(1)         FILTER (WHERE lender = 'FNDA') AS fnda_statement_requested,
        MAX(submitted) FILTER (WHERE lender = 'FNDA') AS fnda_statement_submitted,
        MAX(1)         FILTER (WHERE lender = 'FNDB') AS fndb_statement_requested,
        MAX(submitted) FILTER (WHERE lender = 'FNDB') AS fndb_statement_submitted,
        MAX(1)         FILTER (WHERE lender = 'FNDD') AS fndd_statement_requested,
        MAX(submitted) FILTER (WHERE lender = 'FNDD') AS fndd_statement_submitted
    FROM stmt_per_lender
    GROUP BY application_id
),
bd AS (
    SELECT DISTINCT ON (aas.application_id) aas.application_id, au.id AS bd_id,
           TRIM(CONCAT(au.first_name, ' ', au.last_name)) AS bd
    FROM case_owner aas
    JOIN apps ON apps.application_id = aas.application_id
    JOIN staff_user au ON au.id = aas.user_id
    ORDER BY aas.application_id, aas.created_at DESC
)
SELECT (apps.created_at AT TIME ZONE 'Asia/Kolkata')::date AS day,
       hh.id AS provider_id, hh.name AS hospital, UPPER(TRIM(hh.city)) AS city,
       bd.bd_id, bd.bd,
       {bits('FNDA')} AS fnda,
       {bits('FNDC')} AS fndc,
       {bits('FNDB')} AS fndb,
       {bits('FNDD')} AS fndd,
       COALESCE(disb.fnda_amount, 0) AS fnda_amount, COALESCE(disb.fndc_amount, 0) AS fndc_amount,
       COALESCE(disb.fndb_amount, 0) AS fndb_amount, COALESCE(disb.fndd_amount, 0) AS fndd_amount
FROM apps
LEFT JOIN provider_site hh ON hh.id = apps.provider_id
LEFT JOIN bd ON bd.application_id = apps.application_id
LEFT JOIN lender_flags lf ON lf.application_id = apps.application_id
LEFT JOIN disbursal_summary disb ON disb.case_ref = apps.case_ref
LEFT JOIN stmt_summary st ON st.application_id = apps.application_id
"""


def _run_trusted(sql: str) -> list:
    """Fixed, reviewed SQL that reads tables the AI may not (event_webhook):
    straight to Metabase, like the DRR bulletin. Still one read-only SELECT."""
    s = sql.strip()
    if ";" in s or not re.match(r"^(WITH|SELECT)\b", s, re.I) or PERSONAL.search(s):
        raise RuntimeError("lender outcome query is not a single read-only SELECT without personal data")
    result = explore.DEPS.run_query(s, timeout=240)
    if "error" in result:
        raise RuntimeError(str(result["error"])[:300])
    return result["rows"]


def build(start: dt.date = START) -> dict:
    """One record per application, column-wise: d = created day (from start),
    h = hospital, b = BD, l = one list of step bits per lender (LENDERS
    order), a = the disbursed amounts per lender."""
    t0 = time.time()
    names = explore._Names()
    apps = {"d": [], "h": [], "b": [], "l": [], "a": []}
    for r in _run_trusted(outcome_sql(start)):
        day = explore._day(r["day"])
        if day is None or day < start:
            continue
        apps["d"].append((day - start).days)
        apps["h"].append(names.hospital(r))
        apps["b"].append(names.bd(r))
        apps["l"].append([int(float(r.get(x.lower()) or 0)) for x in LENDERS])
        apps["a"].append([round(explore._num(r.get(f"{x.lower()}_amount")), 2) for x in LENDERS])
    print(f"[OUTCOME] lender outcome built in {time.time() - t0:.1f}s: {len(apps['d'])} applications.")
    return {"version": 1, "start": start.isoformat(), "today": periods.today_ist().isoformat(),
            **names.lists(), "lender_codes": LENDERS, "steps": STEPS, "apps": apps}


explore.DASHBOARDS[SLUG] = {
    "title": "PF lender outcome",
    "description": "Per lender: sent, approved, needs a bank statement, rejected, statement submitted, disbursed.",
    "build": build,
    "hidden": True,                 # chat data only: no page, not listed
    "product": "pf",
}
