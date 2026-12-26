"""Weekly Review 2.0 (app/weekly_review.py; flag WEEKLY_REVIEW): QuickSight's
Weekly Review as one dashboard with three tabs. The page's arithmetic is
checked by running the real page script (Node) on a small snapshot whose
numbers are worked out by hand below."""
import html
import json
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import auth, explore, flags, weekly_review as wr
from app.main import app
from app.sql_guard import _validate_sql
from pagejs import explore_script

ROOT = Path(__file__).resolve().parents[1]
USERS = {"rh": {"password": "pw-rh", "role": "RH"},
         "qa": {"password": "pw-qa", "role": "TESTER"}}
TABS = [wr.HOSPITALS, wr.BDS, wr.LENDERS]


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(auth, "USERS", USERS)
    monkeypatch.setattr(flags.DEPS, "pool", None)
    monkeypatch.setattr(explore.DEPS, "pool", None)
    saved = dict(flags._cache["rollouts"])
    explore._memory.clear()
    explore._parsed.clear()
    wr._shared.clear()
    yield
    explore._memory.clear()
    explore._parsed.clear()
    wr._shared.clear()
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
def test_hidden_for_a_non_tester(client):
    assert flags.FLAGS[wr.FLAG]["default"] == "TESTER"
    rh = listed(client, "rh")
    assert wr.GROUP not in rh and not set(TABS) & set(rh)
    for slug in TABS:
        assert client.get(f"/api/explore/{slug}", headers=bearer("rh")).status_code == 404
        assert client.get(f"/api/explore/{slug}/tabs", headers=bearer("rh")).status_code == 404


def test_testers_see_one_dashboard_with_quicksights_three_tabs(client):
    qa = listed(client, "qa")
    assert wr.GROUP in qa and not set(TABS) & set(qa)
    assert qa[wr.GROUP]["title"] == "Weekly Review 2.0"
    assert qa[wr.GROUP]["tabs"] == ["Existing Partnerships", "BD Tenure wise", "Lender Wise Do & Amount"]
    tabs = client.get(f"/api/explore/{wr.BDS}/tabs", headers=bearer("qa")).json()
    assert tabs["group"] == wr.GROUP and [t["slug"] for t in tabs["tabs"]] == TABS
    r = client.get(f"/explore/{wr.GROUP}", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == f"/explore/{wr.HOSPITALS}"


def test_released_and_turned_off(client):
    flags._cache["rollouts"][wr.FLAG] = "on"
    assert wr.GROUP in listed(client, "rh")
    flags._cache["rollouts"][wr.FLAG] = "off"
    assert wr.GROUP not in listed(client, "qa")


def test_chat_opens_the_group():
    assert explore.match_dashboard_question("open the weekly review dashboard") == wr.GROUP
    assert explore.match_dashboard_question("show the bd tenure dashboard") == wr.BDS


def test_knowledge_cards_give_chat_the_dashboards_rules():
    from app.rag import KnowledgeCards, load_cards
    kb = KnowledgeCards(load_cards(str(ROOT / "knowledge" / "cards.json")))
    ids = ["term_weekly_review", "term_weekly_review_comparisons", "term_weekly_review_tenure", "term_weekly_review_lender"]
    assert all(kb.by_id[i]["type"] == "term" for i in ids)
    # any one of them brings the others (cited by title)
    for i in ids:
        assert set(ids) <= {c["id"] for c in kb.expand([i])}
    base = kb.by_id["term_weekly_review"]["text"]
    assert "only when the question names the weekly review" in base          # the defaults stay the default
    assert "'System Account'" in base and "System Account" in wr.NOT_SYSTEM
    assert "ORDER BY application_id, created_at DESC" in base and "ORDER BY application_id, created_at DESC" in wr.ASSIGNED
    assert "DISTINCT ON (bb.mobile, DATE_TRUNC('month', ae.created_at AT TIME ZONE 'Asia/Kolkata'))" in base
    assert "any channel (no aa.source_channel_id condition)" in base and "aa.source_channel_id IS NULL" not in wr.do_sql()
    tenure = kb.by_id["term_weekly_review_tenure"]["text"]
    assert "/ 30)" in tenure and "'hospital tenure'" not in tenure       # does not pull in the default tenure card
    assert "divided by how many of those three months are on or after the start month" in kb.by_id["term_weekly_review_comparisons"]["text"]
    assert "FNDA, FNDD, FNDC, FNDB" in kb.by_id["term_weekly_review_lender"]["text"]


# ── the queries ─────────────────────────────────────────────────────────
@pytest.mark.parametrize("tz", ["Asia/Kolkata", "UTC"])
def test_queries_pass_the_sql_guard(tz):
    for sql in (wr.qec_sql(tz), wr.do_sql(tz), wr.target_sql(tz), wr.partners_sql(tz)):
        assert _validate_sql(sql) is None
        assert "System Account" in sql                                  # left out everywhere


def test_queries_count_in_ist_by_default():
    for sql in (wr.qec_sql(), wr.do_sql(), wr.target_sql(), wr.partners_sql()):
        assert "'UTC'" not in sql
    assert "(hh.agreement_date AT TIME ZONE 'Asia/Kolkata')::date" in wr.qec_sql()     # a timestamp: its IST day
    assert "(au.date_joined AT TIME ZONE 'Asia/Kolkata')::date" in wr.do_sql()
    q = wr.qec_sql()
    assert "DISTINCT ON (bb.mobile, date_trunc('month', ae.created_at AT TIME ZONE 'Asia/Kolkata'))" in q
    assert "case_lender_link" in q and "aa.source_channel_id IS NULL" in q
    assert "aa.source_channel_id IS NULL" not in wr.do_sql()                   # DO: any channel, as QuickSight


def _who(h, b, city="BANGALORE"):
    return {"provider_id": f"h{h}", "hospital": f"Hospital {h}", "city": city, "agreement_date": "2026-08-28",
            "bd_id": b, "bd": f"BD {b}", "date_joined": "2026-09-15"}


def test_collect_shape(monkeypatch):
    def run(sql):
        if "first_qec" in sql:
            return [{"day": "2026-11-03", **_who(1, 7)}, {"day": "2024-12-31", **_who(1, 7)}]   # before DATA_FROM: dropped
        if "hh.id IN" in sql:
            return [{"provider_id": "h1", "hospital": "Hospital 1", "city": "BANGALORE", "agreement_date": "2026-08-28"},
                    {"provider_id": "h9", "hospital": "Hospital 9", "city": None, "agreement_date": None}]
        if "SUM(CASE" in sql:
            return [{"year": 2026, "month": 11, "qec_t": 10, "do_t": 2, "amt_t": 1000, **_who(1, 7)}]
        return [{"day": "2026-11-10", "amount": 100, "lender": "FNDA", "borrower": 4, **_who(1, 7)}]
    monkeypatch.setattr(explore, "_run", run)
    monkeypatch.setattr(explore, "_calendar_json", lambda: {})
    s = wr.build_performance()
    assert s["start"] == "2025-04-01" and s["tz"] == "Asia/Kolkata"
    assert s["qec"] == {"d": [(wr.dt.date(2026, 11, 3) - wr.START).days], "h": [0], "b": [0]}
    assert s["do"]["k"] == [4] and s["do"]["l"] == [s["lenders"].index("FNDA")] and s["do"]["a"] == [100]
    assert s["targets"]["q"] == [10] and s["months"] == ["2026-11"]
    assert s["partners"]["h"] == [0, 1] and s["h_agreed"] == ["2026-08-28", None] and s["b_joined"] == ["2026-09-15"]
    assert "mobile" not in json.dumps(s)                                 # no personal data
    lend = wr.build_lenders()
    assert "do" in lend and not {"qec", "targets", "partners", "months"} & set(lend)


# ── the page's arithmetic (real page script, hand-worked numbers) ───────
START = wr.dt.date(2025, 4, 1)


def day(s):
    return (wr.dt.date.fromisoformat(s) - START).days


# Alpha (agreed 28 Aug 2026: M2) and BD Xavier (joined 15 Sep 2026: M2), Bangalore;
# Beta (agreed 2020, no activity: listed with zeros); Gamma and BD Yamini (no
# target), Mumbai. Dates 1-24 Nov 2026: 20 of 25 working days, so targets x 0.8.
SNAP = {
    "version": 1, "start": "2025-04-01", "today": "2026-11-24", "tz": "Asia/Kolkata", "calendar": {},
    "cities": ["BANGALORE", "MUMBAI"], "hospitals": [["Alpha", 0], ["Beta", 0], ["Gamma", 1]],
    "bds": ["Xavier", "Yamini"], "lenders": ["FNDA", "FNDC"], "months": ["2026-11"],
    "h_agreed": ["2026-08-28", "2020-01-01", "2024-01-01"], "b_joined": ["2026-09-15", "2025-01-10"],
    "qec": {"d": [day("2026-11-03")] * 4 + [day("2026-10-05")] * 2 + [day("2026-09-02"), day("2026-11-04")],
            "h": [0] * 7 + [2], "b": [0] * 7 + [1]},
    "do": {"d": [day("2026-11-10"), day("2026-10-10"), day("2026-09-10"), day("2026-09-11"), day("2026-11-12")],
           "h": [0, 0, 0, 0, 2], "b": [0, 0, 0, 0, 1], "l": [0, 0, 1, 1, 1], "a": [100, 50, 30, 20, 70], "k": [1, 1, 1, 2, 3]},
    "targets": {"m": [0], "h": [0], "b": [0], "q": [10], "c": [2], "g": [1000]},
    "partners": {"h": [0, 1, 2]},
}
REGIONS = {"regions": ["North", "South", "Other", "No city"], "city_region": {"BANGALORE": "South", "MUMBAI": "North"}}
HARNESS = r"""
const fs = require('fs');
const [, , pageFile, slug, snapFile, regFile] = process.argv;
const snap = JSON.parse(fs.readFileSync(snapFile, 'utf8')), regions = JSON.parse(fs.readFileSync(regFile, 'utf8'));
Date.now = () => Date.parse('2026-11-24T10:00:00Z');
const dummy = () => ({ onclick: null, classList: { add() {}, remove() {}, toggle() {} }, addEventListener() {}, dataset: {}, style: {} });
const els = {};
const el = (id) => els[id] || (els[id] = { innerHTML: '', textContent: '', classList: { add() {}, remove() {}, toggle() {} }, addEventListener() {},
    querySelector: () => dummy(), querySelectorAll: () => [], dataset: {}, style: {}, appendChild() {} });
global.document = { getElementById: el, body: { dataset: { slug }, classList: { toggle() {} } }, addEventListener() {}, querySelector: () => null, querySelectorAll: () => [] };
global.window = { addEventListener() {} };
global.location = { hash: '#' + encodeURIComponent(JSON.stringify({ f: '2026-11-01', t: '2026-11-24' })), href: '' };
global.history = { replaceState() {} }; global.getComputedStyle = () => ({ getPropertyValue: () => '' });
global.setInterval = () => 0; global.AIATheme = { bindButton() {} };
global.AIAAuth = { get: () => ({ token: 't' }), api: async (url) => {
    if (url === '/api/me') return { username: 'qa', role: 'TESTER' };
    if (url === '/api/flags') return {};
    if (url.endsWith('/tabs')) return { group: null, tabs: [] };
    if (url === '/api/explore/regions') return regions;
    return snap;
} };
new Function(fs.readFileSync(pageFile, 'utf8'))();
setTimeout(() => process.stdout.write(el('body').innerHTML), 200);
"""


class _Cards(HTMLParser):
    """Each table card: its title and rows, as {name: [(text, class), ...]}, plus the total row."""
    def __init__(self):
        super().__init__(); self.cards = []; self.cell = None; self.row = None; self.title = False; self.part = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "div" and "text-sm font-semibold" in (a.get("class") or ""):
            self.cards.append({"title": "", "rows": {}, "total": None}); self.title = True
        elif tag in ("thead", "tbody", "tfoot"): self.part = tag
        elif tag == "tr": self.row = []
        elif tag in ("td", "th"): self.cell = ["", a.get("class") or ""]

    def handle_endtag(self, tag):
        if tag == "div" and self.title: self.title = False
        elif tag in ("td", "th") and self.cell is not None:
            self.row.append((html.unescape(self.cell[0]).strip(), self.cell[1])); self.cell = None
        elif tag == "tr" and self.row is not None:
            if self.part == "tbody": self.cards[-1]["rows"][self.row[0][0]] = self.row[1:]
            elif self.part == "tfoot": self.cards[-1]["total"] = self.row[1:]
            self.row = None

    def handle_data(self, data):
        if self.cell is not None: self.cell[0] += data
        elif self.title and self.cards: self.cards[-1]["title"] += data


def render(slug, tmp_path):
    (tmp_path / "page.js").write_text(explore_script(), encoding="utf-8")
    (tmp_path / "h.js").write_text(HARNESS, encoding="utf-8")
    (tmp_path / "snap.json").write_text(json.dumps(SNAP), encoding="utf-8")
    (tmp_path / "reg.json").write_text(json.dumps(REGIONS), encoding="utf-8")
    r = subprocess.run([shutil.which("node"), str(tmp_path / "h.js"), str(tmp_path / "page.js"), slug,
                        str(tmp_path / "snap.json"), str(tmp_path / "reg.json")], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr[-800:]
    p = _Cards(); p.feed(r.stdout)
    return [c for c in p.cards if c["rows"] or c["total"]]


needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


@needs_node
def test_existing_partnerships_numbers(tmp_path):
    cards = render(wr.HOSPITALS, tmp_path)
    assert [c["title"].split("·")[0].strip() for c in cards] == ["Hospital wise Performance (M1-M6)", "Hospital wise Performance (M7 ONWARDS)"]
    alpha = [t for t, _ in cards[0]["rows"]["Alpha"]]
    # city, tenure | QEC: T 10x0.8, 4, TvA, 3M avg (2+1+0)/3 = 1, LMTD 2 | DO: T 1.6, 1 unique,
    # 3M avg = 2 unique borrowers over Aug-Oct / 3 | amount: T 800, 100, 3M avg (50+50+0)/3, LMTD 50
    assert alpha == ["Bangalore", "M2", "8", "4", "50%", "300%", "100%", "1.6", "1", "62.5%", "50%", "0%",
                     "₹800", "₹100", "12.5%", "200%", "100%"]
    cls = [c for _, c in cards[0]["rows"]["Alpha"]]
    assert "wr-r" in cls[4] and "wr-g" in cls[5] and "wr-g" in cls[10]      # TvA 50% red; growth 300% and 50% green
    assert "wr-g" not in cls[3] and "wr-r" not in cls[3]                     # counts are not coloured
    assert list(cards[1]["rows"]) == ["Gamma", "Beta"]                         # a dormant partner is listed with zeros
    beta = [t for t, _ in cards[1]["rows"]["Beta"]]
    assert beta[:4] == ["Bangalore", f"M{(wr.dt.date(2026, 11, 24) - wr.dt.date(2020, 1, 1)).days // 30}", "0", "0"]
    gamma = [t for t, _ in cards[1]["rows"]["Gamma"]]
    assert gamma[3:5] == ["1", ""] and gamma[13] == "₹70"                      # no target: TvA blank
    assert [t for t, _ in cards[1]["total"]][:2] == ["", ""]                   # no city or tenure on a total


@needs_node
def test_bd_tenure_wise_numbers(tmp_path):
    cards = render(wr.BDS, tmp_path)
    assert [c["title"].split("·")[0].strip() for c in cards] == ["BD Performance (M0, M1 & M2)", "BDs with activity but no target (not in QuickSight)"]
    x = [t for t, _ in cards[0]["rows"]["Xavier"]]
    # joined Sep: the 3M average divides by 2 (Sep, Oct): QEC (2+1)/2, DO 2 unique / 2, amount (50+50)/2
    assert x[:2] == ["Bangalore", "M2"] and x[5] == "166.67%" and x[10] == "0%" and x[15] == "100%"
    y = [t for t, _ in cards[1]["rows"]["Yamini"]]
    assert y[:4] == ["Mumbai", "M22", "0", "1"]


@needs_node
def test_lender_wise_numbers(tmp_path):
    card = render(wr.LENDERS, tmp_path)[0]
    assert list(card["rows"]) == ["FNDA", "FNDC"]                              # the Lenders tabs' order
    assert [t for t, _ in card["rows"]["FNDA"]] == ["1", "50%", "0%", "₹100", "59%", "100%", "₹100"]
    assert [t for t, _ in card["rows"]["FNDC"]] == ["1", "50%", "", "₹70", "41%", "", "₹70"]
    assert [t for t, _ in card["total"]][:2] == ["2", "100%"]                  # unique per lender, added up
