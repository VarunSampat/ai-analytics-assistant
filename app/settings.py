"""
Run-time settings an admin can change in the admin portal, without a redeploy.

Declaring a setting (in the module that uses it, at import time):
    settings.register("limits.daily_questions", default=300, kind="int",
                      group="Limits", label="Questions per day (all logins)",
                      minimum=1, maximum=100_000)
Reading it where it is used (every time, so a change applies at once):
    settings.get("limits.daily_questions", DAILY_QUERY_LIMIT)
The second argument is the value to use when no admin has changed it (the
environment variable or the code default), so the env still works as before.

Precedence: a saved row in Supabase app_settings, then the default
passed to get() (the environment), then the registered default. Values are
cached CACHE_SECONDS; if Supabase cannot be read the last values are kept.
Every change is written to app_settings_audit.

Secrets (API keys, passwords, SECRET_KEY) are never settings: they stay in
the hosting environment, and the portal only shows whether each one is set.

Without a database (local runs, tests) changes are kept in memory only and
are lost on restart; the portal says so.
"""
import json
import re
import threading
import time

CACHE_SECONDS = 30
KINDS = ("int", "bool", "choice", "model", "text", "seats", "custom")
MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-/]{0,79}$")

DDL = """
CREATE TABLE IF NOT EXISTS app_settings (
    key         text PRIMARY KEY,
    value       jsonb NOT NULL,
    updated_by  text,
    updated_at  timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS app_settings_audit (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    key         text NOT NULL,
    old_value   jsonb,
    new_value   jsonb,
    changed_by  text NOT NULL,
    changed_at  timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE app_settings ENABLE ROW LEVEL SECURITY;
ALTER TABLE app_settings_audit ENABLE ROW LEVEL SECURITY;
"""


class _Deps:
    """Filled by configure() from app/main.py."""
    pool = None


DEPS = _Deps()

# key -> {"default", "kind", "group", "label", "help", "choices", "minimum", "maximum", "applies"}
SETTINGS = {}

# Saved overrides: key -> {"value", "updated_by", "updated_at"}
_cache = {"rows": {}, "checked": 0.0}
_cache_lock = threading.Lock()
_ready = False
# Without a database, the audit trail lives here (newest last).
_memory_audit = []


def configure(*, pool):
    DEPS.pool = pool


def persistent() -> bool:
    """Do changes survive a restart (is Supabase connected)?"""
    return DEPS.pool is not None


def register(key: str, *, default, kind: str, group: str, label: str, help: str = "",
             choices=None, minimum=None, maximum=None, applies: str = "next question", validator=None):
    """Declare a setting. Call it at import time, next to the code that reads it.
    kind "custom": a structured value checked by `validator(value) -> clean value`
    (raising ValueError with a message for the admin)."""
    if kind not in KINDS:
        raise ValueError(f"unknown setting kind {kind!r}")
    if kind == "custom" and validator is None:
        raise ValueError("a custom setting needs a validator")
    SETTINGS[key] = {"default": default, "kind": kind, "group": group, "label": label,
                     "help": help, "choices": list(choices) if choices else None,
                     "minimum": minimum, "maximum": maximum, "applies": applies, "validator": validator}
    return key


def get(key: str, default=None):
    """The value in force: a saved override, else `default`, else the registered default."""
    row = _rows().get(key)
    if row is not None and key in SETTINGS:
        try:
            return validate(key, row["value"])
        except ValueError as e:      # a hand-edited bad row must not break the app
            print(f"[SETTINGS][WARNING] ignoring saved {key}: {e}")
    if default is not None:
        return default
    spec = SETTINGS.get(key)
    return spec["default"] if spec else None


def validate(key: str, value):
    """The value converted to the setting's type, or ValueError saying what is wrong."""
    spec = SETTINGS.get(key)
    if spec is None:
        raise ValueError(f"Unknown setting {key}.")
    kind = spec["kind"]
    if kind == "custom":
        return spec["validator"](value)
    if kind == "int":
        if isinstance(value, bool):
            raise ValueError("Enter a whole number.")
        try:
            number = int(str(value).strip())
        except (TypeError, ValueError):
            raise ValueError("Enter a whole number.")
        if spec["minimum"] is not None and number < spec["minimum"]:
            raise ValueError(f"The smallest allowed value is {spec['minimum']}.")
        if spec["maximum"] is not None and number > spec["maximum"]:
            raise ValueError(f"The largest allowed value is {spec['maximum']}.")
        return number
    if kind == "bool":
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if text in ("true", "1", "yes", "on"):
            return True
        if text in ("false", "0", "no", "off"):
            return False
        raise ValueError("Choose on or off.")
    if kind == "seats":
        # {login: daily question limit}; a missing or empty entry means the default.
        if not isinstance(value, dict):
            raise ValueError("Expected a list of logins and their limits.")
        out = {}
        for login, limit in value.items():
            login = str(login).strip()
            if not login or len(login) > 150:
                raise ValueError("A login name is 1 to 150 characters.")
            if limit is None or limit == "":
                continue
            if isinstance(limit, bool):
                raise ValueError(f"The limit for {login} must be a whole number.")
            try:
                limit = int(str(limit).strip())
            except ValueError:
                raise ValueError(f"The limit for {login} must be a whole number.")
            lo = spec["minimum"] if spec["minimum"] is not None else 0
            hi = spec["maximum"] if spec["maximum"] is not None else 100_000
            if not lo <= limit <= hi:
                raise ValueError(f"The limit for {login} must be between {lo} and {hi}.")
            out[login] = limit
        return out
    text = str(value if value is not None else "").strip()
    if kind == "choice":
        if text not in (spec["choices"] or []):
            raise ValueError("Choose one of: " + ", ".join(spec["choices"] or []) + ".")
        return text
    if kind == "model":
        if not MODEL_NAME.match(text):
            raise ValueError("A model name is letters, digits, '.', '-', '_' or ':' (e.g. gpt-5.6-luna).")
        return text
    if not text or len(text) > 2000:
        raise ValueError("Enter between 1 and 2000 characters.")
    return text


def describe(defaults: dict = None) -> list:
    """Every setting for the portal: the value in force, its default and who changed it."""
    rows = _rows()
    out = []
    for key, spec in SETTINGS.items():
        default = (defaults or {}).get(key, spec["default"])
        row = rows.get(key)
        out.append({
            "key": key, "group": spec["group"], "label": spec["label"], "help": spec["help"],
            "kind": spec["kind"], "choices": spec["choices"], "minimum": spec["minimum"],
            "maximum": spec["maximum"], "applies": spec["applies"],
            "default": default, "value": get(key, default),
            "overridden": row is not None,
            "updated_by": row["updated_by"] if row else None,
            "updated_at": row["updated_at"] if row else None,
        })
    return out


def set_value(key: str, value, username: str):
    """Save an override (validated) and record it in the audit trail. Returns the stored value."""
    value = validate(key, value)
    old = _rows().get(key)
    now = time.time()
    if DEPS.pool is None:
        with _cache_lock:
            _cache["rows"][key] = {"value": value, "updated_by": username, "updated_at": now}
        _memory_audit.append({"key": key, "old_value": old["value"] if old else None,
                              "new_value": value, "changed_by": username, "changed_at": now})
        return value
    _run("""INSERT INTO app_settings (key, value, updated_by, updated_at)
            VALUES (%s, %s::jsonb, %s, now())
            ON CONFLICT (key) DO UPDATE
              SET value = EXCLUDED.value, updated_by = EXCLUDED.updated_by, updated_at = now()""",
         (key, json.dumps(value), username))
    record(key, old["value"] if old else None, value, username)
    _refresh()
    return value


def reset(key: str, username: str) -> bool:
    """Remove an override so the default applies again. False when there was none."""
    if key not in SETTINGS:
        raise ValueError(f"Unknown setting {key}.")
    old = _rows().get(key)
    if old is None:
        return False
    if DEPS.pool is None:
        with _cache_lock:
            _cache["rows"].pop(key, None)
        _memory_audit.append({"key": key, "old_value": old["value"], "new_value": None,
                              "changed_by": username, "changed_at": time.time()})
        return True
    _run("DELETE FROM app_settings WHERE key = %s", (key,))
    record(key, old["value"], None, username)
    _refresh()
    return True


def record(key: str, old_value, new_value, username: str):
    """One audit row. Also used for feature-flag changes (key 'flag:NAME')."""
    if DEPS.pool is None:
        _memory_audit.append({"key": key, "old_value": old_value, "new_value": new_value,
                              "changed_by": username, "changed_at": time.time()})
        return
    _run("INSERT INTO app_settings_audit (key, old_value, new_value, changed_by) "
         "VALUES (%s, %s::jsonb, %s::jsonb, %s)",
         (key, None if old_value is None else json.dumps(old_value),
          None if new_value is None else json.dumps(new_value), username))


def audit(limit: int = 100) -> list:
    """The newest changes first."""
    if DEPS.pool is None:
        return list(reversed(_memory_audit[-limit:]))
    rows = _run("SELECT key, old_value, new_value, changed_by, "
                "EXTRACT(EPOCH FROM changed_at) FROM app_settings_audit "
                "ORDER BY changed_at DESC LIMIT %s", (limit,), fetch=True)
    return [{"key": k, "old_value": o, "new_value": n, "changed_by": by, "changed_at": float(at)}
            for k, o, n, by, at in rows]


# ── storage ─────────────────────────────────────────────────────────────
def _run(sql: str, params=(), fetch: bool = False):
    global _ready
    conn = DEPS.pool.getconn()
    try:
        with conn.cursor() as cur:
            if not _ready:
                cur.execute(DDL)
                _ready = True
            cur.execute(sql, params)
            rows = cur.fetchall() if fetch else None
        conn.commit()
        return rows
    except Exception:
        conn.rollback()
        raise
    finally:
        DEPS.pool.putconn(conn)


def _load() -> dict:
    rows = _run("SELECT key, value, updated_by, EXTRACT(EPOCH FROM updated_at) "
                "FROM app_settings", fetch=True)
    return {k: {"value": v, "updated_by": by, "updated_at": float(at)} for k, v, by, at in rows}


def _refresh():
    with _cache_lock:
        _cache["checked"] = 0.0
    _rows()


def _rows() -> dict:
    """Saved overrides, read at most every CACHE_SECONDS. A failed read keeps
    the last copy (and waits CACHE_SECONDS before trying again)."""
    if DEPS.pool is None or time.time() - _cache["checked"] < CACHE_SECONDS:
        return _cache["rows"]
    with _cache_lock:
        if time.time() - _cache["checked"] < CACHE_SECONDS:
            return _cache["rows"]
        _cache["checked"] = time.time()
        try:
            _cache["rows"] = _load()
        except Exception as e:
            print(f"[SETTINGS][WARNING] app_settings could not be read; "
                  f"keeping the last copy: {str(e)[:200]}")
    return _cache["rows"]
