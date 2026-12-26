"""Pilot logins, read from the environment."""
import os

# Pseudo-login for the pilot: shared credentials in .env, all with the SAME
# access (no per-role permissions yet — that's the later access-control work).
# This is a lightweight gate to control WHO can use the app during the pilot,
# NOT real authentication. TESTER is the login that sees features switched on
# for testers only (see djangoproject/flags.py). Format in .env, e.g.:
#   ADMIN_USERNAME=admin   ADMIN_PASSWORD=...
#   RH_USERNAME=rh          RH_PASSWORD=...
#   CL_USERNAME=cl          CL_PASSWORD=...
#   TESTER_USERNAME=tester  TESTER_PASSWORD=...
_PILOT_USERS = {}
for _role in ("ADMIN", "RH", "CL", "TESTER"):
    _u = os.getenv(f"{_role}_USERNAME")
    _p = os.getenv(f"{_role}_PASSWORD")
    if _u and _p:
        _PILOT_USERS[_u] = {"password": _p, "role": _role}
# The public demo login (DEMO_LOGIN=true). Nobody types its password: the
# "Try the live demo" button asks /api/demo-login for a token. The password is
# derived from SECRET_KEY so tokens survive a restart.
DEMO_USERNAME = "demo"
if os.getenv("DEMO_LOGIN", "").strip().lower() in ("1", "true", "yes", "on"):
    import hashlib as _hashlib
    import secrets as _secrets
    _seed = os.getenv("SECRET_KEY") or _secrets.token_urlsafe(32)
    _PILOT_USERS[DEMO_USERNAME] = {"password": _hashlib.sha256(("demo:" + _seed).encode()).hexdigest(),
                                   "role": "TESTER"}
if not _PILOT_USERS:
    print("[STARTUP][WARNING] No pilot login credentials found in .env "
          "(ADMIN_USERNAME/ADMIN_PASSWORD, RH_*, CL_*, TESTER_*). Login will reject everyone.")
