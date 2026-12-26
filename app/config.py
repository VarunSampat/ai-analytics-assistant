"""Settings, read once from the environment (.env in development).

Imported first by app/__init__.py, so .env is loaded before any module reads
os.getenv at import time. load_dotenv never overrides a variable that is
already set, so a hosting platform's environment always wins.
"""
import hashlib
import logging
import os
import secrets
from pathlib import Path

try:
    from dotenv import load_dotenv
    here = Path(__file__).resolve()
    for candidate in (here.parent / ".env", here.parent.parent / ".env", Path.cwd() / ".env"):
        if candidate.exists():
            load_dotenv(candidate)
            break
    else:
        load_dotenv()  # fall back to default search
except Exception as _env_err:
    print(f"[STARTUP] dotenv load skipped: {_env_err}")


def _flag(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    return default if value is None else value.strip().lower() in ("1", "true", "yes", "on")


def _csv(value: str) -> list:
    return [v.strip() for v in (value or "").split(",") if v.strip()]


LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(level=LOG_LEVEL, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("aia.config")

# APP_DEBUG (DJANGO_DEBUG is still read so an existing deploy keeps working).
DEBUG = _flag("APP_DEBUG", _flag("DJANGO_DEBUG"))

# Signs login tokens. SECRET_KEY, or DJANGO_SECRET_KEY from the Django days.
# Outside DEBUG the app refuses to start without a strong, unpublished key:
# with a known key anyone could forge an ADMIN token.
SECRET_KEY = os.getenv("SECRET_KEY") or os.getenv("DJANGO_SECRET_KEY") or ""
_PUBLISHED_KEYS = {   # SHA-256 of keys that appear in this repository's history
    "894fc0cbb6ebdb60f800462406c6310220373b695fc88b46cf5046a149ffa323",
    "70377be5085139553d000140cb148da9d0f53330d628332876f22c5bb354800b",
    "ba3462db6f54347210ae129f8a639432df2e26dd3bb22767d9c9dfe2941a8992",  # dev-only-insecure-key
}


def secret_key_problem(key: str):
    if not key:
        return "is not set"
    if hashlib.sha256(key.encode()).hexdigest() in _PUBLISHED_KEYS:
        return "is a key published in this repository's history"
    if len(key) < 32:
        return "is shorter than 32 characters"
    return None


def enforce_secret_key():
    """Called when the web app starts (scripts such as sync_rag do not sign
    tokens and skip it). Outside DEBUG a missing, short or published key
    stops the start; in DEBUG a random key is used for this run."""
    global SECRET_KEY
    problem = secret_key_problem(SECRET_KEY)
    if not problem:
        return
    if not DEBUG:
        raise RuntimeError(
            f"SECRET_KEY (or DJANGO_SECRET_KEY) {problem}. Set it to a long random value, e.g. "
            "python -c \"import secrets; print(secrets.token_urlsafe(50))\"")
    log.warning("SECRET_KEY %s; using a random key for this run (DEBUG only). "
                "Sign-ins will not survive a restart.", problem)
    SECRET_KEY = secrets.token_urlsafe(50)


# Host names this app answers to. "*.example.com" allows subdomains; the
# Django-style ".example.com" is accepted and means the same.
ALLOWED_HOSTS = [("*" + h) if h.startswith(".") else h for h in _csv(
    os.getenv("ALLOWED_HOSTS") or os.getenv("DJANGO_ALLOWED_HOSTS")
    or "ai-assistant.example.com,localhost,127.0.0.1")]

# Public demo: a "Try the live demo" button signs visitors in as the built-in
# "demo" login (role TESTER: every feature on for testers, no admin portal).
DEMO_LOGIN = _flag("DEMO_LOGIN")

# Content-Security-Policy on the pages: "enforce" (default), "report"
# (Report-Only: violations only show in the browser console) or "off".
CSP_MODE = os.getenv("CSP_MODE", "enforce").strip().lower()
if CSP_MODE not in ("enforce", "report", "off"):
    log.warning("CSP_MODE=%r is not enforce/report/off; using enforce.", CSP_MODE)
    CSP_MODE = "enforce"

# Server-to-server callers (the n8n DRR bulletin) send this in an
# X-Service-Token header instead of signing in. It may only ask for the DRR
# bulletin. Unset or shorter than 32 characters means no service access.
SERVICE_API_TOKEN = os.getenv("SERVICE_API_TOKEN", "").strip()
if SERVICE_API_TOKEN and len(SERVICE_API_TOKEN) < 32:
    log.warning("SERVICE_API_TOKEN is shorter than 32 characters; service access is OFF.")
    SERVICE_API_TOKEN = ""

if not os.getenv("OPENAI_API_KEY"):
    print("[STARTUP][WARNING] OPENAI_API_KEY is not set after loading .env — "
          "the agent will fail to authenticate. Check your .env file and restart.")
if not os.getenv("ANTHROPIC_API_KEY"):
    print("[STARTUP][WARNING] ANTHROPIC_API_KEY is not set — complex queries routed "
          "to Claude will fail. Add it to your .env, or all traffic falls back to GPT.")
