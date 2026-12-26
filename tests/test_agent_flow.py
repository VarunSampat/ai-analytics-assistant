"""The core path end to end, offline: the real Agents SDK runner on the shared
agent loop, a scripted model that calls run_loan_sql and set_chart, the SQL
guard, the per-request capture, and the rows in ask_agent's response.
Only the model and Metabase are fakes."""
import json

import pytest
from agents import Agent, ModelResponse, Usage, set_tracing_disabled
from agents.models.interface import Model
from openai.types.responses import (
    ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText,
)

from app import agent, memory

set_tracing_disabled(True)


def _call(name, args, n):
    return ResponseFunctionToolCall(id=f"fc{n}", call_id=f"call{n}", name=name,
                                    arguments=json.dumps(args), type="function_call", status="completed")


def _say(text):
    return ResponseOutputMessage(id="msg", role="assistant", status="completed", type="message",
                                 content=[ResponseOutputText(text=text, type="output_text", annotations=[])])


class ScriptedModel(Model):
    """Turn 1: the given tool calls. Turn 2: a short answer."""

    def __init__(self, calls):
        self.calls, self.turn, self.seen_tools = calls, 0, None

    async def get_response(self, system_instructions, input, model_settings, tools, output_schema,
                           handoffs, tracing, *, previous_response_id=None, conversation_id=None,
                           prompt=None):
        self.turn += 1
        self.seen_tools = [t.name for t in tools]
        out = ([_call(name, args, i) for i, (name, args) in enumerate(self.calls)]
               if self.turn == 1 else [_say("There were 2 disbursals.")])
        return ModelResponse(output=out, usage=Usage(), response_id=None)

    def stream_response(self, *args, **kwargs):
        raise NotImplementedError


@pytest.fixture
def scripted(monkeypatch):
    fetched = []

    def fake_fetch(sql, timeout=60):
        fetched.append(sql)
        return {"rows": [{"lender": "FNDB", "n": "1"}, {"lender": "FNDC", "n": "1"}], "capped": False}
    monkeypatch.setattr(agent, "_fetch_rows", fake_fetch)

    def use(calls):
        model = ScriptedModel(calls)
        scripted_agent = Agent(name="scripted", instructions=agent._INSTRUCTIONS, model=model,
                               tools=agent._TOOLS)
        monkeypatch.setattr(agent, "_route_model", lambda q, has_history=False: (scripted_agent, "scripted"))
        return model, fetched
    return use


def test_tool_rows_reach_the_response(scripted):
    sql = "SELECT ld.lender, COUNT(*) AS n FROM payout_event ld GROUP BY ld.lender"
    model, fetched = scripted([("run_loan_sql", {"query": sql}),
                               ("set_chart", {"chart_type": "bar", "x": "lender", "y": ["n"]})])
    out = agent.ask_agent("disbursals by lender", session_id=memory.session_key("rh", "flow-1"))
    assert fetched == [sql]
    assert out["mode"] == "Database Query Engine"
    assert out["raw_data"] == [{"lender": "FNDB", "n": "1"}, {"lender": "FNDC", "n": "1"}]
    assert out["chart"] == {"type": "bar", "x": "lender", "y": ["n"]}
    assert out["ai_response"] == "There were 2 disbursals." and out["result_id"]
    assert out["generated_sql"] is None                       # never sent to the browser
    assert {"run_loan_sql", "ask_clarification", "set_chart"} <= set(model.seen_tools)


def test_refused_sql_never_reaches_metabase(scripted):
    model, fetched = scripted([("run_loan_sql", {"query": "SELECT * FROM staff_user"})])
    out = agent.ask_agent("show users", session_id=memory.session_key("rh", "flow-2"))
    assert fetched == []
    assert out["raw_data"] is None and out["mode"] == "Standard Conversational Chat"
