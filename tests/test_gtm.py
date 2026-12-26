"""GTM Summary (app/gtm.py; flag GTM_SUMMARY): QuickSight's GTM dashboard as
one dashboard with a tab per sheet, all reading one stored snapshot. The
page's arithmetic is checked by running the real page script (Node) on a
small snapshot whose numbers are worked out by hand below."""
import datetime as dt
import json
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from app import auth, dash_edits, explore, flags, gtm
from app.main import app
from app.sql_guard import _validate_sql
from pagejs import explore_script
from test_weekly_review import _Cards

USERS = {"rh": {"password": "pw-rh", "role": "RH"},
         "qa": {"password": "pw-qa", "role": "TESTER"}}
TABS = [t[0] for t in gtm.TABS]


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


# ── flag, grouping and the shared snapshot ──────────────────────────────
def test_hidden_for_a_non_tester(client):
    assert flags.FLAGS[gtm.FLAG]["default"] == "TESTER"
    rh = listed(client, "rh")
    assert gtm.GROUP not in rh and not set(TABS + [gtm.DATA]) & set(rh)
    for slug in TABS + [gtm.DATA]:
        assert client.get(f"/api/explore/{slug}", headers=bearer("rh")).status_code == 404
    assert client.get(f"/api/explore/{TABS[0]}/tabs", headers=bearer("rh")).status_code == 404


def test_testers_see_one_dashboard_with_quicksights_sheets(client):
    qa = listed(client, "qa")
    assert gtm.GROUP in qa and not set(TABS + [gtm.DATA]) & set(qa)
    assert qa[gtm.GROUP]["title"] == "GTM Summary"
    assert qa[gtm.GROUP]["tabs"][:4] == ["GTM Summary", "GTM Summary Current Report", "City Wise", "City Data"]
    assert len(qa[gtm.GROUP]["tabs"]) == 17 and "DRR" in qa[gtm.GROUP]["tabs"] and "RH KRA" in qa[gtm.GROUP]["tabs"]
    tabs = client.get(f"/api/explore/{gtm.TABS[5][0]}/tabs", headers=bearer("qa")).json()
    assert tabs["group"] == gtm.GROUP and [t["slug"] for t in tabs["tabs"]] == TABS
    assert client.get(f"/api/explore/{gtm.DATA}", headers=bearer("qa")).status_code == 404     # data only, no page
    r = client.get(f"/explore/{gtm.GROUP}", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == f"/explore/{TABS[0]}"


def test_released_and_turned_off(client):
    flags._cache["rollouts"][gtm.FLAG] = "on"
    assert gtm.GROUP in listed(client, "rh")
    flags._cache["rollouts"][gtm.FLAG] = "off"
    assert gtm.GROUP not in listed(client, "qa")


def test_every_tab_reads_one_snapshot_built_once(client, monkeypatch):
    built = []
    monkeypatch.setitem(explore.DASHBOARDS[gtm.DATA], "build", lambda: built.append(1) or {"start": "2024-04-01", "rows": [1, 2]})
    bodies = {client.get(f"/api/explore/{slug}", headers=bearer("qa")).content for slug in TABS}
    assert len(built) == 1 and len(bodies) == 1
    assert set(explore._memory) == {gtm.DATA}                                   # stored once, under the data slug
    assert explore.snapshot_data(TABS[3])["rows"] == [1, 2]                     # chat answers read the same one
    assert client.post(f"/api/explore/{TABS[2]}/refresh", headers=bearer("qa")).status_code == 403   # admins only


def test_chat_opens_the_group_and_tabs():
    assert explore.match_dashboard_question("open the gtm dashboard") == gtm.GROUP
    assert explore.match_dashboard_question("show me the rh kra dashboard") == "gtm-rh-kra"
    assert explore.match_dashboard_question("open daily qec and disb dashboard") == "gtm-daily"
    assert explore.match_dashboard_question("which cities are below drr today?") is None    # the DRR bulletin is untouched


# ── the queries ─────────────────────────────────────────────────────────
@pytest.mark.parametrize("tz", ["Asia/Kolkata", "UTC"])
def test_queries_pass_the_sql_guard(tz):
    for sql in (gtm.qec_sql(tz), gtm.do_sql(tz), gtm.target_sql(tz)):
        assert _validate_sql(sql) is None
        assert "System Account" in sql


def test_queries_follow_quicksights_dataset():
    q, d = gtm.qec_sql(), gtm.do_sql()
    assert "'UTC'" not in q + d + gtm.target_sql()                              # IST, as Weekly Review 2.0
    assert "DISTINCT ON (bb.mobile, date_trunc('month', ae.created_at AT TIME ZONE 'Asia/Kolkata'))" in q
    assert "aa.source_channel_id IS NULL" in q and "aa.source_channel_id IS NULL" not in d    # DO: any channel
    # One RAG per application, Amber first (what QuickSight's exports show).
    assert q.index("THEN 'AMBER'") < q.index("THEN 'GREEN'") < q.index("THEN 'RED'")
    assert "client_cosigner" in q and "DENSE_RANK() OVER (ORDER BY bcb.mobile)" in q    # patients, anonymous
    assert "ld.rules_status" in d and "ld.settled_on" in d
    # A QEC with no lender row counts (question 1159's LEFT JOIN), as NO_LENDER.
    assert "LEFT JOIN app_rag r ON r.application_id = aa.id" in q and "COALESCE(r.rag, 'NO_LENDER')" in q
    assert "bb.mobile AS" not in q + d and "bcb.mobile AS" not in q             # no mobile number leaves the database


def test_collect_shape(monkeypatch):
    who = {"provider_id": "h1", "hospital": "Summit X", "city": "AMRITSAR", "category": "summit_flagship", "provider_type": "summit",
           "bd_id": 7, "bd": "Asha"}

    def run(sql):
        if "first_qec" in sql:
            return [{**who, "day": "2026-11-03", "status": "AMBER", "lead_source": "⁠Insurance desk ", "department": "Surgery", "patient": 4},
                    {**who, "day": "2024-03-30", "status": "GREEN", "lead_source": None, "department": None, "patient": None}]
        if "payout_event" in sql:
            return [{**who, "day": "2026-11-05", "settled_day": None, "amount": "100.5", "lender": "fnda", "status": "NA",
                     "lead_source": "Insurance desk", "department": "Surgery", "borrower": 9}]
        return [{**who, "year": 2026, "month": 11, "qec_t": 5, "do_t": 2, "amt_t": 1000},
                {**who, "year": 2026, "month": 10, "qec_t": 0, "do_t": 0, "amt_t": 0}]

    monkeypatch.setattr(explore, "_run", run)
    monkeypatch.setattr(explore.DEPS, "calendar", lambda: {dt.date(2026, 11, 14): False})
    s = gtm.collect()
    day = (dt.date(2026, 11, 3) - gtm.START).days
    assert s["qec"] == {"d": [day], "h": [0], "b": [0], "s": [1], "p": [4], "ls": [0], "dp": [0]}     # before START: dropped
    assert s["leads"] == ["Insurance desk"]                                    # invisible characters cleaned, one source
    assert s["do"]["sd"] == [None] and s["do"]["s"] == [3] and s["do"]["a"] == [100.5]                # NA -> Others
    assert s["targets"]["q"] == [5] and s["months"] == ["2026-11"]             # an all-zero target row is skipped
    assert s["cities"] == ["AMRITSAR"] and s["cgroups"] == ["DELHI"] and s["city_cgroup"] == [0]       # QuickSight's City_Group
    assert s["cats"] == ["summit_flagship"] and s["h_cat"] == [0] and s["types"] == ["summit"] and s["h_type"] == [0]
    assert s["calendar"] == {"2026-11-14": False} and s["start"] == "2024-04-01"


def test_a_qec_with_no_active_lender(monkeypatch):
    """The hospital had no active lender at QEC time, so the application has no
    lender row: it still counts as a QEC (NO_LENDER), never Green / Amber / Red.
    A disbursal always has a lender, so its rules_status never becomes NO_LENDER."""
    who = {"provider_id": "h1", "hospital": "Metro Care", "city": "BANGALORE", "category": "mid_market", "provider_type": "non-summit",
           "bd_id": 7, "bd": "Asha"}

    def run(sql):
        if "first_qec" in sql:
            return [{**who, "day": "2026-11-03", "status": "NO_LENDER", "lead_source": None, "department": None, "patient": None},
                    {**who, "day": "2026-11-04", "status": "GREEN", "lead_source": None, "department": None, "patient": None}]
        if "payout_event" in sql:
            return [{**who, "day": "2026-11-05", "settled_day": None, "amount": "1", "lender": "fnda", "status": "NO_LENDER",
                     "lead_source": None, "department": None, "borrower": 1}]
        return []

    monkeypatch.setattr(explore, "_run", run)
    monkeypatch.setattr(explore.DEPS, "calendar", lambda: {})
    s = gtm.collect()
    assert s["statuses"][4] == "NO_LENDER" and s["qec"]["s"] == [4, 0]
    assert s["do"]["s"] == [3]                                                 # Others, never the QEC-only status


# ── the page's arithmetic (Node) ────────────────────────────────────────
D0 = dt.date(2024, 4, 1)
day = lambda s: (dt.date.fromisoformat(s) - D0).days
# Cities: Delhi and Amritsar (one city group: DELHI), Bangalore, Lucknow. Hospitals: 0 Summit Delhi (summit),
# 1 Northstar Amritsar, 2 Metro Care, 3 City Care (non-summit). BDs: 0 Asha, 1 Bala, 2 Chitra.
# Dates 1-24 Nov 2026 (today 24 Nov): 20 working days of November's 25; LMTD 1-24 Oct.
SNAP = {
    "start": "2024-04-01", "today": "2026-11-24", "built_at": "2026-11-24T09:00:00+00:00", "calendar": {},
    "cities": ["DELHI", "AMRITSAR", "BANGALORE", "LUCKNOW"], "cgroups": ["DELHI", "BANGALORE", "LUCKNOW"], "city_cgroup": [0, 0, 1, 2],
    "hospitals": [["Summit Delhi", 0], ["Northstar Amritsar", 1], ["Metro Care", 2], ["City Care", 3]],
    "cats": ["summit_flagship", "mid_market"], "h_cat": [0, 1, 1, 1], "types": ["summit", "non-summit"], "h_type": [0, 1, 1, 1],
    "bds": ["Asha", "Bala", "Chitra"], "lenders": ["FNDA"], "months": ["2026-10", "2026-11"],
    "statuses": ["GREEN", "AMBER", "RED", "OTHERS", "NO_LENDER"], "leads": ["Billing Desk", "Inbound"], "departments": ["Surgery", "Medicine"],
    "qec": {  # Delhi 3 (Green, Amber, Red), Amritsar 1 Green, Bangalore Nov 4 (2 on the 24th; 23 Nov no lender), Oct 4, Delhi 30 Oct
        "d": [day("2026-11-03"), day("2026-11-03"), day("2026-11-23"), day("2026-11-10"), day("2026-11-05"), day("2026-11-23"), day("2026-11-24"), day("2026-11-24"),
              day("2026-10-02"), day("2026-10-05"), day("2026-10-12"), day("2026-10-20"), day("2026-10-30")],
        "h": [0, 0, 0, 1, 2, 2, 2, 2, 2, 2, 2, 2, 0], "b": [0, 0, 0, 0, 1, 1, 2, 2, 1, 1, 1, 1, 0],
        "s": [0, 1, 2, 0, 0, 4, 0, 0, 0, 0, 0, 0, 0], "p": [1, 2, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12],
        "ls": [0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0], "dp": [0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0]},
    "do": {  # Delhi: 5 Nov (settled 6 Nov) and 23 Nov, the same borrower; Bangalore: 24 Nov (settled), 10 Oct (settled 12 Oct), 20 Oct (settled 3 Nov)
        "d": [day("2026-11-05"), day("2026-11-23"), day("2026-11-24"), day("2026-10-10"), day("2026-10-20")],
        "sd": [day("2026-11-06"), None, day("2026-11-24"), day("2026-10-12"), day("2026-11-03")],
        "h": [0, 0, 2, 2, 2], "b": [0, 0, 1, 1, 1], "a": [300000, 200000, 500000, 400000, 100000], "k": [7, 7, 8, 9, 10],
        "s": [0, 3, 1, 0, 0], "l": [0, 0, 0, 0, 0], "ls": [0, 0, 0, 0, 0], "dp": [0, 0, 0, 0, 0]},
    "targets": {  # Nov: Delhi/Asha 25 QEC, 10 DO, 10 L; Amritsar/Asha 5 QEC; Bangalore/Bala 50, 20, 20 L. Oct: Bangalore/Bala and /Chitra
        "m": [1, 1, 1, 0, 0], "h": [0, 1, 2, 2, 2], "b": [0, 0, 1, 1, 2],
        "q": [25, 5, 50, 40, 10], "c": [10, 0, 20, 10, 0], "g": [1000000, 0, 2000000, 1000000, 0]},
}
REGIONS = {"regions": ["North", "South", "RoI", "Other", "Excluded", "No city"],
           "city_region": {"DELHI": "North", "AMRITSAR": "North", "BANGALORE": "South", "LUCKNOW": "RoI"}}
HARNESS = r"""
const fs = require('fs');
const [, , pageFile, slug, snapFile, regFile, state] = process.argv;
const snap = JSON.parse(fs.readFileSync(snapFile, 'utf8')), regions = JSON.parse(fs.readFileSync(regFile, 'utf8'));
Date.now = () => Date.parse('2026-11-24T10:00:00Z');
const dummy = () => ({ onclick: null, classList: { add() {}, remove() {}, toggle() {} }, addEventListener() {}, dataset: {}, style: {} });
const els = {};
const el = (id) => els[id] || (els[id] = { innerHTML: '', textContent: '', classList: { add() {}, remove() {}, toggle() {} }, addEventListener() {},
    querySelector: () => dummy(), querySelectorAll: () => [], dataset: {}, style: {}, appendChild() {} });
global.document = { getElementById: el, body: { dataset: { slug }, classList: { toggle() {} } }, addEventListener() {}, querySelector: () => null, querySelectorAll: () => [] };
global.window = { addEventListener() {} };
global.location = { hash: '#' + encodeURIComponent(state), href: '', search: '' };
global.history = { replaceState() {} }; global.getComputedStyle = () => ({ getPropertyValue: () => '' });
global.setInterval = () => 0; global.AIATheme = { bindButton() {} };
global.AIAAuth = { get: () => ({ token: 't' }), api: async (url) => {
    if (url === '/api/me') return { username: 'qa', role: 'TESTER' };
    if (url === '/api/flags') return {};
    if (url.endsWith('/tabs')) return { group: null, tabs: [] };
    if (url === '/api/explore/regions') return regions;
    return JSON.parse(JSON.stringify(snap));
} };
new Function(fs.readFileSync(pageFile, 'utf8'))();
setTimeout(() => process.stdout.write(el('body').innerHTML), 300);
"""
NOV = {"f": "2026-11-01", "t": "2026-11-24"}
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def render(slug, tmp_path, state=None):
    (tmp_path / "page.js").write_text(explore_script(), encoding="utf-8")
    (tmp_path / "h.js").write_text(HARNESS, encoding="utf-8")
    (tmp_path / "snap.json").write_text(json.dumps(SNAP), encoding="utf-8")
    (tmp_path / "reg.json").write_text(json.dumps(REGIONS), encoding="utf-8")
    r = subprocess.run([shutil.which("node"), str(tmp_path / "h.js"), str(tmp_path / "page.js"), slug, str(tmp_path / "snap.json"),
                        str(tmp_path / "reg.json"), json.dumps(state or NOV)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr[-800:]
    p = _Cards(); p.feed(r.stdout)
    cards = [c for c in p.cards if c["rows"] or c["total"]]
    return {name: [t for t, _ in cells] for name, cells in cards[0]["rows"].items()}, [t for t, _ in cards[0]["total"]], cards[0]


@needs_node
def test_city_wise(tmp_path):
    rows, total, _ = render("gtm-city-wise", tmp_path)
    assert set(rows) == {"DELHI", "BANGALORE"}                                  # Amritsar counts under Delhi (City_Group)
    # Region | QEC T 25+5, MTD T x 20/25, A 4, % A 4/24, P 4 x 25/20, Green 2, Amber 1, no active lender 0 | DO Cnt T 10, MTD T 8, A 2, Unq % 1/8, P 2.5,
    # Green 1, Green % 1/2, Amber 0, Amber % 0/1 | Disb/qec T 10/30, Disb/Qec A 2/4 | amount T 10 L, MTD 8 L, A 5 L, 62.5%, P 6.25 L |
    # settled 1, 3 L, 60% | ATS 5 L / 1 borrower
    assert rows["DELHI"] == ["North", "30", "24", "4", "17%", "5", "2", "1", "0", "10", "8", "2", "13%", "3", "1", "50%", "0", "0%",
                             "33%", "50%", "₹10.00 L", "₹8.00 L", "₹5.00 L", "63%", "₹6.25 L", "1", "₹3.00 L", "60%", "₹5,00,000"]
    blr = rows["BANGALORE"]
    assert blr[:6] == ["South", "50", "40", "4", "10%", "5"] and blr[25:28] == ["2", "₹6.00 L", "120%"]   # the 3 Nov settlement of an October DO counts
    assert blr[6:9] == ["3", "0", "1"]                  # Green 3 + no lender 1 (23 Nov) = QEC A 4; never Green / Amber
    assert total[3] == "8" and total[8] == "1" and total[25] == "3"


@needs_node
def test_account_wise_shows_no_active_lender_under_others(tmp_path):
    rows, total, card = render("gtm-hospital-wise", tmp_path)
    # Metro Care, Nov: QEC A 4 = Green 3 + no active lender 1 (23 Nov). Region, City, category, type | QEC T, MTD T, A, % A |
    # Green, Green %, P | Amber, Amber % | Red, Red % | Others, Others %, Others: No active lender
    blr = rows["Metro Care"]
    assert blr[6] == "4" and blr[8:10] == ["3", "75%"] and blr[11:15] == ["0", "0%", "0", "0%"]
    assert blr[15:18] == ["1", "25%", "1"]                                      # Green + Amber + Red + Others = QEC A
    assert rows["Summit Delhi"][15:18] == ["0", "0%", "0"]
    assert total[15] == "1" and total[17] == "1"
    labels = {c["id"]: c["label"] for c in dash_edits.CATALOGUE["gtm-hospital-wise"]}
    assert labels["qO"] == "QEC Others" and labels["qN"] == "QEC Others: No active lender"


@needs_node
def test_drr_on_the_last_date(tmp_path):
    rows, _, card = render("gtm-drr", tmp_path, {**NOV, "m": "qec"})
    # Bangalore: Overall T 50, MTD T 40, achieved 4; DRR = (50 - 2 before the 24th) / 6 working days (24-30 Nov) = 8; today 2 -> 25%
    assert rows["BANGALORE"] == ["50", "40", "4", "10%", "8", "2", "25%"]
    assert rows["DELHI"] == ["25", "20", "3", "15%", "3.67", "0", "0%"]      # (25 - 3 before the 24th) / 6
    rows, _, _ = render("gtm-drr", tmp_path, {**NOV, "m": "st"})
    assert rows["BANGALORE"][:3] == ["18", "14.4", "2"]                         # settled count target = 90% of DO count's


@needs_node
def test_mtd_against_lmtd_and_per_bd(tmp_path):
    rows, _, _ = render("gtm-mtd-lmtd", tmp_path)
    # QEC 4 vs 4 | unique DO 1 vs 2 (10 and 20 Oct) | amount 5 L vs 5 L | settled 2 vs 1 (12 Oct)
    assert rows["BANGALORE"] == ["4", "4", "0%", "1", "2", "-50%", "₹5.00 L", "₹5.00 L", "0%", "2", "1", "100%"]
    rows, _, _ = render("gtm-per-bd", tmp_path)
    # BDs with a target: Nov 1 (Bala), Oct 2 (Bala, Chitra); QEC per BD 4 vs 2
    assert rows["BANGALORE"][:5] == ["1", "2", "4", "2", "100%"]
    assert "North" in rows and "South" in rows and "RoI" not in rows            # Region_Grouped: South, else North


@needs_node
def test_daily_zero_days(tmp_path):
    rows, _, _ = render("gtm-daily", tmp_path)
    # Bala: QEC 5 and 23 Nov, DO 24 Nov; 20 working days -> 18 and 19 with none; then 24 Nov: 0 QEC, 1 DO
    assert rows["Bala"][:6] == ["2", "1", "18", "19", "0", "1"]
    assert rows["Chitra"][:6] == ["2", "0", "19", "20", "2", "0"]


@needs_node
def test_rh_and_cl_kra(tmp_path):
    rows, total, _ = render("gtm-rh-kra", tmp_path)
    # Bangalore: settled T 18, non-Summit 2 (11.11%), settled 2; no city at 80%
    assert rows["BANGALORE"][:5] == ["18", "2", "11.11%", "2", "11%"] and rows["BANGALORE"][7:] == ["0", "1", "0%"]
    assert rows["DELHI"][1] == "0"                                              # Summit Delhi is an Summit hospital
    assert total[7:9] == ["0", "2"]
    rows, _, _ = render("gtm-cl-kra", tmp_path)
    assert rows["BANGALORE"][-3:] == ["1", "0", "0%"]                           # Bala: 2 settled of 18 -> below 80%


@needs_node
def test_month_on_month(tmp_path):
    rows, _, card = render("gtm-account-mom", tmp_path, {"f": "2026-10-01", "t": "2026-11-24", "m": "m_qec", "n": 0})
    assert rows["BANGALORE"] == ["8", "4", "4"]                                 # Total, Nov 2026, Oct 2026
    rows, _, _ = render("gtm-account-mom", tmp_path, {"f": "2026-10-01", "t": "2026-11-24", "m": "m_ats", "n": 0})
    assert rows["BANGALORE"] == ["₹3,33,333", "₹5,00,000", "₹2,50,000"]          # amount ÷ unique borrowers


@needs_node
def test_every_column_sorts_and_shows_which(tmp_path):
    def page(state):
        (tmp_path / "page.js").write_text(explore_script(), encoding="utf-8")
        (tmp_path / "h.js").write_text(HARNESS, encoding="utf-8")
        (tmp_path / "snap.json").write_text(json.dumps(SNAP), encoding="utf-8")
        (tmp_path / "reg.json").write_text(json.dumps(REGIONS), encoding="utf-8")
        r = subprocess.run([shutil.which("node"), str(tmp_path / "h.js"), str(tmp_path / "page.js"), "gtm-hospital-wise", str(tmp_path / "snap.json"),
                            str(tmp_path / "reg.json"), json.dumps(state)], capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert r.returncode == 0, r.stderr[-800:]
        p = _Cards(); p.feed(r.stdout)
        return list(p.cards[[i for i, c in enumerate(p.cards) if c["rows"]][0]]["rows"]), r.stdout
    # A text column (the hospital's city) sorts A -> Z on the first click, Z -> A on the second.
    rows, html = page({**NOV, "s": "city", "d": -1})
    assert rows == ["Northstar Amritsar", "Metro Care", "Summit Delhi"]
    assert 'data-s="city" class=" " title="Click to sort">City<span class="sort-ind">▲</span>' in html
    rows, html = page({**NOV, "s": "city", "d": 1})
    assert rows == ["Summit Delhi", "Metro Care", "Northstar Amritsar"] and "sort-ind\">▼</span>" in html
    # No heading clicked: rows follow the measure picked in the tiles (QEC A, high to low), and its heading says so.
    rows, html = page(NOV)
    assert rows == ["Metro Care", "Summit Delhi", "Northstar Amritsar"]
    assert 'QEC A<span class="sort-ind">▼</span>' in html and html.count('class="sort-ind"') == 1
    assert "nosort" not in html                                                # every heading can be clicked
