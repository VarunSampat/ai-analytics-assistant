"""Your own copy of a fixed dashboard's table (app/copies.py; flag
TABLE_COPIES): the API, who can see what, the landing page, and the real page
script applying a copy's columns, names, order and period (Node)."""
import json
import re
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import auth, copies, explore, flags, home, weekly_review as wr
from app.main import app
from pagejs import explore_script
from test_weekly_review import REGIONS, SNAP, _Cards

ROOT = Path(__file__).resolve().parents[1]
USERS = {"rh": {"password": "pw-rh", "role": "RH"},
         "qa": {"password": "pw-qa", "role": "TESTER"},
         "qb": {"password": "pw-qb", "role": "TESTER"}}
CITY = "city-performance"
STATE = {"f": "2026-11-01", "t": "2026-11-24", "by": "hospital", "cs": {"hide": ["qtva"], "order": [], "names": {}}}


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(auth, "USERS", USERS)
    monkeypatch.setattr(flags.DEPS, "pool", None)
    monkeypatch.setattr(copies.DEPS, "pool", None)
    monkeypatch.setattr(home.DEPS, "pool", None)
    monkeypatch.setattr(home.dashboards, "list_dashboards", lambda a: {"dashboards": [], "can_manage_defaults": False})
    saved = dict(flags._cache["rollouts"])
    copies._mem.clear()
    yield
    copies._mem.clear()
    home._mem_favourites.clear()
    home._mem_usage.clear()
    flags._cache["rollouts"].clear()
    flags._cache["rollouts"].update(saved)


@pytest.fixture
def client():
    return TestClient(app)


def bearer(username):
    u = USERS[username]
    return {"Authorization": "Bearer " + auth.issue_token(username, u["role"], u["password"])}


def make(client, who="qa", slug=CITY, name="My city view", state=None):
    return client.post("/api/copies", headers=bearer(who), json={"slug": slug, "name": name, "state": state or STATE})


# ── flag ─────────────────────────────────────────────────────────────────
def test_hidden_for_a_non_tester(client):
    assert flags.FLAGS[copies.FLAG]["default"] == "TESTER"
    some = str(uuid.uuid4())
    assert client.get("/api/copies").status_code == 401
    assert client.get("/api/copies", headers=bearer("rh")).status_code == 404
    assert make(client, "rh").status_code == 404
    assert client.get(f"/api/copies/{some}", headers=bearer("rh")).status_code == 404
    assert client.put(f"/api/copies/{some}", headers=bearer("rh"), json={"name": "x"}).status_code == 404
    assert client.delete(f"/api/copies/{some}", headers=bearer("rh")).status_code == 404
    assert client.get("/api/flags", headers=bearer("rh")).json()[copies.FLAG] is False
    assert client.get("/api/flags", headers=bearer("qa")).json()[copies.FLAG] is True


def test_released_to_everyone(client):
    flags._cache["rollouts"][copies.FLAG] = "on"
    assert make(client, "rh").status_code == 200


def test_the_page_offers_edit_only_behind_the_flag():
    page = (ROOT / "templates" / "explore.html").read_text(encoding="utf-8")
    assert "COPIES = !!fl.TABLE_COPIES" in page
    assert "const editBtn = COPIES ? `<button type=\"button\" class=\"w-btn\" data-edit" in page
    assert "copyId = COPIES ?" in page                                      # ?copy= is ignored when off


# ── the API ──────────────────────────────────────────────────────────────
def test_save_open_change_delete(client):
    r = make(client)
    assert r.status_code == 200, r.text
    c = r.json()
    assert c["slug"] == CITY and c["name"] == "My city view" and c["url"] == f"/explore/{CITY}?copy={c['id']}"
    assert c["base"] == explore.DASHBOARDS[CITY]["title"]
    assert [x["id"] for x in client.get("/api/copies", headers=bearer("qa")).json()["copies"]] == [c["id"]]
    got = client.get(f"/api/copies/{c['id']}", headers=bearer("qa")).json()
    assert got["state"] == STATE
    new = {**STATE, "per": "mtd"}
    r = client.put(f"/api/copies/{c['id']}", headers=bearer("qa"), json={"name": "  Renamed   view ", "state": new})
    assert r.status_code == 200 and r.json()["name"] == "Renamed view"
    assert client.get(f"/api/copies/{c['id']}", headers=bearer("qa")).json()["state"] == new
    assert client.delete(f"/api/copies/{c['id']}", headers=bearer("qa")).status_code == 200
    assert client.get(f"/api/copies/{c['id']}", headers=bearer("qa")).status_code == 404
    assert client.get("/api/copies", headers=bearer("qa")).json()["copies"] == []


def test_a_tab_of_a_group_is_named_with_its_group(client):
    c = make(client, slug=wr.HOSPITALS).json()
    assert c["base"] == "Weekly Review 2.0 · Existing Partnerships"


def test_checks(client, monkeypatch):
    assert make(client, name="   ").status_code == 400
    assert make(client, name="x" * (copies.MAX_NAME + 1)).status_code == 400
    assert make(client, slug="no-such-dashboard").status_code == 404
    assert make(client, slug=wr.GROUP).status_code == 404                  # a group is not one table
    assert make(client, state={"big": "x" * copies.MAX_STATE_BYTES}).status_code == 400
    assert client.post("/api/copies", headers=bearer("qa"), json={"slug": CITY, "name": "x", "state": [1]}).status_code == 422
    assert client.get("/api/copies/not-an-id", headers=bearer("qa")).status_code == 404
    monkeypatch.setattr(copies, "MAX_COPIES", 2)
    assert make(client).status_code == 200 and make(client).status_code == 200
    r = make(client)
    assert r.status_code == 400 and "up to 2" in r.json()["detail"]


def test_each_login_sees_only_its_own(client):
    c = make(client, "qa").json()
    assert client.get("/api/copies", headers=bearer("qb")).json()["copies"] == []
    assert client.get(f"/api/copies/{c['id']}", headers=bearer("qb")).status_code == 404
    assert client.put(f"/api/copies/{c['id']}", headers=bearer("qb"), json={"name": "mine now"}).status_code == 404
    assert client.delete(f"/api/copies/{c['id']}", headers=bearer("qb")).status_code == 404
    assert client.get(f"/api/copies/{c['id']}", headers=bearer("qa")).json()["name"] == "My city view"


def test_a_copy_of_a_dashboard_the_role_lost_is_gone(client):
    c = make(client, slug=wr.HOSPITALS).json()
    flags._cache["rollouts"][wr.FLAG] = "off"
    assert client.get("/api/copies", headers=bearer("qa")).json()["copies"] == []
    assert client.get(f"/api/copies/{c['id']}", headers=bearer("qa")).status_code == 404
    flags._cache["rollouts"][wr.FLAG] = "TESTER"
    assert client.get(f"/api/copies/{c['id']}", headers=bearer("qa")).status_code == 200


# ── the landing page ─────────────────────────────────────────────────────
def test_home_lists_copies_under_saved_dashboards(client):
    c = make(client, slug=wr.HOSPITALS, name="South M7+").json()
    data = client.get("/api/home", headers=bearer("qa")).json()
    pf = next(b for b in data["buckets"] if b["key"] == "pf")
    item = next(i for i in pf["items"] if i["key"] == f"copy:{c['id']}")
    assert item["kind"] == "saved" and item["badge"] == "My view" and item["title"] == "South M7+"     # PINBOARD_NAMES (tester)
    assert item["url"] == f"/explore/{wr.HOSPITALS}?copy={c['id']}"
    assert item["description"] == "My view of Weekly Review 2.0 · Existing Partnerships"
    assert f"copy:{c['id']}" not in data["recommended"]
    assert client.put(f"/api/home/favourites/copy:{c['id']}", headers=bearer("qa")).status_code == 200
    assert client.post("/api/home/opened", headers=bearer("qa"), json={"item": f"copy:{c['id']}"}).status_code == 200
    assert client.get("/api/home", headers=bearer("qa")).json()["favourites"] == [f"copy:{c['id']}"]
    other = client.get("/api/home", headers=bearer("qb")).json()
    assert not any(i["key"].startswith("copy:") for b in other["buckets"] for i in b["items"])


def test_home_leaves_copies_out_while_the_flag_is_off(client):
    make(client)
    flags._cache["rollouts"][copies.FLAG] = "off"
    data = client.get("/api/home", headers=bearer("qa")).json()
    assert not any(i["key"].startswith("copy:") for b in data["buckets"] for i in b["items"])


# ── the page script applies a copy (Node) ────────────────────────────────
HARNESS = r"""
const fs = require('fs');
const [, , pageFile, slug, snapFile, regFile, cfgFile] = process.argv;
const snap = JSON.parse(fs.readFileSync(snapFile, 'utf8')), regions = JSON.parse(fs.readFileSync(regFile, 'utf8'));
const cfg = JSON.parse(fs.readFileSync(cfgFile, 'utf8'));
Date.now = () => Date.parse('2026-11-24T10:00:00Z');
const dummy = () => ({ onclick: null, classList: { add() {}, remove() {}, toggle() {} }, addEventListener() {}, dataset: {}, style: {} });
const els = {};
const el = (id) => els[id] || (els[id] = { innerHTML: '', textContent: '', classList: { add() {}, remove() {}, toggle() {} }, addEventListener() {},
    querySelector: () => dummy(), querySelectorAll: () => [], dataset: {}, style: {}, appendChild() {} });
global.document = { getElementById: el, body: { dataset: { slug }, classList: { toggle() {} } }, addEventListener() {}, querySelector: () => null, querySelectorAll: () => [] };
global.window = { addEventListener() {} };
global.location = { hash: cfg.hash ? '#' + encodeURIComponent(JSON.stringify(cfg.hash)) : '', search: cfg.search || '', href: '', replace() {} };
global.history = { replaceState() {} }; global.getComputedStyle = () => ({ getPropertyValue: () => '' });
global.setInterval = () => 0; global.setTimeout = global.setTimeout; global.AIATheme = { bindButton() {} };
global.AIAAuth = { get: () => ({ token: 't' }), api: async (url) => {
    if (url === '/api/me') return { username: 'qa', role: 'TESTER' };
    if (url === '/api/flags') return cfg.flags || {};
    if (url.endsWith('/tabs')) return { group: null, tabs: [] };
    if (url === '/api/explore/regions') return regions;
    if (url.startsWith('/api/copies/')) return cfg.copy;
    return snap;
} };
new Function(fs.readFileSync(pageFile, 'utf8'))();
setTimeout(() => process.stdout.write(JSON.stringify({ body: el('body').innerHTML, bar: el('copy-bar').innerHTML, filters: el('filters').innerHTML })), 200);
"""
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def page(tmp_path, cfg, slug=wr.HOSPITALS):
    (tmp_path / "page.js").write_text(explore_script(), encoding="utf-8")
    (tmp_path / "h.js").write_text(HARNESS, encoding="utf-8")
    (tmp_path / "snap.json").write_text(json.dumps(SNAP), encoding="utf-8")
    (tmp_path / "reg.json").write_text(json.dumps(REGIONS), encoding="utf-8")
    (tmp_path / "cfg.json").write_text(json.dumps(cfg), encoding="utf-8")
    r = subprocess.run([shutil.which("node"), str(tmp_path / "h.js"), str(tmp_path / "page.js"), slug, str(tmp_path / "snap.json"),
                        str(tmp_path / "reg.json"), str(tmp_path / "cfg.json")], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr[-800:]
    out = json.loads(r.stdout)
    p = _Cards(); p.feed(out["body"])
    out["cards"] = [c for c in p.cards if c["rows"] or c["total"]]
    out["heads"] = [re.sub(r"<[^>]+>", "", h).strip() for h in re.findall(r"<th data-s=\"[^\"]*\"[^>]*>(.*?)</th>", out["body"].split("</thead>")[0])]
    return out


DATES = {"f": "2026-11-01", "t": "2026-11-24"}


@needs_node
def test_columns_hidden_moved_and_renamed(tmp_path):
    cs = {"hide": ["qtva"], "order": ["do", "qec"], "names": {"qec": "QEC this month"}}
    out = page(tmp_path, {"hash": {**DATES, "cs": cs}, "flags": {"TABLE_COPIES": True}})
    assert out["heads"][:3] == ["Hospitals", "Do Cnt MTD A", "QEC this month"]
    assert "QEC MTD TvA %" not in out["heads"] and "QEC MTD" not in out["heads"]
    # the standard Alpha row, with Do Cnt and QEC first and the TvA left out: the numbers do not change
    alpha = [t for t, _ in out["cards"][0]["rows"]["Alpha"]]
    assert alpha == ["1", "4", "Bangalore", "M2", "8", "300%", "100%", "1.6", "62.5%", "50%", "0%",
                     "₹800", "₹100", "12.5%", "200%", "100%"]
    assert 'title="Standard name: QEC MTD' in out["body"]
    assert "data-edit" in out["body"]


@needs_node
def test_no_edit_button_without_the_flag(tmp_path):
    out = page(tmp_path, {"hash": {**DATES, "cs": {"hide": ["qtva"]}}, "flags": {}})
    assert "data-edit" not in out["body"]
    assert "QEC MTD TvA %" not in out["heads"]                    # a shared link still shows its columns


@needs_node
def test_a_saved_copy_opens_with_its_view_and_a_rolling_period(tmp_path):
    cid = str(uuid.uuid4())
    copy = {"id": cid, "slug": wr.HOSPITALS, "name": "Mine <b>bold</b>", "url": f"/explore/{wr.HOSPITALS}?copy={cid}",
            "state": {"f": "2026-01-01", "t": "2026-01-31", "per": "lastmonth", "by": "hospital",
                      "cs": {"hide": ["qec"], "names": {"do": "<img src=x onerror=alert(1)>"}}}}
    out = page(tmp_path, {"search": f"?copy={cid}", "flags": {"TABLE_COPIES": True}, "copy": copy})
    assert "QEC MTD" not in out["heads"]
    assert "<img src=x" not in out["body"] and "&lt;img src=x onerror=alert(1)&gt;" in out["body"]
    assert "My copy: Mine &lt;b&gt;bold&lt;/b&gt;" in out["bar"]
    assert "01 Oct 2026 – 31 Oct 2026" in out["filters"]          # "Last month" follows the calendar


@needs_node
def test_a_copy_link_is_the_standard_table_without_the_flag(tmp_path):
    cid = str(uuid.uuid4())
    copy = {"id": cid, "slug": wr.HOSPITALS, "name": "Mine", "url": "", "state": {"cs": {"hide": ["qec"]}}}
    out = page(tmp_path, {"hash": DATES, "search": f"?copy={cid}", "flags": {}, "copy": copy})
    assert "QEC MTD" in out["heads"] and out["bar"] == ""
