"""
Instant answers (flag INSTANT_ANSWERS): Patient Financing questions the
dashboards already answer are answered from their stored data, at once, with
no AI and no query.

  QEC / DO / settlements   the City performance data. Counting follows the
                           knowledge cards: QEC = applications (unique
                           borrowers when "unique" is asked), DO = one per
                           disbursal, settlements on their settlement date.
  target vs achievement    the City performance data, by the dashboard's rule
                           (monthly target pro-rated by working days, unique
                           QEC), said in the answer.
  lender RAG               the Lender RAG funnel data: each lender's response;
                           the overall status of an application is the best
                           of its lenders' ('qec overall status').
  lender outcome           the hidden PF lender outcome data (app/lender_outcome.py).

A question is read word by word: a period (app/periods.py), metrics, a split
(city / hospital / BD / lender / day / month / top N) and names (cities,
hospitals, BDs, lenders) found in the data. Any word that is none of these
sends the question to the AI instead: this never guesses.
"""
import datetime as dt
import re

from fastapi import HTTPException

from app import explore, flags, idl, periods

FLAG = flags.register("INSTANT_ANSWERS",
                      "Chat answers QEC / DO / settlement, target vs achievement, lender RAG and lender "
                      "outcome questions from the dashboard data, with no AI")

CITY, RAG, OUTCOME = "city-performance", "lender-funnel", "pf-lender-outcome"

# ── words ───────────────────────────────────────────────────────────────
W_QEC = {"qec", "qecs"}
W_DO = {"do", "dos", "disbursal", "disbursals", "disbursement", "disbursements", "disbursed"}
W_AMOUNT = {"amount", "amounts", "gmv", "value"}
W_ATS = {"ats", "ticket"}
W_SETTLE = {"settlement", "settlements", "settled"}
W_UNIQUE = {"unique", "unq", "distinct"}
W_TARGET = {"target", "targets", "tgt", "achievement", "ach", "tva", "achieved"}
W_RAG = {"rag", "profile"}
W_STATUS = {"green": 0, "amber": 1, "red": 2, "others": 3}
W_OUTCOME = {"sent": "sent", "approved": "approved", "approval": "approved", "approvals": "approved",
             "rejected": "rejected", "rejection": "rejected", "rejections": "rejected",
             "statement": "statement", "statements": "statement", "outcome": "outcome", "outcomes": "outcome",
             "submitted": "statement", "submission": "statement", "submissions": "statement"}
W_GENERAL = {"performance", "summary", "overview", "numbers", "metrics", "kpis", "kpi", "business"}
DIMS = {"city": {"city", "cities", "citywise"}, "hospital": {"hospital", "hospitals", "hospitalwise"},
        "bd": {"bd", "bds", "bde", "bdes", "user", "users", "userwise", "bdwise"},
        "lender": {"lender", "lenders", "lenderwise"}, "day": {"daily", "day", "days", "date", "daywise", "datewise"},
        "month": {"monthly", "month", "months", "monthwise"}}
PLURAL_DIMS = {"cities": "city", "hospitals": "hospital", "bds": "bd", "bdes": "bd", "lenders": "lender",
               "users": "bd", "citywise": "city", "hospitalwise": "hospital", "userwise": "bd", "bdwise": "bd",
               "lenderwise": "lender", "daily": "day", "daywise": "day", "datewise": "day", "monthly": "month",
               "monthwise": "month"}
# AFL = Alpha Finance Limited, the lender FNDA (not the patient-finance product).
LENDER_ALIASES = {"bravo": "FNDB", "fndb": "FNDB", "cobalt": "FNDC", "fndc": "FNDC",
                  "alpha": "FNDA", "alpha": "FNDA", "afl": "FNDA", "fincorp": "FNDA", "fnda": "FNDA",
                  "delta": "FNDD", "fndd": "FNDD"}
FILLER = set("""
a an the of for in on at by to from with and or & vs versus against per each all any every across within over
show me give get pull share see view display tell what whats what's is are was were how many much number numbers
please pls can could you u i we want need would like let lets let's our my their this that these those
count counts total totals overall wise split breakdown break down data report figures rate rates ratio percent
percentage share loan loans medical pf patient financing finance limited status so far till now date dates period
trend top requested needs need pending
""".split())


class _Ask:
    def __init__(self):
        self.metrics, self.dims = [], []
        self.unique = self.target = self.rag = self.general = False
        self.outcome = set()
        self.cities = self.hospitals = self.bds = self.lenders = self.statuses = None
        self.top = None
        self.trend = False


def _add(lst, x):
    if x not in lst:
        lst.append(x)


def read(question: str, names: dict, today: dt.date = None):
    """(ask, period) for a question these answers can handle, else None.
    names: {"cities": [...], "hospitals": [...], "bds": [...]} from the data."""
    q = question or ""
    if idl.is_id_question(q):
        return None
    try:
        period, rest = periods.find(q, today)
    except periods.PeriodError:
        return None
    low = " " + rest.lower().replace("-", " ") + " "
    # Joined forms people type: "city-wise", "day by day", "month on month".
    low = re.sub(r"\b(city|hospital|bd|user|lender|day|date|month)\s+wise\b", r"\1wise", low)
    low = re.sub(r"\bday\s+by\s+day\b", " daily ", low)
    low = re.sub(r"\bmonth\s+on\s+month\b|\bmom\b", " monthly ", low)
    low = re.sub(r"\bbank\s+statements?\b", " statement ", low)
    low = re.sub(r"\bticket\s+size\b", " ats ", low)
    a = _Ask()
    m = re.search(r"\btop\s+(\d{1,2})\b", low)
    if m:
        a.top = int(m.group(1))
        low = low[:m.start()] + " top " + low[m.end():]
    toks = idl._tokens(low)

    city_tok = {}
    for i, c in enumerate(names["cities"]):
        ws = [t for t in idl._tokens(c) if len(t) >= 3]
        if len(ws) == 1:
            city_tok[ws[0]] = i
    hosp_names = names["hospitals"]
    hosp_index, bd_index = idl._name_index(hosp_names), idl._name_index(names["bds"])
    hosp_sets = [set(idl._tokens(n or "")) for n in hosp_names]
    bd_sets = [set(idl._tokens(n or "")) for n in names["bds"]]

    kinds = []
    for n, t in enumerate(toks):
        prev = toks[n - 1] if n else ""
        nxt = toks[n + 1] if n + 1 < len(toks) else ""
        if t in W_QEC:
            _add(a.metrics, "qec")
        elif t in W_DO and not (t == "do" and nxt in ("you", "we", "i")):
            if nxt not in W_AMOUNT:             # "DO amount" is the amount alone
                _add(a.metrics, "do")
        elif t in W_AMOUNT:
            if prev not in W_SETTLE:            # "settlement amount": settlements show their amount
                _add(a.metrics, "amount")
        elif t in W_ATS:
            _add(a.metrics, "ats")
        elif t in W_SETTLE:
            _add(a.metrics, "settle")
        elif t in W_UNIQUE:
            a.unique = True
        elif t in W_TARGET:
            a.target = True
        elif t in W_RAG:
            a.rag = True
        elif t in W_STATUS:
            a.rag = True
            a.statuses = (a.statuses or set()) | {W_STATUS[t]}
        elif t in W_OUTCOME:
            a.outcome.add(W_OUTCOME[t])
        elif t in W_GENERAL:
            a.general = True
        elif t in LENDER_ALIASES:
            a.lenders = (a.lenders or set()) | {LENDER_ALIASES[t]}
        elif t == "trend":
            a.trend = True
        elif t in PLURAL_DIMS:
            _add(a.dims, PLURAL_DIMS[t])
        elif any(t in v for v in DIMS.values()):
            d = next(k for k, v in DIMS.items() if t in v)
            if prev in ("by", "per", "each", "across") or nxt in ("wise",):
                _add(a.dims, d)
            elif t in hosp_index or t in bd_index or t in city_tok:
                kinds.append((t, "name"))
                continue
            # "lender" / "hospital" alone as a noun: a split is meant
            elif d in ("lender", "hospital", "city", "bd"):
                _add(a.dims, d)
        elif t in FILLER or t.isdigit():
            if t.isdigit() and not (prev == "top"):
                return None                 # a number we did not read (an unparsed date?)
        else:
            kinds.append((t, "name"))
            continue
        kinds.append((t, None))

    # Names: cities, hospitals, BDs (as in the ID answers).
    hosp_runs, bd_runs, cities = [], [], set()
    last = None
    for n, (t, k) in enumerate(kinds):
        if k != "name":
            last = None
            continue
        # A city word is the city, unless it sits next to a hospital's own word ("summit chennai").
        near = [kinds[j][0] for j in (n - 1, n + 1) if 0 <= j < len(kinds) and kinds[j][1] == "name"]
        hospital_next = any(x in hosp_index and x not in city_tok for x in near)
        if t in city_tok and not hospital_next:
            cities.add(city_tok[t]); last = "c"
        elif t in hosp_index and t in bd_index:
            hosp_runs.append([t]) if last != "h" else hosp_runs[-1].append(t); last = "h"
        elif t in hosp_index:
            hosp_runs.append([t]) if last != "h" else hosp_runs[-1].append(t); last = "h"
        elif t in bd_index:
            bd_runs.append([t]) if last != "b" else bd_runs[-1].append(t); last = "b"
        else:
            return None                     # a word we cannot place: the AI answers
    if cities:
        a.cities = cities
    if hosp_runs:
        a.hospitals = idl._pick(hosp_runs, hosp_index, hosp_sets)
    if bd_runs:
        a.bds = idl._pick(bd_runs, bd_index, bd_sets)
    if a.trend and not any(d in a.dims for d in ("day", "month")):
        a.dims.append("trend")
    if not (a.metrics or a.target or a.rag or a.outcome or a.general):
        return None                         # nothing we know how to count
    if len([d for d in a.dims if d not in ("trend",)]) > 2:
        return None
    return a, period or periods.month_to_date(today)


# ── adding up ───────────────────────────────────────────────────────────
def _range(snap, p):
    start = dt.date.fromisoformat(snap["start"])
    return (p.start - start).days, (p.end - start).days, start


def _bucket_fn(dim, snap, start, p):
    """group key for a record: (T, i, day) -> key; and its display name."""
    hosp_city = [h[1] for h in snap["hospitals"]]
    daily = (p.end - p.start).days <= 62
    if dim == "trend":
        dim = "day" if daily else "month"
    if dim == "city":
        return (lambda T, i, d: hosp_city[T["h"][i]]), (lambda k: snap["cities"][k]), "City"
    if dim == "hospital":
        return (lambda T, i, d: T["h"][i]), (lambda k: snap["hospitals"][k][0]), "Hospital"
    if dim == "bd":
        return (lambda T, i, d: T["b"][i]), (lambda k: snap["bds"][k]), "BD"
    if dim == "lender":
        return (lambda T, i, d: T["l"][i]), (lambda k: snap["lenders"][k]), "Lender"
    if dim == "day":
        return (lambda T, i, d: d), (lambda k: (start + dt.timedelta(days=k)).isoformat()), "Date"
    if dim == "month":
        return (lambda T, i, d: (start + dt.timedelta(days=d)).strftime("%Y-%m")), (lambda k: k), "Month"
    return (lambda T, i, d: 0), (lambda k: "Total"), ""


def _keep(snap, ask, with_lender=True):
    hosp_city = [h[1] for h in snap["hospitals"]]
    lender_idx = None
    if ask.lenders is not None and with_lender:
        lender_idx = {i for i, n in enumerate(snap.get("lenders") or []) if n.upper() in ask.lenders}

    def keep(T, i):
        h = T["h"][i]
        if ask.hospitals is not None and h not in ask.hospitals:
            return False
        if ask.cities is not None and hosp_city[h] not in ask.cities:
            return False
        if ask.bds is not None and T["b"][i] not in ask.bds:
            return False
        if lender_idx is not None and "l" in T and not isinstance(T["l"][i], list) and T["l"][i] not in lender_idx:
            return False
        return True
    return keep


def _city_metrics(snap, ask, p):
    """QEC / DO / settlements from the City performance data."""
    lo, hi, start = _range(snap, p)
    dim = ask.dims[0] if ask.dims else None
    if dim == "lender" and "qec" in ask.metrics:
        return None                         # QEC is not split by lender here: the RAG data has it
    key, name, label = _bucket_fn(dim, snap, start, p)
    keep = _keep(snap, ask)
    metrics = ask.metrics or ["qec", "do", "amount", "settle"]
    g = {}

    def row(k):
        if k not in g:
            g[k] = {"qec": 0, "uqec": set(), "do": 0, "udo": set(), "amount": 0.0, "settle": 0, "samount": 0.0, "uset": set()}
        return g[k]
    if "qec" in metrics:
        if ask.lenders is not None:
            return None
        T = snap["qec"]
        for i, d in enumerate(T["d"]):
            if lo <= d <= hi and keep(T, i):
                r = row(key(T, i, d)); r["qec"] += 1
                if T["k"][i] is not None:
                    r["uqec"].add(T["k"][i])
    T = snap["do"]
    for i in range(len(T["h"])):
        if not keep(T, i):
            continue
        d, s = T["d"][i], T["s"][i]
        if d is not None and lo <= d <= hi and ({"do", "amount", "ats"} & set(metrics)):
            r = row(key(T, i, d)); r["do"] += 1; r["amount"] += T["a"][i]
            if T["k"][i] is not None:
                r["udo"].add(T["k"][i])
        if s is not None and lo <= s <= hi and "settle" in metrics:
            r = row(key(T, i, s)); r["settle"] += 1; r["samount"] += T["a"][i]
            if T["k"][i] is not None:
                r["uset"].add(T["k"][i])
    if not g:
        row(0 if not dim else None)

    def cols(r):
        out = {}
        for m in metrics:
            if m == "qec":
                out["Unique QEC" if ask.unique else "QEC"] = len(r["uqec"]) if ask.unique else r["qec"]
            elif m == "do":
                out["Unique DO" if ask.unique else "DO count"] = len(r["udo"]) if ask.unique else r["do"]
            elif m == "amount":
                out["Settled amount (₹)" if "settle" in metrics and "do" not in metrics else "DO amount (₹)"] = round(
                    r["samount"] if ("settle" in metrics and "do" not in metrics) else r["amount"])
            elif m == "ats":
                out["ATS (₹)"] = round(r["amount"] / r["do"]) if r["do"] else None
            elif m == "settle":
                out["Unique settled" if ask.unique else "Settled count"] = len(r["uset"]) if ask.unique else r["settle"]
                if "amount" not in metrics:
                    out["Settled amount (₹)"] = round(r["samount"])
        return out
    return _table(g, cols, name, label, ask, dim)


def _table(groups, cols, name, label, ask, dim):
    rows = []
    for k, r in groups.items():
        if k is None:
            continue
        rows.append({**({label: name(k)} if dim else {}), **cols(r)})
    if dim in ("day", "month", "trend"):
        rows.sort(key=lambda r: r[label])
    elif rows and dim:
        first = next(c for c in rows[0] if c != label)
        rows.sort(key=lambda r: -(r[first] or 0))
        if ask.top:
            rows = rows[:ask.top]
    if dim and len(rows) > 1:
        total = {label: "Total"}
        for c in rows[0]:
            if c != label:
                vals = [r[c] for r in rows if isinstance(r.get(c), (int, float))]
                total[c] = sum(vals) if vals and not c.startswith(("Unique", "ATS")) and "%" not in c else None
        if not ask.top:
            rows.append(total)
    return rows


def _working(snap, d):
    cal = snap.get("calendar") or {}
    k = d.isoformat()
    return cal[k] if k in cal else d.weekday() != 6


def _month_shares(snap, a, b):
    """{"YYYY-MM": share of that month's target the dates cover} (the DRR rule)."""
    out = {}
    y, m = a.year, a.month
    while dt.date(y, m, 1) <= b:
        ms = dt.date(y, m, 1)
        me = (dt.date(y + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1))
        lo, hi = max(ms, a), min(me, b)
        days = lambda x, z: sum(1 for i in range((z - x).days + 1) if _working(snap, x + dt.timedelta(days=i)))  # noqa: E731
        allw = days(ms, me)
        out[f"{y}-{m:02d}"] = days(lo, hi) / allw if allw else 0
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _tva(snap, ask, p):
    """Target vs achievement, as City performance shows it."""
    if ask.lenders is not None or any(d in ("lender", "day", "month", "trend") for d in ask.dims):
        return None
    lo, hi, start = _range(snap, p)
    dim = ask.dims[0] if ask.dims else None
    key, name, label = _bucket_fn(dim, snap, start, p)
    keep = _keep(snap, ask)
    which = [m for m in ask.metrics if m in ("qec", "do", "amount")] or ["qec", "do", "amount"]
    shares = _month_shares(snap, p.start, p.end)
    g = {}

    def row(k):
        if k not in g:
            g[k] = {"uq": set(), "do": 0, "amount": 0.0, "tq": 0.0, "tc": 0.0, "tg": 0.0, "mq": 0.0, "mc": 0.0, "mg": 0.0}
        return g[k]
    T = snap["qec"]
    for i, d in enumerate(T["d"]):
        if lo <= d <= hi and keep(T, i) and T["k"][i] is not None:
            row(key(T, i, d))["uq"].add(T["k"][i])
    T = snap["do"]
    for i in range(len(T["h"])):
        d = T["d"][i]
        if d is not None and lo <= d <= hi and keep(T, i):
            r = row(key(T, i, d)); r["do"] += 1; r["amount"] += T["a"][i]
    T = snap["targets"]
    for i in range(len(T["m"])):
        share = shares.get(snap["months"][T["m"][i]])
        if share is None or not keep(T, i):
            continue
        r = row(key(T, i, None))
        r["tq"] += T["q"][i] * share; r["tc"] += T["c"][i] * share; r["tg"] += T["g"][i] * share
        r["mq"] += T["q"][i]; r["mc"] += T["c"][i]; r["mg"] += T["g"][i]

    def pct(a, b):
        return round(100.0 * a / b) if b else None

    def cols(r):
        out = {}
        if "qec" in which:
            out.update({"QEC target (pro-rated)": round(r["tq"]), "Unique QEC": len(r["uq"]),
                        "QEC TvA %": pct(len(r["uq"]), r["tq"]), "QEC month target": round(r["mq"])})
        if "do" in which:
            out.update({"DO target (pro-rated)": round(r["tc"]), "DO count": r["do"],
                        "DO TvA %": pct(r["do"], r["tc"]), "DO month target": round(r["mc"])})
        if "amount" in which:
            out.update({"DO amount target (₹, pro-rated)": round(r["tg"]), "DO amount (₹)": round(r["amount"]),
                        "Amount TvA %": pct(r["amount"], r["tg"]), "DO amount month target (₹)": round(r["mg"])})
        return out
    rows = _table(g, cols, name, label, ask, dim)
    # The total's percentages, from its own totals.
    if rows and rows[-1].get(label) == "Total":
        t = rows[-1]
        for m, a_col, t_col, p_col in (("qec", "Unique QEC", "QEC target (pro-rated)", "QEC TvA %"),
                                       ("do", "DO count", "DO target (pro-rated)", "DO TvA %"),
                                       ("amount", "DO amount (₹)", "DO amount target (₹, pro-rated)", "Amount TvA %")):
            if m in which:
                if m == "qec":
                    t[a_col] = len(set().union(*[g[k]["uq"] for k in g if k is not None]))
                t[p_col] = pct(t[a_col] or 0, t[t_col] or 0)
    return rows


STATUS_NAMES = ["Green", "Amber", "Red", "Others"]


def _rag(snap, ask, p):
    """QEC and DO by each lender's Green / Amber / Red / Others response."""
    lo, hi, start = _range(snap, p)
    dims = [d for d in ask.dims if d != "trend"]
    dim = dims[0] if dims else None
    key, name, label = _bucket_fn(dim, snap, start, p)
    keep = _keep(snap, ask)
    lender_idx = None if ask.lenders is None else {i for i, n in enumerate(snap["lenders"]) if n.upper() in ask.lenders}
    want_do = "do" in ask.metrics or "amount" in ask.metrics
    T = snap["do"] if want_do else snap["qec"]
    g = {}
    per_lender = dim == "lender" or lender_idx is not None
    for i in range(len(T["l"])):
        d = T["d"][i]
        if d is None or not (lo <= d <= hi) or not keep(T, i):
            continue
        if lender_idx is not None and T["l"][i] not in lender_idx:
            continue
        k = key(T, i, d)
        r = g.setdefault(k, {"n": [0, 0, 0, 0], "apps": {}})
        st = T["s"][i]
        if want_do or per_lender:
            r["n"][st] += 1
        else:
            # One overall status per application: the best of its lenders' responses.
            app = T["p"][i]
            r["apps"][app] = min(r["apps"].get(app, 3), st)
    for r in g.values():
        if r["apps"]:
            for st in r["apps"].values():
                r["n"][st] += 1
    show = sorted(ask.statuses) if ask.statuses else [0, 1, 2, 3]
    what = "DO" if want_do else "QEC"

    def cols(r):
        tot = sum(r["n"])
        out = {f"{what}": tot}
        for s in show:
            out[f"{STATUS_NAMES[s]} {what}"] = r["n"][s]
            out[f"{STATUS_NAMES[s]} %"] = round(100.0 * r["n"][s] / tot) if tot else None
        return out
    if not g:
        g[0 if not dim else None] = {"n": [0, 0, 0, 0], "apps": {}}
    rows = _table(g, cols, name, label, ask, dim)
    if rows and dim == "lender" and not want_do and rows[-1].get(label) == "Total":
        rows.pop()       # one application goes to several lenders: lenders' QEC never add up
    if rows and rows[-1].get(label) == "Total":
        t = rows[-1]
        for s in show:
            t[f"{STATUS_NAMES[s]} %"] = round(100.0 * t[f"{STATUS_NAMES[s]} {what}"] / t[what]) if t[what] else None
    return rows, what, per_lender


def _outcome(snap, ask, p):
    """Per lender: sent, approved, needs statement, rejected, statements, disbursed."""
    lo, hi, start = _range(snap, p)
    others = [d for d in ask.dims if d not in ("lender", "trend")]
    dim = others[0] if others else None
    key, name, label = _bucket_fn(dim, snap, start, p)
    keep = _keep(snap, ask, with_lender=False)
    codes = snap["lender_codes"]
    use = [i for i, c in enumerate(codes) if ask.lenders is None or c in ask.lenders]
    steps = snap["steps"]
    bit = {s: 1 << i for i, s in enumerate(steps)}
    T = snap["apps"]
    g = {}
    for i, d in enumerate(T["d"]):
        if not (lo <= d <= hi) or not keep(T, i):
            continue
        k = key(T, i, d)
        for li in use:
            b = T["l"][i][li]
            if not b:
                continue
            r = g.setdefault((k, codes[li]), {s: 0 for s in steps} | {"amount": 0.0})
            for s in steps:
                if b & bit[s]:
                    r[s] += 1
            if b & bit["disbursed"]:
                r["amount"] += T["a"][i][li]
    rows = []
    for (k, code), r in g.items():
        row = {**({label: name(k)} if dim else {}), "Lender": code, "Sent": r["sent"], "Approved": r["approved"],
               "Approval %": round(100.0 * r["approved"] / r["sent"]) if r["sent"] else None,
               "Needs bank statement": r["needs_statement"], "Statement submitted": r["statement_submitted"],
               "Rejected": r["rejected"], "Disbursed": r["disbursed"],
               "Disbursed % of approved": round(100.0 * r["disbursed"] / r["approved"]) if r["approved"] else None,
               "Disbursed amount (₹)": round(r["amount"])}
        if code == "FNDC":
            row["Statement submitted"] = None       # FNDC has no bank-statement step
        rows.append(row)
    rows.sort(key=lambda r: ((r.get(label) or "") if dim in ("day", "month") else "", -r["Sent"]))
    return rows


# ── the answer ──────────────────────────────────────────────────────────
def _names(snap) -> dict:
    return {"cities": snap["cities"], "hospitals": [h[0] for h in snap["hospitals"]], "bds": snap["bds"]}


def _scope(ask, snap) -> str:
    parts = []
    for attr, label, names in (("cities", "", snap["cities"]), ("hospitals", "", [h[0] for h in snap["hospitals"]]),
                               ("bds", "BD ", snap["bds"])):
        idx = getattr(ask, attr)
        if attr == "hospitals" and idx is not None and ask.cities is not None:
            idx = {h for h in idx if snap["hospitals"][h][1] in ask.cities}    # only those in the city asked
        if idx is not None:
            parts.append(label + idl._names_text(idx, names, ""))
    if ask.lenders:
        parts.append(", ".join(sorted(ask.lenders)))
    return "; ".join(parts)


def _fmt(v) -> str:
    if v is None:
        return "—"
    if isinstance(v, float):
        v = round(v)
    return f"{v:,}"


def _summary(rows, label=None) -> str:
    """The total when there is one; otherwise the top row (top N, per lender)."""
    if not rows:
        return "No records for these dates and filters."
    t = rows[-1]
    keys = [k for k in t if not isinstance(t[k], str)]
    if len(rows) == 1 or (label and t.get(label) == "Total"):
        return ("Total: " if len(rows) > 1 else "") + "; ".join(f"{k}: {_fmt(t[k])}" for k in keys[:6]) + "."
    key = label or "Lender"
    first = rows[0]
    shown = [k for k in first if k != key and not isinstance(first[k], str)][:3]
    return (f"{len(rows)} rows. Highest: {first.get(key)} ("
            + "; ".join(f"{k}: {_fmt(first[k])}" for k in shown) + ").")


def _chart(rows, ask, label):
    if not rows or not label or len(rows) < 2:
        return {"type": "cards"} if rows and len(rows) == 1 else {"type": "table"}
    num = [k for k in rows[0] if k != label and isinstance(rows[0][k], (int, float))]
    if not num:
        return {"type": "table"}
    if label in ("Date", "Month"):
        return {"type": "line", "x": label, "y": num[:2]}
    if len(num) > 3:
        return {"type": "table"}
    return {"type": "hbar" if label in ("Hospital", "BD") else "bar", "x": label, "y": num[:1], "sort": "desc"}


def try_answer(question: str, role: str, today: dt.date = None):
    """The instant answer to a question, or None (the AI answers it). Never
    raises: a missing snapshot or an odd question just falls through."""
    if not flags.enabled(FLAG, role):
        return None
    try:
        return _answer(question, today)
    except HTTPException as e:
        print(f"[ANSWERS] data unavailable ({e.detail}); the AI answers instead.")
    except Exception as e:
        print(f"[ANSWERS][WARNING] {type(e).__name__}: {str(e)[:200]}; the AI answers instead.")
    return None


def _answer(question: str, today):
    low = (question or "").lower()
    # Which data: lender outcome words, else RAG words, else City performance.
    pre = re.sub(r"\bbank\s+statements?\b", " statement ", low)
    toks = set(idl._tokens(pre))
    if toks & set(W_OUTCOME):
        slug = OUTCOME
    elif toks & (W_RAG | set(W_STATUS)):
        slug = RAG
    else:
        slug = CITY
    snap = explore.snapshot_data(slug)
    names = _names(snap) if slug != OUTCOME else _names(snap)
    got = read(question, names, today)
    if got is None:
        return None
    ask, p = got
    if p.start < dt.date.fromisoformat(snap["start"]):
        return None                     # before this data starts: the AI answers from the database
    dims = [d for d in ask.dims if d != "trend"] + (["trend"] if "trend" in ask.dims else [])
    ask.dims = dims
    label = None
    if slug == OUTCOME:
        rows = _outcome(snap, ask, p)
        what = ("Lender outcome (sent, approved, bank statement, disbursed per lender; "
                "applications created in these dates, followed to today)")
        source = "the PF lender outcome data"
        dash = None
        label = "Lender"
    elif slug == RAG:
        # Only what the snapshot counts exactly: QEC or DO counts, per lender
        # (or DO overall). Amounts, ATS, settlements, unique and the overall
        # QEC colour (the card counts applications with no lender row as
        # Others; the snapshot has none of them) go to the AI.
        per_lender = "lender" in ask.dims or ask.lenders is not None
        if (ask.target or ask.outcome or ask.unique or set(ask.metrics) - {"qec", "do"}
                or ("do" not in ask.metrics and not per_lender)):
            return None
        rows, what_m, per_lender = _rag(snap, ask, p)
        what = (f"{what_m} by each lender’s Green / Amber / Red response" if per_lender else
                f"{what_m} by Green / Amber / Red response" if what_m == "DO" else
                "QEC by overall response (the best of its lenders' responses; applications with a lender response)")
        source = "the Lender RAG funnel data"
        dash = RAG
        label = {"lender": "Lender", "city": "City", "hospital": "Hospital", "bd": "BD"}.get(ask.dims[0]) if ask.dims else None
    elif ask.target:
        rows = _tva(snap, ask, p)
        if rows is None:
            return None
        what = "Target vs achievement (monthly target pro-rated by working days; QEC = unique borrowers, as on City performance)"
        source = "the City performance data"
        dash = CITY
        label = {"city": "City", "hospital": "Hospital", "bd": "BD"}.get(ask.dims[0]) if ask.dims else None
    else:
        rows = _city_metrics(snap, ask, p)
        if rows is None:
            return None
        parts = {"qec": "QEC", "do": "DO", "amount": "DO amount", "ats": "ATS", "settle": "settlements"}
        what = ", ".join(parts[m] for m in (ask.metrics or ["qec", "do", "amount", "settle"]))
        what = ("Unique " if ask.unique else "") + what
        source = "the City performance data"
        dash = CITY
        dim = ask.dims[0] if ask.dims else None
        label = {"city": "City", "hospital": "Hospital", "bd": "BD", "lender": "Lender", "day": "Date",
                 "month": "Month"}.get(dim)
        if dim == "trend":
            label = "Date" if (p.end - p.start).days <= 62 else "Month"
    scope = _scope(ask, snap)
    built = snap.get("built_at")
    when = ""
    if built:
        try:
            b = dt.datetime.fromisoformat(built).astimezone(periods.IST)
            when = f", refreshed {b:%d %b %H:%M} IST"
        except ValueError:
            pass
    text = (f"**{what}**, {p.label}{(' · ' + scope) if scope else ''}.\n\n{_summary(rows, label)}\n\n"
            f"From {source}{when}; no AI was used.")
    if p.default:
        text += " No dates were given, so this is this month to date."
    out = {"text": text, "rows": rows, "chart": _chart(rows, ask, label), "slug": slug,
           "data_as_of": snap.get("data_as_of")}
    if dash and explore.DASHBOARDS.get(dash):
        out["dashboard"] = {"slug": dash, "title": explore.DASHBOARDS[dash]["title"], "url": f"/explore/{dash}"}
    return out
