"""Instant answers (app/answers.py, flag INSTANT_ANSWERS) and the PF lender
outcome data (app/lender_outcome.py): read the question, add up the stored
dashboard data, never call the AI."""
import datetime as dt
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import answers, auth, explore, flags, lender_outcome
from app import main as main_mod
from app.main import app
from app.rag import KnowledgeCards, load_cards

TODAY = dt.date(2026, 11, 23)
START = dt.date(2026, 4, 1)
USERS = {"rh": {"password": "pw-rh", "role": "RH"}, "qa": {"password": "pw-qa", "role": "TESTER"}}


def day(m, d):
    return (dt.date(2026, m, d) - START).days


HOSPITALS = [["Summit Hospital, Jayanagar, Bangalore", 0], ["Summit Hospital, Park Road, Chennai", 1],
             ["Riverside Hospital, Cunningham Road, Bangalore", 0]]
CITY = {
    "start": START.isoformat(), "today": TODAY.isoformat(), "calendar": {},
    "cities": ["BANGALORE", "CHENNAI"], "hospitals": HOSPITALS,
    "bds": ["Unassigned", "Chris Nair", "Alex Rao"], "lenders": ["FNDB", "FNDC"], "months": ["2026-11"],
    # 4 QEC applications in November, 3 borrowers (borrower 7 applied twice); 1 in October.
    "qec": {"d": [day(11, 2), day(11, 3), day(11, 5), day(11, 6), day(10, 9)], "h": [0, 0, 1, 2, 0],
            "b": [1, 1, 2, 1, 1], "k": [7, 7, 8, 9, 10]},
    # 3 disbursals in November (one settled in November), one in October.
    "do": {"d": [day(11, 4), day(11, 5), day(11, 20), day(10, 10)], "s": [day(11, 10), None, None, None],
           "h": [0, 1, 1, 2], "b": [1, 2, 2, 1], "l": [0, 1, 1, 0], "a": [100000.0, 50000.0, 70000.0, 40000.0],
           "k": [7, 8, 11, 12]},
    "targets": {"m": [0, 0], "h": [0, 1], "b": [1, 2], "q": [100.0, 50.0], "c": [10.0, 5.0], "g": [1000000.0, 500000.0]},
}
RAG = {
    "start": START.isoformat(), "today": TODAY.isoformat(), "statuses": ["GREEN", "AMBER", "RED", "OTHERS"],
    "cities": CITY["cities"], "hospitals": HOSPITALS, "bds": CITY["bds"], "lenders": ["FNDB", "FNDC"],
    # application 0 went to both lenders (red at FNDB, green at FNDC); application 1 to FNDB (amber).
    "qec": {"d": [day(11, 2), day(11, 2), day(11, 3)], "p": [0, 0, 1], "l": [0, 1, 0], "s": [2, 0, 1],
            "h": [0, 0, 1], "b": [1, 1, 2]},
    "do": {"d": [day(11, 4)], "sd": [None], "l": [1], "s": [0], "h": [0], "b": [1], "a": [100000.0], "k": [7]},
}
B = lender_outcome.BIT
OUTCOME = {
    "start": "2025-09-01", "today": TODAY.isoformat(), "cities": CITY["cities"], "hospitals": HOSPITALS,
    "bds": CITY["bds"], "lenders": [], "lender_codes": lender_outcome.LENDERS, "steps": lender_outcome.STEPS,
    "apps": {"d": [(dt.date(2026, 10, 5) - dt.date(2025, 9, 1)).days] * 2, "h": [0, 1], "b": [1, 2],
             # FNDA sent + approved + disbursed / FNDB sent + rejected, for app 1; FNDB sent + approved for app 2.
             "l": [[B["sent"] | B["approved"] | B["disbursed"], 0, B["sent"] | B["rejected"], 0],
                   [0, 0, B["sent"] | B["approved"], 0]],
             "a": [[80000.0, 0, 0, 0], [0, 0, 0, 0]]},
}
SNAPS = {"city-performance": CITY, "lender-funnel": RAG, "pf-lender-outcome": OUTCOME}


@pytest.fixture(autouse=True)
def snapshots(monkeypatch):
    monkeypatch.setattr(explore, "snapshot_data", lambda slug: SNAPS[slug])
    monkeypatch.setattr(auth, "USERS", USERS)
    monkeypatch.setattr(flags.DEPS, "pool", None)
    saved = dict(flags._cache["rollouts"])
    yield
    flags._cache["rollouts"].clear()
    flags._cache["rollouts"].update(saved)


def ask(q):
    return answers._answer(q, TODAY)


def first(rows, col, label=None, name=None):
    row = rows[0] if label is None else next(r for r in rows if r[label] == name)
    return row[col]


# ── the flag ─────────────────────────────────────────────────────────────
def test_flag_starts_as_tester_only():
    assert flags.FLAGS[answers.FLAG]["default"] == "TESTER"
    assert answers.try_answer("DO count this month", "RH", TODAY) is None
    assert answers.try_answer("DO count this month", "TESTER", TODAY) is not None


def test_instant_answers_skip_the_ai_and_the_cap(monkeypatch):
    calls = {"agent": [], "rate": []}
    monkeypatch.setattr(main_mod, "ask_agent", lambda q, session_id=None, **kw: calls["agent"].append(q) or {"mode": "Chat"})
    monkeypatch.setattr(main_mod, "_log_question", lambda *a, **k: None)
    monkeypatch.setattr(main_mod, "_check_and_increment_rate", lambda *a, **k: calls["rate"].append(1) or True)
    client = TestClient(app)
    token = {"Authorization": "Bearer " + auth.issue_token("qa", "TESTER", "pw-qa")}
    out = client.post("/api/ask", headers=token, json={"question": "DO count by city from 1 Nov 2026 to 23 Nov 2026"}).json()
    assert out["mode"] == "Instant answer" and out["model"] is None and "_trace" not in out
    assert out["raw_data"][-1] == {"City": "Total", "DO count": 3}
    assert calls == {"agent": [], "rate": []}
    rh = {"Authorization": "Bearer " + auth.issue_token("rh", "RH", "pw-rh")}
    assert client.post("/api/ask", headers=rh, json={"question": "DO count by city this month"}).json()["mode"] == "Chat"


# ── reading questions ───────────────────────────────────────────────────
NAMES = {"cities": CITY["cities"], "hospitals": [h[0] for h in HOSPITALS], "bds": CITY["bds"]}


@pytest.mark.parametrize("q, metrics, dims", [
    ("DO count by city this month", ["do"], ["city"]),
    ("city wise QEC MTD", ["qec"], ["city"]),
    ("disbursal amount by lender last month", ["amount"], ["lender"]),
    ("DO and settlements hospital wise in October", ["do", "settle"], ["hospital"]),
    ("daily DO count this month", ["do"], ["day"]),
    ("monthly QEC trend this year", ["qec"], ["month"]),
    ("settlement amount by city", ["settle"], ["city"]),
])
def test_reads_metric_and_split(q, metrics, dims):
    a, _ = answers.read(q, NAMES, TODAY)
    assert a.metrics == metrics and a.dims == dims


def test_reads_names_period_and_top():
    a, p = answers.read("Bangalore QEC MTD", NAMES, TODAY)
    assert a.cities == {0} and a.hospitals is None and (p.start, p.end) == (dt.date(2026, 11, 1), TODAY)
    a, _ = answers.read("DO count for Summit hospitals in Chennai this month", NAMES, TODAY)
    assert a.cities == {1} and a.hospitals == {0, 1} and a.dims == ["hospital"]
    a, _ = answers.read("top 2 hospitals by DO amount this month", NAMES, TODAY)
    assert a.top == 2 and a.metrics == ["amount"]
    a, p = answers.read("QEC for Chris", NAMES, TODAY)
    assert a.bds == {1} and p.default                   # no dates: this month to date


@pytest.mark.parametrize("q", ["DO count for Narnia this month", "list the borrowers with DO yesterday",
                               "what is the weather in Bangalore", "ID funnel last month",
                               "why did DO drop in Chennai", "DO count on 31 feb"])
def test_unclear_questions_go_to_the_ai(q):
    assert answers.read(q, NAMES, TODAY) is None


# ── the numbers ──────────────────────────────────────────────────────────
def test_qec_counts_applications_and_unique_borrowers_when_asked():
    assert ask("QEC this month")["rows"] == [{"QEC": 4}]
    assert ask("unique QEC this month")["rows"] == [{"Unique QEC": 3}]
    assert ask("Bangalore QEC this month")["rows"] == [{"QEC": 3}]


def test_do_and_settlements_count_on_their_own_dates():
    rows = ask("DO and settlements this month")["rows"]
    assert rows == [{"DO count": 3, "Settled count": 1, "Settled amount (₹)": 100000}]
    by = ask("disbursal amount by lender this month")["rows"]
    assert first(by, "DO amount (₹)", "Lender", "FNDC") == 120000 and by[-1]["Lender"] == "Total"


def test_top_n_ranks_by_the_metric_asked():
    rows = ask("top 1 hospitals by DO amount this month")["rows"]
    assert rows == [{"Hospital": "Summit Hospital, Park Road, Chennai", "DO amount (₹)": 120000}]


def test_target_vs_achievement_uses_the_dashboards_working_day_rule():
    # 1-23 Nov 2026: 19 working days of November's 25 (Sundays off) -> 76 % of the month's target.
    out = ask("target vs achievement for Bangalore this month")
    r = out["rows"][0]
    assert r["QEC target (pro-rated)"] == 76 and r["QEC month target"] == 100
    assert r["Unique QEC"] == 2 and r["QEC TvA %"] == 3       # unique borrowers, as on City performance
    assert r["DO target (pro-rated)"] == 8 and r["DO count"] == 1
    assert "pro-rated by working days" in out["text"]


def test_rag_answers_only_what_the_snapshot_counts_exactly():
    # The overall QEC colour (applications with no lender row are Others in
    # the card; the snapshot has none of them), amounts, settlements and
    # unique counts by colour go to the AI (audit 23 Nov 2026).
    for q in ("QEC RAG split this month", "green DO amount this month", "settlement count by RAG this month",
              "ATS by RAG this month", "unique green QEC by lender this month"):
        assert ask(q) is None, q
    assert ask("DO RAG split this month")["rows"]                          # DO by the disbursing lender's response
    assert ask("lender wise RAG split of QEC this month")["rows"]


def test_dates_before_the_data_go_to_the_ai():
    assert ask("DO count in March 2025") is None                           # City performance starts 1 Apr 2025
    assert ask("lender outcome in August 2025") is None                    # lender outcome starts 1 Sep 2025


def test_lender_outcome_says_it_counts_by_created_date():
    assert "applications created in these dates" in ask("lender outcome in October")["text"]


def test_lender_wise_qec_never_adds_lenders_up():
    rows = ask("lender wise RAG split of QEC this month")["rows"]
    assert {r["Lender"] for r in rows} == {"FNDB", "FNDC"} and all(r["Lender"] != "Total" for r in rows)


def test_lender_outcome_per_lender():
    out = ask("Bravo approval rate in October")
    assert out["slug"] == "pf-lender-outcome"
    r = out["rows"][0]
    assert (r["Lender"], r["Sent"], r["Approved"], r["Approval %"], r["Rejected"]) == ("FNDB", 2, 1, 50, 1)
    fnda = next(x for x in ask("lender outcome in October")["rows"] if x["Lender"] == "FNDA")
    assert fnda["Disbursed"] == 1 and fnda["Disbursed amount (₹)"] == 80000


def test_pfl_is_alpha_not_the_product():
    # AFL = Alpha Finance Limited = the lender FNDA, however it is written.
    for q in ("AFL approval rate in October", "Alpha approval rate in October",
              "Alpha Finance Limited approval rate in October", "FNDA approval rate in October"):
        assert [r["Lender"] for r in ask(q)["rows"]] == ["FNDA"], q


# ── the lender outcome data ─────────────────────────────────────────────
def test_lender_outcome_sql_has_no_personal_data_and_follows_the_cards():
    sql = lender_outcome.outcome_sql()
    assert not lender_outcome.PERSONAL.search(sql)
    assert explore.BASE in sql and explore.VALID_DO in sql                     # medical loans; the cards' validity
    assert "ops_status = 'disbursed'" not in sql                  # v8's wider rule is not used


def test_hidden_data_is_no_dashboard(monkeypatch):
    # The lender outcome is chat data; it is a page only as a tab of the
    # Lenders group (flag LENDER_DASHBOARDS), never listed on its own.
    from app import lenders
    monkeypatch.setitem(flags._cache["rollouts"], lenders.FLAG, "off")
    client = TestClient(app)
    token = {"Authorization": "Bearer " + auth.issue_token("qa", "TESTER", "pw-qa")}
    assert lender_outcome.SLUG not in [d["slug"] for d in client.get("/api/explore", headers=token).json()["dashboards"]]
    assert client.get(f"/api/explore/{lender_outcome.SLUG}", headers=token).status_code == 404
    monkeypatch.delitem(explore.GROUPS, lenders.GROUP)              # no group holds it: no page at all
    assert client.get(f"/explore/{lender_outcome.SLUG}").status_code == 404


def test_the_lender_outcome_card_states_the_sql_rules():
    kb = KnowledgeCards(load_cards(str(Path(__file__).resolve().parents[1] / "knowledge" / "cards.json")))
    card = kb.by_id["term_lender_outcome"]["text"]
    sql = lender_outcome.outcome_sql()
    for word in ("EXT_FAILURE", "SANCTIONED", "IN_PROGRESS", "patient relation not found", "fathers name required",
                 "residence type required", "approved_limit"):
        assert word in card and word in sql, word
    assert "Never add lenders together" in card
    assert {"rule_medical_loan_base", "rule_disbursal_validity"} <= set(kb.refs["term_lender_outcome"])
