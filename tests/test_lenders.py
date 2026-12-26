"""The Lenders dashboard (app/lenders.py; flag LENDER_DASHBOARDS): QuickSight's
lender sheets as fixed dashboards, grouped with the Lender RAG funnel and the
PF lender outcome into one dashboard with tabs (explore.GROUPS)."""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import answers, auth, explore, flags, lender_outcome, lenders
from app import main as main_mod
from app.main import app
from app.sql_guard import _validate_sql

ROOT = Path(__file__).resolve().parents[1]
USERS = {"rh": {"password": "pw-rh", "role": "RH"},
         "qa": {"password": "pw-qa", "role": "TESTER"}}
TABS = [lenders.VIEW, lenders.ONBOARDING, lenders.FNDA, "lender-funnel", lender_outcome.SLUG]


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


def bearer(username):
    u = USERS[username]
    return {"Authorization": "Bearer " + auth.issue_token(username, u["role"], u["password"])}


def listed(client, who):
    return {d["slug"]: d for d in client.get("/api/explore", headers=bearer(who)).json()["dashboards"]}


# ── flag and grouping ───────────────────────────────────────────────────
def test_flag_starts_as_tester_only(client):
    assert flags.FLAGS[lenders.FLAG]["default"] == "TESTER"
    rh = listed(client, "rh")
    assert "lenders" not in rh and "lender-funnel" in rh                # as before for everyone else
    for slug in (lenders.VIEW, lenders.ONBOARDING, lenders.FNDA, lender_outcome.SLUG):
        assert client.get(f"/api/explore/{slug}", headers=bearer("rh")).status_code == 404
    assert client.get("/api/explore/lender-funnel/tabs", headers=bearer("rh")).json() == {"group": None, "tabs": []}


def test_testers_see_one_lenders_dashboard_with_five_tabs(client):
    qa = listed(client, "qa")
    assert "lenders" in qa and not set(TABS) & set(qa)                  # the group stands in for its tabs
    assert qa["lenders"]["tabs"] == ["Lender view", "Lender onboarding", "FNDA view", "Lender RAG funnel", "Lender outcome"]
    tabs = client.get("/api/explore/lender-funnel/tabs", headers=bearer("qa")).json()
    assert tabs["group"] == "lenders" and [t["slug"] for t in tabs["tabs"]] == TABS
    assert client.get("/api/explore/lenders", headers=bearer("qa")).status_code == 404   # a group has no data of its own


def test_released_group_and_turned_off_group(client):
    flags._cache["rollouts"][lenders.FLAG] = "on"
    assert "lenders" in listed(client, "rh")
    flags._cache["rollouts"][lenders.FLAG] = "off"
    qa = listed(client, "qa")
    assert "lenders" not in qa and "lender-funnel" in qa and lender_outcome.SLUG not in qa


def test_group_page_opens_its_first_tab(client):
    r = client.get("/explore/lenders", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == f"/explore/{lenders.VIEW}"
    page = client.get(f"/explore/{lender_outcome.SLUG}")          # a hidden snapshot is a page as a tab
    assert page.status_code == 200
    for key in ("DEFS['lender-view']", "DEFS['lender-onboarding']", "DEFS['lender-fnda']", "DEFS['pf-lender-outcome']",
                'id="tabs"', "/tabs`"):
        assert key in page.text, key


def test_chat_opens_the_group_and_its_tabs(client, monkeypatch):
    monkeypatch.setattr(main_mod, "_log_question", lambda *a, **k: None)
    monkeypatch.setattr(main_mod, "_check_and_increment_rate", lambda *a, **k: True)
    monkeypatch.setattr(answers, "try_answer", lambda q, role, today=None: None)
    monkeypatch.setattr(main_mod, "ask_agent", lambda q, session_id=None, **kw: {"mode": "Chat", "ai_response": "ai"})
    ask = lambda q, who="qa": client.post("/api/ask", headers=bearer(who), json={"question": q}).json()
    assert ask("open the lenders dashboard")["dashboard"]["url"] == "/explore/lenders"
    assert ask("open the lender onboarding dashboard")["dashboard"]["url"] == f"/explore/{lenders.ONBOARDING}"
    assert ask("open the fnda dashboard")["dashboard"]["url"] == f"/explore/{lenders.FNDA}"
    assert ask("open the lender dashboard")["dashboard"]["url"] == "/explore/lender-funnel"    # unchanged
    assert ask("open the lenders dashboard", "rh")["mode"] == "Chat"                         # not for RH yet


# ── the SQL: QuickSight's rules, no personal data, through the guard ────
def test_lender_view_sql_follows_quicksight():
    sql = lenders.view_sql()
    for rule in ("alr.status <> 'assigned'", "fnda_rt1_offer_type", "('blue', 'green', 'yellow')",
                 "IN ('sanctioned', 'GREEN')", "IN ('new', 'AMBER')", "IN ('rejected', 'RED')",
                 "'Loan Availed', 'Settled', 'Disbursed'", "'loan_cancelled', 'duplicate/test'"):
        assert rule in sql, rule
    assert explore.BASE not in sql                                  # no medical-loan filter, as QuickSight


@pytest.mark.parametrize("sql", [lenders.view_sql(), lenders.onboarding_sql(), lenders.fnda_sql()])
def test_lender_sql_passes_the_guard_and_has_no_personal_data(sql):
    assert _validate_sql(sql) is None
    assert not lender_outcome.PERSONAL.search(sql)


def test_onboarding_is_loan_schemes_of_active_hospitals():
    sql = lenders.onboarding_sql()
    assert "plan_template_link" in sql and "WHERE hh.active" in sql
    assert all(f"BOOL_OR(ll.code = '{c}')" in sql for c in lenders.ONBOARDING_LENDERS)


def test_fnda_view_is_card_1237():
    sql = lenders.fnda_sql()
    assert "EXT_FAILURE_MATCH" in sql and "alr.live_status" in sql and "2026-05-23" in sql and "ll.code = 'FNDA'" in sql


# ── building the snapshots ──────────────────────────────────────────────
def _row(**kw):
    base = {"provider_id": "h1", "hospital": "Summit Oakwood Hospital, Mysore", "provider_city": "MYSORE", "city": "MYSORE",
            "settled_day": None, "amount": 0}
    return {**base, **kw}


def test_lender_view_counts_like_quicksight(monkeypatch):
    rows = [_row(kind="rag", day="2026-11-16", lender="FNDC", stage="GREEN"),
            _row(kind="rag", day="2026-11-17", lender="FNDC", stage="OTHERS"),
            _row(kind="rag", day="2026-11-17", lender="FNDA", stage="FNDA_OTHER"),      # not counted
            _row(kind="rag", day="2025-01-01", lender="FNDD", stage="RED"),             # before the start
            _row(kind="do", day="2026-11-18", settled_day="2026-11-20", lender="FNDA", stage="DISBURSED",
                 amount=300000, city="BANGALORE")]
    monkeypatch.setattr(explore, "_run", lambda sql: rows)
    s = lenders.build_view()
    assert s["statuses"] == ["GREEN", "AMBER", "RED", "OTHERS"] and s["lenders"][:4] == lenders.LENDERS
    assert len(s["rag"]["d"]) == 2 and [s["statuses"][i] for i in s["rag"]["s"]] == ["GREEN", "OTHERS"]
    start = explore.HISTORY_START
    import datetime as dt
    assert s["do"]["d"] == [(dt.date(2026, 11, 18) - start).days] and s["do"]["sd"] == [(dt.date(2026, 11, 20) - start).days]
    assert s["cities"][s["do"]["rc"][0]] == "BANGALORE"                                 # the disbursal's own city
    assert s["cities"][s["hospitals"][s["do"]["h"][0]][1]] == "MYSORE"                 # its hospital keeps its city
    assert len(s["rag"]["p"]) == len(s["rag"]["d"]) and s["rag"]["p"] == [0, 0]       # one application, two rows


def test_totals_count_each_application_once():
    # A lender row counts that lender's cases (QuickSight); the Total and any
    # other level count each application once (best response across lenders),
    # on Lender view, the Lender RAG funnel and the Lender outcome alike.
    page = (ROOT / "templates" / "explore.html").read_text(encoding="utf-8")
    for slug in ("lender-view", "lender-funnel", "pf-lender-outcome"):
        body = page.split(f"DEFS['{slug}'] = ")[1].split("DEFS[")[0]
        assert "const perLender = ctx.dim === 'lender';" in body and "each application once" in body, slug
    assert "dim });" in page and "${DEF.totalLabel ? DEF.totalLabel() : 'Total'}" in page
    card = json.loads((ROOT / "knowledge" / "cards.json").read_text(encoding="utf-8"))
    assert "counts each application once" in next(c["text"] for c in card if c["id"] == "term_lender_view")


def test_onboarding_bits(monkeypatch):
    rows = [{"provider_id": "a", "hospital": "Summit Oakwood", "city": "MYSORE", "fndb": True, "fndc": True, "fndd": True, "fnda": True},
            {"provider_id": "b", "hospital": "DRM", "city": "MYSORE", "fndb": True, "fndc": False, "fndd": False, "fnda": None},
            {"provider_id": "c", "hospital": "Somewhere", "city": None, "fndb": False, "fndc": "true", "fndd": False, "fnda": False}]
    monkeypatch.setattr(explore, "_run", lambda sql: rows)
    s = lenders.build_onboarding()
    assert s["no_dates"] and s["lenders"] == ["FNDA", "FNDD", "FNDC", "FNDB"] and s["hosp"]["l"] == [0b1111, 0b1000, 0b0100]
    assert [s["cities"][s["hospitals"][h][1]] for h in s["hosp"]["h"]] == ["MYSORE", "MYSORE", "NO CITY"]
    assert "regions" not in s and "city_region" not in s          # regions are the admin's, applied by the page


def test_fnda_statuses_read_as_words(monkeypatch):
    rows = [_row(kind="app", day="2026-06-01", status="bank_statement_pending"),
            _row(kind="app", day="2026-06-02", status="bank_statement_pending"),
            _row(kind="app", day="2026-06-02", status=None),
            _row(kind="do", day="2026-06-03", settled_day=None, status=None, amount=150000)]
    monkeypatch.setattr(explore, "_run", lambda sql: rows)
    s = lenders.build_fnda()
    assert s["statuses"] == ["Bank statement pending", "No status"] and s["top"] == [0, 1]
    assert len(s["rows"]["d"]) == 3 and s["do"]["a"] == [150000]


# ── what chat knows ─────────────────────────────────────────────────────
def test_the_cards_state_the_same_rules():
    cards = {c["id"]: c for c in json.loads((ROOT / "knowledge" / "cards.json").read_text(encoding="utf-8"))}
    view, onboarding, fnda = cards["term_lender_view"]["text"], cards["term_lender_onboarding"]["text"], cards["term_fnda_view"]["text"]
    for word in ("fnda_rt1_offer_type", "sanctioned", "Loan Availed", "duplicate/test", "not assigned"):
        assert word in view, word
    assert "plan_template_link" in onboarding and "hh.active" in onboarding
    assert "Mysore" not in onboarding                               # no city list of its own: regions are the admin's
    assert "EXT_FAILURE_MATCH" in fnda and "23 May 2026" in fnda


def test_a_records_own_city_cannot_clash_with_other_columns():
    # City performance's targets use "c" for the DO-count target; a record's
    # own city is "rc", which no other snapshot uses.
    page = (ROOT / "templates" / "explore.html").read_text(encoding="utf-8")
    assert "T.rc ? T.rc[i]" in page and "T.c ? T.c[i]" not in page
    for name in ("view_sql", "fnda_sql", "onboarding_sql"):
        assert '"c"' not in getattr(lenders, name).__code__.co_consts


def test_rows_in_the_order_we_read_them():
    page = (ROOT / "templates" / "explore.html").read_text(encoding="utf-8")
    # catch-all rows last; lenders always FNDA, FNDD, FNDC, FNDB; regions in the admin's order
    assert "const LENDER_ORDER = ['FNDA', 'FNDD', 'FNDC', 'FNDB'];" in page and "'NO CITY'" in page and "'UNASSIGNED'" in page
    for slug in ("lender-view", "lender-funnel", "pf-lender-outcome"):
        assert "fixedOrder: { lender: LENDER_ORDER }" in page.split(f"DEFS['{slug}'] = ")[1].split("DEFS[")[0], slug
    funnel = page.split("DEFS['lender-funnel'] = ")[1].split("DEFS[")[0]
    assert "{ key: 'rag', label: 'RAG split' }, { key: 'do', label: 'Disbursals & settlements' }, { key: 'conv', label: 'Conversion' }" in funnel
    fnda = page.split("DEFS['lender-fnda'] = ")[1].split("DEFS[")[0]
    assert "['Eligibility done', 'Bank statement pending', 'Enhancement available', 'Disbursed', 'Rejected']" in fnda
    assert lenders.ONBOARDING_LENDERS == ["FNDA", "FNDD", "FNDC", "FNDB"]
