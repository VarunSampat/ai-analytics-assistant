"""The company working-day calendar (ref_working_days)."""
import datetime as _dt
import threading
import time

from app.metabase import _metabase_query_all

# ── working days ─────────────────────────────────────────────────────
# The company calendar is ref_working_days: one row per listed date with
# is_working. A listed date follows it (a weekday holiday, or a Sunday that
# is worked); a date that is not listed is a working day unless it is a
# Sunday. The DRR bulletin, the fixed dashboards and the AI's day-wise rule
# all read it from here, so "working day" means the same everywhere. It is
# read at most once an hour; a failed read keeps the last good copy (or,
# before the first one, falls back to the Sunday rule for every date).
_CALENDAR_SQL = """
SELECT DISTINCT ON ((wd.date AT TIME ZONE 'UTC')::date)
       (wd.date AT TIME ZONE 'UTC')::date AS day, wd.is_working
FROM ref_working_days wd
WHERE wd.active
ORDER BY (wd.date AT TIME ZONE 'UTC')::date, wd.updated_at DESC
"""
_CALENDAR_TTL = 3600
_calendar = {"days": {}, "checked": 0.0}
_calendar_lock = threading.Lock()


def working_calendar() -> dict:
    """{date: is_working} for every date listed in ref_working_days."""
    if time.time() - _calendar["checked"] < _CALENDAR_TTL:
        return _calendar["days"]
    with _calendar_lock:
        if time.time() - _calendar["checked"] < _CALENDAR_TTL:
            return _calendar["days"]
        _calendar["checked"] = time.time()
        res = _metabase_query_all(_CALENDAR_SQL, timeout=30)
        if "error" in res:
            print(f"[CALENDAR][WARNING] ref_working_days could not be read; "
                  f"keeping the last copy: {str(res['error'])[:200]}")
        else:
            _calendar["days"] = {_dt.date.fromisoformat(str(r["day"])[:10]): bool(r["is_working"])
                                 for r in res["rows"]}
            print(f"[CALENDAR] {len(_calendar['days'])} dates from ref_working_days.")
    return _calendar["days"]


def _is_working_day(d: _dt.date) -> bool:
    cal = working_calendar()
    return cal[d] if d in cal else d.weekday() != 6


def _working_days_rule() -> str:
    """The AI's rule for is_working in calendar_dim, from the calendar."""
    cal = working_calendar()
    holidays = sorted(d for d, w in cal.items() if not w and d.weekday() != 6)
    sundays = sorted(d for d, w in cal.items() if w and d.weekday() == 6)
    dates = lambda ds: ", ".join(f"DATE '{d}'" for d in ds)
    test = "date_part('isodow', cal_date) <> 7"
    if sundays:
        test = f"({test} OR cal_date IN ({dates(sundays)}))"
    if holidays:
        test += f" AND cal_date NOT IN ({dates(holidays)})"
    return ("every day except Sunday, with the company calendar's exceptions"
            + (f": these weekdays are holidays: {dates(holidays)}" if holidays else "")
            + (f"; these Sundays are working days: {dates(sundays)}" if sundays else "")
            + f". Build is_working in calendar_dim as exactly: {test} AS is_working.")
