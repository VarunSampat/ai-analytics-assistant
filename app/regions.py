"""
Regions: which hospital cities each region (each regional head) covers.

One definition for the whole app, kept as the admin setting "regions.map"
(Admin portal > Regions), because the cities under each regional head change:
  - the AI's region rule (app/prompt.py fills it in for every question);
  - the Region level and filter of the fixed dashboards (the page asks
    /api/explore/regions, so a change shows on the next page load, with no
    rebuild);
  - saved answers: a change retires the region-wise ones (reuse.version).

Region is the HOSPITAL's city (provider_site.city), never the borrower's.
A city in no region is "Other"; an excluded city is left out of region-wise
answers altogether (the rule had "Kochi is excluded"); a hospital with no city
is "No city".

The default is the rule the AI followed until 23 Nov 2026 (app/prompt.py):
North = Mumbai, Pune, Delhi, Amritsar; South = Hyderabad, Bangalore, Chennai,
Mysore, Vizag; RoI = Lucknow, Ahmedabad; Kochi excluded.
"""
import hashlib
import json
import re

from app import settings

KEY = "regions.map"
OTHER, EXCLUDED, NO_CITY = "Other", "Excluded", "No city"
RESERVED = {OTHER.lower(), EXCLUDED.lower(), NO_CITY.lower()}

DEFAULT = {
    "regions": [
        {"name": "North", "cities": ["MUMBAI", "PUNE", "DELHI", "AMRITSAR"]},
        {"name": "South", "cities": ["HYDERABAD", "BANGALORE", "CHENNAI", "MYSORE", "VIZAG"]},
        {"name": "RoI", "cities": ["LUCKNOW", "AHMEDABAD"]},
    ],
    "excluded": ["KOCHI"],
}

# Other spellings of a city, so "Bengaluru" counts as Bangalore wherever it
# appears (payout_event.provider_city and the DRR use these).
SPELLINGS = {"BANGALORE": ["BENGALURU"], "MYSORE": ["MYSURU"], "VIZAG": ["VISAKHAPATNAM"]}
_CANONICAL = {alt: city for city, alts in SPELLINGS.items() for alt in alts}

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 &()/.-]{0,39}$")
_CITY = re.compile(r"^[A-Z][A-Z .-]{0,59}$")          # no quotes: the names go into SQL patterns


def city_key(city) -> str:
    """A city as the dashboards store it: upper case, single spaces, one spelling."""
    c = " ".join(str(city or "").upper().split())
    return _CANONICAL.get(c, c)


def validate(value) -> dict:
    """The admin's map, cleaned, or ValueError saying what to fix."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            raise ValueError("Expected the regions and their cities.")
    if not isinstance(value, dict) or not isinstance(value.get("regions"), list):
        raise ValueError("Expected the regions and their cities.")
    if not 1 <= len(value["regions"]) <= 20:
        raise ValueError("Keep between 1 and 20 regions.")
    seen_names, owner, out = set(), {}, []
    for r in value["regions"]:
        if not isinstance(r, dict):
            raise ValueError("Each region needs a name and its cities.")
        name = " ".join(str(r.get("name") or "").split())
        if not _NAME.match(name):
            raise ValueError(f"“{name or '(blank)'}”: a region name is 1 to 40 letters, digits or spaces.")
        if name.lower() in RESERVED:
            raise ValueError(f"“{name}” is kept for cities in no region; choose another name.")
        if name.lower() in seen_names:
            raise ValueError(f"There are two regions called “{name}”.")
        seen_names.add(name.lower())
        cities = []
        for c in r.get("cities") or []:
            c = city_key(c)
            if not c:
                continue
            if not _CITY.match(c):
                raise ValueError(f"“{c}” does not look like a city name.")
            if c in owner and owner[c] != name:
                raise ValueError(f"{c.title()} is in both {owner[c]} and {name}; a city belongs to one region.")
            if c not in cities:
                cities.append(c)
                owner[c] = name
        out.append({"name": name, "cities": cities})
    excluded = []
    for c in value.get("excluded") or []:
        c = city_key(c)
        if not c:
            continue
        if not _CITY.match(c):
            raise ValueError(f"“{c}” does not look like a city name.")
        if c in owner:
            raise ValueError(f"{c.title()} is in {owner[c]} and also excluded; pick one.")
        if c not in excluded:
            excluded.append(c)
    if sum(len(r["cities"]) for r in out) + len(excluded) > 300:
        raise ValueError("At most 300 cities in all.")
    return {"regions": out, "excluded": excluded}


settings.register(KEY, default=DEFAULT, kind="custom", validator=validate, group="Regions",
                  label="Regions and their cities",
                  help="Which hospital cities each region (regional head) covers. Chat's region-wise answers and "
                       "the dashboards' Region level follow it.",
                  applies="next question, and dashboards when next opened")


def current() -> dict:
    return settings.get(KEY)


def region_of(city, value: dict = None) -> str:
    """The region of a hospital city: a region's name, Excluded, Other or No city."""
    value = value or current()
    c = city_key(city)
    if not c or c in ("UNKNOWN", "NO CITY"):
        return NO_CITY
    if c in value["excluded"]:
        return EXCLUDED
    for r in value["regions"]:
        if c in r["cities"]:
            return r["name"]
    return OTHER


def payload(value: dict = None) -> dict:
    """For the dashboards: the region names in order and each city's region
    (other spellings included)."""
    value = value or current()
    city_region = {}
    for r in value["regions"]:
        for c in r["cities"]:
            city_region[c] = r["name"]
    for c in value["excluded"]:
        city_region[c] = EXCLUDED
    for alt, c in _CANONICAL.items():
        if c in city_region:
            city_region[alt] = city_region[c]
    return {"regions": [r["name"] for r in value["regions"]] + [OTHER, EXCLUDED, NO_CITY],
            "city_region": city_region, "version": version(value)}


def version(value: dict = None) -> str:
    value = value or current()
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode("utf-8")).hexdigest()[:12]


def _patterns(city: str) -> str:
    return " OR ".join(f"<city_col> ILIKE '%{s.lower()}%'" for s in [city] + SPELLINGS.get(city, []))


def prompt_rule(value: dict = None) -> str:
    """The AI's region rule, written from the admin's map."""
    value = value or current()
    names = [r["name"] for r in value["regions"]]
    lines = [f"REGION ({' / '.join(names)}): Region is based on the HOSPITAL's CITY. The admin keeps this list "
             f"(Admin portal > Regions); there are {len(names)} regions:"]
    for r in value["regions"]:
        cities = ", ".join(c.title() for c in r["cities"]) or "(no cities yet)"
        lines.append(f"       * {r['name']} cities: {cities}")
    if value["excluded"]:
        ex = ", ".join(c.title() for c in value["excluded"])
        cond = " AND ".join(f"NOT ({_patterns(c)})" for c in value["excluded"])
        lines.append(f"     EXCLUDED: {ex}. For region-wise queries leave {'it' if len(value['excluded']) == 1 else 'them'} "
                     f"out entirely (do NOT bucket into any region or 'Other'), as a real WHERE/AND condition: {cond}.")
    lines.append("     When a user asks anything \"region-wise\" (or names a region), bucket by these city lists using a CASE "
                 "with ILIKE on the city column (one ILIKE per city and spelling). Use provider_site.city for every metric, "
                 "disbursals included (see the card 'hospital wise, city wise and BD user wise disbursal and settlement'). Pattern:")
    lines.append("       CASE")
    for r in value["regions"]:
        if r["cities"]:
            lines.append(f"         WHEN {' OR '.join(_patterns(c) for c in r['cities'])} THEN '{r['name']}'")
    lines.append("         ELSE 'Other'")
    lines.append("       END AS region")
    lines.append("     GROUP BY this region expression for region-wise breakdowns; or filter on it when the user asks for a "
                 "specific region. Region-wise applies to ALL metrics (disbursals, QEC, settlements, targets, etc.). Cities "
                 "matching none of the lists (and not excluded) fall into 'Other'.")
    return "\n".join(lines)
