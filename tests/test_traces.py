"""The chat trace (app/traces.py) and the admin portal's "Chat: how answers
are built" / "Questions asked" / CSV download."""
import csv
import io

import pytest
from fastapi.testclient import TestClient

from app import admin, answers, auth, flags, settings, traces
from app import main as main_mod
from app.main import app

USERS = {"boss": {"password": "pw-admin", "role": "ADMIN"},
         "rh": {"password": "pw-rh", "role": "RH"},
         "qa": {"password": "pw-qa", "role": "TESTER"}}


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(auth, "USERS", USERS)
    for mod in (flags, settings, traces):
        monkeypatch.setattr(mod.DEPS, "pool", None)
    monkeypatch.setattr(admin, "check_model", lambda name: None)
    monkeypatch.setattr(main_mod, "_log_question", lambda *a, **k: None)
    monkeypatch.setattr(main_mod, "_check_and_increment_rate", lambda *a, **k: True)
    monkeypatch.setattr(answers, "try_answer", lambda q, role, today=None: None)
    saved = dict(flags._cache["rollouts"])
    traces._memory.clear()
    yield
    traces._memory.clear()
    flags._cache["rollouts"].clear()
    flags._cache["rollouts"].update(saved)


@pytest.fixture
def client():
    return TestClient(app)


def bearer(username):
    u = USERS[username]
    return {"Authorization": "Bearer " + auth.issue_token(username, u["role"], u["password"])}


def ask(client, q, who="qa"):
    return client.post("/api/ask", headers=bearer(who), json={"question": q}).json()


def last():
    return traces._memory[-1]


def test_an_ai_answer_records_how_it_was_built(client, monkeypatch):
    monkeypatch.setattr(main_mod, "ask_agent", lambda q, session_id=None, **kw: {
        "mode": "Database Query Engine", "model": "gpt-5.6-luna", "raw_data": [{"n": 1}], "ai_response": "1",
        "_trace": {"sql": "SELECT 1", "cards": ["term_disbursal_count"], "tables": ["payout_event"],
                   "tokens": {"in": 900, "out": 40, "cached": 600}}})
    out = ask(client, "total disbursals in October 2026")
    assert "_trace" not in out                                       # never sent to the browser
    t = last()
    assert (t["path"], t["model"], t["rows"], t["sql"]) == ("ai", "gpt-5.6-luna", 1, "SELECT 1")
    assert t["cards"] == ["term_disbursal_count"] and t["tables"] == ["payout_event"]
    assert (t["tokens_in"], t["tokens_out"], t["tokens_cached"]) == (900, 40, 600)
    assert t["username"] == "qa" and t["ms"] >= 0


def test_each_step_has_its_path(client, monkeypatch):
    monkeypatch.setattr(main_mod, "ask_agent", lambda q, session_id=None, **kw: {"mode": "Database Query Engine"})
    ask(client, "open the city dashboard")
    assert last()["path"] == "dashboard" and last()["model"] is None
    monkeypatch.setattr(main_mod, "_check_and_increment_rate", lambda *a, **k: False)
    ask(client, "total disbursals in October 2026")
    assert last()["path"] == "rate-limited"
    monkeypatch.setattr(main_mod, "_check_and_increment_rate", lambda *a, **k: True)
    monkeypatch.setattr(answers, "try_answer", lambda q, role, today=None: {
        "text": "t", "rows": [{"DO count": 3}], "chart": {"type": "cards"}, "slug": "city-performance"})
    ask(client, "DO count this month")
    assert last()["path"] == "instant" and last()["tables"] == ["city-performance"]


def test_a_failing_trace_store_never_fails_the_answer(client, monkeypatch):
    class Broken:
        def getconn(self):
            raise RuntimeError("database down")
    monkeypatch.setattr(traces.DEPS, "pool", Broken())
    monkeypatch.setattr(main_mod, "ask_agent", lambda q, session_id=None, **kw: {"mode": "Database Query Engine",
                                                                                 "ai_response": "fine"})
    assert ask(client, "total disbursals in October 2026")["ai_response"] == "fine"


def test_refused_questions_are_traced_too():
    from fastapi import HTTPException
    service = {"username": "n8n", "role": auth.SERVICE_ROLE}
    with pytest.raises(HTTPException):
        main_mod._answer(main_mod.QuestionIn(question="QEC by city"), service)   # the service token is DRR only
    assert last()["path"] == "refused" and "DRR" in last()["error"]


# ── the admin portal ────────────────────────────────────────────────────
def test_only_admins_see_the_questions(client, monkeypatch):
    flags._cache["rollouts"]["ADMIN_PORTAL"] = "ADMIN"
    for path in ("/api/admin/chat", "/api/admin/questions", "/api/admin/questions.csv"):
        assert client.get(path, headers=bearer("rh")).status_code == 404
    monkeypatch.setattr(main_mod, "ask_agent", lambda q, session_id=None, **kw: {
        "mode": "Database Query Engine", "model": "m", "raw_data": [], "_trace": {"sql": "SELECT 2"}})
    ask(client, "QEC by city, October 2026")
    rows = client.get("/api/admin/questions", headers=bearer("boss")).json()["rows"]
    assert rows[0]["question"] == "QEC by city, October 2026" and rows[0]["sql"] == "SELECT 2"
    pipe = client.get("/api/admin/chat", headers=bearer("boss")).json()["pipeline"]
    assert [s["key"] for s in pipe][-1] == "ai" and next(s for s in pipe if s["key"] == "ai")["n"] == 1
    assert client.get("/api/admin/questions?from=nonsense", headers=bearer("boss")).status_code == 400


def test_the_csv_download(client, monkeypatch):
    flags._cache["rollouts"]["ADMIN_PORTAL"] = "ADMIN"
    monkeypatch.setattr(main_mod, "ask_agent", lambda q, session_id=None, **kw: {
        "mode": "Database Query Engine", "model": "m", "raw_data": [{"a": 1}],
        "_trace": {"sql": "SELECT 3", "cards": ["c1", "c2"]}})
    ask(client, "DO amount by lender, October 2026")
    r = client.get("/api/admin/questions.csv", headers=bearer("boss"))
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(r.text.lstrip("﻿"))))
    assert rows[0] == traces.CSV_COLUMNS
    assert rows[1][3] == "DO amount by lender, October 2026" and rows[1][4] == "ai" and rows[1][11] == "c1;c2"


def test_admin_page_has_the_chat_section(client):
    page = client.get("/admin").text
    assert 'id="chat"' in page and "/api/admin/questions.csv" in page and 'id="pipe"' in page
