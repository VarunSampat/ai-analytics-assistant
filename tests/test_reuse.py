"""Saved answers (app/reuse.py, flag ANSWER_REUSE): a question asked again
in a fresh chat reruns its saved query instead of asking the AI."""
import datetime as dt
import json

import pytest
from agents import Agent, ModelResponse, Usage, set_tracing_disabled
from agents.models.interface import Model
from fastapi.testclient import TestClient
from openai.types.responses import ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText

from app import admin, agent, auth, flags, memory, reuse, settings
from app import main as main_mod
from app.main import app

set_tracing_disabled(True)

USERS = {"boss": {"password": "pw-admin", "role": "ADMIN"},
         "rh": {"password": "pw-rh", "role": "RH"},
         "qa": {"password": "pw-qa", "role": "TESTER"}}
SQL = "SELECT ld.lender, COUNT(*) AS n FROM payout_event ld GROUP BY ld.lender"
ROWS = [{"lender": "FNDB", "n": "1"}, {"lender": "FNDC", "n": "1"}]


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(auth, "USERS", USERS)
    for mod in (flags, settings, reuse):
        monkeypatch.setattr(mod.DEPS, "pool", None)
    monkeypatch.setattr(admin, "check_model", lambda name: None)
    saved = dict(flags._cache["rollouts"])
    reuse._memory.clear()
    settings._cache["rows"].clear()
    settings._memory_audit.clear()
    yield
    reuse._memory.clear()
    settings._cache["rows"].clear()
    settings._memory_audit.clear()
    flags._cache["rollouts"].clear()
    flags._cache["rollouts"].update(saved)


def bearer(username):
    u = USERS[username]
    return {"Authorization": "Bearer " + auth.issue_token(username, u["role"], u["password"])}


# ── the real agent with a scripted model (as in test_agent_flow) ────────
def _call(name, args, n):
    return ResponseFunctionToolCall(id=f"fc{n}", call_id=f"call{n}", name=name,
                                    arguments=json.dumps(args), type="function_call", status="completed")


class ScriptedModel(Model):
    def __init__(self, calls):
        self.calls, self.turn = calls, 0

    async def get_response(self, system_instructions, input, model_settings, tools, output_schema,
                           handoffs, tracing, *, previous_response_id=None, conversation_id=None, prompt=None):
        self.turn += 1
        out = ([_call(name, args, i) for i, (name, args) in enumerate(self.calls)] if self.turn == 1 else
               [ResponseOutputMessage(id="m", role="assistant", status="completed", type="message",
                                      content=[ResponseOutputText(text="There were 2 disbursals.",
                                                                  type="output_text", annotations=[])])])
        return ModelResponse(output=out, usage=Usage(), response_id=None)

    def stream_response(self, *args, **kwargs):
        raise NotImplementedError


@pytest.fixture
def scripted(monkeypatch):
    rows = {"now": ROWS}
    monkeypatch.setattr(agent, "_fetch_rows", lambda sql, timeout=60: {"rows": rows["now"], "capped": False})
    monkeypatch.setattr(reuse, "_fetch_rows", lambda sql, timeout=60: {"rows": rows["now"], "capped": False})

    def use(calls):
        model = ScriptedModel(calls)
        a = Agent(name="scripted", instructions=agent._INSTRUCTIONS, model=model, tools=agent._TOOLS)
        monkeypatch.setattr(agent, "_route_model", lambda q, has_history=False: (a, "scripted"))
        return model, rows
    return use


ONE_QUERY = [("run_loan_sql", {"query": SQL}), ("set_chart", {"chart_type": "bar", "x": "lender", "y": ["n"]})]


def sid(name):
    return memory.session_key("qa", name)


def test_flag_starts_as_tester_only():
    assert flags.FLAGS[reuse.FLAG]["default"] == "TESTER"


def test_a_fresh_one_query_answer_is_saved_and_reused_without_the_model(scripted):
    model, rows = scripted(ONE_QUERY)
    agent.ask_agent("Disbursals by lender?", session_id=sid("r1"), save_for_reuse="qa")
    assert len(reuse._memory) == 1 and model.turn == 2

    out = reuse.answer("disbursals  BY lender", sid("r2"))          # same words, other case and spacing
    assert out["mode"] == "Reused query" and out["model"] is None and out["reused"]
    assert out["ai_response"] == "There were 2 disbursals." and out["raw_data"] == ROWS
    assert out["chart"] == {"type": "bar", "x": "lender", "y": ["n"]} and out["result_id"]
    assert out["generated_sql"] is None and model.turn == 2          # the model was not asked again

    rows["now"] = [{"lender": "FNDB", "n": "5"}]                     # the data moved on
    changed = reuse.answer("disbursals by lender", sid("r3"))
    assert changed["ai_response"] == reuse.CHANGED_NOTE and changed["raw_data"] == rows["now"]


def test_not_saved_without_the_flag_for_two_queries_or_mid_conversation(scripted):
    scripted(ONE_QUERY)
    agent.ask_agent("disbursals by lender", session_id=sid("n1"))                  # no save_for_reuse
    scripted([("run_loan_sql", {"query": SQL}), ("run_loan_sql", {"query": SQL})])
    agent.ask_agent("disbursals by lender and city", session_id=sid("n2"), save_for_reuse="qa")
    scripted(ONE_QUERY)
    agent.ask_agent("hello", session_id=sid("n3"))
    agent.ask_agent("now by lender", session_id=sid("n3"), save_for_reuse="qa")      # a follow-up
    assert reuse._memory == {}


def test_fixed_dates_the_user_did_not_type_are_good_for_today_only():
    assert reuse.same_day_only("disbursals this month", "WHERE ld.payout_date >= '2026-11-01'")
    assert not reuse.same_day_only("disbursals in October 2026", "WHERE ld.payout_date >= '2026-10-01'")
    assert not reuse.same_day_only("disbursals this month", "WHERE ld.payout_date >= date_trunc('month', CURRENT_DATE)")
    today = dt.date(2026, 11, 23)
    yesterday = {"saved_day": today - dt.timedelta(days=1), "same_day": False}
    assert reuse.still_good(yesterday, today)
    assert not reuse.still_good(dict(yesterday, same_day=True), today)
    assert not reuse.still_good({"saved_day": today - dt.timedelta(days=31), "same_day": False}, today)
    settings.set_value(reuse.MAX_AGE, 0, "boss")                                       # 0 turns reuse off
    assert not reuse.still_good({"saved_day": today, "same_day": False}, today)


def test_changed_definitions_retire_saved_queries(scripted, monkeypatch):
    scripted(ONE_QUERY)
    agent.ask_agent("disbursals by lender", session_id=sid("v1"), save_for_reuse="qa")
    monkeypatch.setitem(reuse._version, "value", "a-new-card-version")
    assert reuse.answer("disbursals by lender", sid("v2")) is None


def test_a_saved_query_the_guard_now_refuses_is_dropped():
    reuse.save("users", "SELECT * FROM staff_user", None, "x", [], "qa")
    assert reuse.answer("users", sid("g1")) is None and reuse._memory == {}


# ── through /api/ask ────────────────────────────────────────────────────
@pytest.fixture
def via_api(monkeypatch):
    calls = []

    def fake_agent(q, session_id=None, save_for_reuse=None):
        calls.append(q)
        if save_for_reuse:
            reuse.save(q, SQL, None, "Saved text.", ROWS, save_for_reuse)
        return {"mode": "Database Query Engine", "ai_response": "Saved text.", "raw_data": ROWS}
    monkeypatch.setattr(main_mod, "ask_agent", fake_agent)
    monkeypatch.setattr(main_mod, "_log_question", lambda *a, **k: None)
    monkeypatch.setattr(main_mod, "_check_and_increment_rate", lambda *a, **k: True)
    monkeypatch.setattr(main_mod, "_data_as_of", lambda: None)
    monkeypatch.setattr(reuse, "_fetch_rows", lambda sql, timeout=60: {"rows": ROWS, "capped": False})
    return calls


def test_the_second_ask_in_a_new_chat_skips_the_ai(via_api):
    client = TestClient(app)
    ask = lambda s, q="disbursals by lender": client.post("/api/ask", headers=bearer("qa"),  # noqa: E731
                                                          json={"question": q, "session_id": s}).json()
    assert ask("a")["mode"] == "Database Query Engine"
    second = ask("b")
    assert second["mode"] == "Reused query" and second["ai_response"] == "Saved text."
    assert via_api == ["disbursals by lender"]
    ask("b", "and by city?")                                    # a follow-up in that chat: the AI
    assert via_api == ["disbursals by lender", "and by city?"]


def test_no_reuse_for_roles_without_the_flag(via_api):
    client = TestClient(app)
    for s in ("a", "b"):
        client.post("/api/ask", headers=bearer("rh"), json={"question": "disbursals by lender", "session_id": s})
    assert via_api == ["disbursals by lender", "disbursals by lender"] and reuse._memory == {}


# ── admin ───────────────────────────────────────────────────────────────
def test_admin_sees_the_counts_and_can_forget_them(via_api):
    flags._cache["rollouts"]["ADMIN_PORTAL"] = "ADMIN"
    client = TestClient(app)
    reuse.save("q1", SQL, None, "t", ROWS, "qa")
    over = client.get("/api/admin", headers=bearer("boss")).json()
    assert over["reuse"]["saved"] == 1 and over["reuse"]["flag"] == reuse.FLAG
    assert any(s["key"] == reuse.MAX_AGE for s in over["settings"])
    assert client.delete("/api/admin/reuse", headers=bearer("rh")).status_code == 404
    r = client.delete("/api/admin/reuse", headers=bearer("boss"))
    assert r.json() == {"forgotten": 1} and reuse._memory == {}
    assert client.get("/api/admin/audit", headers=bearer("boss")).json()["changes"][0]["key"] == "reuse:forget_all"
