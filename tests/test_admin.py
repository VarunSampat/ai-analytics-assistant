"""The admin portal (app/admin.py) and run-time settings (app/settings.py)."""
import re

import pytest
from fastapi.testclient import TestClient

from app import admin, agent, auth, flags, limits, settings
from app.main import app

USERS = {"boss": {"password": "pw-admin", "role": "ADMIN"},
         "rh": {"password": "pw-rh", "role": "RH"},
         "qa": {"password": "pw-qa", "role": "TESTER"}}


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    monkeypatch.setattr(auth, "USERS", USERS)
    monkeypatch.setattr(settings.DEPS, "pool", None)
    monkeypatch.setattr(flags.DEPS, "pool", None)
    monkeypatch.setattr(admin, "check_model", lambda name: None)
    saved_rollouts = dict(flags._cache["rollouts"])
    settings._cache["rows"].clear()
    settings._memory_audit.clear()
    yield
    settings._cache["rows"].clear()
    settings._memory_audit.clear()
    flags._cache["rollouts"].clear()
    flags._cache["rollouts"].update(saved_rollouts)


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def portal_on():
    flags._cache["rollouts"]["ADMIN_PORTAL"] = "ADMIN"


def bearer(username):
    user = USERS[username]
    return {"Authorization": "Bearer " + auth.issue_token(username, user["role"], user["password"])}


# ── who can see it ───────────────────────────────────────────────────────
def test_portal_flag_starts_as_tester_only():
    assert flags.FLAGS["ADMIN_PORTAL"]["default"] == "TESTER"


def test_portal_is_hidden_until_the_flag_is_on_for_admin(client):
    # Default rollout is TESTER: the admin is not a tester, so 404 for everyone.
    assert client.get("/api/admin", headers=bearer("boss")).status_code == 404
    assert client.get("/api/admin", headers=bearer("qa")).status_code == 404     # tester, not admin
    assert client.get("/api/admin").status_code == 401


def test_only_the_admin_login_gets_in(client, portal_on):
    assert client.get("/api/admin", headers=bearer("boss")).status_code == 200
    assert client.get("/api/admin", headers=bearer("rh")).status_code == 404
    flags._cache["rollouts"]["ADMIN_PORTAL"] = "on"          # released: still admin only
    assert client.get("/api/admin", headers=bearer("rh")).status_code == 404
    assert client.put("/api/admin/settings/limits.daily_questions", json={"value": 5},
                      headers=bearer("rh")).status_code == 404
    assert settings.get("limits.daily_questions") != 5


def test_admin_page_renders_with_a_nonce_on_every_inline_script(client):
    r = client.get("/admin")
    assert r.status_code == 200 and "no-store" in r.headers["cache-control"]
    assert not re.search(r"\{%|\{\{\s*\w", r.text)
    nonce = re.search(r"'nonce-([^']+)'", r.headers["content-security-policy"]).group(1)
    for tag in re.findall(r"<script\b[^>]*>", r.text):
        assert "src=" in tag or f'nonce="{nonce}"' in tag, tag
    assert not re.search(r"\son[a-z]+\s*=", r.text), "inline event handlers are blocked by the CSP"


def test_overview_never_returns_secret_values(client, portal_on, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-very-secret-value")
    body = client.get("/api/admin", headers=bearer("boss")).json()
    assert "sk-very-secret-value" not in str(body)
    assert {"name": "OPENAI_API_KEY", "set": True} in body["secrets"]
    assert body["persistent"] is False
    assert {s["key"] for s in body["settings"]} >= {"models.simple", "models.complex", "models.fallback",
                                                    "limits.daily_questions", "limits.agent_timeout_seconds"}


# ── settings ─────────────────────────────────────────────────────────────
def test_saving_a_limit_takes_effect_and_is_audited(client, portal_on):
    r = client.put("/api/admin/settings/limits.daily_questions", json={"value": "2"}, headers=bearer("boss"))
    assert r.status_code == 200 and r.json()["value"] == 2 and r.json()["overridden"]
    assert settings.get("limits.daily_questions", 300) == 2
    limits._rate_state.update(date=None, count=0)
    assert limits._check_and_increment_rate("rh") and limits._check_and_increment_rate("cl")
    assert not limits._check_and_increment_rate("rh")
    changes = client.get("/api/admin/audit", headers=bearer("boss")).json()["changes"]
    assert changes[0]["key"] == "limits.daily_questions" and changes[0]["changed_by"] == "boss"
    assert changes[0]["new_value"] == 2


def test_reset_goes_back_to_the_environment_default(client, portal_on):
    client.put("/api/admin/settings/limits.daily_questions", json={"value": 7}, headers=bearer("boss"))
    r = client.delete("/api/admin/settings/limits.daily_questions", headers=bearer("boss"))
    assert r.status_code == 200 and not r.json()["overridden"]
    assert settings.get("limits.daily_questions", 300) == 300


@pytest.mark.parametrize("key,value,error", [
    ("limits.daily_questions", "abc", "whole number"),
    ("limits.daily_questions", 0, "smallest"),
    ("limits.agent_timeout_seconds", 5000, "largest"),
    ("models.complex", "gpt 5; DROP", "model name"),
])
def test_bad_values_are_refused_with_a_reason(client, portal_on, key, value, error):
    r = client.put(f"/api/admin/settings/{key}", json={"value": value}, headers=bearer("boss"))
    assert r.status_code == 400 and error in r.json()["detail"]
    assert key not in settings._cache["rows"]


def test_unknown_setting_is_404(client, portal_on):
    assert client.put("/api/admin/settings/nope", json={"value": 1}, headers=bearer("boss")).status_code == 404


def test_a_model_openai_does_not_know_is_refused(client, portal_on, monkeypatch):
    monkeypatch.setattr(admin, "check_model", lambda name: f"OpenAI has no model called {name!r}.")
    r = client.put("/api/admin/settings/models.complex", json={"value": "gpt-typo"}, headers=bearer("boss"))
    assert r.status_code == 400 and "gpt-typo" in r.json()["detail"]
    assert settings.get("models.complex") != "gpt-typo"


def test_model_settings_drive_the_router_and_the_run(client, portal_on):
    client.put("/api/admin/settings/models.complex", json={"value": "gpt-5.6-terra"}, headers=bearer("boss"))
    client.put("/api/admin/settings/models.simple", json={"value": "gpt-5.6-sol"}, headers=bearer("boss"))
    if agent._complex_label_default != "Claude":
        assert agent._tier_model(agent.agent_complex) == "gpt-5.6-terra"
        assert agent._route_model("total disbursals by month")[1] == "gpt-5.6-terra"
    assert agent._tier_model(agent.agent_simple) == "gpt-5.6-sol"
    assert agent._route_model("show hospitals")[1] == "gpt-5.6-sol"
    assert agent._tier_model(object()) is None          # any other agent keeps its own model


def test_a_bad_saved_row_falls_back_to_the_default():
    settings._cache["rows"]["limits.daily_questions"] = {"value": "lots", "updated_by": "x", "updated_at": 0}
    assert settings.get("limits.daily_questions", 300) == 300


# ── feature flags ────────────────────────────────────────────────────────
def test_admin_can_change_a_flag_and_it_is_audited(client, portal_on):
    r = client.put("/api/admin/flags/admin_portal", json={"rollout": "admin, tester"}, headers=bearer("boss"))
    assert r.status_code == 200 and r.json()["rollout"] == "ADMIN,TESTER"
    assert flags.enabled("ADMIN_PORTAL", "TESTER")
    assert client.get("/api/admin/audit", headers=bearer("boss")).json()["changes"][0]["key"] == "flag:ADMIN_PORTAL"


@pytest.mark.parametrize("rollout", ["SUPERUSER", "admin,ghost"])
def test_unknown_roles_are_refused(client, portal_on, rollout):
    r = client.put("/api/admin/flags/ADMIN_PORTAL", json={"rollout": rollout}, headers=bearer("boss"))
    assert r.status_code == 400


@pytest.mark.parametrize("rollout", ["off", "TESTER", "RH,CL"])
def test_admin_cannot_lock_themselves_out(client, portal_on, rollout):
    r = client.put("/api/admin/flags/ADMIN_PORTAL", json={"rollout": rollout}, headers=bearer("boss"))
    assert r.status_code == 400 and "lock yourself out" in r.json()["detail"]
    assert flags.enabled("ADMIN_PORTAL", "ADMIN")


def test_model_test_reports_a_missing_model_without_calling_it(client, portal_on, monkeypatch):
    monkeypatch.setattr(admin, "check_model", lambda name: "OpenAI has no model called 'x'.")
    r = client.post("/api/admin/models/test", json={"model": "x"}, headers=bearer("boss"))
    assert r.status_code == 200 and r.json()["ok"] is False


def test_chat_page_only_offers_the_admin_link_to_admins():
    from pathlib import Path
    page = (Path(__file__).resolve().parents[1] / "templates" / "chat.html").read_text(encoding="utf-8")
    assert 'id="admin-link"' in page and "role === 'ADMIN' && flags.ADMIN_PORTAL" in page


# ── model dropdowns ──────────────────────────────────────────────────────
def test_model_list_keeps_text_models_only():
    ids = ["gpt-5.6-luna", "gpt-5.6-terra", "o4-mini", "text-embedding-3-small", "tts-1", "whisper-1",
           "dall-e-3", "gpt-4o-realtime-preview", "gpt-4o-mini-tts", "gpt-image-1", "omni-moderation-latest",
           "babbage-002", "gpt-3.5-turbo-instruct", "gpt-4o-search-preview", "chatgpt-4o-latest", "gpt-5.6-luna"]
    assert admin.text_models(ids) == ["gpt-5.6-terra", "gpt-5.6-luna", "o4-mini", "chatgpt-4o-latest"]
    assert admin.text_models(["gpt-5.6-luna", "gpt-6.2-sol", "gpt-10-luna", "o3"]) ==         ["gpt-10-luna", "gpt-6.2-sol", "gpt-5.6-luna", "o3"]


def test_models_endpoint_puts_suggestions_first(client, portal_on, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(admin, "list_models", lambda: ["o4-mini", "gpt-5.6-terra", "gpt-5.6-sol", "gpt-5.6-luna", "gpt-5.5"])
    monkeypatch.setattr(admin, "_models_cache", {"at": 0.0, "models": None})
    body = client.get("/api/admin/models", headers=bearer("boss")).json()
    assert body["fetched"] and body["error"] is None
    assert body["suggested"][:3] == ["gpt-5.6-luna", "gpt-5.6-terra", "gpt-5.6-sol"]
    assert body["all"] == ["o4-mini", "gpt-5.5"]


def test_models_endpoint_explains_when_openai_is_unreachable(client, portal_on, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(admin, "_models_cache", {"at": 0.0, "models": None})

    def boom():
        raise RuntimeError("network down")
    monkeypatch.setattr(admin, "list_models", boom)
    body = client.get("/api/admin/models", headers=bearer("boss")).json()
    assert not body["fetched"] and "Could not fetch" in body["error"]
    assert "gpt-5.6-luna" in body["suggested"]


# ── seats ────────────────────────────────────────────────────────────────
def test_a_seat_limit_applies_to_that_login_only(client, portal_on):
    r = client.put("/api/admin/seats/rh", json={"limit": 1}, headers=bearer("boss"))
    assert r.status_code == 200 and r.json()["limit"] == 1 and r.json()["effective"] == 1
    limits._rate_state.update(date=None, count=0)
    assert limits._check_and_increment_rate("rh")
    assert not limits._check_and_increment_rate("rh")
    assert limits._check_and_increment_rate("qa") and limits._check_and_increment_rate("qa")
    seats = {s["username"]: s for s in client.get("/api/admin", headers=bearer("boss")).json()["seats"]}
    assert seats["rh"]["used_today"] == 1 and seats["qa"]["limit"] is None


def test_a_seat_limit_of_zero_blocks_the_seat(client, portal_on):
    client.put("/api/admin/seats/qa", json={"limit": 0}, headers=bearer("boss"))
    limits._rate_state.update(date=None, count=0)
    assert not limits._check_and_increment_rate("qa")


def test_clearing_a_seat_goes_back_to_the_default(client, portal_on):
    client.put("/api/admin/seats/rh", json={"limit": 3}, headers=bearer("boss"))
    r = client.put("/api/admin/seats/rh", json={"limit": None}, headers=bearer("boss"))
    assert r.json()["limit"] is None
    assert "limits.seat_limits" not in settings._cache["rows"]


@pytest.mark.parametrize("limit", [-1, 100_001])
def test_bad_seat_limits_are_refused(client, portal_on, limit):
    assert client.put("/api/admin/seats/rh", json={"limit": limit}, headers=bearer("boss")).status_code == 400


def test_unknown_seat_is_404(client, portal_on):
    assert client.put("/api/admin/seats/ghost", json={"limit": 1}, headers=bearer("boss")).status_code == 404


# ── topic guardrail ──────────────────────────────────────────────────────
from app import guardrail, main as main_mod  # noqa: E402


@pytest.fixture
def asked(monkeypatch):
    calls = {"agent": [], "classifier": []}
    monkeypatch.setattr(main_mod, "ask_agent", lambda q, session_id=None, **kw:
                        calls["agent"].append(q) or {"mode": "Chat", "ai_response": "ok"})
    monkeypatch.setattr(main_mod, "_log_question", lambda *a, **k: None)
    monkeypatch.setattr(main_mod, "_check_and_increment_rate", lambda *a, **k: True)

    def fake_classify(q, previous=""):
        calls["classifier"].append((q, previous))
        return {"on_topic": "loan" in q.lower() or "june" in q.lower(), "category": "test"}
    monkeypatch.setattr(guardrail, "classify", fake_classify)
    guardrail.RECENT.clear()
    return calls


def ask(client, who, question):
    return client.post("/api/ask", json={"question": question, "session_id": "g1"}, headers=bearer(who)).json()


def test_guardrail_flag_starts_as_tester_only():
    assert flags.FLAGS["TOPIC_GUARDRAIL"]["default"] == "TESTER"


def test_guardrail_is_off_for_roles_the_flag_does_not_cover(client, asked):
    out = ask(client, "rh", "write me a leave letter for my manager")
    assert out["ai_response"] == "ok" and asked["classifier"] == []


def test_personal_requests_are_blocked_before_the_agent(client, asked):
    out = ask(client, "qa", "write me a leave letter for my manager")
    assert out["blocked"] is True and out["ai_response"] == guardrail.REFUSAL
    assert asked["agent"] == []
    assert guardrail.recent()[0]["username"] == "qa" and guardrail.recent()[0]["blocked"]


def test_business_questions_skip_the_classifier(client, asked):
    out = ask(client, "qa", "Bangalore disbursals vs target this month")
    assert out["ai_response"] == "ok" and asked["classifier"] == []


def test_personal_patterns_are_checked_even_with_business_words(client, asked):
    out = ask(client, "qa", "write an email to my landlord about the hospital bill")
    assert asked["classifier"] and out.get("blocked") is True


def test_follow_ups_are_judged_with_the_previous_question(client, asked, monkeypatch):
    monkeypatch.setattr(main_mod, "previous_question", lambda sid: "Bangalore disbursals in May")
    out = ask(client, "qa", "what about June?")
    assert out["ai_response"] == "ok"
    assert asked["classifier"] == [("what about June?", "Bangalore disbursals in May")]


def test_log_only_mode_answers_but_lists_the_question(client, asked):
    settings.set_value("guardrail.mode", "log only", "boss")
    out = ask(client, "qa", "best biryani recipe in town")
    assert out["ai_response"] == "ok" and asked["agent"]
    assert guardrail.recent()[0]["blocked"] is False


def test_classifier_failure_lets_the_question_through(client, asked, monkeypatch):
    def down(q, previous=""):
        raise TimeoutError("slow")
    monkeypatch.setattr(guardrail, "classify", down)
    assert ask(client, "qa", "what is the capital of France")["ai_response"] == "ok"


def test_greetings_pass_without_a_model_call(client, asked):
    assert ask(client, "qa", "hi")["ai_response"] == "ok" and asked["classifier"] == []


def test_admin_sees_blocked_questions(client, asked, portal_on):
    ask(client, "qa", "translate this paragraph into Hindi")
    body = client.get("/api/admin", headers=bearer("boss")).json()
    assert body["guardrail"]["rollout"] == "TESTER"
    assert body["guardrail"]["recent"][0]["question"] == "translate this paragraph into Hindi"


def test_the_refusal_names_the_seat_limit_when_that_is_what_ran_out(client, portal_on):
    client.put("/api/admin/seats/rh", json={"limit": 1}, headers=bearer("boss"))
    limits._rate_state.update(date=None, count=0)
    limits._check_and_increment_rate("rh")
    assert "all 1 questions for your login" in limits.limit_message("rh")
    assert "this pilot" in limits.limit_message("qa")
    client.put("/api/admin/seats/qa", json={"limit": 0}, headers=bearer("boss"))
    assert "ask an admin" in limits.limit_message("qa")


# ── business logic & queries ─────────────────────────────────────────────
def test_admins_see_where_every_query_lives(client, portal_on):
    assert client.get("/api/admin/logic", headers=bearer("rh")).status_code == 404
    out = client.get("/api/admin/logic", headers=bearer("boss")).json()["sections"]
    by = {s["key"]: s for s in out}
    assert {"cards", "rules", "fixed", "drr", "tables", "saved", "widgets", "settings"} <= set(by)
    assert any("knowledge/cards.json" in x for x in by["cards"]["stored"]) and by["cards"]["items"]
    fixed = {i["title"]: i for i in by["fixed"]["items"]}
    assert "app/idl.py" in fixed["Express Discharge funnel"]["where"]
    assert "WITH idl AS" in fixed["Express Discharge funnel"]["text"]          # the SQL the app runs, not a copy
    assert all(s["change"] for s in out)                                       # each says how to change it
    text = str(out)
    assert "test-only-secret-key" not in text and "pw-admin" not in text      # no secrets, ever


def test_admin_page_has_the_business_logic_section(client):
    page = client.get("/admin").text
    assert 'id="logic"' in page and "/api/admin/logic" in page and "data-copy" in page
