"""The FastAPI app end to end, with the network layers stubbed out."""
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import auth
from app.main import app

USERS = {"rh": {"password": "pw-rh", "role": "RH"},
         "boss": {"password": "pw-admin", "role": "ADMIN"}}


@pytest.fixture(autouse=True)
def pilot_users(monkeypatch):
    monkeypatch.setattr(auth, "USERS", USERS)


@pytest.fixture
def client():
    return TestClient(app)


def bearer(username):
    user = USERS[username]
    return {"Authorization": "Bearer " + auth.issue_token(username, user["role"], user["password"])}


def test_login_issues_a_token_that_me_accepts(client):
    r = client.post("/api/login", json={"username": "rh", "password": "pw-rh"})
    assert r.status_code == 200 and r.json()["ok"] is True
    me = client.get("/api/me", headers={"Authorization": "Bearer " + r.json()["token"]})
    assert me.json() == {"username": "rh", "role": "RH"}


def test_wrong_password_is_refused(client):
    r = client.post("/api/login", json={"username": "rh", "password": "nope"})
    assert r.json() == {"ok": False, "error": "Invalid username or password."}


def test_me_without_a_token_is_401(client):
    r = client.get("/api/me")
    assert r.status_code == 401
    assert isinstance(r.json()["detail"], str)      # auth.js shows data.detail


@pytest.mark.parametrize("path", ["/", "/dashboard", "/explore/city-performance"])
def test_pages_render_without_template_leftovers(client, path):
    r = client.get(path)
    assert r.status_code == 200
    assert "no-store" in r.headers["cache-control"]
    assert not re.search(r"\{%|\{\{\s*\w", r.text), "an unrendered template tag reached the page"


def test_unknown_fixed_dashboard_is_404(client):
    assert client.get("/explore/nope").status_code == 404


def test_brand_assets_only_listed_files(client):
    assert client.get("/brand/favicon.svg").headers["content-type"] == "image/svg+xml"
    assert client.get("/brand/..%2Fmain.py").status_code == 404


def test_api_docs_are_not_published(client):
    assert client.get("/api/docs").status_code == 404
    assert client.get("/api/openapi.json").status_code == 404


def test_dashboard_routes_need_a_token(client):
    assert client.get("/api/dash").status_code == 401
    assert client.get("/api/flags").status_code == 401
    assert client.get("/api/explore").status_code == 401
    assert client.get("/api/flags", headers=bearer("rh")).status_code == 200


def test_unknown_host_is_refused(client):
    assert client.get("/", headers={"host": "evil.example"}).status_code == 400


# ── /api/ask needs a caller (commit: require sign-in on /api/ask) ───────────
import app.main as main_mod                     # noqa: E402
from app import config, memory                 # noqa: E402

# The demo sign-in is public on purpose, and answers 404 unless DEMO_LOGIN is on.
PUBLIC_API = {("POST", "/api/login"), ("POST", "/api/demo-login")}


def test_every_api_route_except_login_needs_a_token(client):
    # app.openapi() lists every API route, routers included, however FastAPI
    # stores them internally (the pages are excluded from the schema).
    checked = 0
    for path, ops in app.openapi()["paths"].items():
        assert path.startswith("/api/"), path
        for method in ops:
            method = method.upper()
            if (method, path) in PUBLIC_API:
                continue
            url = re.sub(r"\{[^}]+\}", "00000000-0000-0000-0000-000000000000", path)
            r = client.request(method, url, json={})
            assert r.status_code == 401, f"{method} {path} answered {r.status_code} without a token"
            checked += 1
    assert checked >= 20


@pytest.fixture
def answered(monkeypatch):
    """Stub the agent, the DRR bulletin and question logging; record calls."""
    calls = {"agent": [], "drr": [], "log": []}
    monkeypatch.setattr(main_mod, "ask_agent", lambda q, session_id=None, **kw:
                        calls["agent"].append((q, session_id)) or {"mode": "Chat", "ai_response": "ok"})
    monkeypatch.setattr(main_mod, "ask_drr", lambda q, session_id=None:
                        calls["drr"].append((q, session_id)) or {"mode": "DRR Bulletin", "ai_response": "drr"})
    monkeypatch.setattr(main_mod, "_log_question", lambda q, role=None, username=None:
                        calls["log"].append((role, username)))
    monkeypatch.setattr(main_mod, "_check_and_increment_rate", lambda *a, **k: True)
    return calls


def test_ask_without_a_token_is_refused_before_any_work(client, answered):
    assert client.post("/api/ask", json={"question": "total disbursals"}).status_code == 401
    assert answered == {"agent": [], "drr": [], "log": []}


def test_who_is_asking_comes_from_the_token_not_the_body(client, answered):
    r = client.post("/api/ask", headers=bearer("rh"),
                    json={"question": "total disbursals", "username": "boss", "role": "ADMIN",
                          "session_id": "tab-1"})
    assert r.status_code == 200 and r.json()["ai_response"] == "ok"
    assert answered["log"] == [("RH", "rh")]
    assert answered["agent"] == [("total disbursals", "rh|tab-1")]


def test_service_token_may_only_ask_for_the_drr_bulletin(client, answered, monkeypatch):
    token = "s" * 40
    monkeypatch.setattr(config, "SERVICE_API_TOKEN", token)
    drr = client.post("/api/ask", headers={"X-Service-Token": token},
                      json={"question": "DRR bulletin", "username": "n8n", "session_id": "n8n-drr"})
    assert drr.status_code == 200 and drr.json()["ai_response"] == "drr"
    assert answered["drr"] == [("DRR bulletin", "service|n8n-drr")]
    other = client.post("/api/ask", headers={"X-Service-Token": token}, json={"question": "list borrowers"})
    assert other.status_code == 403 and answered["agent"] == []
    wrong = client.post("/api/ask", headers={"X-Service-Token": "x" * 40}, json={"question": "DRR bulletin"})
    assert wrong.status_code == 401


def test_service_token_is_off_when_not_configured(client, answered, monkeypatch):
    monkeypatch.setattr(config, "SERVICE_API_TOKEN", "")
    r = client.post("/api/ask", headers={"X-Service-Token": ""}, json={"question": "DRR bulletin"})
    assert r.status_code == 401 and answered["drr"] == []


def test_one_login_cannot_reach_another_logins_answers():
    sess = memory._get_session(memory.session_key("rh", "tab-1"))
    rid = memory._store_result(sess, "q", "SELECT 1", [{"a": "1"}])
    find = main_mod.dashboards.DEPS.find_result
    assert find("rh", "tab-1", rid)["sql"] == "SELECT 1"
    assert find("boss", "tab-1", rid) is None          # same tab id, other login
    assert memory.session_key("rh", None) == "rh|default"
    assert memory.session_key("rh", "") != memory.session_key("boss", "")


def test_reset_clears_only_the_callers_session(client):
    memory._get_session(memory.session_key("rh", "tab-9"))
    memory._get_session(memory.session_key("boss", "tab-9"))
    assert client.post("/api/reset", headers=bearer("rh"), json={"session_id": "tab-9"}).status_code == 200
    assert memory.session_key("rh", "tab-9") not in memory._sessions
    assert memory.session_key("boss", "tab-9") in memory._sessions


# ── pages: CSP, script nonces, escaping (commit: XSS + headers) ─────────────
@pytest.mark.parametrize("path", ["/", "/dashboard", "/explore/city-performance"])
def test_pages_carry_a_csp_whose_nonce_matches_every_inline_script(client, path):
    r = client.get(path)
    csp = r.headers["content-security-policy"]
    nonce = re.search(r"'nonce-([^']+)'", csp).group(1)
    tags = re.findall(r"<script\b[^>]*>", r.text)
    assert tags
    for tag in tags:
        if "src=" in tag:
            assert "cdn.tailwindcss.com" in tag or ("integrity=" in tag and "crossorigin=" in tag), tag
        else:
            assert f'nonce="{nonce}"' in tag, tag
    assert "unsafe-inline" not in csp.split("script-src", 1)[1].split(";", 1)[0]
    assert client.get(path).headers["content-security-policy"] != csp      # fresh nonce per response


@pytest.mark.parametrize("path", ["/", "/dashboard", "/explore/city-performance"])
def test_big_libraries_load_on_first_use_not_with_the_page(client, path):
    # ECharts and SheetJS come from viz/lazy.js when a chart or an Excel download
    # needs them; no script tag in the page waits for them.
    page = client.get(path).text
    assert not re.search(r"<script[^>]*(echarts|xlsx)", page)
    assert "window.AIALazy" in page and "cdnjs.cloudflare.com/ajax/libs/echarts/5.6.0/echarts.min.js" in page
    assert '<link rel="preconnect" href="https://cdnjs.cloudflare.com" crossorigin>' in page
    lazy = (Path(__file__).resolve().parents[1] / "templates" / "viz" / "lazy.js").read_text(encoding="utf-8")
    assert lazy.count("integrity: 'sha512-") == 2 and "s.crossOrigin = 'anonymous'" in lazy


def test_security_headers_on_every_response(client):
    for r in (client.get("/"), client.get("/api/me"), client.get("/brand/favicon.svg")):
        assert r.headers["x-content-type-options"] == "nosniff"
        # SAMEORIGIN: only this app may frame its pages (the home page's chat panel).
        assert r.headers["x-frame-options"] == "SAMEORIGIN"
    assert "frame-ancestors 'self'" in client.get("/").headers["content-security-policy"]
    assert "strict-transport-security" not in client.get("/").headers
    assert "max-age" in client.get("/", headers={"x-forwarded-proto": "https"}).headers["strict-transport-security"]


def test_chat_page_escapes_model_text():
    from pathlib import Path
    page = (Path(__file__).resolve().parents[1] / "templates" / "chat.html").read_text(encoding="utf-8")
    # Every place the model's answer enters the page goes through Viz.esc.
    assert not re.search(r"appendMessage\(\s*data\.ai_response(_above)?\b", page)
    assert "Viz.esc(clarify.question" in page
    assert "aia_transcript_v2" in page


def test_explore_snapshot_is_gzipped_once_with_etag_and_304(client, monkeypatch):
    import gzip
    import json as _json
    import time as _time
    from app import explore
    payload = {"rows": [{"city": "PUNE", "qec": 3}] * 400}
    body = gzip.compress(_json.dumps(payload).encode(), 6)
    entry = {"etag": "abc123", "built_at": _time.time(), "body": body, "checked": _time.time()}
    monkeypatch.setattr(explore, "_stored", lambda slug: entry)
    r = client.get("/api/explore/city-performance", headers=bearer("rh"))
    assert r.status_code == 200
    assert r.headers["content-encoding"] == "gzip" and r.headers["etag"] == '"abc123"'
    assert r.json() == payload                       # httpx removed exactly one gzip layer
    again = client.get("/api/explore/city-performance",
                       headers={**bearer("rh"), "If-None-Match": '"abc123"'})
    assert again.status_code == 304 and again.content == b""


def test_demo_login_is_off_unless_enabled(client):
    assert client.post("/api/demo-login").status_code == 404


def test_demo_login_gives_a_non_admin_token(client, monkeypatch):
    from app import auth, config
    monkeypatch.setattr(config, "DEMO_LOGIN", True)
    monkeypatch.setitem(auth.USERS, "demo", {"password": "derived", "role": "TESTER"})
    data = client.post("/api/demo-login").json()
    assert data["ok"] and data["username"] == "demo" and data["role"] == "TESTER"
    me = client.get("/api/me", headers={"Authorization": f"Bearer {data['token']}"}).json()
    assert me == {"username": "demo", "role": "TESTER"}
