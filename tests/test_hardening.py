"""Login throttling, error hygiene, agent time limit and other hardening."""
import asyncio

import pytest
from fastapi.testclient import TestClient

import app.main as main_mod
from app import agent, auth, drr, limits, llm, metabase
from app.main import app

USERS = {"rh": {"password": "pw-rh", "role": "RH"}}


@pytest.fixture(autouse=True)
def pilot_users(monkeypatch):
    monkeypatch.setattr(auth, "USERS", USERS)
    monkeypatch.setattr(auth, "login_throttle", auth.LoginThrottle())


def login(client, password, client_ip="203.0.113.7", username="rh"):
    return client.post("/api/login", json={"username": username, "password": password},
                       headers={"x-forwarded-for": f"10.0.0.1, {client_ip}"})


def test_repeated_failures_are_throttled_per_client():
    client = TestClient(app)
    for _ in range(auth.LoginThrottle.PER_CLIENT):
        assert login(client, "wrong").json()["ok"] is False
    blocked = login(client, "pw-rh")                        # even the right password
    assert blocked.status_code == 429 and "15 minutes" in blocked.json()["detail"]
    assert login(client, "pw-rh", client_ip="198.51.100.9").json()["ok"] is True   # another client


def test_success_clears_the_clients_failures():
    client = TestClient(app)
    for _ in range(auth.LoginThrottle.PER_CLIENT - 1):
        login(client, "wrong")
    assert login(client, "pw-rh").json()["ok"] is True
    assert login(client, "wrong").json()["ok"] is False      # counting starts again


def test_per_username_backstop_when_addresses_rotate():
    client = TestClient(app)
    for i in range(auth.LoginThrottle.PER_USERNAME):
        login(client, "wrong", client_ip=f"192.0.2.{i}")
    assert login(client, "pw-rh", client_ip="192.0.2.250").status_code == 429


def test_ask_errors_do_not_reach_the_caller(monkeypatch):
    def boom(q, session_id=None, **kw):
        raise RuntimeError("password=hunter2 at db.internal:5432")
    monkeypatch.setattr(main_mod, "ask_agent", boom)
    monkeypatch.setattr(main_mod, "_log_question", lambda *a, **k: None)
    monkeypatch.setattr(main_mod, "_check_and_increment_rate", lambda *a, **k: True)
    client = TestClient(app)
    token = auth.issue_token("rh", "RH", "pw-rh")
    r = client.post("/api/ask", json={"question": "x"}, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    assert "hunter2" not in r.text and "db.internal" not in r.text
    assert r.json()["error"] == "internal_error" and r.json()["ai_response"]


def test_metabase_http_errors_do_not_echo_the_body(monkeypatch):
    class Resp:
        status_code, text = 401, "invalid api key mb_SECRET for host metabase.internal"
    monkeypatch.setattr(metabase, "METABASE_URL", "https://mb.example")
    monkeypatch.setattr(metabase, "METABASE_API_KEY", "k")
    monkeypatch.setattr(metabase, "METABASE_DATABASE_ID", 2)
    monkeypatch.setattr(metabase.requests, "post", lambda *a, **k: Resp())
    for result in (metabase._metabase_query("SELECT 1"), metabase._metabase_query_all("SELECT 1")):
        assert "SECRET" not in result["error"] and "metabase.internal" not in result["error"]


def test_agent_runs_stop_at_the_time_limit(monkeypatch):
    class SlowRunner:
        @staticmethod
        async def run(*a, **k):
            await asyncio.sleep(30)
    monkeypatch.setattr(llm, "Runner", SlowRunner)
    monkeypatch.setattr(llm, "AGENT_TIMEOUT_SECONDS", 0.2)
    with pytest.raises(llm.AgentTimeout):
        llm._run_agent(object(), "q")


def test_tool_capture_without_context_is_never_shared():
    first, second = agent._capture_target(), agent._capture_target()
    first["rows"] = ["secret row"]
    assert second == {} and first is not second
    assert not hasattr(agent, "_fallback_capture")


def test_impossible_drr_date_gets_a_plain_answer():
    out = drr.drr_bulletin("DRR bulletin for 2026-13-45")
    assert "not a real calendar date" in out["error"]


def test_per_login_daily_cap(monkeypatch):
    monkeypatch.setattr(limits, "PER_USER_DAILY_LIMIT", 2)
    monkeypatch.setattr(limits, "DAILY_QUERY_LIMIT", 100)
    limits._rate_state.update(date=None, count=0)
    assert limits._check_and_increment_rate("rh") and limits._check_and_increment_rate("rh")
    assert not limits._check_and_increment_rate("rh")
    assert limits._check_and_increment_rate("cl")
