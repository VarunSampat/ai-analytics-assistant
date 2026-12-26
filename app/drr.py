"""The DRR bulletin: deterministic, no LLM."""
import datetime as _dt
import re

from app.memory import _get_session, _remember
from app.metabase import _metabase_query
from app.workdays import _is_working_day

# ======================================================================
#  DRR BULLETIN — deterministic, no LLM.
# ----------------------------------------------------------------------
#  "Which cities and BDs are below 70% of their daily run rate?" is sent to a
#  WhatsApp group every morning by n8n via /ask, so it must come back in the
#  same shape with the same numbers every time. Any question mentioning DRR
#  therefore skips the agent: one fixed query runs through Metabase and the
#  bulletin is formatted here.
#
#  DRR             = monthly medical-loan target / working days in the month
#  Expected        = DRR x working days elapsed from the 1st to the as-of day
#  % of DRR        = achieved MTD / expected; below DRR_BAR_PCT is flagged,
#                    and DRR_TOP_PCT or more on every metric is a top performer
#  Working day     = working_calendar(): a date listed in ref_working_days
#                    follows its is_working; any other date is a working day
#                    unless it is a Sunday
#  As-of day       = yesterday (IST), or a date written in the question
#
#  Metrics (as the City performance dashboard, not as chat's cards): QEC = unique borrowers
#  (mobile) in the month, credited to the assigned BD, city via the hospital;
#  targets pro-rated by working days; disbursal count and amount (standard
#  status set and junk exclusion, credited via owner_username, city via
#  payout_event.provider_city). Cities on the two sides are spelled
#  differently, so both go through the same bucket.
# ======================================================================
DRR_BAR_PCT = 80          # below bar = TvA% under 80%, as on City performance (decided 23 Nov 2026)
DRR_TOP_PCT = 90


_DRR_TRIGGER_RE = re.compile(r"\bdrr\b|daily run ?rate", re.I)
_DRR_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_DRR_DMY_DATE_RE = re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{4})\b")

_IST = _dt.timezone(_dt.timedelta(hours=5, minutes=30))

from app.explore import BASE, VALID_DO  # noqa: E402  (the same filters as City performance)

# (key, label) in bulletin order.
_DRR_METRICS = [("qec", "QEC"), ("cnt", "Disb count"), ("gmv", "Disb amount")]


def is_drr_question(question: str) -> bool:
    return bool(_DRR_TRIGGER_RE.search(question or ""))


def _drr_as_of(question: str) -> _dt.date:
    """The date written in the question (YYYY-MM-DD or DD-MM-YYYY), else
    yesterday in IST — n8n runs in the morning for the previous day."""
    m = _DRR_ISO_DATE_RE.search(question or "")
    if m:
        return _dt.date(int(m[1]), int(m[2]), int(m[3]))
    m = _DRR_DMY_DATE_RE.search(question or "")
    if m:
        return _dt.date(int(m[3]), int(m[2]), int(m[1]))
    return _dt.datetime.now(_IST).date() - _dt.timedelta(days=1)


def _city_bucket(col: str) -> str:
    """Canonical city label, so 'Bangalore' targets meet 'bengaluru' disbursals."""
    return (f"CASE WHEN {col} ILIKE '%bangalore%' OR {col} ILIKE '%bengaluru%' THEN 'Bengaluru' "
            f"WHEN {col} ILIKE '%mysore%' OR {col} ILIKE '%mysuru%' THEN 'Mysuru' "
            f"WHEN {col} ILIKE '%vizag%' OR {col} ILIKE '%visakhapatnam%' THEN 'Visakhapatnam' "
            f"ELSE initcap(trim({col})) END")


def _drr_sql(month_start: _dt.date, as_of: _dt.date) -> str:
    """One row per (BD user_id, city) with each side's target and MTD achieved.
    user_id is NULL for achievement nobody is credited with; it still counts
    towards its city."""
    end_excl = as_of + _dt.timedelta(days=1)
    return f"""
WITH tgt AS (
  SELECT uet.user_id, {_city_bucket('hh.city')} AS city,
         SUM(uet.value) FILTER (WHERE lower(uet.type) = 'qec') AS qec_t,
         SUM(uet.value) FILTER (WHERE lower(uet.type) = 'disbursal_count') AS cnt_t,
         SUM(uet.value) FILTER (WHERE lower(uet.type) = 'disbursal_gmv') AS gmv_t
  FROM staff_target uet
  JOIN provider_site hh ON hh.id = uet.provider_id
  LEFT JOIN ref_product up ON up.id = uet.product_id
  WHERE uet.active = 'true' AND uet.year = {month_start.year} AND uet.month = {month_start.month}
    AND (uet.product_id IS NULL OR up.code = 'medical_loan')
  GROUP BY 1, 2
),
disb AS (
  SELECT au.id AS user_id, {_city_bucket('hh.city')} AS city,
         COUNT(*) AS cnt_a, SUM(ld.payout_amount) AS gmv_a
  FROM payout_event ld
  JOIN lending_case aa ON aa.case_ref = ld.case_ref
  LEFT JOIN case_bill ala ON ala.application_id = aa.id
  LEFT JOIN provider_site hh ON hh.id = ala.provider_id
  LEFT JOIN staff_user au ON au.username = ld.owner_username
  WHERE {BASE} AND {VALID_DO}
    AND ld.payout_date >= TIMESTAMPTZ '{month_start} 00:00:00+00'
    AND ld.payout_date < TIMESTAMPTZ '{end_excl} 00:00:00+00'
  GROUP BY 1, 2
),
month_checks AS (
  SELECT DISTINCT application_id FROM case_precheck
  WHERE created_at >= TIMESTAMPTZ '{month_start} 00:00:00+05:30'
    AND created_at < TIMESTAMPTZ '{end_excl} 00:00:00+05:30'
),
qec_first AS (
  SELECT ae.application_id, MIN(ae.created_at) AS created_at
  FROM case_precheck ae
  WHERE ae.application_id IN (SELECT application_id FROM month_checks)
  GROUP BY ae.application_id
  HAVING MIN(ae.created_at) >= TIMESTAMPTZ '{month_start} 00:00:00+05:30'
),
unique_qec AS (
  SELECT DISTINCT ON (bb.mobile) qf.application_id
  FROM qec_first qf
  JOIN lending_case aa ON aa.id = qf.application_id
  JOIN client_profile bb ON bb.id = aa.client_id
  WHERE {BASE}
    AND aa.status NOT IN ('new','counselled')
  ORDER BY bb.mobile, qf.created_at ASC
),
qec AS (
  SELECT asg.user_id, {_city_bucket('hh.city')} AS city, COUNT(*) AS qec_a
  FROM unique_qec uq
  LEFT JOIN case_bill ala ON ala.application_id = uq.application_id
  LEFT JOIN provider_site hh ON hh.id = ala.provider_id
  LEFT JOIN case_owner asg ON asg.application_id = uq.application_id
  GROUP BY 1, 2
),
keys AS (
  SELECT user_id, city FROM tgt UNION SELECT user_id, city FROM disb UNION SELECT user_id, city FROM qec
)
SELECT k.user_id, k.city,
       TRIM(au.first_name || ' ' || COALESCE(au.last_name, '')) AS bd_name,
       t.qec_t, t.cnt_t, t.gmv_t, q.qec_a, d.cnt_a, d.gmv_a
FROM keys k
LEFT JOIN tgt t ON t.user_id IS NOT DISTINCT FROM k.user_id AND t.city IS NOT DISTINCT FROM k.city
LEFT JOIN disb d ON d.user_id IS NOT DISTINCT FROM k.user_id AND d.city IS NOT DISTINCT FROM k.city
LEFT JOIN qec q ON q.user_id IS NOT DISTINCT FROM k.user_id AND q.city IS NOT DISTINCT FROM k.city
LEFT JOIN staff_user au ON au.id = k.user_id
"""


def _num(v) -> float:
    return float(v) if v not in (None, "") else 0.0


def _display_name(name: str) -> str:
    """'priya darshini' -> 'Priya Darshini' without lowering 'AvinashPrabhu'."""
    return " ".join(w[:1].upper() + w[1:] for w in (name or "").split())


def _fmt_pct(p: float, bar: float = DRR_BAR_PCT) -> str:
    # Half up (62.5 -> 63), not Python's half-to-even; and a decimal whenever
    # rounding would land on the other side of the bar (69.6 is not "70%").
    whole = int(p + 0.5)
    return f"{p:.1f}%" if (p < bar) != (whole < bar) else f"{whole}%"


def _drr_score(entity: dict, elapsed: int, total: int) -> dict:
    """Add expected and % of DRR per metric, and the list of metrics below the
    bar. A metric with no (or zero) target gets no % and is never flagged."""
    below = []
    for key, label in _DRR_METRICS:
        target = entity.get(f"{key}_t") or 0
        expected = target * elapsed / total
        entity[f"{key}_exp"] = expected
        entity[f"{key}_pct"] = (100.0 * entity.get(f"{key}_a", 0) / expected) if expected else None
        if entity[f"{key}_pct"] is not None and entity[f"{key}_pct"] < DRR_BAR_PCT:
            below.append(label)
    entity["below"] = below
    return entity


def _drr_group_heading(below: list) -> str:
    if len(below) == len(_DRR_METRICS):
        return "🔴 *Below on all three metrics*"
    if len(below) == 2:
        return f"🟠 *Below on {below[0]} and {below[1]}*"
    return f"🟡 *Below on {below[0]} only*"


# Heading order: all three, then the pairs, then the singles — worst first.
_DRR_GROUP_ORDER = [
    ["QEC", "Disb count", "Disb amount"],
    ["QEC", "Disb amount"], ["Disb count", "Disb amount"], ["QEC", "Disb count"],
    ["Disb amount"], ["Disb count"], ["QEC"],
]


def _drr_line(name: str, entity: dict) -> str:
    """'Karri Devi (Visakhapatnam): QEC 63%, Disb count 26%, Disb amount 31%'.
    A single failing metric prints just its %, since the heading names it."""
    below = entity["below"]
    if len(below) == 1:
        key = next(k for k, lbl in _DRR_METRICS if lbl == below[0])
        return f"- {name}: {_fmt_pct(entity[f'{key}_pct'])}"
    parts = [f"{lbl} {_fmt_pct(entity[f'{k}_pct'])}" for k, lbl in _DRR_METRICS if lbl in below]
    return f"- {name}: " + ", ".join(parts)


def _drr_avg_below(entity: dict) -> float:
    pcts = [entity[f"{k}_pct"] for k, lbl in _DRR_METRICS if lbl in entity["below"]]
    return sum(pcts) / len(pcts)


def drr_bulletin(question: str) -> dict:
    """Build both DRR bulletins: below the bar ("text") and top performers
    ("text_above"). Returns {"text", "text_above", "rows", "sql"} or {"error"}."""
    try:
        as_of = _drr_as_of(question)
    except ValueError:
        return {"error": "That date is not a real calendar date. Write it as YYYY-MM-DD, "
                         "e.g. DRR bulletin for 2026-11-14."}
    month_start = as_of.replace(day=1)
    next_month = (month_start + _dt.timedelta(days=32)).replace(day=1)
    month_days = [month_start + _dt.timedelta(days=i) for i in range((next_month - month_start).days)]
    total = sum(_is_working_day(d) for d in month_days)
    elapsed = sum(_is_working_day(d) for d in month_days if d <= as_of)
    if elapsed == 0:
        return {"error": f"No working days in {month_start:%B %Y} up to {as_of:%d %b} yet — "
                         f"there is no DRR to measure."}

    sql = _drr_sql(month_start, as_of)
    result = _metabase_query(sql, timeout=120)
    if "error" in result:
        return {"error": result["error"]}
    rows = result["rows"]
    if not any(_num(r.get("gmv_t")) or _num(r.get("cnt_t")) or _num(r.get("qec_t")) for r in rows):
        return {"error": f"No medical-loan targets are set for {month_start:%B %Y}."}

    # Roll the (BD, city) rows up two ways: every row towards its city, and the
    # rows of BDs who hold a target towards that BD.
    cities, bds = {}, {}
    target_holders = {r["user_id"] for r in rows if r.get("user_id") and
                      any(_num(r.get(f"{k}_t")) for k, _ in _DRR_METRICS)}
    for r in rows:
        buckets = [cities.setdefault(r.get("city") or "Unknown", {"cities": set()})]
        if r.get("user_id") in target_holders:
            buckets.append(bds.setdefault(r["user_id"], {"name": _display_name(r.get("bd_name")),
                                                         "cities": set()}))
        for b in buckets:
            for k, _ in _DRR_METRICS:
                b[f"{k}_t"] = b.get(f"{k}_t", 0) + _num(r.get(f"{k}_t"))
                b[f"{k}_a"] = b.get(f"{k}_a", 0) + _num(r.get(f"{k}_a"))
            if _num(r.get("qec_t")) or _num(r.get("cnt_t")) or _num(r.get("gmv_t")):
                b["cities"].add(r.get("city") or "Unknown")
    for e in list(cities.values()) + list(bds.values()):
        _drr_score(e, elapsed, total)

    weak_cities = sorted((c for c in cities.items() if c[1]["below"]),
                         key=lambda c: (-len(c[1]["below"]), _drr_avg_below(c[1])))
    weak_bds = [b for b in bds.values() if b["below"]]

    # Top performers must clear DRR_TOP_PCT on all three; a metric with no
    # target cannot be shown to clear it, so it disqualifies.
    def _is_top(e):
        return all(e[f"{k}_pct"] is not None and e[f"{k}_pct"] >= DRR_TOP_PCT for k, _ in _DRR_METRICS)

    def _avg_pct(e):
        return sum(e[f"{k}_pct"] for k, _ in _DRR_METRICS) / len(_DRR_METRICS)

    top_cities = sorted(((n, c) for n, c in cities.items() if _is_top(c)), key=lambda c: -_avg_pct(c[1]))
    top_bds = sorted((b for b in bds.values() if _is_top(b)), key=lambda b: -_avg_pct(b))

    lines = [
        f"📊 *DRR Bulletin: Below {DRR_BAR_PCT}% Bar, MTD till {as_of.day} {as_of:%b %Y} (Medical Loan)*",
        f"_{elapsed} of {total} working days done_",
        "",
        f"🏙️ *Cities ({len(weak_cities)})*",
    ]
    if weak_cities:
        for name, c in weak_cities:
            icon = "🔴" if len(c["below"]) == len(_DRR_METRICS) else "🟠"
            parts = [f"{lbl} {_fmt_pct(c[f'{k}_pct'])}" for k, lbl in _DRR_METRICS if lbl in c["below"]]
            lines.append(f"- {icon} *{name}:* " + ", ".join(parts))
    else:
        lines.append(f"- ✅ Every city is at or above {DRR_BAR_PCT}%")
    lines += ["", f"👤 *BDs ({len(weak_bds)})*"]
    if not weak_bds:
        lines.append(f"- ✅ Every BD is at or above {DRR_BAR_PCT}%")
    for group in _DRR_GROUP_ORDER:
        members = sorted((b for b in weak_bds if b["below"] == group), key=_drr_avg_below)
        if not members:
            continue
        lines += ["", _drr_group_heading(group)]
        for b in members:
            lines.append(_drr_line(f"{b['name']} ({', '.join(sorted(b['cities']))})", b))

    def _all_three(e):
        return ", ".join(f"{lbl} {_fmt_pct(e[f'{k}_pct'], DRR_TOP_PCT)}" for k, lbl in _DRR_METRICS)

    above = [
        f"🏆 *DRR Bulletin: {DRR_TOP_PCT}%+ on All Metrics, MTD till {as_of.day} {as_of:%b %Y} (Medical Loan)*",
        f"_{elapsed} of {total} working days done_",
        "",
        f"🏙️ *Cities ({len(top_cities)})*",
    ]
    above += [f"- 🟢 *{n}:* {_all_three(c)}" for n, c in top_cities] or \
             [f"- No city is at {DRR_TOP_PCT}% or above on all three metrics yet"]
    above += ["", f"👤 *BDs ({len(top_bds)})*"]
    above += [f"- {b['name']} ({', '.join(sorted(b['cities']))}): {_all_three(b)}" for b in top_bds] or \
             [f"- No BD is at {DRR_TOP_PCT}% or above on all three metrics yet"]

    # Both bulletins' entities as rows, for the UI's CSV/Excel download.
    def _row(bulletin, level, name, city, e):
        out = {"Bulletin": bulletin, "Level": level, "Name": name, "City": city}
        for k, lbl in _DRR_METRICS:
            out[f"{lbl} target"] = round(e[f"{k}_t"], 2)
            out[f"{lbl} expected MTD"] = round(e[f"{k}_exp"], 2)
            out[f"{lbl} achieved MTD"] = round(e[f"{k}_a"], 2)
            out[f"{lbl} % of DRR"] = None if e[f"{k}_pct"] is None else round(e[f"{k}_pct"], 1)
        out["Below bar on"] = ", ".join(e["below"])
        return out

    def _bd_cities(b):
        return ", ".join(sorted(b["cities"]))

    below_tag, top_tag = f"Below {DRR_BAR_PCT}%", f"{DRR_TOP_PCT}%+ on all"
    table = [_row(below_tag, "City", n, n, c) for n, c in weak_cities]
    table += [_row(below_tag, "BD", b["name"], _bd_cities(b), b)
              for b in sorted(weak_bds, key=lambda b: (_bd_cities(b), b["name"]))]
    table += [_row(top_tag, "City", n, n, c) for n, c in top_cities]
    table += [_row(top_tag, "BD", b["name"], _bd_cities(b), b) for b in top_bds]
    return {"text": "\n".join(lines), "text_above": "\n".join(above),
            "rows": table, "sql": sql.strip()}


def ask_drr(user_question: str, session_id: str = None) -> dict:
    """/ask's answer for a DRR question, in the same response shape as ask_agent.
    The below-the-bar bulletin is ai_response; the top performers come back as
    ai_response_above, so n8n can post them as a second message without
    fetching the data twice."""
    out = drr_bulletin(user_question)
    if "error" in out:
        # Both fields carry it, so neither Telegram node sends an empty message.
        print(f"[DRR] {out['error']}")
        return {"mode": "DRR Bulletin", "model": None, "generated_sql": None,
                "ai_response": out["error"], "ai_response_above": out["error"],
                "raw_data": None}
    print(f"[DRR] bulletins built, {len(out['rows'])} entities listed.")
    did_summarize = _remember(_get_session(session_id), user_question,
                              out["text"] + "\n\n" + out["text_above"],
                              sql=out["sql"], rows=out["rows"])
    return {"mode": "DRR Bulletin", "model": None, "generated_sql": None,
            "ai_response": out["text"], "ai_response_above": out["text_above"],
            "raw_data": out["rows"], "summarized": did_summarize}
