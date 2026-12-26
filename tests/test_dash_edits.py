"""Changing a Verified dashboard's columns from the chat (flag DASHBOARD_EDITS):
app/dash_edits.py (specs, formulas, database columns, versions, the API),
app/dash_editor.py (the chat's side), the /api/ask route, and the real page
script laying a change over a dashboard (Node)."""
import gzip
import importlib.util
import json
import shutil
import subprocess
import threading
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import auth, dash_editor, dash_edits, explore, flags
from app import main as main_mod
from app import weekly_review as wr
from app.main import app
from pagejs import explore_script
from test_weekly_review import REGIONS, SNAP, _Cards

ROOT = Path(__file__).resolve().parents[1]
USERS = {"boss": {"password": "pw-boss", "role": "ADMIN"},
         "qa": {"password": "pw-qa", "role": "TESTER"},
         "qb": {"password": "pw-qb", "role": "TESTER"},
         "rh": {"password": "pw-rh", "role": "RH"}}
CITY = "city-performance"
FLAG = dash_edits.FLAG


def caller(name):
    return {"username": name, "role": USERS[name]["role"]}


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(auth, "USERS", USERS)
    monkeypatch.setattr(flags.DEPS, "pool", None)
    monkeypatch.setattr(dash_edits.DEPS, "pool", None)
    saved = dict(flags._cache["rollouts"])
    dash_edits._mem.clear()
    dash_edits._preview.clear()
    dash_edits._closed.clear()
    yield
    dash_edits._mem.clear()
    dash_edits._preview.clear()
    dash_edits._closed.clear()
    flags._cache["rollouts"].clear()
    flags._cache["rollouts"].update(saved)


@pytest.fixture
def client():
    return TestClient(app)


def bearer(username):
    u = USERS[username]
    return {"Authorization": "Bearer " + auth.issue_token(username, u["role"], u["password"])}


def released():
    flags._cache["rollouts"][FLAG] = "on"


CALC = {"id": "calc:a1", "label": "DO per QEC", "expr": "{do} / {uq}", "kind": "dec"}


# ── the flag and who may do what ─────────────────────────────────────────
def test_hidden_for_a_non_tester(client):
    assert flags.FLAGS[FLAG]["default"] == "TESTER"
    some = str(uuid.uuid4())
    assert client.get(f"/api/edits/proposal/{some}", headers=bearer("rh")).status_code == 404
    assert client.post(f"/api/edits/proposal/{some}/publish", headers=bearer("rh")).status_code == 404
    assert client.get(f"/api/edits/history/{CITY}", headers=bearer("rh")).status_code == 404
    assert client.post(f"/api/edits/restore/{CITY}", headers=bearer("rh"), json={"version": 0, "current": 0}).status_code == 404
    assert client.get("/api/flags", headers=bearer("rh")).json()[FLAG] is False
    assert client.get("/api/flags", headers=bearer("qa")).json()[FLAG] is True
    # The standard version of the columns is for everyone who can open the dashboard.
    r = client.get(f"/api/edits/layer/{CITY}", headers=bearer("rh"))
    assert r.status_code == 200 and r.json()["version"] == 0 and r.json()["spec"] == {}


def test_a_chat_message_is_not_an_edit_while_the_flag_is_off(client, monkeypatch):
    called = []
    monkeypatch.setattr(main_mod.dash_editor, "edit", lambda *a, **k: called.append(a) or None)
    monkeypatch.setattr(main_mod, "_log_question", lambda *a, **k: None)
    client.post("/api/ask", headers=bearer("rh"), json={"question": "add a DO / QEC % column to the city dashboard"})
    assert called == []


def test_only_an_admin_changes_it_for_everyone(client):
    released()
    p = dash_edits.propose(CITY, caller("qa"), {"calc": [CALC]}, "Added DO per QEC")
    assert client.post(f"/api/edits/proposal/{p['id']}/publish", headers=bearer("qa")).status_code == 403
    assert client.get(f"/api/edits/history/{CITY}", headers=bearer("qa")).status_code == 403
    assert client.post(f"/api/edits/restore/{CITY}", headers=bearer("qa"), json={"version": 0, "current": 0}).status_code == 403
    assert dash_edits.current(CITY)["version"] == 0
    hist = client.get(f"/api/edits/history/{CITY}", headers=bearer("boss")).json()
    assert [v["version"] for v in hist["versions"]] == [0]


def test_an_admins_change_preview_save_and_restore(client):
    released()
    delta = {"calc": [CALC], "hide": ["udo"], "names": {"do": "DOs"}}
    p = dash_edits.propose(CITY, caller("boss"), delta, "Added DO per QEC; hid Unique DO")
    # Somebody else's change cannot be opened.
    assert client.get(f"/api/edits/proposal/{p['id']}", headers=bearer("qa")).status_code == 404
    pv = client.get(f"/api/edits/proposal/{p['id']}", headers=bearer("boss")).json()
    assert pv["for_everyone"] is True and pv["mine"] is None
    assert pv["layer"]["calc"] == [CALC] and pv["layer"]["hide"] == ["udo"] and pv["base_version"] == 0
    # Nothing changes for anyone before it is saved.
    assert client.get(f"/api/edits/layer/{CITY}", headers=bearer("rh")).json()["version"] == 0

    v1 = client.post(f"/api/edits/proposal/{p['id']}/publish", headers=bearer("boss"))
    assert v1.status_code == 200 and v1.json()["version"] == 1
    lay = client.get(f"/api/edits/layer/{CITY}", headers=bearer("rh")).json()
    assert lay["version"] == 1 and lay["spec"]["calc"] == [CALC] and lay["spec"]["names"] == {"do": "DOs"}
    assert lay["by"] == "boss" and lay["summary"].startswith("Added DO per QEC")
    # The same preview again: the dashboard moved on since it was made.
    assert client.post(f"/api/edits/proposal/{p['id']}/publish", headers=bearer("boss")).status_code == 409

    hist = client.get(f"/api/edits/history/{CITY}", headers=bearer("boss")).json()["versions"]
    assert [v["version"] for v in hist] == [1, 0]
    back = client.post(f"/api/edits/restore/{CITY}", headers=bearer("boss"), json={"version": 0, "current": 1})
    assert back.status_code == 200 and back.json()["version"] == 2 and back.json()["spec"] == {}
    assert client.get(f"/api/edits/layer/{CITY}", headers=bearer("rh")).json()["spec"] == {}
    again = client.post(f"/api/edits/restore/{CITY}", headers=bearer("boss"), json={"version": 1, "current": 2}).json()
    assert again["version"] == 3 and again["spec"]["calc"] == [CALC]
    # Restoring from a stale page is refused, as is a version that never was.
    assert client.post(f"/api/edits/restore/{CITY}", headers=bearer("boss"), json={"version": 0, "current": 1}).status_code == 409
    assert client.post(f"/api/edits/restore/{CITY}", headers=bearer("boss"), json={"version": 9, "current": 3}).status_code == 404


def test_anyone_elses_change_is_their_own_view(client):
    p = dash_edits.propose(CITY, caller("qa"), {"calc": [CALC], "remove": ["udo"]}, "Mine")
    # A My view cannot take a standard column out: it hides it.
    assert p["delta"]["hide"] == ["udo"] and "remove" not in p["delta"]
    assert p["spec"] == {}                           # the standard is untouched
    pv = client.get(f"/api/edits/proposal/{p['id']}", headers=bearer("qa")).json()
    assert pv["for_everyone"] is False and pv["mine"]["calc"] == [CALC] and pv["layer"] == {}
    with pytest.raises(ValueError, match="only an admin"):
        dash_edits.propose(CITY, caller("qa"), {"data": [{"id": "data:x", "label": "X", "sql": "SELECT 1"}]}, "x")


def test_a_bad_formula_or_column_is_refused():
    with pytest.raises(ValueError, match="no column"):
        dash_edits.propose(CITY, caller("boss"), {"calc": [{**CALC, "expr": "{nope} / {uq}"}]}, "x")
    with pytest.raises(ValueError):
        dash_edits.propose(CITY, caller("boss"), {"calc": [{**CALC, "expr": "{do} +"}]}, "x")


def test_the_layer_shows_a_query_only_to_admins(client):
    col = {"id": "data:r1", "label": "RT1 approvals", "kind": "n", "agg": "sum", "sql": "SELECT 1 AS value"}
    dash_edits._insert({"id": str(uuid.uuid4()), "slug": CITY, "kind": "version", "version": 1, "base_version": 0,
                        "owner": "boss", "role": "ADMIN", "summary": "RT1", "spec": {"data": [col]}, "delta": {},
                        "created_at": dash_edits._now()})
    assert "sql" not in client.get(f"/api/edits/layer/{CITY}", headers=bearer("rh")).json()["spec"]["data"][0]
    assert client.get(f"/api/edits/layer/{CITY}", headers=bearer("boss")).json()["spec"]["data"][0]["sql"] == col["sql"]


def test_a_new_database_column_rebuilds_the_data_when_saved(client, monkeypatch):
    released()
    rebuilt = []
    monkeypatch.setattr(explore, "_rebuild_in_background", rebuilt.append)
    monkeypatch.setattr(dash_edits, "build_data", lambda slug, col, payload=None, ids=None:
                        ({"d": [0], "h": [0], "v": [3.0]}, {"rows": 1, "kept": 1, "total": 3.0}))
    col = {"id": "data:r1", "label": "RT1 approvals", "kind": "n", "agg": "sum", "sql": "SELECT 1"}
    p = dash_edits.propose(CITY, caller("boss"), {"data": [col]}, "RT1")
    assert p["stats"] == {"data:r1": {"rows": 1, "kept": 1, "total": 3.0}}
    pv = client.get(f"/api/edits/proposal/{p['id']}", headers=bearer("boss")).json()
    assert pv["extras"] == {"data:r1": {"d": [0], "h": [0], "v": [3.0]}}
    client.post(f"/api/edits/proposal/{p['id']}/publish", headers=bearer("boss"))
    assert rebuilt == [explore.data_slug(CITY)]


# ── formulas and specs ───────────────────────────────────────────────────
def test_formulas():
    assert dash_edits.parse_expr("pct({do}, {uq})") == ["do", "uq"]
    assert dash_edits.parse_expr(" share({amt}) ") == ["amt"]
    assert dash_edits.parse_expr("-({amt} - {samt}) / 2.5 * {do}") == ["amt", "samt", "do"]
    for bad in ["", "   ", "{do} +", "foo({do})", "pct({do})", "share({do}, {uq})", "{do} ; 1", "{a b}",
                "({do}", "{do})", "{do} {uq}", "1" * 301, "(" * 30 + "1" + ")" * 30, "__import__({do})"]:
        with pytest.raises(ValueError):
            dash_edits.parse_expr(bad)


def test_specs_are_checked():
    ok = dash_edits.clean_spec({"hide": ["a", "a"], "names": {"do": "  Done  DOs "}, "calc": [CALC]}, allow_data=False)
    assert ok == {"hide": ["a"], "names": {"do": "Done DOs"}, "calc": [CALC]}
    for bad in [{"calc": [{**CALC, "kind": "x"}]}, {"calc": [{**CALC, "id": "a1"}]}, {"calc": [CALC, CALC]},
                {"names": {"do": "x" * 61}}, {"names": {"bad id!": "x"}}, {"hide": "do"}, {"calc": [{**CALC, "label": " "}]},
                {"data": [{"id": "data:x", "label": "X", "sql": ""}]}, "nope"]:
        with pytest.raises(ValueError):
            dash_edits.clean_spec(bad, allow_data=True)
    assert dash_edits.public({"data": [{"id": "data:x", "sql": "S"}]}, False) == {"data": [{"id": "data:x"}]}


def test_changes_lay_over_each_other():
    base = {"hide": ["a", "b"], "names": {"c": "C1", "calc:1": "One"}, "order": ["c", "calc:1"],
            "calc": [{"id": "calc:1", "label": "One", "expr": "1", "kind": "n"}]}
    out = dash_edits.merge(base, {"show": ["a"], "hide": ["d"], "remove": ["calc:1"], "names": {"c": "C2"},
                                  "calc": [{"id": "calc:2", "label": "Two", "expr": "2", "kind": "n"}]})
    assert out == {"hide": ["b", "d"], "names": {"c": "C2"}, "order": ["c"],
                   "calc": [{"id": "calc:2", "label": "Two", "expr": "2", "kind": "n"}]}
    # A follow-up in the chat on a change not saved yet.
    both = dash_editor.merge_delta({"hide": ["x"], "show": ["y"]}, {"hide": ["y"], "names": {"z": "Z"}})
    assert both == {"hide": ["x", "y"], "names": {"z": "Z"}}
    assert dash_edits.place(["a", "b", "c"], "n", "a") == ["a", "n", "b", "c"]
    assert dash_edits.place(["a", "b"], "n", None) == ["a", "b", "n"]
    assert dash_edits.check_refs(CITY, {"calc": [{"id": "calc:1", "label": "L", "expr": "{calc:2}", "kind": "n"},
                                                 {"id": "calc:2", "label": "M", "expr": "{do}", "kind": "n"}]}) \
        == ["L: no column {calc:2} on this dashboard (or it comes later)"]


# ── columns from the database ────────────────────────────────────────────
PAYLOAD = {"start": "2026-11-01", "lenders": ["FNDA", "FNDC"]}
IDS = {"hospitals": ["11", "12"], "bds": ["7", None]}


def test_records_land_on_the_snapshots_own_positions():
    rows = [{"day": "2026-11-02", "provider_id": 12, "bd_id": 7, "lender": "fndc", "value": "5"},
            {"day": "2026-11-03T10:00:00", "provider_id": 11, "bd_id": 99, "lender": "FNDA", "value": 2},
            {"day": "2026-10-31", "provider_id": 11, "bd_id": 7, "lender": "FNDA", "value": 1},       # before the start
            {"day": "2026-11-04", "provider_id": 55, "bd_id": 7, "lender": "FNDA", "value": 1},       # not on the dashboard
            {"day": "2026-11-05", "provider_id": 11, "bd_id": None, "lender": "FNDB", "value": None}]
    rec, st = dash_edits.shape(rows, PAYLOAD, IDS, {"agg": "sum"})
    assert rec == {"d": [1, 2, 4], "h": [1, 0, 0], "b": [0, -1, 1], "l": [1, 0, -1], "v": [5.0, 2.0, 0.0]}
    assert st == {"rows": 5, "kept": 3, "before_start": 1, "unknown_hospital": 1, "unknown_bd": 1, "total": 7.0}
    rec, _ = dash_edits.shape([{"day": "2026-11-02", "provider_id": 11, "item": "A9"},
                               {"day": "2026-11-02", "provider_id": 12, "item": "B1"},
                               {"day": "2026-11-03", "provider_id": 11, "item": "A9"}], PAYLOAD, IDS, {"agg": "distinct"})
    assert rec["k"] == [0, 1, 0] and rec["h"] == [0, 1, 0]


def test_a_query_of_the_wrong_shape_says_why(monkeypatch):
    for rows, agg, msg in [([{"provider_id": 11, "value": 1}], "sum", "day column"),
                           ([{"day": "2026-11-02", "value": 1}], "sum", "provider_id, bd_id or lender"),
                           ([{"day": "2026-11-02", "provider_id": 11}], "sum", "value column"),
                           ([{"day": "2026-11-02", "provider_id": 11}], "distinct", "item column")]:
        with pytest.raises(ValueError, match=msg):
            dash_edits.shape(rows, PAYLOAD, IDS, {"agg": agg})
    monkeypatch.setattr(dash_edits, "MAX_RECORDS", 1)
    with pytest.raises(ValueError, match="add them up"):
        dash_edits.shape([{"day": "2026-11-02", "provider_id": 11, "value": 1}] * 2, PAYLOAD, IDS, {"agg": "sum"})


def test_the_snapshot_keeps_ids_on_the_server_and_carries_saved_columns(monkeypatch):
    slug = "t-edits"
    payload = {"start": "2026-11-01", "lenders": ["FNDA"], "cities": [], "hospitals": [["A", 0], ["B", 0]], "bds": ["X"],
               explore.IDS_KEY: {"hospitals": ["11", "12"], "bds": ["7"]}}
    monkeypatch.setitem(explore.DASHBOARDS, slug, {"title": "T", "build": lambda: dict(payload)})
    monkeypatch.setattr(explore.DEPS, "pool", None)
    monkeypatch.setattr(explore.DEPS, "data_as_of", None)
    monkeypatch.setattr(explore, "EXTRAS_HOOK", dash_edits.extras_for)
    monkeypatch.setattr(dash_edits, "check_data_sql", lambda sql: None)
    monkeypatch.setattr(explore, "_run", lambda sql: [{"day": "2026-11-02", "provider_id": 12, "value": 4}])
    col = {"id": "data:r1", "label": "RT1", "kind": "n", "agg": "sum", "sql": "SELECT 1"}
    dash_edits._insert({"id": str(uuid.uuid4()), "slug": slug, "kind": "version", "version": 1, "base_version": 0,
                        "owner": "boss", "role": "ADMIN", "summary": "RT1", "spec": {"data": [col]}, "delta": {},
                        "created_at": dash_edits._now()})
    try:
        entry = explore.rebuild(slug)
        stored = json.loads(gzip.decompress(entry["body"]))
        assert explore.IDS_KEY not in stored
        assert stored["extras"] == {"data:r1": {"d": [1], "h": [1], "v": [4.0]}}
        assert explore.ids_of(slug) == {"hospitals": ["11", "12"], "bds": ["7"]}
        # An added column that fails never stops the dashboard.
        monkeypatch.setattr(explore, "EXTRAS_HOOK", lambda *a: 1 / 0)
        stored = json.loads(gzip.decompress(explore.rebuild(slug)["body"]))
        assert "extras" not in stored and stored["hospitals"] == [["A", 0], ["B", 0]]
    finally:
        explore._memory.pop(slug, None)
        explore._ids_memory.pop(slug, None)


# ── the chat's side ──────────────────────────────────────────────────────
def test_what_looks_like_an_edit():
    on_page = "city-performance"
    for q in ["add DO / QEC as a % column", "hide TvA", "rename DO count to DOs", "show unique DO as %",
              "change DO amount to percentage"]:
        assert dash_editor.looks_like_edit(q, on_page), q
    for q in ["add a column with DO / QEC to the city dashboard", "hide the TvA column on weekly review"]:
        assert dash_editor.looks_like_edit(q), q
    for q in ["what is QEC MTD", "show DO for Mumbai", "why is DO low this week", "hide TvA",
              "make it a bar chart"]:                            # the chat's own chart, with no dashboard open
        assert not dash_editor.looks_like_edit(q), q
    # The request that once reached the chat agent instead, which said it was done.
    assert dash_editor.looks_like_edit("in the DO count trend daily bar graph show the numbers after each bar", on_page)


def model_out(**kw):
    out = {"is_edit": True, "dashboard": CITY, "reply": "The preview shows the new column.", "summary": "Added DO / QEC %",
           "hide": [], "show": [], "remove": [], "rename": [], "add": [], "order": [],
           "charts": {"trend_labels": "", "trend_type": "", "bar_labels": ""}}
    out.update(kw)
    return out


def add(label, formula="", kind="pct", after="", data_description="", data_agg=""):
    return {"label": label, "kind": kind, "after": after, "formula": formula,
            "data_description": data_description, "data_agg": data_agg}


def session():
    return {"lock": threading.Lock(), "history": [], "summary": ""}


def test_the_chat_makes_a_preview_and_builds_on_it():
    seen = []

    def ask(question, instructions):
        seen.append(instructions)
        return answers.pop(0)
    answers = [model_out(add=[add("DO / QEC %", "pct({do}, {uq})", after="do")]),
               model_out(hide=["udo"], summary="Hid Unique DO")]
    sess = session()
    out = dash_editor.edit("add DO / QEC as a % column", caller("qa"), sess, dashboard=CITY, ask=ask)
    card = out["dashboard_edit"]
    assert out["mode"] == "Dashboard edit" and out["ai_response"] == "The preview shows the new column."
    assert card["url"] == f"/explore/{CITY}?edit={card['id']}" and card["for_everyone"] is False
    assert card["changes"] == ["New column: DO / QEC % = pct(DO count, Unique QEC)"]
    assert "do = DO count" in seen[0] and "a sales user (not an admin)" in seen[0]
    first = dash_edits._get(card["id"])
    new_id = first["delta"]["calc"][0]["id"]
    order = first["delta"]["order"]
    assert order[order.index("do") + 1] == new_id

    # "also hide unique DO": the same preview, one more change.
    out = dash_editor.edit("also hide unique DO", caller("qa"), sess, dashboard=CITY, ask=ask)
    second = dash_edits._get(out["dashboard_edit"]["id"])
    assert "is not saved yet" in seen[1] and new_id in seen[1]
    assert second["delta"]["calc"][0]["id"] == new_id and second["delta"]["hide"] == ["udo"]
    assert second["summary"] == "Added DO / QEC %; Hid Unique DO"


def test_a_change_kept_or_discarded_is_not_built_on(client):
    sess = session()
    first = dash_editor.edit("rename DO count to DOs", caller("qa"), sess, dashboard=CITY,
                             ask=lambda q, i: model_out(rename=[{"id": "do", "label": "DOs"}], summary="Renamed DO count"))
    pid = first["dashboard_edit"]["id"]
    # The same request again, before saving: one change, said once.
    again = dash_editor.edit("rename DO count to DOs", caller("qa"), sess, dashboard=CITY,
                             ask=lambda q, i: model_out(rename=[{"id": "do", "label": "DOs"}], summary="Renamed DO count"))
    assert dash_edits._get(again["dashboard_edit"]["id"])["summary"] == "Renamed DO count"
    # Somebody else cannot close it; its owner can (kept as My view, or discarded).
    assert client.post(f"/api/edits/proposal/{pid}/close", headers=bearer("qb")).status_code == 404
    assert client.post(f"/api/edits/proposal/{again['dashboard_edit']['id']}/close", headers=bearer("qa")).status_code == 200
    assert client.post(f"/api/edits/proposal/{pid}/close", headers=bearer("rh")).status_code == 404      # flag off
    seen = []
    nxt = dash_editor.edit("hide unique DO", caller("qa"), sess, dashboard=CITY,
                           ask=lambda q, i: seen.append(i) or model_out(hide=["udo"], summary="Hid Unique DO"))
    row = dash_edits._get(nxt["dashboard_edit"]["id"])
    assert row["delta"] == {"hide": ["udo"]} and row["summary"] == "Hid Unique DO"
    assert "is not saved yet" not in seen[0]


def test_a_change_on_a_my_view_knows_its_own_columns():
    view = {"calc": [{"id": "calc:own1", "label": "My DO %", "expr": "pct({do}, {uq})"}, {"id": "bad id!", "label": "x", "expr": "1"}],
            "hide": ["udo", "<script>"], "names": {"do": "DOs"}}
    assert dash_editor.clean_view(view) == {"calc": [{"id": "calc:own1", "label": "My DO %", "expr": "pct({do}, {uq})"}],
                                            "hide": ["udo"], "names": {"do": "DOs"}}
    seen = []

    def ask(q, i):
        seen.append(i)
        return model_out(add=[add("Twice mine", "{calc:own1} * 2", after="calc:own1")], hide=["calc:own1"], summary="Doubled")
    out = dash_editor.edit("add my DO % times two and hide mine", caller("qa"), session(), dashboard=CITY, view=view, ask=ask)
    assert "its own columns: calc:own1 = My DO % = pct({do}, {uq})" in seen[0] and "renamed in it: do -> DOs" in seen[0]
    row = dash_edits._get(out["dashboard_edit"]["id"])
    assert row["delta"]["hide"] == ["calc:own1"] and row["delta"]["calc"][0]["expr"] == "{calc:own1} * 2"
    order = row["delta"]["order"]
    assert order[order.index("calc:own1") + 1] == row["delta"]["calc"][0]["id"]
    assert out["dashboard_edit"]["changes"] == ["New column: Twice mine = My DO % * 2", "Hidden: My DO %"]
    # An admin's change is for everyone: their own view plays no part, and its columns are unknown there.
    seen.clear()
    out = dash_editor.edit("add my DO % times two", caller("boss"), session(), dashboard=CITY, view=view, ask=ask)
    assert "own view" not in seen[0] and "no column {calc:own1}" in out["ai_response"]


def test_chart_settings():
    assert dash_edits.clean_charts({"trend": {"labels": True, "type": "bar"}, "bar": {"labels": False}})         == {"trend": {"labels": True, "type": "bar"}, "bar": {"labels": False}}
    for bad in [{"pie": {}}, {"trend": {"labels": 1}}, {"trend": {"type": "pie"}}, {"bar": {"type": "line"}}, {"trend": {"colour": "red"}}, "x"]:
        with pytest.raises(ValueError):
            dash_edits.clean_charts(bad)
    assert dash_edits.merge({"charts": {"trend": {"labels": True}}}, {"charts": {"trend": {"type": "line"}, "bar": {"labels": False}}})         == {"charts": {"trend": {"labels": True, "type": "line"}, "bar": {"labels": False}}}
    every = {"trend": {"labels": "inside", "type": "area", "trendline": "moving", "average": True, "minmax": False,
                       "cumulative": True, "smooth": False},
             "bar": {"labels": "inside", "top": 25, "order": "low", "average": True, "share": True}}
    assert dash_edits.clean_charts(every) == every
    for bad in [{"bar": {"top": 7}}, {"bar": {"top": True}}, {"bar": {"share": 1}}, {"trend": {"trendline": "cubic"}},
                {"trend": {"labels": "outside"}}, {"bar": {"order": "name"}}, {"trend": {"top": 10}}]:
        with pytest.raises(ValueError):
            dash_edits.clean_charts(bad)
    assert dash_edits.chart_lines(every)[:2] == ["Trend chart: numbers inside the bars", "Trend chart: as an area"]
    assert "Bar chart: top 25 bars" in dash_edits.chart_lines(every)


def test_an_admin_saves_a_charts_settings_for_everyone(client):
    url = f"/api/edits/charts/{CITY}"
    body = {"chart": "trend", "settings": {"trendline": "linear", "average": True}, "current": 0}
    assert client.post(url, headers=bearer("rh"), json=body).status_code == 404          # flag off for RH
    assert client.post(url, headers=bearer("qa"), json=body).status_code == 403          # not an admin
    released()
    r = client.post(url, headers=bearer("boss"), json=body)
    assert r.status_code == 200 and r.json()["version"] == 1
    assert r.json()["spec"] == {"charts": {"trend": {"trendline": "linear", "average": True}}}
    assert r.json()["summary"] == "Trend chart: a straight trendline, an average line"
    # The bar chart's settings join it; the trend's stay. Saved settings are the standard for everyone.
    bar = client.post(url, headers=bearer("boss"), json={"chart": "bar", "settings": {"top": 10}, "current": 1}).json()
    assert bar["spec"]["charts"] == {"trend": {"trendline": "linear", "average": True}, "bar": {"top": 10}}
    assert client.get(f"/api/edits/layer/{CITY}", headers=bearer("rh")).json()["spec"]["charts"]["bar"] == {"top": 10}
    # A stale page, a bad setting, or nothing new is refused.
    assert client.post(url, headers=bearer("boss"), json={**body, "current": 1}).status_code == 409
    assert client.post(url, headers=bearer("boss"), json={"chart": "bar", "settings": {"top": 7}, "current": 2}).status_code == 400
    assert client.post(url, headers=bearer("boss"), json={"chart": "pie", "settings": {}, "current": 2}).status_code == 400
    assert client.post(url, headers=bearer("boss"), json={"chart": "bar", "settings": {"top": 10}, "current": 2}).status_code == 400
    # Back to the chart as built: an empty setting list takes the chart out of the spec.
    back = client.post(url, headers=bearer("boss"), json={"chart": "trend", "settings": {}, "current": 2}).json()
    assert back["spec"] == {"charts": {"bar": {"top": 10}}} and back["summary"] == "Trend chart as built"


def test_chart_extras_from_the_chat():
    charts = {"trend_labels": "", "trend_type": "", "trend_trendline": "linear", "trend_average": "on", "trend_minmax": "",
              "trend_cumulative": "", "trend_smooth": "", "bar_labels": "inside", "bar_top": "25", "bar_order": "low",
              "bar_average": "", "bar_share": "off"}
    out = dash_editor.edit("add a trendline to the trend chart and show the 25 lowest bars with numbers inside",
                           caller("boss"), session(), dashboard=CITY, ask=lambda q, i: model_out(charts=charts, summary="Charts"))
    assert dash_edits._get(out["dashboard_edit"]["id"])["spec"] == {"charts": {
        "trend": {"trendline": "linear", "average": True}, "bar": {"labels": "inside", "top": 25, "order": "low", "share": False}}}
    assert "Trend chart: a straight trendline" in out["dashboard_edit"]["changes"]
    assert "Bar chart: top 25 bars" in out["dashboard_edit"]["changes"]
    assert dash_editor.looks_like_edit("add a trendline", CITY) and dash_editor.looks_like_edit("show the running total", CITY)


def test_numbers_on_the_trend_chart_from_the_chat():
    ask = lambda q, i: model_out(charts={"trend_labels": "on", "trend_type": "", "bar_labels": ""}, summary="Numbers on the trend")  # noqa: E731
    out = dash_editor.edit("in the DO count trend daily bar graph show the numbers after each bar", caller("boss"), session(),
                           dashboard=CITY, ask=ask)
    card = out["dashboard_edit"]
    assert card["changes"] == ["Trend chart: numbers on each bar / point"]
    assert dash_edits._get(card["id"])["spec"] == {"charts": {"trend": {"labels": True}}}


def test_what_cannot_be_changed_is_said_plainly():
    out = dash_editor.edit("make the trend chart green", caller("boss"), session(), dashboard=CITY,
                           ask=lambda q, i: model_out(reply="Chart colours can't be changed from the chat yet."))
    assert out["ai_response"] == "Chart colours can't be changed from the chat yet." and "dashboard_edit" not in out


def test_not_an_edit_goes_on_to_the_usual_answer():
    assert dash_editor.edit("show the DO column for Pune", caller("qa"), session(), dashboard=CITY,
                            ask=lambda q, i: model_out(is_edit=False)) is None
    out = dash_editor.edit("add a % column", caller("qa"), session(), ask=lambda q, i: model_out(dashboard="", reply="Which one?"))
    assert out["ai_response"] == "Which one?" and "dashboard_edit" not in out


def test_only_an_admin_adds_a_column_from_the_database(monkeypatch):
    asked = []
    monkeypatch.setattr(dash_edits, "build_data", lambda slug, col, payload=None, ids=None:
                        ({"d": [], "h": [], "v": []}, {"rows": 4, "kept": 3, "total": 3.0}))
    want = model_out(add=[add("RT1 approvals", kind="n", data_description="count of RT1 approvals", data_agg="count")])
    out = dash_editor.edit("add RT1 approvals as a column", caller("qa"), session(), dashboard=CITY,
                           ask=lambda q, i: want, data_sql=lambda *a: asked.append(a) or "SELECT 1")
    assert asked == [] and "only an admin can add" in out["ai_response"]
    out = dash_editor.edit("add RT1 approvals as a column", caller("boss"), session(), dashboard=CITY,
                           ask=lambda q, i: want, data_sql=lambda *a: asked.append(a) or "SELECT 1 AS value")
    assert asked == [(CITY, "count of RT1 approvals", "count")]
    card = out["dashboard_edit"]
    assert card["for_everyone"] is True
    assert card["data"] == [{"label": "RT1 approvals", "sql": "SELECT 1 AS value", "rows": 4, "kept": 3, "total": 3.0}]
    assert dash_edits._get(card["id"])["delta"]["data"][0]["agg"] == "sum"       # a count adds up the rows' 1s


def test_the_ask_route_sends_edits_to_the_editor_and_counts_once(client, monkeypatch):
    counted, edits, agent = [], [], []
    monkeypatch.setattr(main_mod, "_log_question", lambda *a, **k: None)
    monkeypatch.setattr(main_mod, "_check_and_increment_rate", lambda u: counted.append(u) or True)
    monkeypatch.setattr(main_mod.answers, "try_answer", lambda *a, **k: None)
    monkeypatch.setattr(main_mod.guardrail, "check", lambda *a, **k: {"allowed": True, "on_topic": True})
    monkeypatch.setattr(main_mod, "ask_agent", lambda q, session_id=None, **kw: agent.append(q) or {"mode": "Chat", "ai_response": "ok"})
    result = {"mode": "Dashboard edit", "ai_response": "Preview ready.", "dashboard_edit": {"id": "x"}, "_trace": {"path": "dashboard edit"}}
    monkeypatch.setattr(main_mod.dash_editor, "edit", lambda q, c, s, dashboard=None, view=None:
                        edits.append((q, c["username"], dashboard, view)) or dict(result))

    view = {"hide": ["do"]}
    r = client.post("/api/ask", headers=bearer("qa"), json={"question": "hide the TvA column", "dashboard": CITY, "view": view}).json()
    assert r["mode"] == "Dashboard edit" and r["dashboard_edit"] == {"id": "x"} and "_trace" not in r
    assert edits == [("hide the TvA column", "qa", CITY, view)] and counted == ["qa"]

    # The model says it is not an edit after all: the usual answer, counted once in all.
    monkeypatch.setattr(main_mod.dash_editor, "edit", lambda *a, **k: None)
    counted.clear()
    r = client.post("/api/ask", headers=bearer("qa"), json={"question": "change in QEC tables this month"}).json()
    assert r["ai_response"] == "ok" and agent == ["change in QEC tables this month"] and counted == ["qa"]


# ── the page lays the change over the dashboard (Node) ───────────────────
HARNESS = r"""
const fs = require('fs');
const [, , pageFile, slug, snapFile, regFile, cfgFile] = process.argv;
const snap = JSON.parse(fs.readFileSync(snapFile, 'utf8')), regions = JSON.parse(fs.readFileSync(regFile, 'utf8'));
const cfg = JSON.parse(fs.readFileSync(cfgFile, 'utf8'));
Date.now = () => Date.parse('2026-11-24T10:00:00Z');
const dummy = () => ({ onclick: null, classList: { add() {}, remove() {}, toggle() {} }, addEventListener() {}, dataset: {}, style: {} });
const els = {};
const el = (id) => els[id] || (els[id] = { id, innerHTML: '', textContent: '', classList: { add() {}, remove() {}, toggle() {} }, addEventListener() {},
    querySelector: () => dummy(), querySelectorAll: () => [], dataset: {}, style: {}, appendChild() {} });
global.document = { getElementById: el, body: { dataset: { slug }, classList: { toggle() {} } }, addEventListener() {}, querySelector: () => null, querySelectorAll: () => [] };
global.window = { addEventListener() {} };
// A stand-in for ECharts: what each chart is told to draw, by its box.
const drawn = {};
if (cfg.echarts) global.echarts = { init: (box) => ({ setOption(o) { drawn[box.id] = o; }, on() {}, isDisposed: () => false, dispose() {}, resize() {} }) };
global.location = { hash: cfg.hash ? '#' + encodeURIComponent(JSON.stringify(cfg.hash)) : '', search: cfg.search || '', href: '', replace() {}, origin: 'http://x' };
global.history = { replaceState() {} }; global.getComputedStyle = () => ({ getPropertyValue: () => '' });
global.setInterval = () => 0; global.AIATheme = { bindButton() {} };
global.AIAAuth = { get: () => ({ token: 't' }), api: async (url) => {
    if (url === '/api/me') return { username: 'qa', role: cfg.role || 'TESTER' };
    if (url === '/api/flags') return cfg.flags || {};
    if (url.endsWith('/tabs')) return { group: null, tabs: [] };
    if (url === '/api/explore/regions') return regions;
    if (url.startsWith('/api/edits/layer/')) return cfg.layer || { version: 0, spec: {} };
    if (url.startsWith('/api/edits/proposal/')) return cfg.proposal;
    if (url.startsWith('/api/copies/')) return cfg.copy;
    return snap;
} };
new Function(fs.readFileSync(pageFile, 'utf8'))();
setTimeout(() => process.stdout.write(JSON.stringify({ body: el('body').innerHTML, bar: el('edit-bar').innerHTML, changes: el('changes').textContent,
    view: window.AIAView ? window.AIAView() : null,
    charts: Object.fromEntries(Object.entries(drawn).map(([k, o]) => [k, { type: o.series[0].type, labels: !!(o.series[0].label && o.series[0].label.show) }])),
    opts: drawn, notes: { bar: el('bar-note').textContent, trend: el('trend-note').textContent } })), 200);
"""
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
DATES = {"f": "2026-11-01", "t": "2026-11-24"}


def page(tmp_path, cfg, snap=None, slug=wr.HOSPITALS):
    (tmp_path / "page.js").write_text(explore_script(), encoding="utf-8")
    (tmp_path / "h.js").write_text(HARNESS, encoding="utf-8")
    (tmp_path / "snap.json").write_text(json.dumps(snap or SNAP), encoding="utf-8")
    (tmp_path / "reg.json").write_text(json.dumps(REGIONS), encoding="utf-8")
    (tmp_path / "cfg.json").write_text(json.dumps({"hash": DATES, **cfg}), encoding="utf-8")
    r = subprocess.run([shutil.which("node"), str(tmp_path / "h.js"), str(tmp_path / "page.js"), slug, str(tmp_path / "snap.json"),
                        str(tmp_path / "reg.json"), str(tmp_path / "cfg.json")], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr[-800:]
    out = json.loads(r.stdout)
    p = _Cards(); p.feed(out["body"])
    out["cards"] = [c for c in p.cards if c["rows"] or c["total"]]
    import re
    out["heads"] = [re.sub(r"<[^>]+>", "", h).strip() for h in re.findall(r"<th data-s=\"[^\"]*\"[^>]*>(.*?)</th>", out["body"].split("</thead>")[0])]
    return out


def cell(out, row, head):
    """The text of one cell of the first table ("Total" for its total row)."""
    i = out["heads"].index(head) - 1                 # heads[0] is the row name
    card = out["cards"][0]
    return (card["total"] if row == "Total" else card["rows"][row])[i][0]


LAYER = {"version": 2, "spec": {
    "hide": ["qtva"], "names": {"qec": "QEC done"},
    "calc": [{"id": "calc:x1", "label": "DO per QEC", "expr": "{do} / {qec}", "kind": "dec"},
             {"id": "calc:x2", "label": "QEC share", "expr": "share({qec})", "kind": "pct"},
             {"id": "calc:x3", "label": "Per target", "expr": "pct({qec}, {qT})", "kind": "pct"},
             {"id": "calc:x4", "label": "By zero", "expr": "{do} / ({qec} - 4)", "kind": "dec"}]}}


@needs_node
def test_the_saved_version_shows_for_everyone(tmp_path):
    out = page(tmp_path, {"layer": LAYER, "flags": {}})
    assert "QEC MTD TvA %" not in out["heads"] and "QEC done" in out["heads"] and "QEC MTD" not in out["heads"]
    assert out["heads"][-4:] == ["DO per QEC", "QEC share", "Per target", "By zero"]
    assert cell(out, "Alpha", "QEC done") == "4" and cell(out, "Alpha", "Do Cnt MTD A") == "1"
    assert cell(out, "Alpha", "DO per QEC") == "0.25"
    # share() is of the whole total: Gamma's QEC (no target) is in another section.
    assert cell(out, "Alpha", "QEC share") == "80%" and cell(out, "Total", "QEC share") == "80%"
    assert cell(out, "Alpha", "By zero") == "—"
    assert cell(out, "Alpha", "Per target") == "50%"         # 4 of a target of 8 for the dates
    assert 'title="Renamed from QEC MTD' in out["body"]
    assert out["bar"] == "" and out["changes"] == ""        # no preview, no history without the flag


@needs_node
def test_a_column_from_the_database_adds_up_with_the_filters(tmp_path):
    day = lambda s: (wr.dt.date.fromisoformat(s) - wr.dt.date(2025, 4, 1)).days      # noqa: E731
    snap = {**SNAP, "extras": {"data:z1": {"d": [day("2026-11-02"), day("2026-11-05"), day("2026-10-02"), day("2026-11-06")],
                                           "h": [0, 0, 0, 2], "b": [0, 0, 0, 1], "v": [5, 7, 100, 9]},
                               "data:z2": {"d": [day("2026-11-02")] * 3, "h": [0, 0, 0], "b": [0, 0, 0], "v": [1, 1, 1], "k": [0, 1, 0]}}}
    layer = {"version": 1, "spec": {"data": [{"id": "data:z1", "label": "RT1 approvals", "kind": "n", "agg": "sum"},
                                             {"id": "data:z2", "label": "Unique apps", "kind": "n", "agg": "distinct"},
                                             {"id": "data:z3", "label": "Not built yet", "kind": "n", "agg": "sum"}]}}
    out = page(tmp_path, {"layer": layer}, snap=snap)
    assert cell(out, "Alpha", "RT1 approvals") == "12"            # October's 100 is outside the dates
    assert cell(out, "Total", "RT1 approvals") == "12"            # Gamma (no target) is in another section
    assert cell(out, "Alpha", "Unique apps") == "2"
    assert cell(out, "Alpha", "Not built yet") == "—"


@needs_node
def test_an_admin_previews_a_change_from_the_chat(tmp_path):
    pid = str(uuid.uuid4())
    proposal = {"id": pid, "slug": wr.HOSPITALS, "summary": "Hid QEC <b>TvA</b>", "base_version": 2, "current_version": 2,
                "for_everyone": True, "layer": {"hide": ["qtva", "q3"], "calc": LAYER["spec"]["calc"][:1]}, "mine": None,
                "extras": {}, "stats": {}}
    cfg = {"search": f"?edit={pid}", "role": "ADMIN", "layer": LAYER, "proposal": proposal}
    out = page(tmp_path, {**cfg, "flags": {"DASHBOARD_EDITS": True}})
    assert "Save for everyone" in out["bar"] and "Hid QEC &lt;b&gt;TvA&lt;/b&gt;" in out["bar"]
    assert "QEC MTD Vs 3M Avg" not in out["heads"] and "QEC MTD" in out["heads"] and "QEC share" not in out["heads"]
    assert out["changes"] == "🕘 Changes · v2"
    stale = page(tmp_path, {**cfg, "proposal": {**proposal, "current_version": 3}, "flags": {"DASHBOARD_EDITS": True}})
    assert "data-pv-pub disabled" in stale["bar"]
    # Without the flag the link is the standard dashboard.
    off = page(tmp_path, {**cfg, "flags": {}})
    assert off["bar"] == "" and "QEC share" in off["heads"] and off["changes"] == ""


@needs_node
def test_anyone_else_previews_it_as_their_own_view(tmp_path):
    pid = str(uuid.uuid4())
    mine = {"hide": ["qtva"], "calc": [{"id": "calc:m1", "label": "Mine %", "expr": "pct({do}, {qec})", "kind": "pct"}],
            "names": {"do": "DOs"}}
    proposal = {"id": pid, "slug": wr.HOSPITALS, "summary": "Mine", "base_version": 0, "current_version": 0,
                "for_everyone": False, "layer": {}, "mine": mine, "extras": {}, "stats": {}}
    out = page(tmp_path, {"search": f"?edit={pid}", "proposal": proposal, "flags": {"DASHBOARD_EDITS": True, "TABLE_COPIES": True}})
    assert "Save as my copy" in out["bar"] and "Save for everyone" not in out["bar"]
    assert "Mine %" in out["heads"] and "DOs" in out["heads"] and "QEC MTD TvA %" not in out["heads"]
    assert cell(out, "Alpha", "Mine %") == "25%"
    assert out["changes"] == ""


@needs_node
def test_a_change_from_the_chat_adds_to_a_saved_my_view(tmp_path):
    cid, pid = str(uuid.uuid4()), str(uuid.uuid4())
    own = {"id": "calc:own1", "label": "My QEC x2", "expr": "{qec} * 2", "kind": "n"}
    copy = {"id": cid, "slug": wr.HOSPITALS, "name": "Mine", "url": "", "state": {**DATES, "cs": {
        "hide": ["qtva"], "order": ["do", "qec"], "names": {"qec": "QEC done"}, "calc": [own]}}}
    std = [c["id"] for c in dash_edits.columns_of(wr.HOSPITALS)]
    mine = {"hide": ["q3"], "names": {"do": "DOs"}, "order": std[:std.index("do") + 1] + ["calc:m2"] + std[std.index("do") + 1:] + ["calc:own1"],
            "calc": [{"id": "calc:m2", "label": "Twice mine", "expr": "{calc:own1} * 2", "kind": "n"}]}
    proposal = {"id": pid, "slug": wr.HOSPITALS, "summary": "More", "base_version": 0, "current_version": 0,
                "for_everyone": False, "layer": {}, "mine": mine, "extras": {}, "stats": {}}
    out = page(tmp_path, {"hash": None, "search": f"?copy={cid}&edit={pid}", "copy": copy, "proposal": proposal,
                          "flags": {"DASHBOARD_EDITS": True, "TABLE_COPIES": True}})
    # The view's own order, hidden columns, names and column stay; the change adds to them.
    assert out["heads"][:4] == ["Hospitals", "DOs", "Twice mine", "QEC done"]
    assert "My QEC x2" in out["heads"] and "QEC MTD TvA %" not in out["heads"] and "QEC MTD Vs 3M Avg" not in out["heads"]
    assert cell(out, "Alpha", "My QEC x2") == "8" and cell(out, "Alpha", "Twice mine") == "16"
    assert out["view"]["calc"] == [{"id": "calc:own1", "label": "My QEC x2", "expr": "{qec} * 2"},
                                   {"id": "calc:m2", "label": "Twice mine", "expr": "{calc:own1} * 2"}]
    assert sorted(out["view"]["hide"]) == ["q3", "qtva"]


@needs_node
def test_the_charts_follow_the_saved_settings(tmp_path):
    plain = page(tmp_path, {"echarts": True})
    assert plain["charts"] == {"bar": {"type": "bar", "labels": True}, "trend": {"type": "bar", "labels": False}}    # 24 days: daily bars
    layer = {"version": 1, "spec": {"charts": {"trend": {"labels": True, "type": "line"}, "bar": {"labels": False}}}}
    out = page(tmp_path, {"echarts": True, "layer": layer})
    assert out["charts"] == {"bar": {"type": "bar", "labels": False}, "trend": {"type": "line", "labels": True}}
    # A My view's own setting wins over the standard's.
    mine = page(tmp_path, {"echarts": True, "layer": layer, "hash": {**DATES, "cs": {"charts": {"trend": {"type": "bar"}}}}})
    assert mine["charts"]["trend"] == {"type": "bar", "labels": True}


@needs_node
def test_the_charts_extra_settings_are_drawn(tmp_path):
    charts = {"bar": {"labels": "inside", "top": 5, "order": "low", "average": True, "share": True},
              "trend": {"type": "area", "labels": True, "trendline": "linear", "minmax": True, "cumulative": True}}
    out = page(tmp_path, {"echarts": True, "layer": {"version": 1, "spec": {"charts": charts}}, "flags": {}})
    bar, trend = out["opts"]["bar"], out["opts"]["trend"]
    s = bar["series"][0]
    assert s["label"]["position"] == "insideRight" and s["markLine"]["data"] == [{"type": "average", "name": "Average"}]
    vals = [d["value"] for d in s["data"]]
    assert abs(sum(vals) - 100) < 0.01 and out["notes"]["bar"] == " · % of the total"      # every row shown: they add up to 100%
    assert vals == sorted(vals, reverse=True)           # lowest first: the chart lists bottom-up, so the lowest is on top
    assert [x["type"] for x in trend["series"]] == ["line", "line"] and trend["series"][1]["name"] == "Trend"
    main = trend["series"][0]
    assert main["areaStyle"] == {"opacity": 0.3} and main["label"]["show"] is True and len(main["markPoint"]["data"]) == 2
    assert main["data"] == sorted(main["data"]) and out["notes"]["trend"] == " · running total"      # a running total only grows
    line = trend["series"][1]["data"]
    assert len(line) == len(main["data"]) and line[0] < line[-1] and "legend" in trend
    # A moving average over 7 days of daily points; nothing set: the chart as built, no ⚙ without the flag.
    moving = page(tmp_path, {"echarts": True, "layer": {"version": 1, "spec": {"charts": {"trend": {"trendline": "moving"}}}}})
    ma = moving["opts"]["trend"]["series"][1]
    assert ma["name"] == "7-day average" and ma["data"][:6] == [None] * 6 and ma["data"][6] is not None
    assert "data-chart-set" not in moving["body"] and "markLine" not in moving["opts"]["bar"]["series"][0]
    plain = moving["opts"]["bar"]["series"][0]
    assert plain["label"]["position"] == "right" and len(plain["data"]) <= 15


@needs_node
def test_each_chart_has_its_settings_button_with_the_flag(tmp_path):
    out = page(tmp_path, {"flags": {"DASHBOARD_EDITS": True}})
    assert 'data-chart-set="bar"' in out["body"] and 'data-chart-set="trend"' in out["body"]
    assert "data-chart-set" not in page(tmp_path, {"flags": {"TABLE_COPIES": True}})["body"]


@needs_node
def test_the_column_list_the_chat_knows_is_up_to_date():
    spec = importlib.util.spec_from_file_location("dashboard_columns", ROOT / "scripts" / "dashboard_columns.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    want = mod.render(mod.columns_by_dashboard())
    assert (ROOT / "app" / "dashboard_columns.json").read_text(encoding="utf-8") == want, \
        "run: python scripts/dashboard_columns.py"
