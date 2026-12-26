"""Create the demo loan database: every table in schema.json, filled with
invented data that follows the business rules in knowledge/cards.json.

    DATA_DATABASE_URL=postgresql://... python scripts/seed_demo_db.py --yes

It DROPS and recreates the demo tables in that database. Everything is
random but repeatable (fixed seed): names, phone numbers, hospitals, amounts.
Phone numbers all start with 90000, a range no real subscriber uses here.
"""
import argparse
import datetime as dt
import json
import os
import random
import sys
import uuid
from pathlib import Path

import psycopg2
from psycopg2.extras import Json, execute_values

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TENANT = "3f2c9a71-5b8e-4d2a-9c61-7e0b4a2d1f58"   # the demo company (rule 'medical loan base conditions')
BORROWER_TYPE = 54                                 # content_type_id of a borrower
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
START = dt.date(2024, 4, 1)
IDL_START = dt.date(2026, 1, 1)

R = random.Random(20261226)


def uid() -> str:
    return str(uuid.UUID(int=R.getrandbits(128), version=4))


def at(day: dt.date, h0: int = 9, h1: int = 20) -> dt.datetime:
    return dt.datetime(day.year, day.month, day.day, R.randint(h0, h1 - 1), R.randint(0, 59),
                       R.randint(0, 59), tzinfo=IST)


def later(t: dt.datetime, minutes_lo: int, minutes_hi: int) -> dt.datetime:
    return t + dt.timedelta(minutes=R.randint(minutes_lo, minutes_hi))


# ── DDL ──────────────────────────────────────────────────────────────────
TYPES = {"float8": "double precision", "_varchar": "varchar[]", "int2": "smallint"}

EXTRA_TABLES = {
    "ref_working_days": [("id", "uuid"), ("active", "bool"), ("created_at", "timestamptz"),
                         ("updated_at", "timestamptz"), ("date", "timestamptz"), ("is_working", "bool"),
                         ("description", "varchar")],
    "event_webhook": [("id", "uuid"), ("created_at", "timestamptz"), ("service", "varchar"), ("data", "jsonb")],
    "case_lender_link_history": [("id", "uuid"), ("history_id", "int8"), ("history_date", "timestamptz"),
                                 ("created_at", "timestamptz"), ("application_id", "uuid"),
                                 ("funder_id", "uuid"), ("live_status", "varchar")],
}


def guess_type(col: str) -> str:
    if col == "id" or col.endswith("_id"):
        return "uuid"
    if col.endswith("_at"):
        return "timestamptz"
    if col.endswith("_date"):
        return "date"
    if col in ("active",) or col.startswith("is_"):
        return "bool"
    return "varchar"


def table_columns() -> dict:
    from app.catalog import EXTRA_COLUMNS, TABLE_COLUMNS
    meta = json.loads((ROOT / "schema.json").read_text(encoding="utf-8"))
    out = {}
    for t in meta["tables"]:
        cols = [(f["name"], f["database_type"]) for f in t["fields"]]
        have = {c for c, _ in cols}
        for c in TABLE_COLUMNS.get(t["name"], []):
            if c not in have:
                cols.append((c, guess_type(c)))
                have.add(c)
        for c, typ in EXTRA_COLUMNS.get(t["name"], []):
            if c not in have:
                cols.append((c, typ))
                have.add(c)
        out[t["name"]] = cols
    out.update(EXTRA_TABLES)
    return out


def create_tables(cur, tables: dict):
    for name, cols in tables.items():
        cur.execute(f"DROP TABLE IF EXISTS {name} CASCADE")
        body = ", ".join(f"{c} {TYPES.get(t, t)}" + (" PRIMARY KEY" if c == "id" and name != "case_lender_link_history" else "")
                         for c, t in cols)
        cur.execute(f"CREATE TABLE {name} ({body})")
    for table, col in [("case_bill", "application_id"), ("case_precheck", "application_id"),
                       ("case_lender_link", "application_id"), ("case_owner", "application_id"),
                       ("payout_event", "case_ref"), ("lending_case", "case_ref"), ("lending_case", "client_id"),
                       ("staff_target", "user_id"), ("doc_file", "object_id"), ("rules_outcome", "application_id"),
                       ("case_disposition", "application_id"), ("case_partner_ref", "application_id")]:
        cur.execute(f"CREATE INDEX ON {table} ({col})")


def insert(cur, tables: dict, name: str, rows: list):
    if not rows:
        return
    known = [c for c, _ in tables[name]]
    keys = sorted({k for r in rows for k in r})
    unknown = set(keys) - set(known)
    if unknown:
        raise SystemExit(f"{name}: unknown columns {sorted(unknown)}")
    values = [tuple(Json(r[k]) if isinstance(r.get(k), (dict, list)) and k != "case_type" else r.get(k)
                    for k in keys) for r in rows]
    execute_values(cur, f"INSERT INTO {name} ({', '.join(keys)}) VALUES %s", values, page_size=2000)


# ── reference data ───────────────────────────────────────────────────────
CITIES = {  # city: (state, areas, weight)
    "Mumbai": ("Maharashtra", ["Andheri", "Powai", "Thane West", "Chembur"], 5),
    "Pune": ("Maharashtra", ["Kothrud", "Hadapsar", "Baner"], 3),
    "Delhi": ("Delhi", ["Saket", "Dwarka", "Rohini", "Karol Bagh"], 5),
    "Amritsar": ("Punjab", ["Ranjit Avenue", "Lawrence Road"], 1),
    "Hyderabad": ("Telangana", ["Banjara Hills", "Gachibowli", "Kukatpally"], 4),
    "Bangalore": ("Karnataka", ["Whitefield", "Jayanagar", "Hebbal", "Indiranagar"], 5),
    "Chennai": ("Tamil Nadu", ["Adyar", "Anna Nagar", "Velachery"], 4),
    "Mysore": ("Karnataka", ["Kuvempunagar", "Vijayanagar"], 1),
    "Vizag": ("Andhra Pradesh", ["MVP Colony", "Dwaraka Nagar"], 1),
    "Lucknow": ("Uttar Pradesh", ["Gomti Nagar", "Aliganj"], 2),
    "Ahmedabad": ("Gujarat", ["Navrangpura", "Satellite"], 2),
    "Kochi": ("Kerala", ["Edappally", "Kakkanad"], 1),
}
BRANDS = ["Summit", "Riverside", "Oakwood", "Pinecrest", "Lakeview", "Sunrise", "Greenfield", "Harbor",
          "Maple", "Northstar", "Silverline", "Bluebell"]
FIRST = ["Aarav", "Diya", "Kabir", "Ishaan", "Anaya", "Vihaan", "Myra", "Reyansh", "Sara", "Arjun", "Tara",
         "Rohan", "Nisha", "Dev", "Kiara", "Aditi", "Neel", "Zoya", "Manav", "Leela", "Omar", "Ritu", "Sameer",
         "Pia", "Yusuf", "Naina", "Kunal", "Asha", "Bala", "Chitra", "Farah", "Gautam", "Hema", "Imran"]
LAST = ["Rao", "Shah", "Nair", "Iyer", "Mehta", "Kapoor", "Das", "Pillai", "Gill", "Reddy", "Bose", "Khan",
        "Joshi", "Menon", "Verma", "Kulkarni", "Sethi", "Chopra", "Banerjee", "Patel", "Dutta", "Saxena"]
LENDERS = [("FNDA", "Alpha Finance Limited", "Alpha"), ("FNDB", "Bravo Credit", "Bravo"),
           ("FNDC", "Cobalt Capital", "Cobalt"), ("FNDD", "Delta Lending", "Delta")]
SPECIALITIES = ["s", "m", "og", "or", "op", "et", "on", "ur", "de", "ca", "ne", "dt", "ph", "di", "o", ""]
LEAD_SOURCES = ["Billing Desk", "Doctor Referral", "Walk-in", "Insurance Desk", "Camp", "", None]
HOLIDAYS = ["01-26", "03-14", "08-15", "10-02", "10-20", "11-01", "12-25"]


def name() -> tuple:
    return R.choice(FIRST), R.choice(LAST)


def mobile() -> int:
    return int(f"90000{R.randint(0, 99999):05d}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=os.getenv("DATA_DATABASE_URL", ""))
    ap.add_argument("--yes", action="store_true", help="drop and recreate the demo tables")
    ap.add_argument("--scale", type=float, default=1.0, help="applications per day multiplier")
    ap.add_argument("--if-stale", type=int, metavar="DAYS",
                    help="do nothing when the newest application is under DAYS days old")
    args = ap.parse_args()
    if not args.url:
        raise SystemExit("Set DATA_DATABASE_URL or pass --url.")
    if not args.yes:
        raise SystemExit("This drops and recreates the demo tables. Re-run with --yes.")
    if args.if_stale is not None:
        newest = newest_application(args.url)
        if newest and (dt.datetime.now(IST) - newest).days < args.if_stale:
            print(f"[SEED] demo data is current (newest application {newest:%d %b %Y}); not reseeding.")
            return
        print(f"[SEED] demo data {'is stale' if newest else 'is missing'}; seeding.")

    today = dt.date.today()
    tables = table_columns()
    rows = {t: [] for t in tables}
    now = dt.datetime.now(IST)

    def add(table, **kw):
        kw.setdefault("id", uid())
        cols = {c for c, _ in tables[table]}
        if "created_at" in cols:
            kw.setdefault("created_at", now)
        if "updated_at" in cols:
            kw.setdefault("updated_at", kw.get("created_at", now))
        if "active" in cols:
            kw.setdefault("active", True)
        rows[table].append(kw)
        return kw

    # geography
    states, city_ids, pins = {}, {}, {}
    for city, (state, _, _) in CITIES.items():
        if state not in states:
            states[state] = add("ref_region", name=state)["id"]
        city_ids[city] = add("ref_city", name=city.upper(), state_id=states[state])["id"]
        pins[city] = [add("ref_postcode", pincode=R.randint(110001, 699999), city_id=city_ids[city])["id"]
                      for _ in range(4)]

    # products, lenders, partners, labels
    products = {code: add("ref_product", code=code, name=label)["id"]
                for code, label in [("medical_loan", "Medical Loan"), ("idl", "Express Discharge")]}
    funders = {code: add("funder", code=code, name=nm, display_name=disp, status="active", eta=R.randint(1, 4))["id"]
               for code, nm, disp in LENDERS}
    rt1_partner = add("ref_partner", code="fnda_rt1_offer_type", name="Alpha RT1 offer")["id"]
    addons = [add("ref_partner_product", code=c, name=n, cost=cost, description=n)
              for c, n, cost in [("HC", "Health Cover", 1499.0), ("HS", "Hospicash", 799.0), ("PA", "Personal Accident", 499.0)]]
    labels = {n: add("doc_label", name=n, display_name=n.replace("_", " ").title())["id"]
              for n in ["delivery_order", "delivery_order_final", "kyc", "bill"]}
    idel = add("ref_rules_type", code="IDEL", name="Express eligibility", rules_type="eligibility")["id"]

    # plans
    plans = []
    for code, _, disp in LENDERS:
        for tenure, adv in [(6, 0), (9, 1), (12, 2)]:
            plans.append(add("plan_template", name=f"{code.lower()}_{tenure}_{adv}", display_name=f"{disp} {tenure}/{adv}",
                             funder_id=funders[code], tenure=tenure, tenure_type="months", total_no_of_emi=tenure,
                             no_of_advance_emi=adv, no_of_post_emi=tenure - adv, roi_min=0.0, roi_max=R.choice([0.0, 12.0, 18.0]),
                             roi_interest_type="flat", installment_type="monthly", processing_fee_applicable=True,
                             processing_fee_type="percentage", processing_fee=R.choice([1.5, 2.0, 2.5]),
                             discount_name="no cost", discount_type="percentage", discount_value=R.choice([4.0, 6.0, 8.0]),
                             funder_irr=R.choice([14.0, 16.5, 18.0])))

    # hospitals
    hospitals = []
    for city, (_, areas, weight) in CITIES.items():
        for _ in range(max(1, weight)):
            brand = R.choice(BRANDS)
            area = R.choice(areas)
            h = add("provider_site", name=f"{brand} Hospital, {area}, {city}", city=city,
                    active=R.random() > 0.05, agreement_date=at(START - dt.timedelta(days=R.randint(0, 700))),
                    provider_type="summit" if brand == "Summit" else "non-summit",
                    category=R.choice(["flagship", "mid_market", "mid_market", "standard"]),
                    processing_fee_type="percentage", processing_fee_value=str(R.choice([0, 1, 2])),
                    discount_deduct=R.random() < 0.5, discount_type="percentage", ownership_type="private",
                    funder_id=funders[R.choice(LENDERS)[0]])
            h["_weight"] = R.uniform(0.5, 2.0) * weight
            h["_idl"] = R.random() < 0.3
            h["_lenders"] = R.sample([c for c, _, _ in LENDERS], R.randint(2, 4))
            hospitals.append(h)
            if h["_idl"]:
                add("provider_product_link", provider_id=h["id"], product_id=products["idl"])
            add("provider_product_link", provider_id=h["id"], product_id=products["medical_loan"])
            for p in plans:
                if any(p["name"].startswith(c.lower()) for c in h["_lenders"]) and R.random() < 0.7:
                    add("plan_template_link", object_id=h["id"], content_type_id=31, plan_template_id=p["id"])

    # staff: BDs, each covering a few hospitals
    staff, next_id = [], 101
    for i in range(30):
        f, l = name()
        u = add("staff_user", id=next_id, username=f"{f.lower()}.{l.lower()}{i}", first_name=f, last_name=l,
                is_active=R.random() > 0.1, date_joined=at(START - dt.timedelta(days=R.randint(-500, 600))),
                employee_code=f"EMP{next_id:04d}", tenant_id=TENANT, mobile=mobile())
        next_id += 1
        staff.append(u)
    add("staff_user", id=next_id, username="system.account", first_name="System", last_name="Account",
        is_active=True, date_joined=at(START), employee_code="EMP0000", tenant_id=TENANT)
    for h in hospitals:
        h["_bds"] = R.sample(staff, R.choice([1, 1, 2]))

    # working-day calendar: national holidays off, the odd Sunday worked
    for year in range(START.year, today.year + 1):
        for md in HOLIDAYS:
            d = dt.date.fromisoformat(f"{year}-{md}")
            add("ref_working_days", date=dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc),
                is_working=False, description="Holiday")
    # targets: per BD per hospital per month, sized to the hospital's share of
    # the expected volume so achievement lands around 70-120%
    total_w = sum(h["_weight"] for h in hospitals)
    month = START.replace(day=1)
    while month <= today:
        growth = 1 + (month - START).days / 700
        qec_month = 10 * growth * 26 * 0.84 * args.scale
        for h in hospitals:
            for bd in h["_bds"]:
                qec = qec_month * h["_weight"] / total_w / len(h["_bds"]) * R.uniform(0.95, 1.35)
                dos = qec * 0.5
                for typ, val in [("qec", qec), ("disbursal_count", dos), ("disbursal_gmv", dos * 190000),
                                 ("cross_sell", dos * 0.3)]:
                    add("staff_target", user_id=bd["id"], provider_id=h["id"], product_id=products["medical_loan"],
                        year=month.year, month=month.month, type=typ,
                        value=round(val) if R.random() > 0.04 else 0, active=True)
        month = (month + dt.timedelta(days=32)).replace(day=1)

    # applications
    weights = [h["_weight"] for h in hospitals]
    borrowers, seq, hist_seq = [], 100000, 1
    day = START
    while day <= today:
        growth = 1 + (day - START).days / 700
        n = int(R.gauss(10, 3) * growth * args.scale * (0.35 if day.weekday() == 6 else 1))
        for _ in range(max(0, n)):
            h = R.choices(hospitals, weights)[0]
            idl = h["_idl"] and day >= IDL_START and R.random() < 0.3
            created = at(day)
            if borrowers and R.random() < 0.08:
                bb = R.choice(borrowers)
            else:
                f, l = name()
                bb = add("client_profile", first_name=f, last_name=l, mobile=mobile(), tenant_id=TENANT,
                         gender=R.choice(["m", "f"]), title=R.choice(["Mr", "Ms", "Mrs"]),
                         date_of_birth=dt.date(R.randint(1960, 2003), R.randint(1, 12), R.randint(1, 28)),
                         created_at=created)
                borrowers.append(bb)
                add("client_employment", object_id=bb["id"], content_type_id=BORROWER_TYPE, created_at=created,
                    monthly_income=float(R.randrange(15000, 180000, 1000)),
                    employment_type=R.choice(["salaried", "salaried", "self_employed", "business"]),
                    occupation=R.choice(["engineer", "teacher", "trader", "driver", "nurse", "manager", "farmer"]),
                    company=R.choice(["Acme Corp", "Globex", "Initech", "Umbrella Retail", "Self"]),
                    medium_of_salary=R.choice(["bank", "bank", "cash"]), itr_available=R.random() < 0.4)
                add("postal_address", object_id=bb["id"], content_type_id=BORROWER_TYPE, created_at=created,
                    address_type="resident", address_line_1=f"{R.randint(1, 400)}, {R.choice(['MG Road', 'Station Road', 'Lake View', 'Park Street'])}",
                    pincode_id=R.choice(pins[h["city"]]), ownership_type=R.choice(["owned", "rented"]),
                    vintage=R.randint(1, 20))
            seq += 1
            purpose = "idl" if idl else "medical_loan"
            aa = add("lending_case", case_ref=f"AC{seq}", case_purpose=purpose, created_at=created,
                     tenant_id=TENANT if R.random() > 0.03 else uid(),
                     source_channel_id=None if R.random() > 0.04 else uid(), client_id=bb["id"],
                     amount_required=float(R.randrange(20000, 400000, 500)), status="new")
            bd = R.choice(h["_bds"]) if R.random() > 0.06 else None
            if bd:
                add("case_owner", application_id=aa["id"], user_id=bd["id"], created_at=later(created, 1, 90))
            bill = round(aa["amount_required"] * R.uniform(1.0, 1.3), -2)
            ala = add("case_bill", application_id=aa["id"], provider_id=h["id"], created_at=created,
                      amount_requested=aa["amount_required"], bill_amount=bill, bill_date=day,
                      speciality=R.choice(SPECIALITIES), lead_source=R.choice(LEAD_SOURCES),
                      patient_name=" ".join(name()), patient_is_client=R.choice(["yes", "no"]),
                      status="active", invoice_no=f"INV{seq}")

            # funnel
            if idl:
                seed_idl(add, aa, bb, h, created, funders, labels, idel, today)
                continue
            r = R.random()
            if r < 0.08:
                continue                                   # new
            aa["status"] = "counselled"
            if r < 0.16:
                continue                                   # counselled, no QEC
            aa["status"] = "eligibility_done"
            first = later(created, 5, 240)
            for k in range(R.choice([1, 1, 1, 2, 3])):
                add("case_precheck", application_id=aa["id"], created_at=later(first, k * 30, k * 30 + 20),
                    status="done", source="app")
            sent = [c for c in h["_lenders"] if not (c == "FNDA" and first.date() < dt.date(2025, 1, 1))] or ["FNDB"]
            bands = {}
            for code in sent:
                band = R.choices(["GREEN", "AMBER", "RED", "new", "EXT_FAILURE"], [42, 22, 28, 5, 3])[0]
                bands[code] = band
                ref = f"{code}-{R.randint(10**7, 10**8 - 1)}"
                t = later(first, 1, 30)
                live = {"GREEN": "eligibility_done", "AMBER": "bank_statement_pending", "RED": "rejected"}.get(band, "assigned")
                add("case_lender_link", application_id=aa["id"], funder_id=funders[code], created_at=t,
                    funder_risk_band=band, live_status=live, funder_case_ref=ref,
                    approved_limit=int(round(aa["amount_required"] * R.uniform(0.8, 1.2), -3)) if band == "GREEN" else 0,
                    status="assigned" if R.random() < 0.04 else "sent",
                    reason="Declined due to Internal Policy" if band == "RED" and R.random() < 0.5 else None,
                    funder_response={"decision": band.lower()} if band != "new" else None)
                if code == "FNDA":
                    colour = {"GREEN": R.choice(["green", "blue", "yellow"]), "AMBER": "red"}.get(band)
                    if colour:
                        add("case_partner_ref", application_id=aa["id"], third_party_id=rt1_partner, case_ref=colour,
                            created_at=t)
                    add("event_webhook", service="FNDA_RT1_OFFER", created_at=later(t, 1, 60),
                        data={"Activity_ID": ref, "segments": colour or "red",
                              "offer": {"Personal Loan": {"offer_eligibile": "YES" if band == "GREEN" else "NO",
                                                          "loan_amount": str(int(aa["amount_required"])) if band == "GREEN" else ""}}})
                if code == "FNDB":
                    statuses = (["NEED_BANK_STATEMENT", "UNDER_REVIEW", "APPROVED"] if band == "AMBER"
                                else ["APPROVED"] if band == "GREEN" else ["REJECTED"])
                    for k, st in enumerate(statuses):
                        add("event_webhook", service="FNDB", created_at=later(t, 60 * k, 60 * k + 50),
                            data={"customerRefId": ref, "customerStatus": st,
                                  "customerSubStatus": "BANK_STATEMENT_FAILED" if st == "NEED_BANK_STATEMENT" and R.random() < 0.3 else None})
                if code in ("FNDA", "FNDB", "FNDD") and band == "AMBER":
                    link = uid()
                    for k, st in enumerate(["eligibility_done", "bank_statement_pending",
                                            R.choice(["under_review", "suspended", "eligibility_done"])]):
                        add("case_lender_link_history", id=link, history_id=hist_seq, application_id=aa["id"],
                            funder_id=funders[code], live_status=st, created_at=t,
                            history_date=later(t, 120 * k, 120 * k + 100))
                        hist_seq += 1
            green = [c for c, b in bands.items() if b == "GREEN"]
            aa["sub_status"] = R.choice(["kyc_pending", "rfd_pending", "repayment_pending", "insurance_policy_pending", None])
            if not green or R.random() > 0.72:
                aa["status"] = "approved" if green else "rejected" if all(b == "RED" for b in bands.values()) else "eligibility_done"
                continue
            # disbursal
            lender = R.choice(green)
            pay_day = first.date() + dt.timedelta(days=R.choice([0, 0, 1, 1, 2, 3, 5, 8]))
            if pay_day > today:
                continue
            aa["status"], aa["sub_status"] = "disbursed", None
            aa["funder_id"] = ala["funder_id"] = funders[lender]
            plan = R.choice([p for p in plans if p["funder_id"] == funders[lender]])
            ala["plan_template_id"] = plan["id"]
            amount = float(round(aa["amount_required"] * R.uniform(0.85, 1.0), -2))
            settled = pay_day + dt.timedelta(days=R.randint(2, 25))
            state = R.choices(["Disbursed", "Loan Availed", "Settled"], [25, 15, 60])[0]
            if state == "Settled" and settled > today:
                state = "Disbursed"
            ops = R.choices([None, "disbursed", "loan_cancelled", "duplicate/test"], [40, 55, 4, 1])[0]
            add("payout_event", case_ref=aa["case_ref"], crm_ref=f"CRM{seq}", created_at=at(pay_day),
                payout_date=at(pay_day), payout_amount=amount, status=state, ops_status=ops,
                provider_name=h["name"], provider_city=h["city"].upper(), owner_username=bd["username"] if bd else None,
                lender=lender, rules_status="APPROVE", mobile=str(bb["mobile"]), plan_display_name=plan["display_name"],
                settled_on=at(settled) if state == "Settled" else None, utr_number=f"UTR{R.randint(10**11, 10**12 - 1)}")
            loan = add("loan_account", application_id=aa["id"], external_id=f"LN{seq}", payout_date=pay_day,
                       tenure=plan["tenure"], tenure_type="months", roi=plan["roi_max"], roi_interest_type="flat",
                       processing_fee=plan["processing_fee"], processing_fee_type="percentage", loan_type="medical",
                       settled_amount=amount if state == "Settled" else None,
                       settled_on=settled if state == "Settled" else None, created_at=at(pay_day))
            if R.random() < 0.3:
                add("addon_sale", identifier=loan["external_id"], application_id=aa["id"], date_of_sale=pay_day,
                    status="active", is_bundled=R.random() < 0.5, product_id=R.choice(addons)["id"],
                    customer_identifier=str(bb["mobile"]), created_at=at(pay_day))
        day += dt.timedelta(days=1)

    for h in hospitals:
        for k in [k for k in h if k.startswith("_")]:
            del h[k]
    conn = psycopg2.connect(args.url)
    with conn, conn.cursor() as cur:
        create_tables(cur, tables)
        for t in tables:
            insert(cur, tables, t, rows[t])
    conn.close()
    for t in sorted(tables):
        print(f"{t:28s} {len(rows[t]):>8,}")


def newest_application(url: str):
    """created_at of the newest demo application, or None when there is none."""
    conn = psycopg2.connect(url, connect_timeout=10)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.lending_case') IS NOT NULL")
            if not cur.fetchone()[0]:
                return None
            cur.execute("SELECT MAX(created_at) FROM lending_case")
            return cur.fetchone()[0]
    finally:
        conn.close()


def seed_idl(add, aa, bb, h, created, funders, labels, idel, today):
    """An Express Discharge application through its funnel stages."""
    r = R.random()
    if r < 0.25:
        return
    add("case_disposition", application_id=aa["id"], created_at=later(created, 10, 120),
        question="Counselled?", response="yes")
    aa["status"] = "counselled"
    if r < 0.35:
        return
    aa["status"] = "eligibility_done"
    t = later(created, 60, 600)
    ok = R.random() < 0.75
    add("rules_outcome", application_id=aa["id"], rules_type_id=idel, created_at=t, trigger="app",
        outcome={"final_status": "APPROVE" if ok else "REJECT"}, status="done",
        approved_limit=aa["amount_required"] if ok else 0)
    if not ok:
        return
    code = R.choice(["FNDB", "FNDC"])
    add("case_lender_link", application_id=aa["id"], funder_id=funders[code], created_at=later(t, 5, 60),
        funder_risk_band="GREEN", live_status="eligibility_done", status="sent",
        approved_limit=int(round(aa["amount_required"], -3)), funder_case_ref=f"{code}-{R.randint(10**7, 10**8 - 1)}")
    aa["sub_status"] = R.choice(["insurance_policy_pending", "kyc_pending", "limit_block_pending", None])
    if R.random() < 0.8:
        when = later(t, 600, 4000)
        if when.date() <= today:
            add("doc_file", object_id=bb["id"], content_type_id=BORROWER_TYPE, label_id=labels["delivery_order"],
                created_at=when, file="ido.pdf", status="uploaded")
            if R.random() < 0.75 and (when + dt.timedelta(days=2)).date() <= today:
                add("doc_file", object_id=bb["id"], content_type_id=BORROWER_TYPE,
                    label_id=labels["delivery_order_final"], created_at=later(when, 600, 2800),
                    file="fdo.pdf", status="uploaded")
                aa["status"], aa["sub_status"] = "disbursed", None


if __name__ == "__main__":
    main()
