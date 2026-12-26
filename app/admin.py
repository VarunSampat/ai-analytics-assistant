"""
The admin portal's API: models, limits and feature flags, changed without a
redeploy.

Who can use it: the ADMIN login, and only while the ADMIN_PORTAL flag is on
for ADMIN. Anyone else gets 404 (401 without a token), so the portal looks
like it does not exist. The flag starts as TESTER (the tester login is not an
admin), so to use the portal set its rollout to ADMIN in Supabase
feature_flags; to release it set it to 'on' (the ADMIN check stays).

Every change is validated, written to app_settings (flags to
feature_flags) and recorded in app_settings_audit.
"""
import os
import re
import threading
import time
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel

from app import auth, flags, guardrail, limits, logic, regions, reuse, settings, traces
from app.db import _LOG_TABLE
from app.llm import CLAUDE_MODEL, MODEL_SUGGESTIONS, USE_CLAUDE

FLAG = flags.register("ADMIN_PORTAL", "Admin portal: models, limits and feature flags (ADMIN login only)")

# Shown as set / not set only; values never leave the server.
SECRETS = ["OPENAI_API_KEY", "ANTHROPIC_API_KEY", "METABASE_URL", "METABASE_API_KEY",
           "DATA_DATABASE_URL", "DB_HOST", "DB_PASSWORD", "SUPABASE_DB_HOST", "SUPABASE_DB_PASSWORD", "SECRET_KEY", "SERVICE_API_TOKEN"]


def admin_user(caller: dict = Depends(flags.required(FLAG))) -> dict:
    if caller.get("role") != auth.ADMIN_ROLE:
        raise HTTPException(404, "Not found.")
    return caller


router = APIRouter(tags=["admin"])


class SettingIn(BaseModel):
    value: Any


class RolloutIn(BaseModel):
    rollout: str


class ModelTestIn(BaseModel):
    model: str


class SeatIn(BaseModel):
    limit: Optional[int] = None      # None = use the default per-login limit


def _environment() -> list:
    """Settings that still live only in the hosting environment (read-only here)."""
    return [
        {"label": "Claude for the complex tier (USE_CLAUDE)", "value": "on" if USE_CLAUDE else "off"},
        {"label": "Claude model (CLAUDE_MODEL)", "value": CLAUDE_MODEL},
        {"label": "Embedding model (RAG_EMBED_MODEL)",
         "value": os.getenv("RAG_EMBED_MODEL", "text-embedding-3-small")},
        {"label": "Knowledge-card retrieval (KNOWLEDGE_RAG)", "value": os.getenv("KNOWLEDGE_RAG", "false")},
        {"label": "Schema retrieval (SCHEMA_RAG)", "value": os.getenv("SCHEMA_RAG", "false")},
    ]


def _flags() -> list:
    return [{"name": name, "description": f["description"], "default": f["default"],
             "rollout": flags.rollout_of(name)} for name, f in sorted(flags.FLAGS.items())]


def _seats() -> list:
    """Every pilot login (seat) with its limit and today's use."""
    own = settings.get("limits.seat_limits") or {}
    used = limits.usage_today()["per_login"]
    return [{"username": name, "role": user["role"], "limit": own.get(name),
             "effective": limits.seat_limit(name), "used_today": used.get(name, 0)}
            for name, user in sorted(auth.USERS.items(), key=lambda kv: (kv[1]["role"], kv[0]))]


@router.get("")
def overview(caller: dict = Depends(admin_user)):
    """Everything the portal shows."""
    usage = limits.usage_today()
    return {
        "persistent": settings.persistent(),
        "settings": settings.describe(),
        "seats": _seats(),
        "usage_today": {"date": usage["date"], "total": usage["total"]},
        "guardrail": {"flag": guardrail.FLAG, "rollout": flags.rollout_of(guardrail.FLAG),
                      "recent": guardrail.recent(100)},
        "reuse": {**reuse.stats(), "flag": reuse.FLAG, "rollout": flags.rollout_of(reuse.FLAG)},
        "flags": _flags(),
        "roles": sorted(flags.ROLES),
        "secrets": [{"name": n, "set": bool(os.getenv(n, "").strip())} for n in SECRETS],
        "environment": _environment(),
        "model_suggestions": MODEL_SUGGESTIONS,
        "claude_in_use": bool(USE_CLAUDE),
    }


def check_model(name: str) -> Optional[str]:
    """None when OpenAI knows the model, else why it cannot be used. Costs no tokens."""
    if not os.getenv("OPENAI_API_KEY", "").strip():
        return "OPENAI_API_KEY is not set, so the model can't be checked."
    try:
        from openai import OpenAI
        OpenAI(timeout=10.0, max_retries=0).models.retrieve(name)
        return None
    except Exception as e:
        status = getattr(e, "status_code", None)
        if status == 404:
            return f"OpenAI has no model called {name!r} for this API key."
        return f"Could not check the model with OpenAI ({type(e).__name__}). Try again."


# ── models ──────────────────────────────────────────────────────────────
# Everything the API key can use for text, newest families first. Speech,
# image, embedding, moderation and legacy completion models are left out.
_NOT_CHAT = re.compile(r"embedding|tts|whisper|dall-e|davinci|babbage|audio|realtime|transcribe|"
                       r"image|moderation|search|instruct|computer-use|sora", re.I)
_CHAT = re.compile(r"^(gpt-|o\d|chatgpt-|ft:gpt-)", re.I)
MODELS_TTL = 3600
_models_cache = {"at": 0.0, "models": None}
_models_lock = threading.Lock()


def _natural(name: str):
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", name.lower())]


def text_models(ids) -> list:
    """The text-generation models among `ids`: GPT first, then the o-series,
    then the rest, newest version first within each."""
    keep = sorted({i for i in ids if _CHAT.match(i) and not _NOT_CHAT.search(i)}, key=_natural, reverse=True)
    family = lambda i: 0 if i.lower().startswith("gpt-") else 1 if re.match(r"o\d", i, re.I) else 2  # noqa: E731
    return sorted(keep, key=family)          # stable: keeps newest-first inside each family


def list_models() -> list:
    """Text model ids from OpenAI (cached an hour). Raises when OpenAI can't be asked."""
    from openai import OpenAI
    return text_models(m.id for m in OpenAI(timeout=15.0, max_retries=0).models.list())


@router.get("/models")
def models(caller: dict = Depends(admin_user)):
    """The model dropdowns: suggestions first, then every text model the key can use."""
    error = None
    with _models_lock:
        if _models_cache["models"] is None or time.time() - _models_cache["at"] > MODELS_TTL:
            if not os.getenv("OPENAI_API_KEY", "").strip():
                error = "OPENAI_API_KEY is not set, so the model list can't be fetched."
            else:
                try:
                    _models_cache.update(models=list_models(), at=time.time())
                except Exception as e:
                    error = f"Could not fetch the model list from OpenAI ({type(e).__name__})."
                    print(f"[ADMIN] model list failed: {str(e)[:200]}")
        available = list(_models_cache["models"] or [])
    in_use = [s["value"] for s in settings.describe() if s["kind"] == "model"]
    suggested = [m for m in dict.fromkeys(MODEL_SUGGESTIONS + in_use) if not available or m in available or m in in_use]
    return {"suggested": suggested, "all": [m for m in available if m not in suggested],
            "fetched": bool(available), "error": error}


# ── seats ───────────────────────────────────────────────────────────────
@router.put("/seats/{username}")
def save_seat(username: str, data: SeatIn, caller: dict = Depends(admin_user)):
    """Set (or clear, with null) one login's daily question limit."""
    if username not in auth.USERS:
        raise HTTPException(404, "Unknown login.")
    seats = dict(settings.get("limits.seat_limits") or {})
    if data.limit is None:
        seats.pop(username, None)
    else:
        seats[username] = data.limit
    try:
        if seats:
            settings.set_value("limits.seat_limits", seats, caller["username"])
        else:
            settings.reset("limits.seat_limits", caller["username"])
    except ValueError as e:
        raise HTTPException(400, str(e))
    return next(s for s in _seats() if s["username"] == username)


@router.put("/settings/{key}")
def save_setting(key: str, data: SettingIn, caller: dict = Depends(admin_user)):
    if key not in settings.SETTINGS:
        raise HTTPException(404, "Unknown setting.")
    try:
        value = settings.validate(key, data.value)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if settings.SETTINGS[key]["kind"] == "model":
        problem = check_model(value)
        if problem:
            raise HTTPException(400, problem)
    settings.set_value(key, value, caller["username"])
    return next(s for s in settings.describe() if s["key"] == key)


@router.delete("/settings/{key}")
def reset_setting(key: str, caller: dict = Depends(admin_user)):
    if key not in settings.SETTINGS:
        raise HTTPException(404, "Unknown setting.")
    settings.reset(key, caller["username"])
    return next(s for s in settings.describe() if s["key"] == key)


@router.put("/flags/{name}")
def save_flag(name: str, data: RolloutIn, caller: dict = Depends(admin_user)):
    name = name.strip().upper()
    if name not in flags.FLAGS:
        raise HTTPException(404, "Unknown flag.")
    old = flags.rollout_of(name)
    try:
        if name == FLAG:
            roles = flags.parse_rollout(data.rollout)
            if "*" not in roles and auth.ADMIN_ROLE not in roles:
                raise ValueError("ADMIN_PORTAL must stay on for ADMIN, or you would lock yourself out.")
        value = flags.set_rollout(name, data.rollout)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if value != old:
        settings.record(f"flag:{name}", old, value, caller["username"])
    return next(f for f in _flags() if f["name"] == name)


@router.delete("/reuse")
def forget_saved_answers(caller: dict = Depends(admin_user)):
    """Forget every saved query; each question goes to the AI again next time."""
    n = reuse.forget_all()
    settings.record("reuse:forget_all", n, 0, caller["username"])
    return {"forgotten": n}


@router.get("/logic")
def business_logic(caller: dict = Depends(admin_user)):
    """Where every query and definition lives, what it says now, and how to change it (read-only)."""
    return {"sections": logic.overview()}


# ── regions: which cities each regional head covers ──────────────────────
_CITY_SQL = ("SELECT UPPER(TRIM(hh.city)) AS city, COUNT(*) AS hospitals FROM provider_site hh "
             "WHERE hh.active AND hh.city IS NOT NULL AND TRIM(hh.city) <> '' GROUP BY UPPER(TRIM(hh.city))")
_cities_cache = {"at": 0.0, "rows": None}


def _hospital_cities() -> list:
    """[(city, active hospitals)] from the database, cached ten minutes. [] when it can't be read."""
    if _cities_cache["rows"] is not None and time.time() - _cities_cache["at"] < 600:
        return _cities_cache["rows"]
    try:
        from app import explore
        rows = [(regions.city_key(r["city"]), int(float(r["hospitals"] or 0))) for r in explore._run(_CITY_SQL)]
    except Exception as e:
        print(f"[ADMIN][WARNING] hospital cities not read: {str(e)[:160]}")
        return _cities_cache["rows"] or []
    merged = {}
    for c, n in rows:
        merged[c] = merged.get(c, 0) + n
    _cities_cache.update(at=time.time(), rows=sorted(merged.items(), key=lambda x: (-x[1], x[0])))
    return _cities_cache["rows"]


@router.get("/regions")
def regions_view(caller: dict = Depends(admin_user)):
    """The region map in force, its default, and every hospital city with its region."""
    s = next(x for x in settings.describe() if x["key"] == regions.KEY)
    value = s["value"]
    known = dict(_hospital_cities())
    for r in value["regions"]:                      # cities set by hand but with no active hospital now
        for c in r["cities"]:
            known.setdefault(c, 0)
    for c in value["excluded"]:
        known.setdefault(c, 0)
    return {"value": value, "default": regions.DEFAULT, "overridden": s["overridden"],
            "updated_by": s["updated_by"], "updated_at": s["updated_at"],
            "cities": [{"city": c, "hospitals": n, "region": regions.region_of(c, value)}
                       for c, n in sorted(known.items(), key=lambda x: (-x[1], x[0]))],
            "rule": regions.prompt_rule(value)}


# ── chat: how answers are built, and every question asked ────────────────
def _dates(date_from, date_to):
    try:
        traces._bounds(date_from, date_to)
    except ValueError:
        raise HTTPException(400, "Dates are YYYY-MM-DD.")
    return date_from, date_to


@router.get("/chat")
def chat_pipeline(date_from: Optional[str] = Query(None, alias="from"), date_to: Optional[str] = Query(None, alias="to"),
                  caller: dict = Depends(admin_user)):
    """The steps a question goes through, with how many each answered and how fast."""
    date_from, date_to = _dates(date_from, date_to)
    return {"pipeline": traces.pipeline(date_from, date_to), "persistent": traces.DEPS.pool is not None}


@router.get("/questions")
def questions(date_from: Optional[str] = Query(None, alias="from"), date_to: Optional[str] = Query(None, alias="to"),
              user: Optional[str] = None, path: Optional[str] = None, q: Optional[str] = None,
              limit: int = Query(200, ge=1, le=1000), caller: dict = Depends(admin_user)):
    """The newest traced questions with how each was answered."""
    date_from, date_to = _dates(date_from, date_to)
    return {"rows": traces.recent(date_from, date_to, user, path, q, limit)}


@router.get("/questions.csv")
def questions_csv(date_from: Optional[str] = Query(None, alias="from"), date_to: Optional[str] = Query(None, alias="to"),
                  user: Optional[str] = None, path: Optional[str] = None, q: Optional[str] = None,
                  caller: dict = Depends(admin_user)):
    """Every question logged in the range (question_logs, the live app's too), with its trace where there is one."""
    date_from, date_to = _dates(date_from, date_to)
    body = traces.export_csv(_LOG_TABLE, date_from, date_to, user, path, q)
    name = f"aia-questions_{date_from or 'last-7-days'}_{date_to or 'today'}.csv"
    return Response(content="﻿" + body, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@router.get("/audit")
def audit(caller: dict = Depends(admin_user)):
    return {"changes": settings.audit(100)}


@router.post("/models/test")
def test_model(data: ModelTestIn, caller: dict = Depends(admin_user)):
    """One tiny request to the model, so a name can be tried before it is saved."""
    try:
        name = settings.validate("models.simple", data.model)
    except ValueError as e:
        raise HTTPException(400, str(e))
    problem = check_model(name)
    if problem:
        return {"ok": False, "model": name, "error": problem}
    started = time.time()
    try:
        from openai import OpenAI
        resp = OpenAI(timeout=60.0, max_retries=0).responses.create(
            model=name, input="Reply with the single word OK.")
        usage = getattr(resp, "usage", None)
        return {"ok": True, "model": name, "reply": (resp.output_text or "").strip()[:200],
                "seconds": round(time.time() - started, 2),
                "input_tokens": getattr(usage, "input_tokens", None),
                "output_tokens": getattr(usage, "output_tokens", None)}
    except Exception as e:
        print(f"[ADMIN] model test for {name} failed: {str(e)[:300]}")
        return {"ok": False, "model": name, "seconds": round(time.time() - started, 2),
                "error": f"The model did not answer ({type(e).__name__}). See the server log."}
