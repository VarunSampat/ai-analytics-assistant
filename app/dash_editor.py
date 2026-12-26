"""
The chat's dashboard editor (flag DASHBOARD_EDITS): "add DO ÷ QEC as a %
column to GTM City Wise", "hide TvA% on Weekly Review BDs", "rename QEC A to
QEC achieved", "add a column with the RT1 approvals per hospital" (admins).

  1. looks_like_edit(): a cheap word check, so ordinary questions never pay
     for this step. On a dashboard's floating chat the page's slug comes with
     the question, and naming the dashboard is not needed.
  2. One model call with a fixed JSON shape (the dashboards the login can open
     and their columns, from app/dashboard_columns.json, and any change saved
     before) says whether it is an edit, which dashboard and what changes. Not
     an edit: the question goes on to the usual answer path.
  3. A column from the database (admins only) gets its SQL from the loan
     agent itself (its schema and business rules), checked and test-run by
     app/dash_edits.py.
  4. The change is stored as a proposal; the chat shows a card that opens the
     dashboard with the preview, where it is saved (or not).
A follow-up in the same chat ("also hide DO count") builds on a proposal that
was not saved yet.
"""
import json
import re
import threading
import time

from app import dash_edits, explore, flags, settings
from app.auth import is_admin
from app.llm import COMPLEX_MODEL

FLAG = dash_edits.FLAG

# A strong verb on a dashboard is a change by itself ("hide TvA"); a weak one
# also asks questions ("show DO for Mumbai"), so it needs a column word too.
_STRONG = re.compile(r"\b(hide|unhide|rename|re-name|reorder|remove|delete|drop|swap|undo|revert|restore)\b", re.I)
_VERBS = re.compile(r"\b(add|remove|delete|drop|hide|unhide|show|rename|re-name|reorder|move|change|convert|replace|"
                    r"make|put|include|exclude|swap|undo|revert|restore|edit|turn)\b", re.I)
_TARGETS = re.compile(r"\b(columns?|cols?|fields?|headings?|headers?|percent(age)?s?|ratios?|dashboards?|tables?|"
                      r"tabs?|absolute|charts?|graphs?|bars?|trends?|trendlines?|labels?|lines?|cumulative|"
                      r"running total|data points?|moving average)\b|%", re.I)
_PLACES = re.compile(r"\b(columns?|dashboards?|tabs?)\b", re.I)
PENDING_SECONDS = 1800          # a proposal not saved within this long is not built on


def looks_like_edit(question: str, dashboard: str = None) -> bool:
    """A change to a dashboard's table, as opposed to a question about the data.
    Without a dashboard open, the message must name a column, dashboard or tab."""
    q = question or ""
    if not _VERBS.search(q):
        return False
    if dashboard:
        return bool(_STRONG.search(q) or _TARGETS.search(q))
    return bool(_PLACES.search(q))


# ── what the model is told ──────────────────────────────────────────────
def pages_for(role: str) -> list:
    """[(slug, title)] of the dashboard pages a role can open, groups as "Group · Tab"."""
    out = []
    for item in explore.listing(role):
        for slug in item.get("members") or [item["slug"]]:
            d = explore.DASHBOARDS.get(slug)
            if not d:
                continue
            title = f"{item['title']} · {d.get('tab') or d['title']}" if item.get("members") else d["title"]
            out.append((slug, title))
    return out


def _named(question: str, pages: list) -> set:
    """Dashboards the question names (by its chat names or its tab title)."""
    q = " ".join((question or "").lower().split())
    hits = set()
    for slug, title in pages:
        names = list(explore.ALIASES.get(slug, ())) + [title.split(" · ")[-1].lower()]
        if any(len(n) > 3 and n in q for n in names):
            hits.add(slug)
    return hits


def catalogue_text(pages: list, detailed: set) -> str:
    lines = []
    for slug, title in pages:
        lines.append(f"- {slug}: {title}")
        if slug not in detailed:
            continue
        cols = [c for c in dash_edits.columns_of(slug) if not c.get("csv_only")]
        if cols:
            lines.append("  columns: " + "; ".join(
                f"{c['id']} = {c['label']}" + (f" ({c['csv']})" if c.get("csv") else "") + f" [{c['kind']}]" for c in cols))
        else:
            lines.append("  columns: depend on the data (not listed); only hide/rename what the user names")
        spec = dash_edits.current(slug)["spec"]
        added = spec.get("calc", []) + spec.get("data", [])
        if added:
            lines.append("  added before: " + "; ".join(f"{c['id']} = {c['label']}" + (f" = {c['expr']}" if c.get("expr") else " (from the database)") for c in added))
        if spec.get("hide"):
            lines.append("  hidden now: " + ", ".join(spec["hide"]))
        if spec.get("names"):
            lines.append("  renamed now: " + "; ".join(f"{k} -> {v}" for k, v in spec["names"].items()))
    return "\n".join(lines)


_RULES = """You change the tables of Acme Lending's Verified dashboards when a sales or admin user asks in the chat.

WHO IS ASKING: {who}

DECIDE
- is_edit: true when the message asks to change how a dashboard looks: its table (add, hide, show, rename, reorder or take out columns; show a number as a %; undo a change) or its charts (numbers on the bars and where, bars / line / area, a trendline, an average line, highest and lowest marked, a running total, how many bars and in what order, bars as a % of the total). A question about the data ("show DO for Mumbai", "what is QEC MTD", "why is DO low", "DO trend this month") is NOT an edit: is_edit false and everything else empty. Nor is a change to a chart in the chat's own answers ("make it a pie", "show it as bars" right after a data answer).
- dashboard: the slug of the dashboard to change. {current}If it is unclear which dashboard, is_edit true, dashboard "" and ask which one in reply.
- Use only the column ids listed for that dashboard (or ids of columns added before).

HOW TO CHANGE
- New worked-out column: add with formula. Formula: {{id}} for a column, numbers, + - * / and ( ), pct(a, b) = 100 * a / b, share(a) = a as a % of the table's total. Examples: pct({{do}}, {{qec}}) "DO / QEC %"; share({{amt}}) "Share of DO amount %"; {{amt}} / {{do}} "Amount per DO".
- "Show X as %" / absolute to percentage: add a pct column (share(x) for share of total, or pct(x, y) of another column) right after X (after = X's id). Hide X too only if the user wants it replaced ("instead of", "change X to %").
- kind: n = count, ₹ = rupee amount, pct = percentage, dec = ratio with decimals.
- Take a column out: hide it (a dashboard's own columns can only be hidden). Use remove only for columns added before (ids starting calc: or data:).
- Rename: rename with the new heading. Show again: show.
- Order: order = the full list of column ids in the new order, only when the user asks to move columns; else [].
- after: the column id the new column goes after ("" = at the end).
- Data the dashboard does not have (e.g. RT1 approvals, bank statements, insurance, a field not listed): {data_rule}
- Charts: every dashboard has two. The bar chart shows the measure picked in the tiles by the table's rows (top 15, highest first, its number at the end of each bar). The trend chart shows that measure over time: daily bars for up to two months of dates, else a monthly line. In charts, "" = no change; set only what the user asks for:
  trend_labels "on" (numbers above each point / bar), "inside" (inside the bars), "off"; trend_type "bar", "line", "area"; trend_trendline "linear" (a straight trend), "moving" (moving average: 7 days, or 3 months), "none"; trend_average "on"/"off" (a dashed average line); trend_minmax "on"/"off" (mark the highest and lowest); trend_cumulative "on"/"off" (a running total); trend_smooth "on"/"off" (a curved line).
  bar_labels "on" (at the end of each bar), "inside", "off"; bar_top "5", "10", "15", "20", "25" or "50" (how many bars; the nearest one when another number is asked); bar_order "high" (highest first) or "low" (lowest first); bar_average "on"/"off"; bar_share "on" (each bar as a % of the total) / "off".
  Which measure the charts show is picked by clicking a tile, not changed here. Anyone can also change these with the ⚙ Chart button on each chart.
- Undo / go back: an admin uses the dashboard's Changes button (history); reply saying so, is_edit true, no other changes.
- Anything else about a dashboard that is not listed here (colours, a new chart, a different measure on a chart, filters, a chart's size): is_edit true, no changes, and reply plainly that it can't be changed from the chat yet. Never say a change was made when it was not.

REPLY
- reply: one or two short plain sentences for a sales user: what the preview will show, and that it is saved only when they press Save there. Never say it is saved already. Name columns by their headings, not ids.
- summary: under 90 characters, e.g. "Added DO / QEC %; hid DO count".
"""

_WHO_ADMIN = ("an ADMIN. After they press Save in the preview, the change becomes the dashboard's standard for "
              "everyone (every version is kept and can be restored).")
_WHO_USER = ("a sales user (not an admin). After they press Save in the preview, the change becomes their own "
             "My view; the standard dashboard stays as it is.")
_DATA_ADMIN = ("add with data_description (exactly what to add up or count per record, with the business rule, "
               "e.g. 'count of applications whose RT1 webhook came back approved, dated by the webhook day') and "
               "data_agg: sum (add up an amount), count (count records) or distinct (unique borrowers, "
               "applications...). formula stays \"\". Only when no listed column can give it.")
_DATA_USER = ("you cannot add it: only an admin can add columns from the database. Say so in reply (they can ask "
              "an admin); make any other change asked.")

# The model's chart fields: name -> the words it may use ("" = no change).
_ON_OFF = ("on", "off")
_CHART_CHOICES = {
    "trend_labels": ("on", "inside", "off"), "trend_type": ("bar", "line", "area"),
    "trend_trendline": ("linear", "moving", "none"), "trend_average": _ON_OFF, "trend_minmax": _ON_OFF,
    "trend_cumulative": _ON_OFF, "trend_smooth": _ON_OFF,
    "bar_labels": ("on", "inside", "off"), "bar_top": ("5", "10", "15", "20", "25", "50"),
    "bar_order": ("high", "low"), "bar_average": _ON_OFF, "bar_share": _ON_OFF,
}


def _chart_delta(ch: dict) -> dict:
    """The model's chart fields -> spec charts ({"trend": {...}, "bar": {...}})."""
    out = {}
    for key, choices in _CHART_CHOICES.items():
        word = (ch or {}).get(key) or ""
        if word not in choices:
            continue
        chart, setting = key.split("_", 1)
        value = {"on": True, "off": False}.get(word, word)
        if setting == "top":
            value = int(word)
        out.setdefault(chart, {})[setting] = value
    return out


_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "is_edit": {"type": "boolean"},
        "dashboard": {"type": "string"},
        "reply": {"type": "string"},
        "summary": {"type": "string"},
        "hide": {"type": "array", "items": {"type": "string"}},
        "show": {"type": "array", "items": {"type": "string"}},
        "remove": {"type": "array", "items": {"type": "string"}},
        "rename": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                              "properties": {"id": {"type": "string"}, "label": {"type": "string"}},
                                              "required": ["id", "label"]}},
        "add": {"type": "array", "items": {"type": "object", "additionalProperties": False, "properties": {
            "label": {"type": "string"}, "kind": {"type": "string", "enum": list(dash_edits.KINDS)},
            "after": {"type": "string"}, "formula": {"type": "string"},
            "data_description": {"type": "string"},
            "data_agg": {"type": "string", "enum": ["", "sum", "count", "distinct"]}},
            "required": ["label", "kind", "after", "formula", "data_description", "data_agg"]}},
        "order": {"type": "array", "items": {"type": "string"}},
        "charts": {"type": "object", "additionalProperties": False,
                   "properties": {k: {"type": "string", "enum": ["", *v]} for k, v in _CHART_CHOICES.items()},
                   "required": list(_CHART_CHOICES)},
    },
    "required": ["is_edit", "dashboard", "reply", "summary", "hide", "show", "remove", "rename", "add", "order", "charts"],
}


def _ask_model(question: str, instructions: str) -> dict:
    from openai import OpenAI
    resp = OpenAI(timeout=60.0, max_retries=1).responses.create(
        model=settings.get("models.complex", COMPLEX_MODEL),
        instructions=instructions,
        input=question[:2000],
        text={"format": {"type": "json_schema", "name": "dashboard_edit", "schema": _SCHEMA, "strict": True}},
    )
    return json.loads(resp.output_text)


# ── SQL for a column from the database: the loan agent writes it ────────
def write_data_sql(slug: str, description: str, agg: str) -> str:
    """The loan agent's SELECT for a data column (its schema and business rules
    apply), at the grain the dashboard adds up. Raises ValueError."""
    from app import agent as loan
    from app.prompt import _retrieve_context
    start = explore.snapshot_data(explore.data_slug(slug))["start"]
    measure = ("value (the amount to add up)" if agg == "sum"
               else "item (the id to count once, e.g. the application id; never a mobile number)" if agg == "distinct"
               else "value (how many records in that group)")
    question = (
        f"Write and run ONE PostgreSQL SELECT that feeds a dashboard column: {description}. "
        f"Return one row per day x hospital x BD (x lender when the measure belongs to one lender, such as a "
        f"disbursal or a lender's response){'' if agg != 'distinct' else ' x item'} with EXACTLY these columns: "
        f"day (the IST date the record counts on), provider_id (provider_site.id), bd_id (the BD's "
        f"staff_user.id, the assigned BD as on the other dashboards), lender (the lender code in "
        f"upper case; leave this column out when the measure has no lender), {measure}. "
        f"Only records from {start} onwards. No LIMIT, no ORDER BY. Apply the usual business rules for this measure "
        f"(medical loan base conditions, validity).")
    capture = {"rows": None, "sql": None, "clarify": None, "chart": None, "capped": False, "queries": 0}
    token = loan._capture_var.set(capture)
    try:
        sess = {"lock": threading.Lock(), "history": [], "summary": ""}
        loan._run_agent(loan.agent_complex, question, context=_retrieve_context(sess, question),
                        model=loan._tier_model(loan.agent_complex))
    finally:
        loan._capture_var.reset(token)
    if not capture.get("sql"):
        raise ValueError("no working query could be written for it")
    return capture["sql"].strip().rstrip(";").strip()


# ── the edit ────────────────────────────────────────────────────────────
def _delta_from(out: dict, slug: str, spec_now: dict, admin: bool, data_sql) -> tuple:
    """The model's answer -> an edit delta for app/dash_edits.py, and notes."""
    known = dash_edits.known_ids(slug, spec_now)
    keep = lambda ids: [i for i in ids if i in known]          # noqa: E731
    delta = {"hide": keep(out["hide"]), "show": keep(out["show"]), "remove": keep(out["remove"]),
             "names": {r["id"]: r["label"] for r in out["rename"] if r["id"] in known and r["label"].strip()},
             "calc": [], "data": []}
    notes = []
    order = keep(out["order"]) or list(spec_now.get("order") or dash_edits.default_order(slug, spec_now))
    for a in out["add"]:
        if a["formula"].strip():
            col = {"id": dash_edits.new_id("calc"), "label": a["label"], "expr": a["formula"].strip(), "kind": a["kind"]}
            delta["calc"].append(col)
        elif a["data_description"].strip():
            if not admin:
                notes.append(f"“{a['label']}” needs data from the database, which only an admin can add.")
                continue
            agg = a["data_agg"] or "sum"
            sql = data_sql(slug, a["data_description"], agg)
            col = {"id": dash_edits.new_id("data"), "label": a["label"], "kind": a["kind"],
                   "agg": "sum" if agg == "count" else agg, "sql": sql}
            delta["data"].append(col)
        else:
            continue
        order = dash_edits.place(order, col["id"], a["after"] if a["after"] in known else None)
    if delta["calc"] or delta["data"] or out["order"]:
        delta["order"] = order
    delta["charts"] = _chart_delta(out.get("charts"))
    return {k: v for k, v in delta.items() if v}, notes


def merge_delta(a: dict, b: dict) -> dict:
    """Two deltas one after the other (a follow-up on a change not saved yet)."""
    out = dash_edits.merge(a, b)
    show = (set(a.get("show", [])) - set(b.get("hide", []))) | set(b.get("show", []))
    remove = set(a.get("remove", [])) | set(b.get("remove", []))
    if show:
        out["show"] = sorted(show)
    if remove:
        out["remove"] = sorted(remove)
    return out


def change_lines(slug: str, delta: dict, spec_now: dict) -> list:
    """What the change does, in words for the chat card."""
    label = {c["id"]: c["label"] for c in dash_edits.columns_of(slug)}
    label.update({c["id"]: c["label"] for c in spec_now.get("calc", []) + spec_now.get("data", [])})
    label.update({c["id"]: c["label"] for c in delta.get("calc", []) + delta.get("data", [])})
    name = lambda i: label.get(i, i)                              # noqa: E731
    pretty = lambda e: re.sub(r"\{([^{}]+)\}", lambda m: name(m.group(1)), e)  # noqa: E731
    out = [f"New column: {c['label']} = {pretty(c['expr'])}" for c in delta.get("calc", [])]
    out += [f"New column from the database: {c['label']}" for c in delta.get("data", [])]
    if delta.get("hide"):
        out.append("Hidden: " + ", ".join(name(i) for i in delta["hide"]))
    if delta.get("show"):
        out.append("Shown again: " + ", ".join(name(i) for i in delta["show"]))
    if delta.get("remove"):
        out.append("Taken out: " + ", ".join(name(i) for i in delta["remove"]))
    out += [f"Renamed: {name(k)} → {v}" for k, v in delta.get("names", {}).items()]
    if delta.get("order") and not (delta.get("calc") or delta.get("data")):
        out.append("Columns reordered")
    out += dash_edits.chart_lines(delta.get("charts"))
    return out


def clean_view(view) -> dict:
    """The user's own view on screen (a My view, or columns changed on the
    page), as the page reports it: {"calc": [{id, label, expr}], "hide": [ids],
    "names": {id: heading}}. Only used to tell the model what is on screen."""
    if not isinstance(view, dict):
        return {}
    ok = lambda i: isinstance(i, str) and bool(dash_edits._ID.match(i))         # noqa: E731
    one_line = lambda v, n: " ".join(str(v or "").split())[:n]                 # noqa: E731
    calc = [{"id": c["id"], "label": one_line(c.get("label"), dash_edits.MAX_LABEL), "expr": str(c.get("expr") or "")[:dash_edits.MAX_EXPR]}
            for c in (view.get("calc") if isinstance(view.get("calc"), list) else [])[:dash_edits.MAX_CALC]
            if isinstance(c, dict) and ok(c.get("id")) and c["id"].startswith("calc:")]
    hide = [i for i in (view.get("hide") if isinstance(view.get("hide"), list) else [])[:100] if ok(i)]
    names = {k: one_line(v, dash_edits.MAX_LABEL) for k, v in list((view.get("names") if isinstance(view.get("names"), dict) else {}).items())[:100]
             if ok(k) and isinstance(v, str) and v.strip()}
    return {k: v for k, v in {"calc": calc, "hide": hide, "names": names}.items() if v}


def edit(question: str, caller: dict, sess: dict, dashboard: str = None, view: dict = None,
         data_sql=write_data_sql, ask=_ask_model):
    """The chat's answer to a dashboard edit request, or None when it is not
    one (the usual answer path takes it). view: the user's own columns on
    that dashboard's page now (clean_view), which a change adds to."""
    role, admin = caller.get("role"), is_admin(caller)
    pages = pages_for(role)
    slugs = {s for s, _ in pages}
    if dashboard not in slugs:
        dashboard = None
    # An admin's change is for everyone: their own view on screen plays no part.
    view = clean_view(view) if dashboard and not admin else {}
    detailed = ({dashboard} if dashboard else set()) | _named(question, pages)
    with sess["lock"]:
        pending = sess.get("dash_edit")
    if pending and (time.time() - pending["at"] > PENDING_SECONDS or dash_edits.is_closed(pending["id"])):
        pending = None
    if pending:
        detailed.add(pending["slug"])
    if not detailed:
        detailed = slugs
    current_line = (f"The user is on the dashboard {dashboard} now: use it unless they name another. "
                    if dashboard else "")
    if pending:
        added = pending["delta"].get("calc", []) + pending["delta"].get("data", [])
        current_line += (f"Their last change to {pending['slug']} (\"{pending['summary']}\") is not saved yet; a "
                         f"follow-up like \"also hide X\" adds to it on that dashboard"
                         + (f" (its new columns: {'; '.join(c['id'] + ' = ' + c['label'] for c in added)})" if added else "")
                         + ". ")
    if view:
        bits = []
        if view.get("calc"):
            bits.append("its own columns: " + "; ".join(f"{c['id']} = {c['label']} = {c['expr']}" for c in view["calc"]))
        if view.get("hide"):
            bits.append("hidden in it: " + ", ".join(view["hide"]))
        if view.get("names"):
            bits.append("renamed in it: " + "; ".join(f"{k} -> {v}" for k, v in view["names"].items()))
        current_line += (f"On screen is the user's own view of {dashboard} ({'; '.join(bits)}); a change adds to it. "
                         "Its own columns can be hidden, renamed or used in a formula like the others. ")
    instructions = (_RULES.format(who=_WHO_ADMIN if admin else _WHO_USER, current=current_line,
                                  data_rule=_DATA_ADMIN if admin else _DATA_USER)
                    + "\n\nDASHBOARDS (slug: title; columns as id = heading [kind]):\n" + catalogue_text(pages, detailed))
    out = ask(question, instructions)
    if not out.get("is_edit"):
        return None
    slug = out.get("dashboard") if out.get("dashboard") in slugs else None
    title = dict(pages).get(slug)
    base = {"mode": "Dashboard edit", "model": settings.get("models.complex", COMPLEX_MODEL), "generated_sql": None,
            "raw_data": None, "_trace": {"path": "dashboard edit", "tables": [slug] if slug else []}}
    if not slug:
        return {**base, "ai_response": out.get("reply") or "Which dashboard should I change? Name it, or ask in the chat on that dashboard."}
    now = dash_edits.current(slug)
    spec_now = now["spec"]
    build_on = pending if pending and pending["slug"] == slug and pending["base_version"] == now["version"] else None
    # A follow-up sees the columns of the change not saved yet as well, and
    # the user's own columns on screen (theirs only: never in a change for everyone).
    spec_view = dash_edits.merge(spec_now, build_on["delta"]) if build_on else spec_now
    own = [{**c, "kind": "n"} for c in view.get("calc", [])] if slug == dashboard else []
    if own:
        spec_view = dash_edits.merge(spec_view, {"calc": [c for c in own if c["id"] not in dash_edits.known_ids(slug, spec_view)]})
    try:
        delta, notes = _delta_from(out, slug, spec_view, admin, data_sql)
    except ValueError as e:
        return {**base, "ai_response": f"I couldn't add that column from the database: {e}."}
    reply = " ".join([out.get("reply") or ""] + notes).strip()
    if not delta:
        return {**base, "ai_response": reply or "There is nothing to change on that dashboard for this."}
    if build_on:
        delta = merge_delta(build_on["delta"], delta)
        parts = f"{build_on['summary']}; {out.get('summary') or ''}".split("; ")
        summary = "; ".join(dict.fromkeys(p.strip() for p in parts if p.strip()))      # the same request twice: said once
    else:
        summary = out.get("summary") or "Changed the columns"
    try:
        p = dash_edits.propose(slug, caller, delta, summary, own_ids=[c["id"] for c in own])
    except ValueError as e:
        return {**base, "ai_response": f"I couldn't make that change: {e}. Try saying it another way."}
    with sess["lock"]:
        sess["dash_edit"] = {"id": p["id"], "slug": slug, "summary": p["summary"], "delta": p["delta"],
                             "base_version": p["base_version"], "at": time.time()}
    card = {"id": p["id"], "slug": slug, "title": title, "url": f"/explore/{slug}?edit={p['id']}",
            "summary": p["summary"], "for_everyone": admin, "changes": change_lines(slug, p["delta"], spec_view)}
    if admin and p["delta"].get("data"):
        card["data"] = [{"label": c["label"], "sql": c["sql"], **p["stats"].get(c["id"], {})} for c in p["delta"]["data"]]
    return {**base, "ai_response": reply, "dashboard_edit": card}
