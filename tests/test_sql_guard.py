"""The SQL guard (app/sql_guard.py).

MUST_PASS is what the agent is taught to write (the prompt's own skeletons,
read live from the instructions) and what the fixed dashboards run. If one
of these starts failing, a real answer would start failing in production.
MUST_FAIL is every bypass found in the security review, and more.
"""
import datetime as dt

import pytest

from app import explore
from app.prompt import _INSTRUCTIONS_TEMPLATE
from app.sql_guard import _validate_sql


def _between(text, start, end):
    return text.split(start, 1)[1].split(end, 1)[0].strip()


UNIQUE_QEC_SKELETON = _between(_INSTRUCTIONS_TEMPLATE, "Required pattern (default count):",
                               'For "unique QEC"')

BASE = ("aa.tenant_id = '3f2c9a71-5b8e-4d2a-9c61-7e0b4a2d1f58' AND aa.source_channel_id IS NULL "
        "AND aa.case_purpose = 'medical_loan'")
VALID = ("ld.status IN ('Loan Availed','Settled','Disbursed') AND (ld.ops_status NOT IN "
         "('loan_cancelled','duplicate/test') OR ld.ops_status IS NULL)")

START = dt.date(2026, 4, 1)
MUST_PASS = {
    "skeleton: unique qec": UNIQUE_QEC_SKELETON,
    "fixed: qec": explore._qec_sql(START),
    "fixed: disbursal": explore._do_sql(START),
    "fixed: targets": explore._target_sql(START),
    "fixed: lender qec": explore._lender_qec_sql(START),
    "fixed: lender disbursal": explore._lender_do_sql(START),
    "simple count": "SELECT COUNT(*) FROM payout_event",
    "monthly trend": f"""SELECT DATE_TRUNC('month', ld.payout_date) AS month,
        COUNT(DISTINCT ld.mobile::bigint) AS disbursals, SUM(ld.payout_amount) AS gmv
        FROM payout_event ld JOIN lending_case aa ON aa.case_ref = ld.case_ref
        WHERE {BASE} AND {VALID} GROUP BY 1 ORDER BY 1""",
    "disbursement export": f"""SELECT DISTINCT ON (ld.id)
        (bb.first_name || ' ' || COALESCE(bb.last_name,'')) AS name, ld.created_at,
        ld.payout_date AS disbursement_date,
        COALESCE(NULLIF(TRIM(au.first_name || ' ' || COALESCE(au.last_name,'')),''), ld.owner_username) AS bd_name,
        hh.name AS provider_name, UPPER(hh.city) AS city, bb.mobile AS associated_borrower_phone,
        bb.date_of_birth AS associated_borrower_dob,
        COALESCE(NULLIF(TRIM(bc.first_name || ' ' || COALESCE(bc.last_name,'')),''), ala.patient_name) AS patient_name,
        ala.disease_type, ld.payout_amount AS gross_loan_amount,
        ROUND(ld.payout_amount::numeric / NULLIF(split_part(ld.plan_display_name,'/',1)::int,0)
          * (split_part(ld.plan_display_name,'/',1)::int - split_part(ld.plan_display_name,'/',2)::int), 2) AS net_amount,
        'Medical Loan' AS loan_type, ld.settled_on, ld.utr_number, ld.plan_display_name AS scheme
        FROM payout_event ld
        LEFT JOIN lending_case aa ON aa.case_ref = ld.case_ref
        LEFT JOIN client_profile bb ON bb.id = aa.client_id
        LEFT JOIN case_bill ala ON ala.application_id = aa.id
        LEFT JOIN provider_site hh ON hh.id = ala.provider_id
        LEFT JOIN client_cosigner bc ON bc.application_id = aa.id
        LEFT JOIN staff_user au ON au.username = ld.owner_username
        WHERE {BASE} AND {VALID} AND ld.payout_date >= '2026-06-01' AND ld.payout_date < '2026-07-01'
        ORDER BY ld.id, bc.created_at DESC NULLS LAST""",
    "region case": f"""SELECT CASE
          WHEN hh.city ILIKE '%mumbai%' OR hh.city ILIKE '%pune%' THEN 'North'
          WHEN hh.city ILIKE '%bangalore%' OR hh.city ILIKE '%bengaluru%' THEN 'South'
          ELSE 'Other' END AS region, COUNT(*) AS disbursals
        FROM payout_event ld JOIN lending_case aa ON aa.case_ref = ld.case_ref
        LEFT JOIN case_bill ala ON ala.application_id = aa.id
        LEFT JOIN provider_site hh ON hh.id = ala.provider_id
        WHERE NOT (hh.city ILIKE '%kochi%') AND {BASE} AND {VALID} GROUP BY 1""",
    "target vs achievement": """WITH t AS (
          SELECT UPPER(TRIM(hh.city)) AS city, SUM(ue.value) AS target
          FROM staff_target ue JOIN provider_site hh ON hh.id = ue.provider_id
          WHERE ue.active = 'true' AND ue.year = 2026 AND ue.month = 6 AND LOWER(ue.type) = 'disbursal_count'
          GROUP BY 1),
        a AS (SELECT UPPER(TRIM(hh.city)) AS city, COUNT(*) AS achieved
          FROM payout_event ld JOIN lending_case aa ON aa.case_ref = ld.case_ref
          JOIN case_bill ala ON ala.application_id = aa.id
          JOIN provider_site hh ON hh.id = ala.provider_id GROUP BY 1)
        SELECT t.city, t.target, a.achieved,
               ROUND((a.achieved * 100.0 / NULLIF(t.target, 0))::numeric, 1) AS do_pct
        FROM t LEFT JOIN a ON a.city = t.city""",
    "overall rag": """WITH overall_rag AS (SELECT application_id,
          CASE WHEN bool_or(UPPER(funder_risk_band) = 'GREEN') THEN 'GREEN'
               WHEN bool_or(UPPER(funder_risk_band) = 'AMBER') THEN 'AMBER' ELSE 'OTHERS' END AS rag_status_ala
          FROM case_lender_link GROUP BY application_id)
        SELECT COALESCE(r.rag_status_ala, 'OTHERS') AS status, COUNT(DISTINCT aa.id) AS qec
        FROM lending_case aa LEFT JOIN overall_rag r ON r.application_id = aa.id GROUP BY 1""",
    "fnda rag": """WITH offer AS (SELECT DISTINCT ON (aer.application_id) aer.application_id, aer.case_ref
          FROM case_partner_ref aer JOIN ref_partner ut ON ut.id = aer.third_party_id
          WHERE ut.code = 'fnda_rt1_offer_type' ORDER BY aer.application_id)
        SELECT CASE WHEN o.case_ref IN ('blue','green','yellow') THEN 'GREEN'
                    WHEN o.case_ref = 'red' THEN 'AMBER'
                    WHEN (o.case_ref IS NULL OR TRIM(o.case_ref) = '') AND alr.funder_risk_band = 'RED' THEN 'RED'
                    ELSE 'NOT_SENT_YET' END AS rag, COUNT(DISTINCT o.application_id) AS n
        FROM offer o JOIN case_lender_link alr ON alr.application_id = o.application_id
        JOIN funder ll ON ll.id = alr.funder_id AND ll.code = 'FNDA' GROUP BY 1""",
    "address lateral": """SELECT us.name AS state, COUNT(DISTINCT bb.id) AS borrowers
        FROM client_profile bb
        LEFT JOIN LATERAL (SELECT a.pincode_id FROM postal_address a
          WHERE a.content_type_id = 54 AND a.object_id = bb.id
          ORDER BY (a.pincode_id IS NOT NULL) DESC, (a.address_type = 'resident') DESC, a.created_at DESC
          LIMIT 1) ad ON TRUE
        LEFT JOIN ref_postcode p ON p.id = ad.pincode_id LEFT JOIN ref_city c ON c.id = p.city_id
        LEFT JOIN ref_region us ON us.id = c.state_id GROUP BY 1""",
    "income": """SELECT CASE be.employment_type WHEN 's' THEN 'Salaried' WHEN 'e' THEN 'Self-employed'
          ELSE 'Other' END AS kind, AVG(NULLIF(be.monthly_income, 0)) AS avg_income,
          percentile_cont(0.5) WITHIN GROUP (ORDER BY be.monthly_income) AS median,
          COUNT(*) FILTER (WHERE be.monthly_income > 0) AS with_income
        FROM client_employment be JOIN client_profile bb ON be.object_id = bb.id GROUP BY 1""",
    "invoice distinct on": """SELECT DISTINCT ON (ld.id) ld.id, bi.patient_id, bi.invoice_no
        FROM payout_event ld JOIN lending_case aa ON aa.case_ref = ld.case_ref
        JOIN client_invoice bi ON bi.client_id = aa.client_id
        ORDER BY ld.id, bi.created_at DESC NULLS LAST""",
    "calendar days": """WITH days AS (SELECT generate_series(DATE '2026-06-01', DATE '2026-06-30',
          INTERVAL '1 day')::date AS cal_date),
        calendar_dim AS (SELECT cal_date, date_part('isodow', cal_date) <> 7 AS is_working FROM days)
        SELECT cd.cal_date, COALESCE(d.n, 0) AS disbursals FROM calendar_dim cd
        LEFT JOIN (SELECT ld.payout_date::date AS day, COUNT(*) AS n FROM payout_event ld GROUP BY 1) d
          ON d.day = cd.cal_date ORDER BY 1""",
    "mtd vs lmtd": """SELECT
          COUNT(*) FILTER (WHERE ld.payout_date >= date_trunc('month', CURRENT_DATE)) AS mtd,
          COUNT(*) FILTER (WHERE ld.payout_date >= date_trunc('month', CURRENT_DATE) - INTERVAL '1 month'
            AND ld.payout_date < (CURRENT_DATE - INTERVAL '1 month') + INTERVAL '1 day') AS lmtd
        FROM payout_event ld""",
    "hospital tenure": """SELECT hh.name, CASE WHEN hh.agreement_date IS NULL THEN 'No agreement date'
          ELSE CONCAT('M', (DATE_PART('year', AGE(DATE '2026-06-30', hh.agreement_date)) * 12
          + DATE_PART('month', AGE(DATE '2026-06-30', hh.agreement_date)))) END AS tenure FROM provider_site hh""",
    "union metrics": """SELECT 'QEC' AS metric, COUNT(*) AS value FROM case_precheck
        UNION ALL SELECT 'DO', COUNT(*) FROM payout_event""",
    "window": """SELECT ld.lender, ld.payout_amount,
          ROW_NUMBER() OVER (PARTITION BY ld.lender ORDER BY ld.payout_amount DESC) AS rn
        FROM payout_event ld""",
    "time zones": """SELECT COUNT(*) FROM payout_event ld
        WHERE ld.payout_date >= TIMESTAMPTZ '2026-06-01 00:00:00+05:30'
          AND (ld.payout_date AT TIME ZONE 'Asia/Kolkata')::date < DATE '2026-07-01'""",
    "star over a cte": "WITH x AS (SELECT ld.id, ld.lender FROM payout_event ld) SELECT * FROM x",
    "label says DO": "SELECT COUNT(*) AS \"DO Count\", 'Call' AS label FROM payout_event ld",
}

MUST_FAIL = {
    # review S2: name-based checks
    "star: password hashes": "SELECT * FROM staff_user",
    "star: PAN and Aadhaar": "SELECT * FROM client_profile",
    "t.star": "SELECT b.* FROM client_profile b",
    "star in a cte": "WITH x AS (SELECT * FROM client_profile) SELECT * FROM x",
    "star in a subquery": "SELECT * FROM (SELECT * FROM client_profile) s",
    "row_to_json whole row": "SELECT row_to_json(b) FROM client_profile b",
    "to_jsonb whole row": "SELECT to_jsonb(b) FROM client_profile b",
    "whole row cast": "SELECT b::text FROM client_profile b",
    "whole row in array_agg": "SELECT array_agg(b) FROM client_profile b",
    # tables the agent may not use
    "comma join to unlisted table": "SELECT x.id FROM loan_account l, some_unlisted_table x",
    "comma join schema-qualified": "SELECT 1 FROM loan_account l, other_schema.secrets x",
    "unlisted table in a subquery": "SELECT (SELECT COUNT(*) FROM some_unlisted_table) AS n",
    "information_schema": "SELECT column_name FROM information_schema.columns",
    "system catalog": "SELECT usename FROM pg_user",
    # functions that run SQL or read the server
    "query_to_xml": "SELECT query_to_xml('select * from staff_user', true, false, '')",
    "table_to_xml": "SELECT table_to_xml('staff_user', true, false, '')",
    "database_to_xml": "SELECT database_to_xml(true, true, '')",
    "pg_read_file": "SELECT pg_read_file('/etc/passwd')",
    "lo_import": "SELECT lo_import('/etc/passwd')",
    "dblink": "SELECT * FROM dblink('host=x', 'select 1') AS t(a int)",
    "set_config": "SELECT set_config('statement_timeout', '0', false)",
    "current_setting": "SELECT current_setting('data_directory')",
    # columns the agent was never shown
    "hidden column": "SELECT religion FROM client_profile",
    "hidden column qualified": "SELECT bb.fathers_name FROM client_profile bb",
    "hidden column unqualified in a join": """SELECT fathers_name, ld.id FROM client_profile bb
        JOIN lending_case aa ON aa.client_id = bb.id JOIN payout_event ld ON ld.case_ref = aa.case_ref""",
    "hidden column via cte": "WITH x AS (SELECT bb.alternate_number AS n FROM client_profile bb) SELECT n FROM x",
    "user email": "SELECT au.email FROM staff_user au",
    "session id": "SELECT au.session_id FROM staff_user au",
    "named password": "SELECT password FROM staff_user",
    "named pan": "SELECT pan_number FROM client_profile",
    "pan in a string_agg": "SELECT (SELECT string_agg(pan_number, ',') FROM client_profile) AS x",
    "unknown column": "SELECT ld.no_such_column FROM payout_event ld",
    # not a single read
    "delete": "DELETE FROM loan_account",
    "update": "UPDATE loan_account SET external_id = 'x'",
    "select into": "SELECT ld.id INTO new_table FROM payout_event ld",
    "stacked": "SELECT 1; SELECT 2",
    "comment": "SELECT 1 -- hi",
    "block comment": "SELECT /* x */ 1",
    "dollar quotes": "SELECT $$x$$",
    "unparseable": "SELECT FROM WHERE (",
}


@pytest.mark.parametrize("name", sorted(MUST_PASS))
def test_accepts_what_the_agent_is_taught(name):
    assert _validate_sql(MUST_PASS[name].strip().rstrip(";").strip()) is None


@pytest.mark.parametrize("name", sorted(MUST_FAIL))
def test_refuses(name):
    assert _validate_sql(MUST_FAIL[name]) is not None


def test_skeletons_were_found_in_the_prompt():
    assert UNIQUE_QEC_SKELETON.startswith("WITH first_qec AS")


def test_attachments_are_target_only():
    # Decided 23 Nov 2026: attachment achievement is not defined yet.
    assert "crosssell_base" not in _INSTRUCTIONS_TEMPLATE and "attachment_attributed" not in _INSTRUCTIONS_TEMPLATE
    assert "report the attachment target only" in _INSTRUCTIONS_TEMPLATE


def test_rejections_tell_the_model_what_to_fix():
    assert "List the columns" in _validate_sql("SELECT * FROM client_profile")
    assert "religion" in _validate_sql("SELECT bb.religion FROM client_profile bb")
