"""Sign-in: pilot logins, signed bearer tokens, and the FastAPI dependencies
that protect the API.

Tokens are JWTs (HS256, SECRET_KEY) holding the username, the role and "pv",
a keyed fingerprint of the login's password. Changing a pilot password
therefore signs every token for that login out. Because pv is an HMAC under
SECRET_KEY, a token never reveals anything that could be brute-forced back
into the password (the old Django token carried a plain SHA-256 prefix).
The role always comes from the current configuration, never from the token
or the request body.
"""
import hashlib
import hmac
import threading
import time
from collections import deque
from typing import Optional

import jwt
from fastapi import HTTPException, Request

from app import config
from app.users import _PILOT_USERS

TOKEN_MAX_AGE = 7 * 24 * 3600       # sign in again after a week
ADMIN_ROLE = "ADMIN"                # the only role that manages default dashboards
SERVICE_ROLE = "SERVICE"            # n8n and other server-to-server callers
SERVICE_USERNAME = "service"
_ALGORITHM = "HS256"
_AUDIENCE = "ai-assistant"

# username -> {"password": str, "role": str}. Tests replace it.
USERS = _PILOT_USERS


def _digest(value: str) -> bytes:
    return hashlib.sha256((value or "").encode()).digest()


def _pw_tag(password: str) -> str:
    return hmac.new(config.SECRET_KEY.encode(), b"pv:" + (password or "").encode(),
                    hashlib.sha256).hexdigest()[:32]


def verify_password(username: str, password: str) -> Optional[dict]:
    """{"username", "role", "password"} when the pair is right, else None. The
    comparison takes the same time whether or not the username exists."""
    username = (username or "").strip()
    user = USERS.get(username)
    expected = user["password"] if user else "\x00no-such-user"
    ok = hmac.compare_digest(_digest(password), _digest(expected))
    if not (user and ok):
        return None
    return {"username": username, "role": user["role"], "password": user["password"]}


def issue_token(username: str, role: str, password: str) -> str:
    now = int(time.time())
    claims = {"sub": username, "role": role, "pv": _pw_tag(password),
              "iat": now, "exp": now + TOKEN_MAX_AGE, "aud": _AUDIENCE}
    return jwt.encode(claims, config.SECRET_KEY, algorithm=_ALGORITHM)


def check_token(token: str) -> Optional[dict]:
    """The signed-in user as {"username", "role"}, or None."""
    if not token:
        return None
    try:
        data = jwt.decode(token, config.SECRET_KEY, algorithms=[_ALGORITHM], audience=_AUDIENCE,
                          options={"require": ["exp", "sub", "pv"]})
    except jwt.PyJWTError:
        return None
    user = USERS.get(data.get("sub"))
    if not user or not hmac.compare_digest(_pw_tag(user["password"]), str(data.get("pv"))):
        return None
    return {"username": data["sub"], "role": user["role"]}


class LoginThrottle:
    """Failed sign-ins per (client, username) and per username, in a sliding
    window. The pair limit stops one client guessing; the per-username limit
    is the backstop when the client address cannot be trusted (it comes from
    X-Forwarded-For) and is set high so a typo-prone team is never locked
    out. In memory, per process, like the rest of the pilot's state."""

    WINDOW = 15 * 60
    PER_CLIENT = 10
    PER_USERNAME = 50
    MAX_KEYS = 10_000

    def __init__(self):
        self._fails = {}
        self._lock = threading.Lock()

    def _keys(self, client: str, username: str):
        username = (username or "").strip().lower()[:100]
        return [(("c", client, username), self.PER_CLIENT), (("u", username), self.PER_USERNAME)]

    def _recent(self, key, now):
        q = self._fails.get(key)
        while q and now - q[0] > self.WINDOW:
            q.popleft()
        return q

    def blocked(self, client: str, username: str) -> bool:
        now = time.time()
        with self._lock:
            return any(len(self._recent(k, now) or ()) >= limit for k, limit in self._keys(client, username))

    def failed(self, client: str, username: str):
        now = time.time()
        with self._lock:
            if len(self._fails) > self.MAX_KEYS:
                for k in [k for k in self._fails if not self._recent(k, now)]:
                    del self._fails[k]
            for k, _ in self._keys(client, username):
                self._fails.setdefault(k, deque()).append(now)

    def succeeded(self, client: str, username: str):
        with self._lock:
            self._fails.pop(self._keys(client, username)[0][0], None)


login_throttle = LoginThrottle()


def client_address(request: Request) -> str:
    """The caller's address: the last X-Forwarded-For entry (the one Render's
    proxy appends), else the socket peer."""
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded.strip():
        return forwarded.split(",")[-1].strip()[:64]
    return request.client.host if request.client else "unknown"


def bearer_token(request: Request) -> str:
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    return value.strip() if scheme.lower() == "bearer" else ""


def current_user(request: Request) -> dict:
    """FastAPI dependency: the signed-in user, or 401 (the pages sign out on 401)."""
    user = check_token(bearer_token(request))
    if user is None:
        raise HTTPException(401, "Please sign in again.", headers={"WWW-Authenticate": "Bearer"})
    return user


def user_or_service(request: Request) -> dict:
    """FastAPI dependency for /api/ask: a signed-in user, or a server caller
    with the X-Service-Token header (role SERVICE, DRR bulletin only)."""
    supplied = request.headers.get("x-service-token")
    if supplied is None:
        return current_user(request)
    expected = config.SERVICE_API_TOKEN
    if expected and hmac.compare_digest(_digest(supplied), _digest(expected)):
        return {"username": SERVICE_USERNAME, "role": SERVICE_ROLE}
    raise HTTPException(401, "Invalid service token.")


def is_admin(auth: dict) -> bool:
    return (auth or {}).get("role") == ADMIN_ROLE
