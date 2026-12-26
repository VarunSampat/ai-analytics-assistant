"""Home's "This month" tiles (app/home_summary.py; flag HOME_SUMMARY): QEC,
DO and settlement count against target, month to date, with GTM Summary's
numbers (its snapshot; the same small snapshot as tests/test_gtm.py)."""
import datetime as dt
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import auth, explore, flags, gtm, home_summary, periods
from app.main import app
from test_gtm import SNAP

USERS = {"rh": {"password": "pw-rh", "role": "RH"},
         "qa": {"password": "pw-qa", "role": "TESTER"}}


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(auth, "USERS", USERS)
    monkeypatch.setattr(flags.DEPS, "pool", None)
    monkeypatch.setattr(explore, "snapshot_data", lambda slug: {**SNAP, "data_as_of": "2026-11-24 09:00"} if slug == gtm.DATA else None)
    monkeypatch.setattr(periods, "today_ist", lambda: dt.date(2026, 11, 24))
    saved = dict(flags._cache["rollouts"])
    yield
    flags._cache["rollouts"].clear()
    flags._cache["rollouts"].update(saved)


def get(who):
    u = USERS[who]
    token = auth.issue_token(who, u["role"], u["password"])
    return TestClient(app).get("/api/home/summary", headers={"Authorization": "Bearer " + token})


def test_hidden_for_a_non_tester():
    assert flags.FLAGS[home_summary.FLAG]["default"] == "TESTER"
    assert get("rh").status_code == 404
    flags._cache["rollouts"][home_summary.FLAG] = "on"
    assert get("rh").status_code == 200


def test_month_to_date_against_target():
    out = get("qa").json()
    assert (out["from"], out["to"], out["data_as_of"]) == ("2026-11-01", "2026-11-24", "2026-11-24 09:00")
    t = {x["key"]: x for x in out["tiles"]}
    assert [x["label"] for x in out["tiles"]] == ["QEC Count vT", "DO Count vT", "Settlement Count vT"]
    # 1-24 Nov is 20 of November's 25 working days. QEC: 8 against (25 + 5 + 50) x 20/25 = 64.
    assert (t["qec"]["value"], t["qec"]["target"], t["qec"]["month_target"], t["qec"]["pct"]) == (8, 64, 80, 12.5)
    # DO: 2 unique borrowers (the 5 and 23 Nov disbursals are one) against 30 x 20/25 = 24.
    assert (t["do"]["value"], t["do"]["target"], t["do"]["pct"]) == (2, 24, 8.3)
    # Settled on 3, 6 and 24 Nov (one of them an October DO) against 90% of 24.
    assert (t["settled"]["value"], t["settled"]["target"], t["settled"]["month_target"], t["settled"]["pct"]) == (3, 21.6, 27, 13.9)
    # Amounts. DO: 3 L + 2 L + 5 L against (10 L + 20 L) x 20/25 = 24 L. Settled: 3 L + 5 L + 1 L against 90% of 24 L.
    assert "amount" not in t["qec"]
    assert t["do"]["amount"] == {"value": 1000000, "target": 2400000, "month_target": 3000000, "pct": 41.7}
    assert t["settled"]["amount"] == {"value": 900000, "target": 2160000, "month_target": 2700000, "pct": 41.7}


def test_a_tile_opens_city_wise_only_where_gtm_is_open():
    assert get("qa").json()["url"] == "/explore/gtm-city-wise"
    flags._cache["rollouts"][home_summary.FLAG] = "on"
    flags._cache["rollouts"][gtm.FLAG] = "TESTER"
    assert get("rh").json()["url"] is None                                     # the numbers, but no GTM page to open


def test_no_target_this_month():
    out = home_summary.month_to_date({**SNAP, "months": ["2026-10"], "targets": {"m": [0], "h": [2], "b": [1], "q": [40], "c": [10], "g": [1]}},
                                     dt.date(2026, 11, 24))
    assert all(x["pct"] is None and x["target"] == 0 for x in out["tiles"])


# ── the tiles' colours (templates/home.html) ────────────────────────────────
@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_tile_colours_red_under_70_amber_to_90_green_after():
    page = (Path(__file__).resolve().parents[1] / "templates" / "home.html").read_text(encoding="utf-8")
    tone = re.search(r"^\s*(const tone = .*;)\s*$", page, re.M).group(1)
    cases = [0, 50, 69.4, 69.5, 70, 75, 89.4, 89.5, 90, 100, 140]
    code = tone + f"\nprocess.stdout.write(JSON.stringify({cases}.map(tone)));"
    out = subprocess.run([shutil.which("node"), "-e", code], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    # On the % as shown: 69.5 reads "70%", so it is amber, not red.
    assert json.loads(out.stdout) == ["bad", "bad", "bad", "mid", "mid", "mid", "mid", "good", "good", "good", "good"]
    assert ".kpi .p.mid" in page and ".kpi .bar.mid i" in page
