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
if not _PILOT_USERS:
    print("[STARTUP][WARNING] No pilot login credentials found in .env "
          "(ADMIN_USERNAME/ADMIN_PASSWORD, RH_*, CL_*, TESTER_*). Login will reject everyone.")
