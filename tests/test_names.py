"""Simpler names for sales users (flag PINBOARD_NAMES; words in
templates/viz/words.js, landing-page badges in app/home.py): built-in
dashboards get a "✓ Verified" badge, pinned chat answers live on Pinboards,
a saved table layout is "My view"."""
import json
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import auth, copies, dashboards, flags, home, weekly_review as wr
from app.main import app
from test_copies import DATES, needs_node, page

ROOT = Path(__file__).resolve().parents[1]
USERS = {"rh": {"password": "pw-rh", "role": "RH"}, "qa": {"password": "pw-qa", "role": "TESTER"}}
SAVED = [{"id": "11111111-1111-1111-1111-111111111111", "name": "Team review", "widgets": 2, "shared": True},
         {"id": "22222222-2222-2222-2222-222222222222", "name": "City review", "widgets": 1, "shared": False}]
WORDS = ROOT / "templates" / "viz" / "words.js"


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(auth, "USERS", USERS)
    monkeypatch.setattr(flags.DEPS, "pool", None)
    monkeypatch.setattr(home.DEPS, "pool", None)
    monkeypatch.setattr(copies.DEPS, "pool", None)
    monkeypatch.setattr(dashboards, "list_dashboards", lambda a: {"dashboards": SAVED, "can_manage_defaults": False})
    saved = dict(flags._cache["rollouts"])
    yield
    copies._mem.clear()
    flags._cache["rollouts"].clear()
    flags._cache["rollouts"].update(saved)


def bearer(username):
    u = USERS[username]
    return {"Authorization": "Bearer " + auth.issue_token(username, u["role"], u["password"])}


def badges(client, who):
    data = client.get("/api/home", headers=bearer(who)).json()
    return {i["key"]: (i["badge"], i["description"]) for b in data["buckets"] for i in b["items"]}


def test_tester_only_and_the_landing_page_follows_it():
    client = TestClient(app)
    assert flags.FLAGS[home.NAMES_FLAG]["default"] == "TESTER"
    assert client.get("/api/flags", headers=bearer("rh")).json()[home.NAMES_FLAG] is False
    flags._cache["rollouts"][home.FLAG] = "on"                     # the landing page for RH too
    rh, qa = badges(client, "rh"), badges(client, "qa")
    assert rh["fixed:city-performance"][0] == "Standard" and qa["fixed:city-performance"][0] == "✓ Verified"
    assert rh[f"saved:{SAVED[0]['id']}"] == ("Team", "2 widgets") and qa[f"saved:{SAVED[0]['id']}"] == ("Team pinboard", "2 pinned answers")
    assert rh[f"saved:{SAVED[1]['id']}"] == ("Mine", "1 widget") and qa[f"saved:{SAVED[1]['id']}"] == ("My pinboard", "1 pinned answer")
    flags._cache["rollouts"][home.NAMES_FLAG] = "on"
    assert badges(client, "rh")["fixed:city-performance"][0] == "✓ Verified"


def test_a_saved_view_on_the_landing_page():
    client = TestClient(app)
    c = client.post("/api/copies", headers=bearer("qa"), json={"slug": wr.HOSPITALS, "name": "South", "state": {}}).json()
    assert badges(client, "qa")[f"copy:{c['id']}"] == ("My view", "My view of Weekly Review 2.0 · Existing Partnerships")


def test_every_page_loads_the_words_and_switches_on_the_flag():
    client = TestClient(app)
    for path in ("/home", "/explore/city-performance", "/dashboard", "/", "/admin"):
        html = client.get(path).text
        assert "window.AIAWords" in html and "AIAWords.use(" in html, path
    assert 'data-w="badge.verified"' in client.get("/explore/city-performance").text
    assert 'data-w="nav.pinboards"' in client.get("/").text and 'data-w="pin.title"' in client.get("/").text
    assert 'data-w="pb.tabTeam"' in client.get("/dashboard").text and 'data-w="nav.pinboardsHome"' in client.get("/home").text


WORDS_CHECK = r"""
const fs = require('fs');
global.window = {};
global.document = { querySelectorAll: () => [] };
new Function(fs.readFileSync(process.argv[2], 'utf8').replace('{% raw %}', '').replace('{% endraw %}', ''))();
const W = window.AIAWords, out = { off: {}, on: {} };
for (const mode of ['off', 'on']) {
    W.use(mode === 'on' ? { PINBOARD_NAMES: true } : {});
    for (const k of W.keys()) out[mode][k] = String(W.w(k, 'NAME', 2, true));
}
process.stdout.write(JSON.stringify(out));
"""


@needs_node
def test_the_new_words_are_plain(tmp_path):
    (tmp_path / "check.js").write_text(WORDS_CHECK, encoding="utf-8")
    r = subprocess.run([shutil.which("node"), str(tmp_path / "check.js"), str(WORDS)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr[-800:]
    out = json.loads(r.stdout)
    assert out["off"].keys() == out["on"].keys() and len(out["on"]) > 60
    for key, text in out["on"].items():
        low = text.lower()
        for jargon in ("widget", "fixed", "default dashboard", "query", "sql", "my copy", "standard table"):
            assert jargon not in low, (key, text)
    assert out["on"]["badge.verified"] == "✓ Verified" and "Pinboards" in out["on"]["nav.pinboards"]
    assert out["off"]["badge.verified"] == "⭐ Fixed dashboard"                       # off: unchanged


@needs_node
def test_a_saved_view_says_view_with_the_flag(tmp_path):
    cid = str(uuid.uuid4())
    copy = {"id": cid, "slug": wr.HOSPITALS, "name": "Mine", "url": "", "state": DATES}
    on = page(tmp_path, {"search": f"?copy={cid}", "flags": {"TABLE_COPIES": True, "PINBOARD_NAMES": True}, "copy": copy})
    assert "✎ My view: Mine" in on["bar"] and "Verified table" in on["bar"] and "My copy" not in on["bar"]
    off = page(tmp_path, {"search": f"?copy={cid}", "flags": {"TABLE_COPIES": True}, "copy": copy})
    assert "✎ My copy: Mine" in off["bar"]
