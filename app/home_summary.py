"""
Home's "This month" tiles (flag HOME_SUMMARY): QEC, DO and settlement count
against target, month to date, at the top of Quick access.

The numbers are GTM Summary's (app/gtm.py: QuickSight's rules), added up
from its stored snapshot, so there is no query and they equal the total row
of GTM Summary > City Wise for the same dates:

  QEC Count vT         QEC A ÷ QEC MTD T
  DO Count vT          Unq DO Cnt A ÷ DO Cnt MTD T (QuickSight's DO Cnt Unq % A),
                       and DO Amnt A ÷ DO Amnt MTD T
  Settlement Count vT  Settled Cnt A ÷ Settled Cnt MTD T (90% of DO Cnt MTD T),
                       and Settled Amount A ÷ Settled Amnt MTD T (90% of DO Amnt MTD T)

MTD T = this month's targets × working days from the 1st to today ÷ working
days in the month (company calendar, Sundays off), as on the dashboards.
"""
import datetime as dt

from fastapi import Depends

from app import explore, flags, gtm, home, periods

FLAG = flags.register("HOME_SUMMARY",
                      "Home: this month's QEC, DO and settlement count vs target tiles in Quick access")
OPENS = "gtm-city-wise"                      # where a tile leads (the same numbers, by city)


def month_to_date(snap: dict, today: dt.date) -> dict:
    """The three tiles from a GTM snapshot, for the 1st of today's month to today."""
    start = dt.date.fromisoformat(snap["start"])
    first = today.replace(day=1)
    last = (first.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
    cal = snap.get("calendar") or {}

    def working_days(a: dt.date, b: dt.date) -> int:
        n = 0
        while a <= b:
            k = a.isoformat()
            n += bool(cal[k]) if k in cal else a.weekday() != 6
            a += dt.timedelta(days=1)
        return n

    all_days = working_days(first, last)
    share = working_days(first, today) / all_days if all_days else 0
    lo, hi = (first - start).days, (today - start).days
    inside = lambda d: d is not None and lo <= d <= hi

    qec = sum(1 for d in snap["qec"]["d"] if inside(d))
    dos = snap["do"]
    udo = len({k for d, k in zip(dos["d"], dos["k"]) if inside(d) and k is not None})
    settled = sum(1 for s in dos["sd"] if inside(s))
    do_amount = sum(a for d, a in zip(dos["d"], dos["a"]) if inside(d))
    settled_amount = sum(a for s, a in zip(dos["sd"], dos["a"]) if inside(s))

    key = first.strftime("%Y-%m")
    month = snap["months"].index(key) if key in snap["months"] else None
    t = snap["targets"]
    q_month = sum(v for m, v in zip(t["m"], t["q"]) if m == month)
    c_month = sum(v for m, v in zip(t["m"], t["c"]) if m == month)
    g_month = sum(v for m, v in zip(t["m"], t["g"]) if m == month)

    def measure(value, month_target):
        target = month_target * share
        return {"value": round(value, 2), "target": round(target, 2), "month_target": round(month_target, 2),
                "pct": round(100 * value / target, 1) if target else None}

    def tile(key_, label, value, month_target, note, amount=None):
        out = {"key": key_, "label": label, **measure(value, month_target), "note": note}
        if amount:
            out["amount"] = measure(*amount)
        return out

    # QuickSight's settled targets: 90% of the DO count and DO amount targets.
    return {"from": first.isoformat(), "to": today.isoformat(), "tiles": [
        tile("qec", "QEC Count vT", qec, q_month, "QEC A vs QEC MTD T"),
        tile("do", "DO Count vT", udo, c_month, "Unique DO vs DO Cnt MTD T", (do_amount, g_month)),
        tile("settled", "Settlement Count vT", settled, 0.9 * c_month, "Settled Cnt A vs Settled Cnt MTD T",
             (settled_amount, 0.9 * g_month)),
    ]}


@home.router.get("/summary")
def summary(caller: dict = Depends(flags.required(FLAG))):
    """This month's tiles for Home. 503/502 (like a dashboard) while the GTM
    data is first being prepared or cannot be had."""
    snap = explore.snapshot_data(gtm.DATA)
    out = month_to_date(snap, periods.today_ist())
    out["data_as_of"] = snap.get("data_as_of")
    out["url"] = f"/explore/{OPENS}" if explore.visible(OPENS, caller.get("role")) else None
    return out
