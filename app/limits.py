"""Pilot daily query cap."""
import os
import threading

from app import settings

# ----------------------------------------------------------------------
#  PILOT: daily global rate limit + pseudo-login.
#  Both are lightweight measures for the pilot run — NOT production-grade.
# ----------------------------------------------------------------------
import datetime as _dt

# Daily query cap shared across ALL users. When the day's count exceeds the
# limit, the API returns a friendly message instead of answering. In-memory:
# the counter resets at midnight (date change) and also on server restart.
# Configurable via .env: DAILY_QUERY_LIMIT (default 300).
try:
    DAILY_QUERY_LIMIT = int(os.getenv("DAILY_QUERY_LIMIT", "300"))
except ValueError:
    DAILY_QUERY_LIMIT = 300

_rate_lock = threading.Lock()
_rate_state = {"date": None, "count": 0}   # {"date": date, "count": int}


# Optional cap per login per day (0 = none), so one login cannot use up the
# whole shared allowance. Configurable via .env: PER_USER_DAILY_LIMIT.
try:
    PER_USER_DAILY_LIMIT = int(os.getenv("PER_USER_DAILY_LIMIT", "0"))
except ValueError:
    PER_USER_DAILY_LIMIT = 0
_user_counts = {}                           # username -> count, for _rate_state["date"]

# The admin portal can change both caps without a redeploy; the env values
# above stay the defaults.
settings.register("limits.daily_questions", default=DAILY_QUERY_LIMIT, kind="int", group="Limits",
                  label="Questions per day (all logins together)", minimum=1, maximum=100_000,
                  help="When reached, everyone is told to try again tomorrow. Counts reset at midnight "
                       "and when the app restarts.")
settings.register("limits.per_login_daily_questions", default=PER_USER_DAILY_LIMIT, kind="int",
                  group="Limits", label="Questions per day for one login (0 = no limit)",
                  minimum=0, maximum=100_000,
                  help="Stops one login from using up the shared daily allowance.")
settings.register("limits.seat_limits", default={}, kind="seats", group="Seats",
                  label="Questions per day, per seat", minimum=0, maximum=100_000,
                  help="A limit for one login (seat) replaces the default above for that login. "
                       "0 blocks the seat.")


def seat_limit(username: str):
    """The daily question limit for one login: its own seat limit if an admin
    set one, else the default per-login limit (0 = no limit)."""
    seats = settings.get("limits.seat_limits") or {}
    if username in seats:
        return seats[username]
    return settings.get("limits.per_login_daily_questions", PER_USER_DAILY_LIMIT)


def limit_message(username: str = None) -> str:
    """What to tell someone whose question was refused by a daily cap."""
    cap = seat_limit(username) if username else 0
    seats = settings.get("limits.seat_limits") or {}
    if username and username in seats and seats[username] == 0:
        return "This login can't ask questions at the moment. Please ask an admin."
    if username and cap and usage_today()["per_login"].get(username, 0) >= cap:
        return (f"You've used all {cap} questions for your login today. Please try again tomorrow, "
                "or ask an admin to raise your limit.")
    return "The daily question limit for this pilot has been reached. Please try again tomorrow."


def usage_today() -> dict:
    """Questions counted so far today, in total and per login."""
    with _rate_lock:
        if _rate_state["date"] != _dt.date.today():
            return {"date": str(_dt.date.today()), "total": 0, "per_login": {}}
        return {"date": str(_rate_state["date"]), "total": _rate_state["count"],
                "per_login": dict(_user_counts)}


def _check_and_increment_rate(username: str = None) -> bool:
    """Return True if a query is allowed (and count it), False if the daily
    global limit (or this login's PER_USER_DAILY_LIMIT) is already reached.
    Resets automatically on date change."""
    daily_cap = settings.get("limits.daily_questions", DAILY_QUERY_LIMIT)
    seats = settings.get("limits.seat_limits") or {}
    seat_set = bool(username) and username in seats
    per_login_cap = seats[username] if seat_set else settings.get(
        "limits.per_login_daily_questions", PER_USER_DAILY_LIMIT)
    with _rate_lock:
        today = _dt.date.today()
        if _rate_state["date"] != today:
            # New day (or first call) — reset the counters.
            _rate_state["date"] = today
            _rate_state["count"] = 0
            _user_counts.clear()
        if _rate_state["count"] >= daily_cap:
            return False
        # A seat limit of 0 blocks that login; the default limit of 0 means none.
        if username and (per_login_cap or seat_set) and _user_counts.get(username, 0) >= per_login_cap:
            return False
        _rate_state["count"] += 1
        if username:
            _user_counts[username] = _user_counts.get(username, 0) + 1
        return True
