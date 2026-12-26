"""The direct Postgres mode of the query client (DATA_DATABASE_URL)."""
import datetime as dt
import decimal
import uuid

from app import metabase


def _fake(monkeypatch, columns, rows):
    seen = {}

    def run(sql, timeout, limit=None):
        seen.update(sql=sql, limit=limit)
        return {"columns": columns, "rows": rows[:limit] if limit else rows}

    monkeypatch.setattr(metabase, "DATA_DATABASE_URL", "postgresql://demo")
    monkeypatch.setattr(metabase, "_direct_query", run)
    return seen


def test_chat_results_are_text_like_metabase(monkeypatch):
    _fake(monkeypatch, ["city", "n", "n"], [("PUNE", decimal.Decimal("12"), {"a": 1}), ("GOA", None, [1])])
    out = metabase._fetch_rows("SELECT 1")
    assert out == {"rows": [{"city": "PUNE", "n": "12", "n_2": '{"a": 1}'},
                            {"city": "GOA", "n": None, "n_2": "[1]"}], "capped": False}


def test_big_results_are_capped(monkeypatch):
    monkeypatch.setattr(metabase, "_ROW_CAP", 3)
    seen = _fake(monkeypatch, ["i"], [(i,) for i in range(10)])
    out = metabase._fetch_rows("SELECT i")
    assert seen["limit"] == 4 and len(out["rows"]) == 3 and out["capped"] is True


def test_dashboard_rows_keep_numbers_and_iso_dates(monkeypatch):
    u = uuid.uuid4()
    _fake(monkeypatch, ["day", "amount", "id"], [(dt.date(2026, 11, 2), decimal.Decimal("1.5"), u)])
    assert metabase._metabase_query_all("SELECT 1") == {"rows": [{"day": "2026-11-02", "amount": 1.5, "id": str(u)}]}


def test_page_limit_reports_truncation(monkeypatch):
    monkeypatch.setattr(metabase, "_METABASE_PAGE_ROWS", 2)
    _fake(monkeypatch, ["i"], [(1,), (2,), (3,)])
    out = metabase._metabase_query("SELECT i")
    assert len(out["rows"]) == 2 and out["truncated"] is True


def test_errors_pass_through(monkeypatch):
    monkeypatch.setattr(metabase, "DATA_DATABASE_URL", "postgresql://demo")
    monkeypatch.setattr(metabase, "_direct_query", lambda sql, timeout, limit=None: {"error": "boom"})
    assert metabase._fetch_rows("SELECT 1") == {"error": "boom"}
