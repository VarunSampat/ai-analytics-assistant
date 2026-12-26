"""
Feature flags: turn a feature on, off, or on for some logins only, without a
redeploy.

Adding a flag (in code, next to the feature):
    flags.register("NEW_REPORT", "Monthly report page")      # default: TESTER only
    if flags.enabled("NEW_REPORT", role): ...
    @router.get(..., dependencies=[Depends(flags.required("NEW_REPORT"))])   # 404 when off

Changing a flag (no redeploy): edit its row in Supabase, table
feature_flags. The app picks the change up within CACHE_SECONDS.
    rollout = 'on'              everyone
    rollout = 'off'             nobody
    rollout = 'TESTER'          only the tester login
    rollout = 'TESTER,ADMIN'    those roles only (comma-separated)
A new flag starts as DEFAULT_ROLLOUT (testers only), so a half-built feature
never reaches everyone by accident; set its row to 'on' to release it. A flag
with no row uses the default it was registered with. register() adds the
row the first time it runs, so every flag shows up in the table to edit.

If Supabase cannot be read, the last values read are kept; before the first
successful read, every flag uses its registered default.
"""
import os
import threading
import time

from fastapi import APIRouter, Depends, HTTPException

from app.auth import current_user

CACHE_SECONDS = 30
# What a newly registered flag starts as. DEFAULT_FLAG_ROLLOUT=on shows every
# feature to everyone (the demo); an admin can still change each one.
DEFAULT_ROLLOUT = (os.getenv("DEFAULT_FLAG_ROLLOUT") or "TESTER").strip() or "TESTER"
ROLES = {"ADMIN", "RH", "CL", "TESTER"}   # the pilot logins' roles (app/users.py)
EVERYONE = {"on", "true", "all", "*"}
NOBODY = {"off", "false", "none", ""}

DDL = """
CREATE TABLE IF NOT EXISTS feature_flags (
    name        text PRIMARY KEY,
    rollout     text NOT NULL DEFAULT 'TESTER',
    description text,
    updated_at  timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE feature_flags ALTER COLUMN rollout SET DEFAULT 'TESTER';
ALTER TABLE feature_flags ENABLE ROW LEVEL SECURITY;
"""


class _Deps:
    """Filled by configure() from urls.py."""
    pool = None


DEPS = _Deps()

# name -> {"default": rollout, "description": str}
FLAGS = {}

_cache = {"rollouts": {}, "checked": 0.0}
_cache_lock = threading.Lock()
_ready = False


def configure(*, pool):
    DEPS.pool = pool
    for name, f in FLAGS.items():      # flags registered before the pool existed
        _save_default(name, f["default"], f["description"])


def register(name: str, description: str = "", default: str = DEFAULT_ROLLOUT):
    """Declare a flag. Call it at import time, next to the feature it guards."""
    name = name.strip().upper()
    FLAGS[name] = {"default": default, "description": description}
    _save_default(name, default, description)
    return name


def parse_rollout(value) -> set:
    """'on' -> {'*'}, 'off' -> set(), 'tester, admin' -> {'TESTER', 'ADMIN'}."""
    value = (value or "").strip().lower()
    if value in EVERYONE:
        return {"*"}
    if value in NOBODY:
        return set()
    return {r.strip().upper() for r in value.split(",") if r.strip()}


def enabled(name: str, role: str = None) -> bool:
    """Is this flag on for this role? An unknown flag is off, with a warning."""
    name = name.strip().upper()
    if name not in FLAGS:
        print(f"[FLAGS][WARNING] unknown flag {name!r}; treating it as off.")
        return False
    roles = parse_rollout(_rollouts().get(name, FLAGS[name]["default"]))
    return "*" in roles or (role or "").upper() in roles


def for_role(role: str = None) -> dict:
    """Every flag, on or off for this role."""
    return {name: enabled(name, role) for name in sorted(FLAGS)}


def rollout_of(name: str) -> str:
    """The rollout in force for a flag: its saved row, else its registered default."""
    name = name.strip().upper()
    return _rollouts().get(name, FLAGS[name]["default"] if name in FLAGS else "off")


def set_rollout(name: str, rollout: str) -> str:
    """Change a registered flag's rollout (the admin portal). Returns the
    normalised value. Without a database it lasts until the app restarts."""
    name = name.strip().upper()
    if name not in FLAGS:
        raise ValueError(f"Unknown flag {name}.")
    value = (rollout or "").strip()
    if value.lower() in EVERYONE:
        value = "on"
    elif value.lower() in NOBODY:
        value = "off"
    else:
        roles = [r.strip().upper() for r in value.split(",") if r.strip()]
        unknown = [r for r in roles if r not in ROLES]
        if not roles or unknown:
            raise ValueError("Use on, off, or roles separated by commas: " + ", ".join(sorted(ROLES)) + ".")
        value = ",".join(roles)
    if DEPS.pool is None:
        with _cache_lock:
            _cache["rollouts"][name] = value
        return value
    _run("INSERT INTO feature_flags (name, rollout, description, updated_at) "
         "VALUES (%s, %s, %s, now()) ON CONFLICT (name) DO UPDATE "
         "SET rollout = EXCLUDED.rollout, updated_at = now()",
         (name, value, FLAGS[name]["description"]))
    with _cache_lock:
        _cache["checked"] = 0.0
    _rollouts()
    return value


def required(name: str):
    """A FastAPI dependency: 404 when the flag is off for the signed-in role, so
    an unfinished feature looks like it does not exist. Use it as
    @router.get(..., dependencies=[Depends(flags.required("NEW_REPORT"))])."""
    def guard(auth: dict = Depends(current_user)):
        if not enabled(name, auth.get("role")):
            raise HTTPException(404, "Not found.")
        return auth
    return guard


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


def _load_rollouts() -> dict:
    return dict(_run("SELECT name, rollout FROM feature_flags", fetch=True))


def _rollouts() -> dict:
    """Rollouts from Supabase, read at most every CACHE_SECONDS. A failed read
    keeps the last copy (and waits CACHE_SECONDS before trying again)."""
    if DEPS.pool is None or time.time() - _cache["checked"] < CACHE_SECONDS:
        return _cache["rollouts"]
    with _cache_lock:
        if time.time() - _cache["checked"] < CACHE_SECONDS:
            return _cache["rollouts"]
        _cache["checked"] = time.time()
        try:
            _cache["rollouts"] = {k.upper(): v for k, v in _load_rollouts().items()}
        except Exception as e:
            print(f"[FLAGS][WARNING] feature_flags could not be read; "
                  f"keeping the last copy: {str(e)[:200]}")
    return _cache["rollouts"]


def _save_default(name: str, default: str, description: str):
    """Add the flag's row if it has none. Never changes a row someone edited."""
    if DEPS.pool is None:
        return
    try:
        _run("INSERT INTO feature_flags (name, rollout, description) "
             "VALUES (%s, %s, %s) ON CONFLICT (name) DO NOTHING",
             (name, default, description))
    except Exception as e:
        print(f"[FLAGS][WARNING] could not add {name} to feature_flags: {str(e)[:200]}")


# ── API ─────────────────────────────────────────────────────────────────
router = APIRouter(tags=["flags"])


@router.get("")
def my_flags(auth: dict = Depends(current_user)):
    """{flag: true/false} for the signed-in login, so pages can hide what is off."""
    return for_role(auth.get("role"))
