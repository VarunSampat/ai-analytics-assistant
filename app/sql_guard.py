"""Validation of model-written SQL before it reaches Metabase.

Two passes. The text checks (unchanged from the Django version) refuse
writes, stacked statements, comments, odd quoting, system catalogs and the
blocked column names. The structural checks parse the query with sqlglot
and refuse what text matching cannot see: tables reached through a comma
join or a subquery, SELECT * / t.* over a real table, whole-row references
such as row_to_json(b), functions that run SQL or read the server
(query_to_xml, table_to_xml, dblink, set_config...), and any column of a
real table that is not in the agent's schema (TABLE_COLUMNS).
"""
import json
import re

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import traverse_scope

from app.catalog import EXTRA_COLUMNS, SCHEMA_JSON_PATH, TABLE_COLUMNS, TABLE_WHITELIST

# ======================================================================
#  SQL SECURITY VALIDATION
# ----------------------------------------------------------------------
#  Defense-in-depth at the TOOL layer. The prompt is advisory and an LLM can be
#  talked around it; this is enforced in code and cannot be prompted away.
#
#  IMPORTANT: this is Layer 2. The strongest protection is Layer 1 — a READ-ONLY
#  database user in Metabase that only has access to the whitelisted tables and
#  NOT to sensitive columns. If the DB physically cannot return PII, no prompt
#  trick matters. Set that up in your DB/Metabase config; this code cannot.
# ======================================================================

# Columns that must NEVER be returned, even if a query asks for them.
_BLOCKED_COLUMNS = {
    "pan_number", "aadhar_number", "aadhar_code", "password", "session_id",
}

# Tokens/patterns that indicate an attempt to do more than a single safe read.
# NOTE: UNION / UNION ALL is intentionally NOT forbidden — it's needed for
# structured multi-metric results (target-vs-achievement). UNION is only an
# exfiltration risk if it can reach other tables/columns; that risk is already
# covered because (a) every referenced table must be in TABLE_WHITELIST and
# (b) blocked PII columns are rejected regardless. So a UNION can only combine
# rows from allowed tables/columns — safe.
_FORBIDDEN_PATTERNS = [
    r";\s*\S",                       # a second statement after a semicolon
    r"--",                           # SQL line comment (can smuggle payloads)
    r"/\*",                          # SQL block comment
    r"\binto\s+outfile\b", r"\binto\s+dumpfile\b",
    r"\b(insert|update|delete|drop|alter|create|truncate|grant|revoke|copy|merge|call|do)\b",
    # Postgres's own tables, views and functions (pg_user, pg_shadow, pg_sleep,
    # pg_read_file...). Named after a comma ("FROM a, pg_user") a table skips
    # the FROM/JOIN name check below, so every pg_ name is refused here.
    r"\bpg_[a-z0-9_]*", r"\binformation_schema\b",
]

# NOTE: the validator's allowed-table set is derived from TABLE_WHITELIST at call
# time (see _validate_sql) so there is a SINGLE source of truth. Add a table to
# TABLE_WHITELIST and both the schema AND this security check pick it up — no
# separate list to keep in sync.


# Quoted text is data ('DO Count', 'Call') or a name ("Unique DO"), never a
# command, so the command and table checks read the SQL with it blanked out.
# Without this, users' everyday "DO" (disbursal) in a label rejected the whole
# query as the DO command. Blanking is only safe for quoting a plain scan can
# follow, so the other styles are refused outright: E'...' and U&'...' (a
# backslash or escape can end the string somewhere else) and $$...$$ dollar
# quotes. Plain '...' assumes standard_conforming_strings, Postgres's default.
_SQL_STRING_RE = re.compile(r"'(?:[^']|'')*'")
_SQL_QUOTED_NAME_RE = re.compile(r'"(?:[^"]|"")*"')
_SQL_ODD_QUOTING_RE = re.compile(r"(?<![a-z0-9_$])(?:e|u&|b|x)''|\$[a-z0-9_]*\$")


def _sql_code_only(low: str):
    """(the SQL with every string as '' and every quoted name as "q", None),
    or (None, reason) when its quoting cannot be followed safely."""
    code = _SQL_STRING_RE.sub("''", low)
    if _SQL_ODD_QUOTING_RE.search(code):
        return None, "Query rejected: E'...', U&'...' and $$...$$ quoting are not allowed."
    if "'" in code.replace("''", ""):
        return None, "Query rejected: it has an unclosed quote."
    code = _SQL_QUOTED_NAME_RE.sub('"q"', code)
    if '"' in code.replace('"q"', ""):
        return None, "Query rejected: it has an unclosed quote."
    return code, None


def _validate_sql(sql: str):
    """Return None if the query is a safe single read, else an error string.
    Enforced in code — not overridable by any prompt or user instruction.
    """
    low = " " + sql.lower() + " "
    # Commands and tables are checked on the SQL outside quotes; blocked
    # columns (3) are still checked on the full text, quotes included.
    code, problem = _sql_code_only(low)
    if problem:
        return problem
    stripped = code.strip()

    # 1. Must be a read: a plain SELECT or a WITH ... SELECT (CTE). Both are safe reads.
    if not (stripped.startswith("select") or stripped.startswith("with")):
        return "Only SELECT (or WITH ... SELECT) queries are permitted."

    # 2. No forbidden statements/patterns (write ops, stacked queries, comments, UNION, system tables).
    for pat in _FORBIDDEN_PATTERNS:
        if re.search(pat, code):
            return "Query rejected: only a single, comment-free SELECT over the allowed tables is permitted."

    # 3. No blocked PII columns anywhere in the text.
    for col in _BLOCKED_COLUMNS:
        if re.search(r"\b" + re.escape(col) + r"\b", low):
            return "Query rejected: it references a restricted column that cannot be returned."

    # 4. Every referenced base table (after FROM / JOIN) must be in the whitelist.
    #    Derived from TABLE_WHITELIST (single source of truth), lowercased.
    #    CTE names (defined via "<name> AS (") are NOT real tables — collect and
    #    exclude them, or a valid WITH query would be wrongly rejected.
    allowed_tables = {t.lower() for t in TABLE_WHITELIST}
    cte_names = set(re.findall(r"(?:with|,)\s*([a-zA-Z_][a-zA-Z0-9_]*)\s+as\s*\(", code))
    # LATERAL is a join keyword, not a table. Drop it before extracting names, or
    # "LEFT JOIN LATERAL (SELECT ...)" is read as a table called 'lateral' and the
    # query is wrongly rejected. Dropping the keyword (rather than skipping the
    # name) keeps "JOIN LATERAL some_table" checked: it becomes "JOIN some_table".
    low_tables = re.sub(r"\blateral\s+", " ", code)
    # A table named in double quotes ("x") would slip past the name check below.
    if re.search(r'\b(?:from|join)\s+"', low_tables):
        return "Query rejected: table names cannot be written in double quotes."
    referenced = re.findall(r"\b(?:from|join)\s+([a-zA-Z_][a-zA-Z0-9_]*)", low_tables)
    for tbl in referenced:
        if tbl in cte_names:
            continue  # reference to a CTE defined in this query, not a base table
        if tbl not in allowed_tables:
            return (f"Query rejected: table '{tbl}' is not accessible. "
                    f"Only the documented loan-management tables may be queried.")

    # 5. The structure: tables anywhere in the query, stars, whole rows,
    #    functions and every column, read from a real parse of the SQL.
    return _structure_problem(sql)


# ======================================================================
#  STRUCTURAL CHECKS (sqlglot)
# ----------------------------------------------------------------------
#  Still Layer 2: a read-only Metabase database user with column-level grants
#  (Layer 1) is what makes PII physically unreachable. These checks make the
#  code enforce the same tables and columns the agent's prompt shows it.
# ======================================================================

# Columns the prompt's own skeletons use that are not in TABLE_COLUMNS: the
# attachment rule matches a cross-sell to a borrower by mobile or email.
PROMPT_COLUMNS = {"client_profile": ["email"]}

# Set-returning functions allowed directly in FROM.
_FROM_FUNCTIONS = {"generate_series", "unnest"}

# Functions that run SQL given as text, read files or the server, reach other
# databases, change settings, or turn a whole row into one value.
_DENIED_FUNCTION_RE = re.compile(
    r"^(pg_|lo_|dblink|query_to_|table_to_|schema_to_|database_to_|cursor_to_|xml"
    r"|set_config$|current_setting$|txid_|inet_|has_\w*privilege$|version$"
    r"|row_to_json$|to_json$|to_jsonb$|json_populate|jsonb_populate|hstore$)")


def _real_columns() -> dict:
    """{table: [every column]} of the whitelisted tables, from schema.json
    plus EXTRA_COLUMNS. Used to resolve unqualified names and expand stars
    the way Postgres would, so hidden columns cannot slip through."""
    wanted = {t.lower() for t in TABLE_WHITELIST}
    real = {t: {} for t in wanted}
    try:
        with open(SCHEMA_JSON_PATH, encoding="utf-8") as f:
            meta = json.load(f)
        for table in meta.get("tables", []):
            name = (table.get("name") or "").lower()
            if name in wanted:
                for field in table.get("fields", []):
                    real[name][field["name"].lower()] = "text"
    except Exception as e:      # the schema text already warns about a missing file
        print(f"[SQL_GUARD][WARNING] schema.json unreadable ({e}); only listed columns are known.")
    for name in wanted:
        for col in TABLE_COLUMNS.get(name, []):
            real[name].setdefault(col.lower(), "text")
        for col, _type in EXTRA_COLUMNS.get(name, []):
            real[name].setdefault(col.lower(), "text")
    return real


_REAL_COLUMNS = _real_columns()
_ALLOWED_COLUMNS = {
    t: ({c.lower() for c in TABLE_COLUMNS[t]} if t in TABLE_COLUMNS else set(_REAL_COLUMNS[t]))
       | {c.lower() for c, _ in EXTRA_COLUMNS.get(t, [])}
       | {c.lower() for c in PROMPT_COLUMNS.get(t, [])}
    for t in _REAL_COLUMNS
}
for _cols in _ALLOWED_COLUMNS.values():
    _cols -= _BLOCKED_COLUMNS


def _func_name(fn) -> str:
    if isinstance(fn, exp.Anonymous):
        return str(fn.name or "").lower()
    try:
        return fn.sql_name().lower()
    except Exception:
        return type(fn).__name__.lower()


def _resolve(scope, alias: str):
    """The source an alias names, looking outward for correlated references."""
    while scope is not None:
        if alias in scope.sources:
            return scope.sources[alias]
        scope = scope.parent
    return None


def _is_table(source) -> bool:
    return isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier)


def _structure_problem(sql: str):
    try:
        trees = [t for t in sqlglot.parse(sql, read="postgres") if t is not None]
    except SqlglotError:
        return "Query rejected: it could not be parsed. Simplify the query and try again."
    if len(trees) != 1:
        return "Query rejected: send exactly one SELECT statement."
    tree = trees[0]
    if not isinstance(tree, (exp.Select, exp.Union, exp.Intersect, exp.Except, exp.Subquery)):
        return "Only SELECT (or WITH ... SELECT) queries are permitted."
    for kind in (exp.Insert, exp.Update, exp.Delete, exp.Drop, exp.Create, exp.Alter,
                 exp.Command, exp.Merge, exp.Into):
        if tree.find(kind) is not None:
            return "Only SELECT (or WITH ... SELECT) queries are permitted."

    for fn in tree.find_all(exp.Func):
        name = _func_name(fn)
        if _DENIED_FUNCTION_RE.match(name):
            return f"Query rejected: the function {name}() is not allowed."

    allowed_tables = {t.lower() for t in TABLE_WHITELIST}
    ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    for table in tree.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier):
            name = _func_name(table.this) if isinstance(table.this, exp.Func) else ""
            if name not in _FROM_FUNCTIONS:
                return "Query rejected: only tables and generate_series() may follow FROM or JOIN."
            continue
        name, schema = table.name.lower(), (table.db or "").lower()
        if table.catalog or (schema and schema != "public"):
            return "Query rejected: only the documented loan-management tables may be queried."
        if not schema and name in ctes:
            continue
        if name not in allowed_tables:
            return (f"Query rejected: table '{name}' is not accessible. "
                    f"Only the documented loan-management tables may be queried.")
        if schema:
            table.set("db", None)            # public.x is x; resolve it like the rest

    try:
        scopes = traverse_scope(tree)
    except SqlglotError:
        return "Query rejected: it could not be parsed. Simplify the query and try again."
    for scope in scopes:
        # SELECT * / t.* over a real table would return columns the agent was
        # never shown (and any column added to the table later).
        for proj in scope.expression.selects if isinstance(scope.expression, exp.Select) else []:
            if isinstance(proj, exp.Star) and any(_is_table(s) for s in scope.sources.values()):
                return ("Query rejected: SELECT * is not allowed on a table. "
                        "List the columns you need.")
        for col in scope.columns:
            if isinstance(col.this, exp.Star):
                if _is_table(_resolve(scope, col.table)):
                    return (f"Query rejected: {col.table}.* is not allowed on a table. "
                            "List the columns you need.")
            elif not col.table and _is_table(_resolve(scope, col.name)):
                source = _resolve(scope, col.name)
                if col.name.lower() not in _REAL_COLUMNS.get(source.name.lower(), {}):
                    return (f"Query rejected: '{col.name}' refers to a whole row of "
                            f"{source.name}. Select its columns by name.")

    try:
        qualified = qualify(tree, schema=_REAL_COLUMNS, dialect="postgres",
                            validate_qualify_columns=True, quote_identifiers=False,
                            identify=False)
        scopes = traverse_scope(qualified)
    except SqlglotError as e:
        detail = str(e).split("\n")[0][:160]
        return (f"Query rejected: {detail}. Use only the tables and columns in the schema.")
    for scope in scopes:
        for col in scope.columns:
            source = _resolve(scope, col.table)
            if _is_table(source):
                table = source.name.lower()
                if col.name.lower() not in _ALLOWED_COLUMNS.get(table, set()):
                    return (f"Query rejected: column {table}.{col.name} is not available. "
                            "Use only the columns listed in the schema.")
    return None
