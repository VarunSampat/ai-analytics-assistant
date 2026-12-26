"""Express Discharge (ID): the funnel dashboard, its chat answers and the
EXPRESS_DISCHARGE flag (app/idl.py, app/periods.py, app/explore.py).

The fixture rebuilds QuickSight's PDF of 22 Nov 2026 (two hospitals, 1-19
Oct 2026) as records, one per application, with each stage's bit set for the
right number of applications; the tables must come out exactly as the PDF."""
import datetime as dt
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import auth, explore, flags, idl, periods
from app import main as main_mod
from app.main import app
from app.rag import KnowledgeCards, load_cards
from app.sql_guard import _validate_sql

USERS = {"rh": {"password": "pw-rh", "role": "RH"},
         "qa": {"password": "pw-qa", "role": "TESTER"}}
TODAY = dt.date(2026, 11, 23)

# Per BD: leads, counselled, started, qec, approved, insurance, kyc, nach,
# agreement, interim DO, final DO (the PDF's top, mid and bottom funnels).
PDF_BDS = {
    ("Summit Speciality Hospitals, Westgate, Chennai", "Alex Rao"): (29, 29, 29, 28, 17, 16, 16, 16, 15, 14, 11),
    ("Summit Speciality Hospitals, Westgate, Chennai", "Ben Shah"): (36, 36, 36, 36, 28, 27, 26, 26, 26, 23, 22),
    ("Riverside Hospital, Eastside, Mumbai", "Unassigned"): (116, 0, 26, 23, 3, 3, 2, 2, 2, 1, 1),
    ("Riverside Hospital, Eastside, Mumbai", "Chris Nair"): (136, 135, 69, 67, 55, 54, 54, 54, 53, 52, 50),
    ("Riverside Hospital, Eastside, Mumbai", "Dana Iyer"): (131, 131, 57, 57, 46, 45, 44, 44, 44, 35, 34),
}
ORDER = ["counselled", "started", "qec", "approved", "insurance", "kyc", "nach", "agreement", "interim", "final"]


def make_snapshot():
    hospitals = ["Riverside Hospital, Eastside, Mumbai", "Summit Speciality Hospitals, Westgate, Chennai",
                 "Summit Hospital, Park Road, Chennai"]
    cities = ["MUMBAI", "CHENNAI"]
    bds = ["Unassigned", "Chris Nair", "Dana Iyer", "Alex Rao", "Ben Shah", "Summit ParkRoad"]
    start = idl.START
    apps = {"d": [], "i": [], "h": [], "b": [], "s": []}
    for (hosp, bd), counts in PDF_BDS.items():
        leads, rest = counts[0], counts[1:]
        for n in range(leads):
            bits = sum(idl.BIT[s] for s, c in zip(ORDER, rest) if n < c)
            apps["d"].append((dt.date(2026, 10, 1 + n % 19) - start).days)       # 1-19 Oct
            apps["i"].append((dt.date(2026, 9, 5) - start).days if bits & idl.BIT["interim"] else None)
            apps["h"].append(hospitals.index(hosp))
            apps["b"].append(bds.index(bd))
            apps["s"].append(bits)
    # Outside the PDF's dates: must not be counted.
    apps["d"].append((dt.date(2026, 10, 20) - start).days)
    apps["i"].append(None)
    apps["h"].append(0)
    apps["b"].append(1)
    apps["s"].append(0)
    return {"version": 1, "start": start.isoformat(), "today": TODAY.isoformat(), "calendar": {},
            "cities": cities, "hospitals": [[hospitals[0], 0], [hospitals[1], 1], [hospitals[2], 1]],
            "bds": bds, "lenders": [], "stages": idl.STAGES, "ratios": idl.RATIOS, "views": idl.VIEWS,
            "apps": apps}


SNAP = make_snapshot()
OCT = periods.Period(dt.date(2026, 10, 1), dt.date(2026, 10, 19), "1-19 Oct")


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(auth, "USERS", USERS)
    monkeypatch.setattr(flags.DEPS, "pool", None)
    monkeypatch.setattr(explore.DEPS, "pool", None)
    saved = dict(flags._cache["rollouts"])
    explore._memory.clear()
    explore._parsed.clear()
    yield
    explore._memory.clear()
    explore._parsed.clear()
    flags._cache["rollouts"].clear()
    flags._cache["rollouts"].update(saved)


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def calls(monkeypatch):
    seen = {"agent": [], "rate": []}
    monkeypatch.setattr(main_mod, "ask_agent", lambda q, session_id=None, **kw:
                        seen["agent"].append(q) or {"mode": "Chat", "ai_response": "ok"})
    monkeypatch.setattr(main_mod, "_log_question", lambda *a, **k: None)
    monkeypatch.setattr(main_mod, "_check_and_increment_rate", lambda *a, **k: seen["rate"].append(a) or True)
    monkeypatch.setitem(explore.DASHBOARDS[idl.SLUG], "build", lambda: make_snapshot())
    return seen


def bearer(username):
    u = USERS[username]
    return {"Authorization": "Bearer " + auth.issue_token(username, u["role"], u["password"])}


def table(view, period=OCT, **filters):
    ask = {"view": view, "period": period, "hospitals": None, "bds": None, "cities": None, **filters}
    rows = idl.funnel_table(SNAP, ask)["rows"]
    labels = [label for _, label in idl.VIEW[view]["columns"]]
    return {("Total" if r["Hospital"] == "Total" else r["BD"] if r["BD"] != "All BDs" else r["Hospital"]):
            [r[c] for c in labels] for r in rows}


# ── flag ─────────────────────────────────────────────────────────────────
def test_flag_starts_as_tester_only():
    assert flags.FLAGS[idl.FLAG]["default"] == "TESTER"


def test_dashboard_is_hidden_from_roles_without_the_flag(client, calls):
    listed = lambda who: [d["slug"] for d in client.get("/api/explore", headers=bearer(who)).json()["dashboards"]]  # noqa: E731
    assert idl.SLUG in listed("qa") and idl.SLUG not in listed("rh")
    assert "city-performance" in listed("rh")
    assert client.get(f"/api/explore/{idl.SLUG}", headers=bearer("rh")).status_code == 404
    assert client.post(f"/api/explore/{idl.SLUG}/refresh", headers=bearer("rh")).status_code == 404
    r = client.get(f"/api/explore/{idl.SLUG}", headers=bearer("qa"))
    assert r.status_code == 200 and r.json()["views"][0]["key"] == "top"


def test_released_flag_shows_it_to_everyone(client, calls):
    flags._cache["rollouts"][idl.FLAG] = "on"
    assert client.get(f"/api/explore/{idl.SLUG}", headers=bearer("rh")).status_code == 200


def test_id_questions_without_the_flag_get_one_line_and_no_ai(client, calls):
    for q in ("ID funnel last month", "open the ID funnel dashboard", "how many IDL leads today"):
        out = client.post("/api/ask", headers=bearer("rh"), json={"question": q}).json()
        assert out["mode"] == "Not available" and "Express Discharge" in out["ai_response"]
    assert calls["agent"] == []


def test_chat_opens_the_dashboard_for_testers(client, calls):
    out = client.post("/api/ask", headers=bearer("qa"), json={"question": "open the ID funnel dashboard"}).json()
    assert out["mode"] == "Dashboard" and out["dashboard"]["url"] == f"/explore/{idl.SLUG}"


def test_explore_page_carries_the_id_definition(client):
    r = client.get(f"/explore/{idl.SLUG}")
    assert r.status_code == 200 and "DEFS['id-funnel']" in r.text
    assert "tableFirst: true" in r.text                          # the ID funnel is always table first


def test_wide_table_first_layout_is_tester_only_for_the_other_dashboards(client):
    assert flags.FLAGS[explore.WIDE_FLAG]["default"] == "TESTER"
    assert client.get("/api/flags", headers=bearer("qa")).json()[explore.WIDE_FLAG] is True
    assert client.get("/api/flags", headers=bearer("rh")).json()[explore.WIDE_FLAG] is False
    page = client.get("/explore/city-performance").text
    assert "fl.WIDE_DASHBOARDS" in page and "body.wide" in page


def test_filter_lists_search_as_you_type_everywhere(client):
    page = client.get("/explore/city-performance").text
    assert 'placeholder="Type to search · Enter = only these"' in page
    assert "opts.length > 8" not in page                         # no longer only for long lists
    chat = client.get("/").text
    assert 'placeholder="Type to search · Enter = only these"' in chat    # chart filters (viz.js)


# ── the numbers: QuickSight's PDF ───────────────────────────────────────
def test_top_funnel_matches_the_pdf():
    t = table("top")
    assert t["Total"] == [448, 331, 74, 117, 217, 48, 211, 97, 149, 71]
    assert t["Summit Speciality Hospitals, Westgate, Chennai"] == [65, 65, 100, 0, 65, 100, 64, 98, 45, 70]
    assert t["Riverside Hospital, Eastside, Mumbai"] == [383, 266, 69, 117, 152, 40, 147, 97, 104, 71]
    assert t["Alex Rao"] == [29, 29, 100, 0, 29, 100, 28, 97, 17, 61]
    assert t["Unassigned"] == [116, 0, 0, 116, 26, 22, 23, 88, 3, 13]       # 88.46 rounds once, to 88


def test_mid_funnel_matches_the_pdf():
    t = table("mid")
    assert t["Total"] == [149, 145, 97, 142, 95, 142, 100, 140, 99]
    assert t["Unassigned"] == [3, 3, 100, 2, 67, 2, 100, 2, 100]
    assert t["Ben Shah"] == [28, 27, 96, 26, 93, 26, 100, 26, 100]


def test_bottom_funnel_matches_the_pdf():
    t = table("bottom")
    assert t["Total"] == [140, 125, 89, 118, 94]
    assert t["Dana Iyer"] == [44, 35, 80, 34, 97]


def test_bd_conversion_matches_the_pdf_with_its_own_qec_percent():
    t = table("bd")
    assert t["Total"] == [448, 331, 74, 211, 64, 149, 71, 140, 94, 125, 89, 118, 94]
    assert t["Unassigned"] == [116, 0, 0, 23, None, 3, 13, 2, 67, 1, 50, 1, 100]   # no counselling: no QEC %
    labels = [label for _, label in idl.VIEW["top"]["columns"]] + [label for _, label in idl.VIEW["bd"]["columns"]]
    assert "QEC % of started" in labels and "QEC % of counselled" in labels


def test_rolling_view_counts_on_the_interim_do_date():
    t = table("rolling", period=periods.Period(dt.date(2026, 9, 1), dt.date(2026, 9, 30), "Sep"))
    assert t["Total"][:2] == [125, 118]           # every interim DO was uploaded on 5 Sep
    assert table("rolling")["Total"][0] == 0      # none in October


def test_filters_by_hospital_and_bd():
    riverside = {0}
    assert table("top", hospitals=riverside)["Total"][0] == 383
    assert table("top", bds={1})["Total"][0] == 136


# ── chat answers from the snapshot ──────────────────────────────────────
def test_funnel_question_is_answered_from_the_snapshot_without_ai_or_cap(client, calls, monkeypatch):
    monkeypatch.setattr(explore, "snapshot_data", lambda slug: SNAP)
    q = "ID BD conversion for Riverside and Summit Westgate from 1 Oct to 19 Oct"
    out = client.post("/api/ask", headers=bearer("qa"), json={"question": q}).json()
    assert out["mode"] == "ID Funnel" and out["model"] is None
    total = out["raw_data"][-1]
    assert total["Hospital"] == "Total" and total["Leads Created"] == 448 and total["Final Disbursals"] == 118
    assert "448 leads" in out["ai_response"] and out["dashboard"]["slug"] == idl.SLUG
    assert out.get("result_id") is None             # no SQL behind it, so nothing to pin
    assert calls["agent"] == [] and calls["rate"] == []


def test_other_id_questions_go_to_the_ai(client, calls, monkeypatch):
    monkeypatch.setattr(explore, "snapshot_data", lambda slug: SNAP)
    out = client.post("/api/ask", headers=bearer("qa"), json={"question": "list ID applications pending KYC"}).json()
    assert out["mode"] == "Chat" and calls["agent"] == ["list ID applications pending KYC"]


@pytest.mark.parametrize("question", [
    "list ID applications pending KYC",            # a listing, not the funnel
    "ID funnel for Narnia last month",             # a word we cannot place
    "ID funnel on 31 feb",                         # not a real date
    "ID funnel trend month wise",                  # a trend
])
def test_matcher_hands_unclear_questions_to_the_ai(question):
    assert idl.match_funnel_question(question, SNAP, TODAY) is None


def test_matcher_reads_view_period_and_names():
    a = idl.match_funnel_question("IDL top funnel last month for Chris", SNAP, TODAY)
    assert a["view"] == "top" and a["bds"] == {1} and a["hospitals"] is None
    assert (a["period"].start, a["period"].end) == (dt.date(2026, 10, 1), dt.date(2026, 10, 31))
    b = idl.match_funnel_question("express discharge rolling funnel since 1 sep", SNAP, TODAY)
    assert b["view"] == "rolling" and b["period"].start == dt.date(2026, 9, 1)
    # "summit" names hospitals and a BD login; next to "westgate" it is the hospital.
    c = idl.match_funnel_question("ID funnel for summit westgate", SNAP, TODAY)
    assert c["hospitals"] == {1} and c["bds"] is None
    assert c["period"].default and c["period"].start == dt.date(2026, 11, 1)      # no dates: MTD


def test_only_real_id_questions_count_as_id():
    assert idl.is_id_question("ID funnel for October") and idl.is_id_question("IDL leads today")
    assert idl.is_id_question("express discharge conversion")
    assert idl.is_id_question("IDO count for Riverside last month") and idl.is_id_question("how many FDOs yesterday")
    assert not idl.is_id_question("what is the application id of AIA123")
    assert not idl.is_id_question("disbursals by lender this month")
    assert not idl.is_id_question("share the training video") and not idl.is_id_question("an idol")


def test_ido_and_fdo_are_business_words_for_the_guardrail(monkeypatch):
    from app import guardrail
    monkeypatch.setattr(guardrail, "classify", lambda *a, **k: pytest.fail("the classifier was asked"))
    for q in ("IDO count last month", "FDOs at Riverside yesterday", "interim DO for Summit"):
        assert guardrail.check(q)["allowed"] and guardrail.check(q)["via"] == "rules"


def test_the_glossary_teaches_the_jargon():
    kb = KnowledgeCards(load_cards(str(Path(__file__).resolve().parents[1] / "knowledge" / "cards.json")))
    g = kb.by_id["rule_glossary"]
    assert g["type"] == "rule"                                   # rule cards are always in the prompt
    for phrase in ("ID or IDL = Express Discharge", "IDO = Interim DO", "FDO = Final DO", "QEC = quick eligibility check",
                   "BD = business development", "TvA = target vs achievement"):
        assert phrase in g["text"]
    assert "IDO" in kb.by_id["term_idl_delivery_orders"]["text"] and "FDO" in kb.by_id["term_idl_delivery_orders"]["text"]


def test_the_cards_and_the_dashboard_query_say_the_same_thing():
    """The dashboard's SQL (app/idl.py) and the AI's cards are written from the
    same definitions; this fails if one changes without the other."""
    kb = KnowledgeCards(load_cards(str(Path(__file__).resolve().parents[1] / "knowledge" / "cards.json")))
    cards = " ".join(kb.by_id[c]["text"] for c in ("rule_idl_base", "term_idl_stages", "term_idl_delivery_orders",
                                                    "term_idl_rolling", "term_idl_percentages"))
    sql = idl.funnel_sql()
    shared = [f"bt.code = '{idl.IDEL_CODE}'", "outcome ->> 'final_status' IS NOT NULL", "approved_limit > 0",
              "status NOT IN ('new', 'counselled')", "'delivery_order'", "'delivery_order_final'",
              f"content_type_id = {idl.BORROWER_CONTENT_TYPE}", f"p.code = '{idl.PRODUCT_CODE}' AND r.active IS TRUE",
              "aa.case_purpose = 'idl' AND aa.active IS TRUE"]
    for fragment in shared:
        assert fragment in sql and fragment in cards, fragment
    for mobile in idl.TEST_MOBILES:
        assert mobile in sql and mobile in cards
    for statuses in idl._NOT_YET.values():
        for s in statuses:
            assert f"'{s}'" in sql and f"'{s}'" in kb.by_id["term_idl_stages"]["text"], s
    assert f"at least {idl.ACTIVE_MIN_APPS} ID applications in the {idl.ACTIVE_DAYS} days before today" in cards
    assert f"INTERVAL '{idl.ACTIVE_DAYS} days'" in sql and f"COUNT(*) >= {idl.ACTIVE_MIN_APPS}" in sql
    for name in ("QEC % of started", "QEC % of counselled"):
        assert name in kb.by_id["term_idl_percentages"]["text"]
        assert any(name == label for v in idl.VIEWS for _, label in v["columns"])


# ── the query and the data access ───────────────────────────────────────
def test_funnel_sql_passes_the_guard_and_finds_documents_through_the_label():
    sql = idl.funnel_sql()
    assert _validate_sql(sql.strip()) is None
    assert "GROUP BY dd.object_id" in sql and "dl.name IN ('delivery_order', 'delivery_order_final')" in sql
    assert "dd.object_id = aa" not in sql and "dd.object_id = idl" not in sql     # no per-application lookup
    assert "outcome ->> 'final_status' IS NOT NULL" in sql and "approved_limit > 0" in sql
    # Only ID-active hospitals: ID switched on for the hospital, or 10+ ID
    # applications in the last 90 days (the setting misses Riverside Eastside).
    assert "provider_product_link" in sql and "p.code = 'idl' AND r.active IS TRUE" in sql
    assert "INTERVAL '90 days'" in sql and "HAVING COUNT(*) >= 10" in sql
    assert "WHERE ala.provider_id IN (SELECT provider_id FROM active_hospitals)" in sql


@pytest.mark.parametrize("sql", ["SELECT dd.file FROM doc_file dd",
                                 "SELECT dd.password FROM doc_file dd",
                                 "SELECT dd.other_file FROM doc_file dd"])
def test_document_files_and_passwords_stay_out_of_reach(sql):
    assert _validate_sql(sql)


def test_id_cards_load_and_cite_each_other():
    kb = KnowledgeCards(load_cards(str(Path(__file__).resolve().parents[1] / "knowledge" / "cards.json")))
    assert {"rule_idl_base", "term_idl_stages", "term_idl_delivery_orders", "term_idl_rolling",
            "term_idl_percentages"} <= set(kb.by_id)
    assert set(kb.refs["rule_idl_base"]) >= {"term_idl_stages", "term_idl_delivery_orders", "term_idl_percentages"}
    assert "rule_idl_base" in kb.refs["rule_medical_loan_base"]


# ── periods ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize("text, start, end", [
    ("from 1 Oct to 19 Oct", (2026, 10, 1), (2026, 10, 19)),
    ("1-19 oct", (2026, 10, 1), (2026, 10, 19)),
    ("2026-10-01 to 2026-10-19", (2026, 10, 1), (2026, 10, 19)),
    ("last month", (2026, 10, 1), (2026, 10, 31)),
    ("mtd", (2026, 11, 1), (2026, 11, 23)),
    ("in october", (2026, 10, 1), (2026, 10, 31)),
    ("dec", (2025, 12, 1), (2025, 12, 31)),
    ("last 7 days", (2026, 11, 17), (2026, 11, 23)),
    ("last 3 months", (2026, 9, 1), (2026, 11, 23)),
    ("q3 fy27", (2026, 10, 1), (2026, 11, 23)),
    ("ytd", (2026, 4, 1), (2026, 11, 23)),
    ("fy26", (2025, 4, 1), (2026, 3, 31)),
])
def test_periods(text, start, end):
    p, _ = periods.find(f"ID funnel {text}", TODAY)
    assert (p.start, p.end) == (dt.date(*start), dt.date(*end))


def test_may_the_verb_is_not_may_the_month():
    assert periods.find("may I see the ID funnel", TODAY)[0] is None
    assert periods.find("ID funnel for may", TODAY)[0].start == dt.date(2026, 5, 1)


def test_impossible_dates_raise():
    with pytest.raises(periods.PeriodError):
        periods.find("ID funnel 31 feb", TODAY)


def test_snapshot_round_trips_through_the_page_endpoint(client, calls):
    r = client.get(f"/api/explore/{idl.SLUG}", headers=bearer("qa"))
    body = r.json()
    assert body["stages"] == idl.STAGES and len(body["apps"]["s"]) == len(SNAP["apps"]["s"])
