"""Regions (admin-configurable, app/regions.py) and the metric decisions of the
23 Nov 2026 audit, kept in step across chat's rules, the cards, the fixed
dashboards and the DRR bulletin."""
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import admin, auth, drr, explore, flags, prompt, regions, reuse, settings
from app.main import app

ROOT = Path(__file__).resolve().parents[1]
USERS = {"boss": {"password": "pw-admin", "role": "ADMIN"},
         "rh": {"password": "pw-rh", "role": "RH"}}
CARDS = {c["id"]: c for c in json.loads((ROOT / "knowledge" / "cards.json").read_text(encoding="utf-8"))}


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(auth, "USERS", USERS)
    for mod in (flags, settings):
        monkeypatch.setattr(mod.DEPS, "pool", None)
    monkeypatch.setattr(admin, "check_model", lambda name: None)
    monkeypatch.setattr(admin, "_hospital_cities", lambda: [("BANGALORE", 42), ("INDORE", 7), ("KOCHI", 2)])
    saved_rows = dict(settings._cache["rows"])
    saved_flags = dict(flags._cache["rollouts"])
    flags._cache["rollouts"]["ADMIN_PORTAL"] = "ADMIN"
    yield
    settings._cache["rows"].clear(); settings._cache["rows"].update(saved_rows)
    flags._cache["rollouts"].clear(); flags._cache["rollouts"].update(saved_flags)


def bearer(username):
    u = USERS[username]
    return {"Authorization": "Bearer " + auth.issue_token(username, u["role"], u["password"])}


# ── regions ─────────────────────────────────────────────────────────────
def test_default_regions_are_the_rule_chat_followed():
    v = regions.current()
    assert [(r["name"], r["cities"]) for r in v["regions"]] == [
        ("North", ["MUMBAI", "PUNE", "DELHI", "AMRITSAR"]),
        ("South", ["HYDERABAD", "BANGALORE", "CHENNAI", "MYSORE", "VIZAG"]),
        ("RoI", ["LUCKNOW", "AHMEDABAD"])]
    assert v["excluded"] == ["KOCHI"]
    assert [regions.region_of(c) for c in ("Bengaluru", "kochi", "Indore", "", "UNKNOWN")] == \
        ["South", "Excluded", "Other", "No city", "No city"]


@pytest.mark.parametrize("bad, says", [
    ({"regions": []}, "between 1 and 20"),
    ({"regions": [{"name": "South", "cities": ["Bangalore"]}, {"name": "West", "cities": ["Bengaluru"]}]}, "belongs to one region"),
    ({"regions": [{"name": "Other", "cities": []}]}, "kept for cities in no region"),
    ({"regions": [{"name": "A", "cities": ["X'Y"]}]}, "does not look like a city"),
    ({"regions": [{"name": "A", "cities": ["PUNE"]}], "excluded": ["pune"]}, "also excluded"),
])
def test_bad_region_maps_are_refused(bad, says):
    with pytest.raises(ValueError, match=says):
        regions.validate(bad)


def test_admin_edits_regions_and_chat_and_dashboards_follow():
    client = TestClient(app)
    assert client.get("/api/admin/regions", headers=bearer("rh")).status_code == 404
    view = client.get("/api/admin/regions", headers=bearer("boss")).json()
    assert {c["city"]: c["region"] for c in view["cities"]}["INDORE"] == "Other" and not view["overridden"]
    before = reuse.version()
    new = {"regions": [{"name": "South", "cities": ["BANGALORE", "KOCHI"]}, {"name": "West", "cities": ["INDORE", "PUNE"]}],
           "excluded": []}
    assert client.put("/api/admin/settings/regions.map", json={"value": new}, headers=bearer("boss")).status_code == 200
    # chat's rule is written from it for the next question, and saved answers are retired
    text = prompt._agent_instructions(None, None)
    assert "REGION (South / West)" in text and "* West cities: Indore, Pune" in text and "<<REGIONS>>" not in text
    assert "KOCHI IS EXCLUDED" not in text and reuse.version() != before
    # the dashboards' Region level
    m = client.get("/api/explore/regions", headers=bearer("rh")).json()
    assert m["regions"][:2] == ["South", "West"] and m["city_region"]["KOCHI"] == "South"
    assert m["city_region"]["BENGALURU"] == "South"                 # other spellings follow
    bad = client.put("/api/admin/settings/regions.map", headers=bearer("boss"),
                     json={"value": {"regions": [{"name": "A", "cities": ["PUNE"]}, {"name": "B", "cities": ["pune"]}]}})
    assert bad.status_code == 400


def test_pages_use_the_admins_regions():
    page = (ROOT / "templates" / "explore.html").read_text(encoding="utf-8")
    assert "/api/explore/regions" in page and "REG.city_region" in page
    assert 'id="regions"' in (ROOT / "templates" / "admin.html").read_text(encoding="utf-8")
    assert "Mysore" not in CARDS["term_lender_onboarding"]["text"]


# ── the decisions, in every place that states them ──────────────────────
def test_qec_against_target_is_unique_and_targets_are_pro_rated():
    tva, period = CARDS["term_target_vs_achievement"]["text"], CARDS["rule_target_period"]["text"]
    assert "COUNT(DISTINCT bb.mobile)" in tva and "under 80 is below bar" in tva
    assert "pro-rate the target of that month by working days" in period and "not pro-rated" not in period
    t = prompt._INSTRUCTIONS_TEMPLATE
    assert "QEC COMPARED WITH A TARGET is always unique borrowers" in t and "a TvA % under 80% is below bar" in t
    assert drr.DRR_BAR_PCT == 80


def test_fnda_colour_is_one_rule():
    for text in (explore._STATUS_SQL, explore._LATEST_RESPONSE_CTE):
        assert "fnda_rt1_offer_type" in explore._LATEST_RESPONSE_CTE
        assert "IN ('blue','green','yellow') THEN 'GREEN'" in explore._STATUS_SQL
    assert "blue, green or yellow" in CARDS["term_funder_risk_band"]["text"]
    t = prompt._INSTRUCTIONS_TEMPLATE
    assert "Never drop a FNDA QEC for having no RT1 record" in t and "INNER JOIN that CTE" not in t


def test_prompt_contradictions_are_gone():
    t = prompt._INSTRUCTIONS_TEMPLATE
    assert "COUNT(DISTINCT ld.mobile::bigint) AS disbursals" not in t                    # trend example (A6)
    assert "not a cohort" in t and "not a cohort" in CARDS["rule_metric_own_dates"]["text"]   # conversion (A4)
    assert "CURRENT_DATE" not in t.replace("never use CURRENT_DATE", "")                  # IST, not UTC (B6)
    assert "ld.provider_name ILIKE" not in t                                              # C1
    assert "via staff_user.username = payout_event.owner_username" in t     # C2
    assert "this quarter" not in t and "no documented rules yet" not in t
    assert "NULLIF(COUNT(DISTINCT ld.id),0) AS ats" in t


def test_drr_uses_the_dashboards_filters():
    import datetime as dt
    sql = drr._drr_sql(dt.date(2026, 11, 1), dt.date(2026, 11, 22))
    assert explore.BASE in sql and explore.VALID_DO in sql
    assert "case_type" not in sql and "ld.provider_city" not in sql
    assert "AT TIME ZONE 'UTC')::date >=" not in sql                                     # index-friendly dates


def test_no_card_has_an_apostrophe_inside_a_word():
    # The card loader reads text between two apostrophes as a reference to
    # another card; "lender's" would throw the pairing off.
    for cid, c in CARDS.items():
        assert not re.search(r"\w'\w", c["text"]), cid
