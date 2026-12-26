"""Compact fixed dashboards (flag COMPACT_DASHBOARDS): tighter cards, the
drill path in the first table's title row, one line per row. Layout only:
the numbers are the same as without it."""
import pytest
from fastapi.testclient import TestClient

from app import auth, explore, flags, weekly_review as wr
from app.main import app
from test_copies import DATES, needs_node, page

USERS = {"rh": {"password": "pw-rh", "role": "RH"}, "qa": {"password": "pw-qa", "role": "TESTER"}}


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(auth, "USERS", USERS)
    monkeypatch.setattr(flags.DEPS, "pool", None)


def bearer(username):
    u = USERS[username]
    return {"Authorization": "Bearer " + auth.issue_token(username, u["role"], u["password"])}


def test_compact_layout_is_tester_only():
    client = TestClient(app)
    assert flags.FLAGS[explore.COMPACT_FLAG]["default"] == "TESTER"
    assert client.get("/api/flags", headers=bearer("qa")).json()[explore.COMPACT_FLAG] is True
    assert client.get("/api/flags", headers=bearer("rh")).json()[explore.COMPACT_FLAG] is False
    html = client.get("/explore/city-performance").text
    assert "S.compact = !!fl.COMPACT_DASHBOARDS" in html and "body.compact table.t td .nm" in html


STANDARD_ALPHA = ["Bangalore", "M2", "8", "4", "50%", "300%", "100%", "1.6", "1", "62.5%", "50%", "0%",
                  "₹800", "₹100", "12.5%", "200%", "100%"]


@needs_node
def test_compact_and_wide_puts_the_drill_path_in_the_title_row(tmp_path):
    out = page(tmp_path, {"hash": DATES, "flags": {"COMPACT_DASHBOARDS": True, "WIDE_DASHBOARDS": True, "TABLE_COPIES": True}})
    first = out["body"].split("<table")[0]
    assert 'data-c="-1"' in first and "Hospital wise Performance (M1-M6)" in first
    assert first.count('class="px-4 pt-4"') == 0                    # no row of its own for the drill path
    assert out["body"].count("data-edit") == 2                      # Edit on every table card
    assert out["body"].count("data-csv") == 1
    assert [t for t, _ in out["cards"][0]["rows"]["Alpha"]] == STANDARD_ALPHA
    assert '<span class="nm">Alpha</span>' in out["body"] and 'title="Alpha · click to drill down"' in out["body"]
    assert "Do_<wbr>Amnt_<wbr>T_<wbr>MTD_<wbr>Para" in out["body"]


@needs_node
def test_without_the_flag_the_layout_is_unchanged(tmp_path):
    out = page(tmp_path, {"hash": DATES, "flags": {"WIDE_DASHBOARDS": True}})
    first = out["body"].split("<table")[0]
    assert first.count('class="px-4 pt-4"') == 1                    # the drill path keeps its own row
    assert "data-edit" not in out["body"]
    assert [t for t, _ in out["cards"][0]["rows"]["Alpha"]] == STANDARD_ALPHA
