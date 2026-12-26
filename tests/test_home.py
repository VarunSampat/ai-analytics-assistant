"""The landing page (app/home.py, templates/home.html; flag HOME_LANDING),
the chat panel's framing rules, and readable day-mode colours."""
import re
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import auth, dashboards, flags, home, idl
from app.main import app

ROOT = Path(__file__).resolve().parents[1]
USERS = {"rh": {"password": "pw-rh", "role": "RH"},
         "qa": {"password": "pw-qa", "role": "TESTER"},
         "qb": {"password": "pw-qb", "role": "TESTER"}}
SAVED = [{"id": "11111111-1111-1111-1111-111111111111", "name": "IDL weekly", "widgets": 3, "shared": True},
         {"id": "22222222-2222-2222-2222-222222222222", "name": "City review", "widgets": 1, "shared": False}]


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(auth, "USERS", USERS)
    monkeypatch.setattr(flags.DEPS, "pool", None)
    monkeypatch.setattr(home.DEPS, "pool", None)
    monkeypatch.setattr(dashboards, "list_dashboards", lambda a: {"dashboards": SAVED, "can_manage_defaults": False})
    saved = dict(flags._cache["rollouts"])
    home._mem_favourites.clear()
    home._mem_usage.clear()
    yield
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


def keys(bucket):
    return [i["key"] for i in bucket["items"]]


# ── flag ─────────────────────────────────────────────────────────────────
def test_flag_starts_as_tester_only(client):
    assert flags.FLAGS[home.FLAG]["default"] == "TESTER"
    assert client.get("/api/home", headers=bearer("rh")).status_code == 404
    assert client.put("/api/home/favourites/fixed:city-performance", headers=bearer("rh")).status_code == 404
    assert client.get("/api/home").status_code == 401
    assert client.get("/api/home", headers=bearer("qa")).status_code == 200


def test_home_page_renders_with_nonces_and_no_inline_handlers(client):
    r = client.get("/home")
    assert r.status_code == 200 and "no-store" in r.headers["cache-control"]
    nonce = re.search(r"'nonce-([^']+)'", r.headers["content-security-policy"]).group(1)
    scripts = re.findall(r"<script(?![^>]*\bsrc=)([^>]*)>", r.text)
    assert scripts and all(f'nonce="{nonce}"' in s for s in scripts)
    assert not re.search(r"\son(click|load|error|change|input|submit)\s*=", r.text, re.I)
    assert "/?embed=1" in r.text                        # the chat panel


# ── buckets ──────────────────────────────────────────────────────────────
def test_dashboards_land_in_their_product_bucket(client):
    out = client.get("/api/home", headers=bearer("qa")).json()
    pf, iid = out["buckets"]
    assert (pf["key"], pf["title"], iid["key"], iid["title"]) == ("pf", "Patient Financing", "id", "Express Discharge")
    # The Lender RAG funnel is a tab of the Lenders group (LENDER_DASHBOARDS, tester only), shown once.
    # Weekly Review 2.0 (WEEKLY_REVIEW) and GTM Summary (GTM_SUMMARY), tester only, are one item each with their tabs too.
    assert {"fixed:city-performance", "fixed:lenders", "fixed:weekly-review", "fixed:gtm-summary", f"saved:{SAVED[1]['id']}"} == set(keys(pf))
    gtm = next(i for i in pf["items"] if i["key"] == "fixed:gtm-summary")
    assert gtm["tabs"][:2] == ["GTM Summary", "GTM Summary Current Report"] and len(gtm["tabs"]) == 17
    weekly = next(i for i in pf["items"] if i["key"] == "fixed:weekly-review")
    assert weekly["tabs"] == ["Existing Partnerships", "BD Tenure wise", "Lender Wise Do & Amount"]
    lenders = next(i for i in pf["items"] if i["key"] == "fixed:lenders")
    assert lenders["url"] == "/explore/lenders" and "Lender RAG funnel" in lenders["tabs"] and len(lenders["tabs"]) == 5
    assert {f"fixed:{idl.SLUG}", f"saved:{SAVED[0]['id']}"} == set(keys(iid))   # "IDL weekly" goes by its name
    team = next(i for i in iid["items"] if i["kind"] == "saved")
    assert team["badge"] == "Team pinboard" and team["url"] == f"/dashboard?d={SAVED[0]['id']}"   # PINBOARD_NAMES (tester)
    assert next(i for i in pf["items"] if i["key"] == "fixed:city-performance")["badge"] == "✓ Verified"
    mine = next(i for i in pf["items"] if i["kind"] == "saved")
    assert mine["badge"] == "My pinboard" and mine["description"] == "1 pinned answer"


def test_the_id_funnel_follows_its_own_flag(client):
    flags._cache["rollouts"][home.FLAG] = "on"
    rh = client.get("/api/home", headers=bearer("rh")).json()
    assert f"fixed:{idl.SLUG}" not in [k for b in rh["buckets"] for k in keys(b)]   # EXPRESS_DISCHARGE is tester only


@pytest.mark.parametrize("name, bucket", [("IDL weekly", "id"), ("ID funnel copy", "id"), ("FDO tracker", "id"),
                                          ("Express discharge review", "id"), ("City review", "pf"),
                                          ("Idea board", "pf"), ("Lender RAG", "pf")])
def test_saved_dashboards_go_by_their_name(name, bucket):
    assert home.bucket_of_name(name) == bucket


def test_saved_dashboards_missing_without_a_database_is_said(client, monkeypatch):
    def boom(a):
        raise HTTPException(503, "Dashboards need the app database, which is not configured.")
    monkeypatch.setattr(dashboards, "list_dashboards", boom)
    out = client.get("/api/home", headers=bearer("qa")).json()
    assert "can't be shown" in out["saved_note"] and "fixed:city-performance" in keys(out["buckets"][0])


# ── favourites, frequently used, recommended ────────────────────────────
def test_favourites_are_per_login(client):
    assert client.put("/api/home/favourites/fixed:city-performance", headers=bearer("qa")).status_code == 200
    assert client.get("/api/home", headers=bearer("qa")).json()["favourites"] == ["fixed:city-performance"]
    assert client.get("/api/home", headers=bearer("qb")).json()["favourites"] == []
    client.delete("/api/home/favourites/fixed:city-performance", headers=bearer("qa"))
    assert client.get("/api/home", headers=bearer("qa")).json()["favourites"] == []
    assert client.put("/api/home/favourites/../../etc", headers=bearer("qa")).status_code in (400, 404)


def test_frequently_used_and_recommended(client):
    for item in ["fixed:lender-funnel", "fixed:lender-funnel", f"fixed:{idl.SLUG}"]:
        assert client.post("/api/home/opened", json={"item": item}, headers=bearer("qa")).status_code == 200
    out = client.get("/api/home", headers=bearer("qa")).json()
    # Opens of a dashboard that is now a tab count for its group.
    assert out["frequent"] == [{"key": "fixed:lenders", "opens": 2}, {"key": f"fixed:{idl.SLUG}", "opens": 1}]
    # Recommended: team dashboards and fixed ones never opened; not the starred ones.
    assert out["recommended"] == ["fixed:city-performance", "fixed:weekly-review", "fixed:gtm-summary", f"saved:{SAVED[0]['id']}"]
    client.put("/api/home/favourites/fixed:city-performance", headers=bearer("qa"))
    assert "fixed:city-performance" not in client.get("/api/home", headers=bearer("qa")).json()["recommended"]
    assert client.post("/api/home/opened", json={"item": "nonsense"}, headers=bearer("qa")).status_code == 400


# ── the chat panel ───────────────────────────────────────────────────────
def test_only_this_app_may_frame_its_pages(client):
    r = client.get("/")
    assert r.headers["x-frame-options"] == "SAMEORIGIN"
    assert "frame-ancestors 'self'" in r.headers["content-security-policy"]


def test_chat_page_knows_the_panel_and_the_landing_page():
    page = (ROOT / "templates" / "chat.html").read_text(encoding="utf-8")
    assert "AIA_EMBED" in page and "aiaBase.target = '_top'" in page        # links open in the main window
    assert "flags.HOME_LANDING" in page and "location.replace('/home')" in page and "AIA_STAY" in page


def test_floating_chat_is_tester_only_on_the_other_pages(client):
    assert flags.FLAGS[home.WIDGET_FLAG]["default"] == "TESTER"
    assert client.get("/api/flags", headers=bearer("rh")).json()[home.WIDGET_FLAG] is False
    assert client.get("/api/flags", headers=bearer("qa")).json()[home.WIDGET_FLAG] is True
    for path in ("/explore/city-performance", "/dashboard", "/admin"):
        page = client.get(path).text
        assert 'id="chat-fab"' in page and 'id="chat-panel"' in page and "/?embed=1" in page, path
        assert re.search(r"if \(fl\.CHAT_WIDGET && window\.AIAChat\) AIAChat\.enable\(\w*\);", page), path   # shown only while the flag is on
        assert '<button id="chat-fab" type="button" class="press hidden"' in page            # hidden until enabled
        assert "#chat-fab.hidden { display: none; }" in page


def test_home_always_has_the_floating_chat_and_the_chat_page_never_nests_it(client):
    home_page = client.get("/home").text
    assert 'id="chat-fab"' in home_page and re.search(r"AIAChat\.enable\(\w*\);", home_page)
    assert "fl.CHAT_WIDGET" not in home_page                    # Home does not depend on the new flag
    chat = client.get("/").text
    assert 'id="chat-fab"' not in chat and "chat_widget" not in chat


def test_other_pages_record_opens_and_link_home():
    explore_page = (ROOT / "templates" / "explore.html").read_text(encoding="utf-8")
    dash_page = (ROOT / "templates" / "dashboard.html").read_text(encoding="utf-8")
    assert "/api/home/opened" in explore_page and "'fixed:' + (grp && grp.group ? grp.group : SLUG)" in explore_page
    assert "/api/home/opened" in dash_page and "'saved:' + id" in dash_page
    for page in (explore_page, dash_page):
        assert 'id="chat-link"' in page and "cl.href = '/home'" in page


# ── day mode ─────────────────────────────────────────────────────────────
def _luminance(hex_colour):
    h = hex_colour.lstrip("#")
    channels = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast(a, b):
    hi, lo = sorted([_luminance(a), _luminance(b)], reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_day_mode_text_is_readable():
    css = (ROOT / "templates" / "viz" / "theme.css").read_text(encoding="utf-8")
    light = css.split(':root, :root[data-theme="light"] {', 1)[1].split("}", 1)[0]
    tokens = dict(re.findall(r"--([a-z0-9-]+):\s*(#[0-9a-fA-F]{6})", light))
    for text in ("text", "text-dim", "text-faint", "accent"):
        for background in ("surface", "surface-2", "bg"):
            ratio = _contrast(tokens[text], tokens[background])
            assert ratio >= 4.5, f"--{text} on --{background} is {ratio:.2f}:1"
    assert _contrast(tokens["on-accent"], tokens["accent-strong"]) >= 4.5      # white on violet buttons
