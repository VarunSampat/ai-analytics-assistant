"""
Express Discharge (ID): the funnel QuickSight used to email as the "MTD
report", rebuilt as a fixed dashboard (no AI), plus chat answers from it.

Five views, as in QuickSight, rows hospital -> BD:
  Top funnel     leads, counselling, app started, QEC, QEC approved
  Mid funnel     QEC approved, insurance, KYC, NACH, agreement
  Bottom funnel  agreement, interim DO, final disbursal
  Rolling        interim DO, final disbursal, RFD and repayment pending,
                 dated by the interim DO instead of the application
  BD conversion  the whole funnel in one table

The definitions are QuickSight's (the user chose to match it exactly; every
number in its PDF of 22 Nov 2026 is reproduced). They differ from the backend's
own rules in places, see AI-Assistant_IDL_Integration.md:
  population   case_purpose = 'idl', active, created on or after
               1 Apr 2026, four test mobiles left out, at an ID-active
               hospital (see ACTIVE_DAYS); one row per application
  counselled   an case_disposition row exists
  started      status not 'new' or 'counselled'
  QEC          an ID Eligibility BRE result (ref_rules_type code IDEL) with a
               final_status
  approved     a lender row with approved_limit > 0
  insurance / KYC / NACH / agreement
               approved, and the current sub_status is not one of the steps
               before (so a closed application counts as through every step)
  interim DO / final DO
               a borrower document labelled delivery_order /
               delivery_order_final; the interim DO date is the first upload
  RFD / repayment pending
               the current sub_status

How it runs: one reviewed SQL through Metabase, at most once an hour, stored
as a compressed snapshot (app/explore.py), filtered in the browser. Chat
answers ("ID funnel for Riverside in October") add up the same snapshot here in
Python, so neither costs an OpenAI call.

Behind the EXPRESS_DISCHARGE flag, which also covers ID questions to the AI.
"""
import datetime as dt
import re
import time

from app import explore, flags, periods

FLAG = flags.register("EXPRESS_DISCHARGE",
                      "Express Discharge (ID): funnel dashboard, chat answers and ID questions")

SLUG = "id-funnel"
START = dt.date(2026, 4, 1)
TEST_MOBILES = ("9999999999", "9999180169", "9743064264", "9623784299")
# django_content_type borrower.borrower: DO documents hang off the borrower
# (checked 23 Nov 2026; 5 old ones on the application are left out, as in QS).
BORROWER_CONTENT_TYPE = 54
IDEL_CODE = "IDEL"
PRODUCT_CODE = "idl"
# ID-active hospitals (user's rule, 23 Nov 2026): ID switched on for the
# hospital (provider_product_link), OR at least ACTIVE_MIN_APPS ID
# applications in the last ACTIVE_DAYS days. The product setting misses
# Riverside Eastside, the biggest ID hospital, hence the volume rule. Stray leads
# at any other hospital are left out of every number, as in QuickSight.
ACTIVE_DAYS = 90
ACTIVE_MIN_APPS = 10

# One bit per stage, in this order (the snapshot carries the list).
STAGES = ["counselled", "started", "qec", "approved", "insurance", "kyc", "nach", "agreement",
          "interim", "final", "rfd", "repayment"]
BIT = {s: 1 << i for i, s in enumerate(STAGES)}

# The sub_status values that mean a step is not done yet (QuickSight's rule).
_NOT_YET = {
    "insurance": ["insurance_policy_pending"],
    "kyc": ["insurance_policy_pending", "kyc_pending", "limit_block_pending"],
    "nach": ["insurance_policy_pending", "kyc_pending", "limit_block_pending", "nach_pending"],
    "agreement": ["insurance_policy_pending", "kyc_pending", "limit_block_pending", "nach_pending",
                  "agreement_signing_pending"],
}

# Every column any view shows: counts (a stage, 'leads' or 'pending') and
# percentages (numerator, denominator).
RATIOS = {
    "counselled_pct": ("counselled", "leads"),
    "started_pct": ("started", "leads"),
    "qec_started_pct": ("qec", "started"),
    "qec_counselled_pct": ("qec", "counselled"),
    "approved_pct": ("approved", "qec"),
    "insurance_pct": ("insurance", "approved"),
    "kyc_pct": ("kyc", "approved"),
    "nach_pct": ("nach", "kyc"),
    "agreement_nach_pct": ("agreement", "nach"),
    "agreement_approved_pct": ("agreement", "approved"),
    "interim_pct": ("interim", "agreement"),
    "final_pct": ("final", "interim"),
}

VIEWS = [
    {"key": "top", "label": "Top funnel", "date": "created", "columns": [
        ["leads", "Leads Created"], ["counselled", "Counselling Done"], ["counselled_pct", "Counselling %"],
        ["pending", "Counselling Pending"], ["started", "App Started"], ["started_pct", "App Started %"],
        ["qec", "QEC Count"], ["qec_started_pct", "QEC % of started"], ["approved", "QEC Approved"],
        ["approved_pct", "QEC Approval %"]]},
    {"key": "mid", "label": "Mid funnel", "date": "created", "columns": [
        ["approved", "QEC Approved"], ["insurance", "Insurance Policy Uploaded"], ["insurance_pct", "Insurance Upload %"],
        ["kyc", "KYC Completed"], ["kyc_pct", "KYC %"], ["nach", "NACH Completed"], ["nach_pct", "NACH %"],
        ["agreement", "Agreement Completed"], ["agreement_nach_pct", "Agreement %"]]},
    {"key": "bottom", "label": "Bottom funnel", "date": "created", "columns": [
        ["agreement", "Agreement Completed"], ["interim", "Interim DO Generated"], ["interim_pct", "Interim DO %"],
        ["final", "Final Disbursals"], ["final_pct", "Disbursal %"]]},
    {"key": "rolling", "label": "Rolling bottom funnel", "date": "interim", "columns": [
        ["interim", "Interim DO Generated"], ["final", "Final Disbursals"], ["final_pct", "Disbursal %"],
        ["rfd", "RFD Pending"], ["repayment", "Repayment Pending"]]},
    {"key": "bd", "label": "BD conversion", "date": "created", "columns": [
        ["leads", "Leads Created"], ["counselled", "Counselling"], ["counselled_pct", "Counselling %"],
        ["qec", "QEC Count"], ["qec_counselled_pct", "QEC % of counselled"], ["approved", "QEC Approved"],
        ["approved_pct", "QEC Approval %"], ["agreement", "Agreement"], ["agreement_approved_pct", "Agreement %"],
        ["interim", "Interim DO"], ["interim_pct", "Interim DO %"], ["final", "Final Disbursals"],
        ["final_pct", "Discharge %"]]},
]
VIEW = {v["key"]: v for v in VIEWS}


def _in(values) -> str:
    return ", ".join(f"'{v}'" for v in values)


def funnel_sql(start: dt.date = START) -> str:
    """One row per ID application: IST created day, first interim-DO day,
    hospital, city, BD and the stage bits. Every side table is cut to one row
    per application (or borrower) before the join, so nothing fans out, and
    documents are found through the label index (doc_file has no
    index on object_id)."""
    approved = "a.application_id IS NOT NULL"
    conditions = [
        ("counselled", "c.application_id IS NOT NULL"),
        ("started", "idl.status NOT IN ('new', 'counselled')"),
        ("qec", "q.application_id IS NOT NULL"),
        ("approved", approved),
        *[(s, f"{approved} AND idl.sub_status NOT IN ({_in(_NOT_YET[s])})")
          for s in ("insurance", "kyc", "nach", "agreement")],
        ("interim", "docs.interim_at IS NOT NULL"),
        ("final", "docs.has_final"),
        ("rfd", "idl.sub_status = 'rfd_pending'"),
        ("repayment", "idl.sub_status = 'repayment_pending'"),
    ]
    stages = "\n     + ".join(f"(CASE WHEN {cond} THEN {BIT[name]} ELSE 0 END)" for name, cond in conditions)
    return f"""
WITH idl AS (
  SELECT aa.id, aa.client_id, aa.status, COALESCE(aa.sub_status, '') AS sub_status, aa.created_at
  FROM lending_case aa
  JOIN client_profile bb ON bb.id = aa.client_id
  WHERE aa.case_purpose = 'idl' AND aa.active IS TRUE
    AND aa.created_at >= TIMESTAMPTZ '{start} 00:00:00+05:30'
    AND bb.mobile NOT IN ({_in(TEST_MOBILES)})
),
qec AS (
  SELECT DISTINCT bo.application_id
  FROM rules_outcome bo
  JOIN ref_rules_type bt ON bt.id = bo.rules_type_id
  WHERE bt.code = '{IDEL_CODE}' AND bo.outcome ->> 'final_status' IS NOT NULL
),
approved AS (
  SELECT DISTINCT alr.application_id
  FROM case_lender_link alr
  JOIN idl ON idl.id = alr.application_id
  WHERE alr.approved_limit > 0
),
counselled AS (
  SELECT DISTINCT d.application_id
  FROM case_disposition d
  JOIN idl ON idl.id = d.application_id
),
bd AS (
  SELECT DISTINCT ON (aas.application_id) aas.application_id, au.id AS bd_id,
         TRIM(CONCAT(au.first_name, ' ', au.last_name)) AS bd
  FROM case_owner aas
  JOIN idl ON idl.id = aas.application_id
  JOIN staff_user au ON au.id = aas.user_id
  ORDER BY aas.application_id, aas.created_at DESC
),
docs AS (
  SELECT dd.object_id AS client_id,
         MIN(dd.created_at) FILTER (WHERE dl.name = 'delivery_order') AS interim_at,
         BOOL_OR(dl.name = 'delivery_order_final') AS has_final
  FROM doc_file dd
  JOIN doc_label dl ON dl.id = dd.label_id
  WHERE dl.name IN ('delivery_order', 'delivery_order_final')
    AND dd.content_type_id = {BORROWER_CONTENT_TYPE}
  GROUP BY dd.object_id
),
active_hospitals AS (
  SELECT r.provider_id
  FROM provider_product_link r
  JOIN ref_product p ON p.id = r.product_id
  WHERE p.code = '{PRODUCT_CODE}' AND r.active IS TRUE
  UNION
  SELECT ala.provider_id
  FROM idl
  JOIN case_bill ala ON ala.application_id = idl.id
  WHERE idl.created_at >= now() - INTERVAL '{ACTIVE_DAYS} days'
  GROUP BY ala.provider_id
  HAVING COUNT(*) >= {ACTIVE_MIN_APPS}
)
SELECT (idl.created_at AT TIME ZONE 'Asia/Kolkata')::date AS day,
       (docs.interim_at AT TIME ZONE 'Asia/Kolkata')::date AS interim_day,
       hh.id AS provider_id, hh.name AS hospital, UPPER(TRIM(hh.city)) AS city,
       bd.bd_id, bd.bd,
       {stages} AS stages
FROM idl
LEFT JOIN case_bill ala ON ala.application_id = idl.id
LEFT JOIN provider_site hh ON hh.id = ala.provider_id
LEFT JOIN bd ON bd.application_id = idl.id
LEFT JOIN counselled c ON c.application_id = idl.id
LEFT JOIN qec q ON q.application_id = idl.id
LEFT JOIN approved a ON a.application_id = idl.id
LEFT JOIN docs ON docs.client_id = idl.client_id
WHERE ala.provider_id IN (SELECT provider_id FROM active_hospitals)
"""


def build_id_funnel(start: dt.date = START) -> dict:
    """The snapshot: one record per application, column-wise. d = created day
    and i = first interim-DO day (days from `start`), h = hospital, b = BD,
    s = stage bits."""
    t0 = time.time()
    names = explore._Names()
    apps = {"d": [], "i": [], "h": [], "b": [], "s": []}
    for r in explore._run(funnel_sql(start)):
        day = explore._day(r["day"])
        if day is None or day < start:
            continue
        interim = explore._day(r.get("interim_day"))
        apps["d"].append((day - start).days)
        apps["i"].append((interim - start).days if interim and interim >= start else None)
        apps["h"].append(names.hospital(r))
        apps["b"].append(names.bd(r))
        apps["s"].append(int(float(r.get("stages") or 0)))
    print(f"[IDL] id-funnel built in {time.time() - t0:.1f}s: {len(apps['d'])} applications.")
    return {
        "version": 1,
        "start": start.isoformat(),
        "today": periods.today_ist().isoformat(),
        "calendar": explore._calendar_json(),
        **names.lists(),
        "stages": STAGES, "ratios": RATIOS, "views": VIEWS,
        "apps": apps,
    }


explore.DASHBOARDS[SLUG] = {
    "product": "id",                    # the landing page's Express Discharge bucket
    "summary": "Leads to IDO and FDO, by hospital and BD.",
    "title": "Express Discharge funnel",
    "description": "ID applications from lead to final disbursal by hospital and BD: "
                   "top, mid, bottom and rolling funnels and BD conversion (as QuickSight's MTD report).",
    "build": build_id_funnel,
    "flag": FLAG,
}
explore.ALIASES[SLUG] = ("id funnel dashboard", "id funnel", "express discharge dashboard",
                         "express discharge funnel", "idl dashboard", "idl funnel dashboard", "idl funnel",
                         "id dashboard", "id conversion dashboard", "id mtd dashboard")


# ── adding up (the same arithmetic as the dashboard page) ───────────────
def _blank() -> dict:
    return {"leads": 0, **{s: 0 for s in STAGES}}


def tally(snap: dict, lo: dt.date, hi: dt.date, *, by_interim: bool = False,
          hospitals=None, bds=None, cities=None) -> dict:
    """{(hospital index, bd index): counts} for the records in [lo, hi] on the
    created day (or the interim-DO day), within the optional index sets."""
    start = dt.date.fromisoformat(snap["start"])
    a, b = (lo - start).days, (hi - start).days
    apps, stages = snap["apps"], snap.get("stages", STAGES)
    city_of = [h[1] for h in snap["hospitals"]]
    days = apps["i"] if by_interim else apps["d"]
    out = {}
    for n, day in enumerate(days):
        if day is None or day < a or day > b:
            continue
        h, bd = apps["h"][n], apps["b"][n]
        if (hospitals is not None and h not in hospitals) or (bds is not None and bd not in bds) \
                or (cities is not None and city_of[h] not in cities):
            continue
        x = out.get((h, bd))
        if x is None:
            x = out[(h, bd)] = _blank()
        x["leads"] += 1
        bits = apps["s"][n]
        for j, s in enumerate(stages):
            if bits & (1 << j):
                x[s] += 1
    return out


def _add(into: dict, more: dict):
    for k, v in more.items():
        into[k] += v


def value(counts: dict, column: str):
    """A column's value: a count, Counselling Pending, or a percentage (None
    when the denominator is 0)."""
    if column == "pending":
        return counts["leads"] - counts["counselled"]
    if column in RATIOS:
        num, den = RATIOS[column]
        return 100.0 * counts[num] / counts[den] if counts[den] else None
    return counts[column]


def whole(v):
    """A percentage rounded once, half up, as QuickSight shows it (88.46 -> 88)."""
    return None if v is None else int(v + 0.5)


def pct_text(v) -> str:
    return "—" if v is None else f"{whole(v)}%"


# ── chat: "ID funnel for Riverside in October" ─────────────────────────────
# An ID question: idl / express discharge, or "id" next to a funnel word
# ("id funnel", "for id"), so "application id" is not one.
_ID_RE = re.compile(
    r"\bidl\b|\bexpress[\s-]*discharge\b|\bidos?\b|\bfdos?\b"          # IDO = interim DO, FDO = final DO
    r"|\bid\s+(?:funnel|conversion|bd|bds|leads?|dashboard|top|mid|middle|bottom|rolling|counsell?ing|qec|"
    r"approv\w*|insurance|kyc|nach|agreement|interim|final|disbursals?|dos?|report|mtd|numbers|product|business)\b"
    r"|\b(?:for|of|in|on)\s+id\b(?!\s*(?:=|is|of|number))", re.I)

# Words that ask for the funnel tables (any one is enough with an ID word).
_FUNNEL_RE = re.compile(r"\b(funnel|conversion|bd\s+conversion|rolling|top|mid|middle|bottom|"
                        r"journey|mtd\s+report|dashboard\s+numbers?)\b", re.I)

# Everything else a funnel question may contain. A word outside these, the
# period and the matched names sends the question to the AI instead.
_VOCAB = set("""
a an the of for in on at by to from with and or & vs versus per each all any every across within
show me give get pull share see view display tell what whats what's is are was were how many much
please pls can could you u i we want need would like let lets let's our my their this that these those
id idl express discharge funnel funnels conversion conversions journey application applications app apps
top mid middle bottom rolling bd bds bde bdes wise hospital hospitals hosp city cities split breakdown
break down table numbers number data report mtd stats summary overview performance figures metrics
lead leads counselling counseling counselled counseled qec qecs approval approved approvals insurance
kyc nach agreement agreements interim final disbursal disbursals disbursement disbursements discharge
discharges do dos ido idos fdo fdos rfd repayment pending started stage stages percent percentage rate rates ratio
count counts total totals
dashboard fixed standard so far till now date dates period
""".split())

# Words in hospital names that do not identify a hospital.
_HOSPITAL_FILLER = set("""
hospital hospitals the and of speciality specialty specialities multispeciality multi super institute
centre center medical research health healthcare care clinic clinics ltd pvt limited private road nagar
sciences science memorial trust foundation general city
""".split())

_DETAIL_RE = re.compile(r"\b(list|which|who|names?|mobile|phone|amount|sanction\w*|average|avg|trend|daily|"
                        r"weekly|monthly|day[\s-]*wise|week[\s-]*wise|month[\s-]*wise|why|reasons?|reject\w*|"
                        r"lender\w*|compare|comparison|chart|graph|pie|bar)\b", re.I)


def is_id_question(question: str) -> bool:
    return bool(_ID_RE.search(question or ""))


def _tokens(text: str) -> list:
    return re.findall(r"[a-z0-9&']+", text.lower())


def _name_index(names: list) -> dict:
    """{token: set(indexes)} for the distinctive words of each name."""
    index = {}
    for i, name in enumerate(names):
        for t in set(_tokens(name or "")):
            if len(t) >= 3 and t not in _HOSPITAL_FILLER and not t.isdigit():
                index.setdefault(t, set()).add(i)
    return index


def _pick(runs: list, index: dict, token_sets: list) -> set:
    """Indexes named by runs of adjacent tokens: a name with every token of
    a run ("summit westgate"), or, failing that, any token of it."""
    out = set()
    for run in runs:
        both = [i for i, toks in enumerate(token_sets) if set(run) <= toks]
        if both:
            out.update(both)
        else:
            for t in run:
                out |= index.get(t, set())
    return out


def match_funnel_question(question: str, snap: dict, today: dt.date = None):
    """What a chat question asks of the ID funnel, or None when it is not a
    plain funnel question (then the AI answers it). Returns {view, period,
    hospitals, bds, cities} with index sets (None = all)."""
    q = question or ""
    if not is_id_question(q) or not _FUNNEL_RE.search(q) or _DETAIL_RE.search(q):
        return None
    try:
        period, rest = periods.find(q, today)
    except periods.PeriodError:
        return None

    low = rest.lower()
    if re.search(r"\bbd\s+conversion\b|\bbd\s*wise\s+conversion\b", low):
        view = "bd"
    elif re.search(r"\brolling\b", low):
        view = "rolling"
    elif re.search(r"\btop\b", low):
        view = "top"
    elif re.search(r"\bmid(dle)?\b", low):
        view = "mid"
    elif re.search(r"\bbottom\b", low):
        view = "bottom"
    else:
        view = "bd"
    # "rolling" names a view, "bottom" in "rolling bottom funnel" does not.

    hosp_names = [h[0] for h in snap["hospitals"]]
    cities = snap["cities"]
    bd_names = snap["bds"]
    hosp_index, bd_index = _name_index(hosp_names), _name_index(bd_names)
    city_tokens = {}
    for i, c in enumerate(cities):
        toks = [t for t in _tokens(c) if len(t) >= 3]
        if len(toks) == 1:
            city_tokens[toks[0]] = i
    hosp_sets = [set(_tokens(n or "")) for n in hosp_names]
    bd_sets = [set(_tokens(n or "")) for n in bd_names]

    # What each word is: filler (None), a city, a hospital word, a BD word.
    kinds = []
    for t in _tokens(low):
        if t in _VOCAB:
            kinds.append((t, None))
        elif t in hosp_index and t in bd_index:
            kinds.append((t, "hb"))             # e.g. "summit": hospitals and a BD login
        elif t in hosp_index:
            kinds.append((t, "h"))
        elif t in bd_index:
            kinds.append((t, "b"))
        elif t in city_tokens:
            kinds.append((t, "c"))
        else:
            return None                         # a word we cannot place: not a plain funnel question
    # A word that names both a hospital and a BD takes its neighbour's side
    # ("summit westgate" is a hospital); alone, it is a hospital.
    for n, (t, k) in enumerate(kinds):
        if k == "hb":
            near = {kinds[j][1] for j in (n - 1, n + 1) if 0 <= j < len(kinds)}
            kinds[n] = (t, "b" if "b" in near and "h" not in near else "h")

    hosp_runs, bd_runs, picked_cities = [], [], set()
    last = None
    for t, k in kinds:
        if k == "h":
            if last == "h":
                hosp_runs[-1].append(t)
            else:
                hosp_runs.append([t])
        elif k == "b":
            if last == "b":
                bd_runs[-1].append(t)
            else:
                bd_runs.append([t])
        elif k == "c":
            picked_cities.add(city_tokens[t])
        last = k

    hospitals = _pick(hosp_runs, hosp_index, hosp_sets) if hosp_runs else None
    bds = _pick(bd_runs, bd_index, bd_sets) if bd_runs else None
    return {"view": view, "period": period or periods.month_to_date(today),
            "hospitals": hospitals, "bds": bds, "cities": picked_cities or None}


def funnel_table(snap: dict, ask: dict) -> dict:
    """The rows for a matched question: each hospital (with all its BDs),
    then its BDs, then the total. Also the total counts for the summary."""
    view = VIEW[ask["view"]]
    p = ask["period"]
    counts = tally(snap, p.start, p.end, by_interim=view["date"] == "interim",
                   hospitals=ask["hospitals"], bds=ask["bds"], cities=ask["cities"])
    hosp_names, bd_names = [h[0] for h in snap["hospitals"]], snap["bds"]
    per_h, total = {}, _blank()
    for (h, b), c in counts.items():
        per_h.setdefault(h, {"all": _blank(), "bds": {}})
        _add(per_h[h]["all"], c)
        per_h[h]["bds"][b] = c
        _add(total, c)
    first = view["columns"][0][0]

    def row(hosp: str, bd: str, c: dict) -> dict:
        out = {"Hospital": hosp, "BD": bd}
        for col, label in view["columns"]:
            out[label] = whole(value(c, col)) if col in RATIOS else value(c, col)
        return out

    rows = []
    for h, g in sorted(per_h.items(), key=lambda kv: (-(value(kv[1]["all"], first) or 0), hosp_names[kv[0]])):
        rows.append(row(hosp_names[h], "All BDs", g["all"]))
        for b, c in sorted(g["bds"].items(), key=lambda kv: (-(value(kv[1], first) or 0), bd_names[kv[0]])):
            rows.append(row(hosp_names[h], bd_names[b], c))
    rows.append(row("Total", "", total))
    return {"rows": rows, "total": total, "view": view}


def _summary(view: dict, t: dict) -> str:
    """One line through the funnel for the total."""
    if view["key"] == "rolling":
        return (f"{t['interim']:,} IDOs (interim DOs) → {t['final']:,} FDOs (final disbursals) "
                f"({pct_text(value(t, 'final_pct'))}); {t['rfd']:,} RFD pending, {t['repayment']:,} repayment pending.")
    if view["key"] == "top":
        return (f"{t['leads']:,} leads → {t['counselled']:,} counselled ({pct_text(value(t, 'counselled_pct'))}) → "
                f"{t['started']:,} started ({pct_text(value(t, 'started_pct'))} of leads) → {t['qec']:,} QEC "
                f"({pct_text(value(t, 'qec_started_pct'))} of started) → {t['approved']:,} approved "
                f"({pct_text(value(t, 'approved_pct'))}).")
    if view["key"] == "mid":
        return (f"{t['approved']:,} QEC approved → {t['insurance']:,} insurance uploaded "
                f"({pct_text(value(t, 'insurance_pct'))}) → {t['kyc']:,} KYC ({pct_text(value(t, 'kyc_pct'))} of approved) → "
                f"{t['nach']:,} NACH ({pct_text(value(t, 'nach_pct'))}) → {t['agreement']:,} agreements "
                f"({pct_text(value(t, 'agreement_nach_pct'))}).")
    if view["key"] == "bottom":
        return (f"{t['agreement']:,} agreements → {t['interim']:,} IDOs (interim DOs) ({pct_text(value(t, 'interim_pct'))}) → "
                f"{t['final']:,} FDOs (final disbursals) ({pct_text(value(t, 'final_pct'))}).")
    return (f"{t['leads']:,} leads → {t['counselled']:,} counselled ({pct_text(value(t, 'counselled_pct'))}) → "
            f"{t['qec']:,} QEC ({pct_text(value(t, 'qec_counselled_pct'))} of counselled) → {t['approved']:,} approved "
            f"({pct_text(value(t, 'approved_pct'))}) → {t['agreement']:,} agreements "
            f"({pct_text(value(t, 'agreement_approved_pct'))}) → {t['interim']:,} IDOs (interim DOs) "
            f"({pct_text(value(t, 'interim_pct'))}) → {t['final']:,} FDOs (final disbursals) ({pct_text(value(t, 'final_pct'))}).")


def _names_text(indexes, names: list, all_text: str, limit: int = 4) -> str:
    if indexes is None:
        return all_text
    picked = sorted({names[i] for i in indexes})
    if not picked:
        return "none matched"
    return ", ".join(picked[:limit]) + (f" and {len(picked) - limit} more" if len(picked) > limit else "")


def answer_funnel(question: str, snap: dict, ask: dict) -> dict:
    """The chat answer for a matched funnel question: a summary, the table
    and a link to the dashboard. No query, no AI."""
    built = funnel_table(snap, ask)
    view, total, p = built["view"], built["total"], ask["period"]
    date_word = "interim DO date" if view["date"] == "interim" else "application created date"
    where = []
    if ask["cities"] is not None:
        where.append(_names_text(ask["cities"], snap["cities"], ""))
    if ask["hospitals"] is not None:
        where.append(_names_text(ask["hospitals"], [h[0] for h in snap["hospitals"]], ""))
    if ask["bds"] is not None:
        where.append("BD " + _names_text(ask["bds"], snap["bds"], ""))
    scope = "; ".join(where) if where else "all hospitals and BDs"
    title = "ID " + view["label"].lower().replace("bd ", "BD ")
    if not total["leads"]:
        text = f"**{title}**, {p.label} by {date_word}, {scope}: no ID applications."
    else:
        text = f"**{title}**, {p.label} by {date_word}, {scope}.\n\n{_summary(view, total)}"
    if p.default:
        text += "\n\nNo dates were given, so this is this month to date."
    text += ("\n\nThe table has each hospital and its BDs. The other views (top, mid, bottom, rolling, "
             "BD conversion) are on the Express Discharge funnel dashboard.")
    return {"text": text, "rows": built["rows"]}
