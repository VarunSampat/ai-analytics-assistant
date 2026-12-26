"""The tables and columns the agent may use, and the schema text built from
schema.json (Metabase metadata)."""
import json
import os
import re

from app.rag import schema_document

# ======================================================================
#  SCHEMA — built automatically from your Metabase metadata JSON.
# ----------------------------------------------------------------------
#  Put the Metabase metadata file (the {"tables": [...]} JSON) in your project
#  and point SCHEMA_JSON_PATH at it. List ONLY the tables you want the agent to
#  use in TABLE_WHITELIST — everything else in the file is ignored, so the agent
#  can't query tables you don't expose and isn't overwhelmed with irrelevant ones.
#
#  When the database changes, refresh the JSON (re-pull from Metabase) and
#  restart — no hand-editing of the schema text needed. Your QUERY/JOIN/BEHAVIOR
#  rules below are kept separate and are NOT regenerated.
# ======================================================================

# Path to the Metabase metadata JSON. Defaults to a file next to manage.py; can
# be overridden with an env var.
SCHEMA_JSON_PATH = os.getenv(
    "SCHEMA_JSON_PATH",
    str((__import__("pathlib").Path(__file__).resolve().parent.parent / "schema.json")),
)

# ONLY these tables are exposed to the agent. Edit this list to add/remove tables.
TABLE_WHITELIST = [
    "case_precheck",
    "client_status",
    "lending_case",
    "case_owner",
    "client_profile",
    "provider_site",
    "staff_user",
    "case_bill",
    "payout_event",
    "plan_template",
    "plan_template_link",
    "funder",
    "staff_target",
    "case_lender_link",
    "case_partner_ref",
    "ref_partner",
    "addon_sale",
    "loan_account",
    "ref_partner_product",
    "client_cosigner",
    "client_invoice",
    "client_employment",
    "postal_address",
    "ref_postcode",
    "ref_city",
    "ref_region",
    "ref_product",
    # Express Discharge (ID): the QuickSight funnel's stages (cards rule_idl_*).
    "case_disposition",
    "rules_outcome",
    "ref_rules_type",
    "doc_file",
    "doc_label",
    "provider_product_link",
]

# Per-table COLUMN control. For any table listed here, ONLY these columns are
# included in the schema the agent sees — everything else is dropped (less noise,
# fewer tokens). A table NOT listed here keeps ALL its columns. Primary/foreign
# keys you join on must be included here, or the agent won't know they exist.
#
# Leave a table out of this dict to include all its columns; add it with a short
# list to trim. Column names must match the database column names exactly.
TABLE_COLUMNS = {
    "case_precheck": [
        "id", "created_at", "updated_at", "status", "application_id",
    ],
    "client_status": [
        "id", "mobile", "funder_risk_band",
    ],
    "lending_case": [
        "id", "active", "created_at", "updated_at", "case_ref",
        "status", "tenant_id", "client_id", "funder_id", "amount_required", "sub_status", "source_channel_id",
        "case_purpose",
    ],
    "case_owner": [
        "id", "active", "created_at", "updated_at",
        "application_id", "user_id",
    ],
    # occupation_type / source_of_income / gross_annual_income are 100% NULL here
    # and occupation is 99.7% NULL — dropped so the agent cannot answer an income
    # or occupation question from a dead column. client_employment is the source.
    "client_profile": [
        "id", "created_at", "updated_at", "title", "first_name",
        "middle_name", "last_name", "mobile", "gender", "date_of_birth",
        "tenant_id", "user_id",
    ],
    "provider_site": [
        "id", "name", "active",
        "agreement_date", "processing_fee_type", "processing_fee_value", "funder_id", "city", "discount_deduct",
         "provider_type", "discount_type", "category",
    ],
    "staff_user": [
        "id", "username", "first_name",
        "last_name", "is_active", "mobile", "source_channel_id",
        "employee_code", "date_joined",
    ],
    "case_bill": [
        "id", "active", "created_at", "updated_at", "amount_requested",
        "application_id", "status", "provider_id", "patient_id", "name",
        "speciality", "plan_template_id", "disease_type", "bill_amount", "bill_date", "invoice_no",
        "date_of_discharge", "discharged", "funder_id", "patient_name", "patient_is_client",
        # funder_risk_band is left out on purpose: it has known problems,
        # and the overall QEC status is built from case_lender_link.
        "case_type", "lead_source",
    ],
    "payout_event": [
        "id", "active", "created_at", "updated_at", "case_ref", "crm_ref",
        "payout_date", "payout_amount", "ops_status", "status",
        "provider_name", "provider_city", "owner_username", "lender", "rules_status",
        "mobile", "settled_on", "plan_display_name", "utr_number",
    ],
    "plan_template": [
        "id", "active", "created_at", "updated_at", "name", "display_name",
        "roi_min", "roi_max", "roi_interest_type", "tenure", "tenure_type",
        "processing_fee_applicable", "processing_fee_type", "processing_fee",
        "installment_type", "total_no_of_emi", "no_of_advance_emi", "no_of_post_emi",
        "discount_name", "discount_type", "discount_value", "funder_id",
        "funder_irr",
    ],
    "plan_template_link": [
        "id", "active", "created_at", "updated_at", "object_id", "plan_template_id",
    ],
    "funder": [
        "id", "display_name", "name", "code",
    ],
    "staff_target": [
        "id", "active", "created_at", "updated_at",
        "user_id", "provider_id", "product_id", "year", "month", "type", "value",
    ],
    "case_lender_link": [
        "id", "active", "created_at", "updated_at", "application_id", "funder_id", "reason", "funder_response", "application_status", "funder_risk_band", "live_status",
        "approved_limit",   # > 0 = Express Discharge "QEC approved" (card term_idl_stages)
        "status",           # 'assigned' rows were never sent (QuickSight's lender view leaves them out)
    ],
    "case_partner_ref": [
        "id", "application_id", "case_ref", "third_party_id",
    ],
    "ref_partner": [
        "id", "code",
    ],
    "addon_sale": [
        "id", "active", "identifier", "date_of_sale", "status", "is_bundled",
        "application_id", "product_id", "customer_identifier",
    ],
    "loan_account": [
        "id", "external_id", "application_id",
    ],
    "ref_partner_product": [
        "id", "name", "code", "cost", "description",
    ],
    "client_cosigner": [
        "id", "active", "created_at", "updated_at", "title", "first_name",
        "middle_name", "last_name", "mobile", "relation_to_client",
        "date_of_birth", "application_id",
    ],
    "client_invoice": [
        "id", "active", "created_at", "updated_at", "final_invoice_number",
        "invoice_no", "bill_amount", "bill_date", "client_id", "patient_id",
    ],
    # object_id is the borrower FK (generic relation, single content type =
    # borrower.borrower). email is deliberately excluded (personal data), and so
    # are sub_occupation / date_of_joining / department / work_experience, which
    # are empty or all-zero for every row and would only invite blank answers.
    "client_employment": [
        "id", "active", "created_at", "updated_at", "object_id",
        "monthly_income", "employment_type", "occupation", "company",
        "medium_of_salary", "itr_available",
    ],
    # Borrower address. object_id is the FK, but UNLIKE client_employment this
    # generic relation is shared: only 21,750 of 52,600 rows are borrowers, so
    # content_type_id is included and every query MUST filter it to 54.
    # lat / long are dropped (NULL on every row) and so are owner_name /
    # relation_with_owner (97% NULL, and third-party personal names).
    "postal_address": [
        "id", "active", "created_at", "updated_at", "object_id", "content_type_id",
        "address_type", "address_line_1", "address_line_2", "landmark",
        "ownership_type", "vintage", "pincode_id",
    ],
    "ref_postcode": [
        "id", "pincode", "city_id",
    ],
    "ref_city": [
        "id", "name", "state_id",
    ],
    "ref_region": [
        "id", "name",
    ],
    "ref_product": [
        "id", "code", "name", "active",
    ],
    # Express Discharge (ID). Only what the ID cards use: never documents'
    # file, other_file or password, and only the BRE result, not its inputs.
    "case_disposition": [
        "id", "active", "created_at", "application_id",
    ],
    "rules_outcome": [
        "id", "active", "created_at", "application_id", "rules_type_id", "status", "outcome", "approved_limit",
    ],
    "ref_rules_type": [
        "id", "code", "rules_type", "name",
    ],
    "doc_file": [
        "id", "active", "created_at", "object_id", "content_type_id", "label_id",
    ],
    "doc_label": [
        "id", "name",
    ],
    "provider_product_link": [
        "id", "active", "provider_id", "product_id",
    ],
}


# Columns that EXIST in the database but are absent from the Metabase metadata
# snapshot, because schema.json goes stale between pulls. Without this the agent
# cannot see them at all — _build_schema_text can only list what the JSON holds,
# so a real column silently vanishes from the prompt even while a rule below
# tells the agent to select it (utr_number was in exactly that state). Refreshing
# schema.json is the permanent fix; this keeps the prompt truthful until then.
EXTRA_COLUMNS = {
    "staff_target": [("product_id", "uuid")],
    "payout_event": [("utr_number", "varchar")],
}


def _build_schema_text(json_path: str, whitelist: list, column_map: dict,
                       extra_map: dict = None) -> str:
    """Read the Metabase metadata JSON and produce a compact schema description
    for only the whitelisted tables (and, where specified, only the allowed
    columns). Returns formatted text for the prompt.

    Metabase shape: {"tables": [ {"name": ..., "fields": [ {"name":..., "database_type":..., "semantic_type":..., "fk_target_field_id":...}, ... ]}, ... ]}
    column_map: {table_name: [allowed_col, ...]}. Tables absent from this map keep all columns.
    """
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
    except FileNotFoundError:
        print(f"[SCHEMA][WARNING] Metadata file not found at {json_path}. "
              f"Falling back to an empty schema — the agent will not know any tables.")
        return "(No schema available — metadata file missing.)"
    except Exception as e:
        print(f"[SCHEMA][WARNING] Could not parse metadata JSON: {e}")
        return "(No schema available — metadata file could not be parsed.)"

    tables = meta.get("tables", []) if isinstance(meta, dict) else []
    wanted = {name.lower() for name in whitelist}
    # Normalize the column map to lowercase table keys for matching.
    col_map_lower = {k.lower(): set(v) for k, v in column_map.items()}

    # Index tables by name for ordered output following the whitelist.
    by_name = {}
    for t in tables:
        tname = (t.get("name") or "").lower()
        if tname in wanted:
            by_name[tname] = t

    lines = []
    for i, name in enumerate(whitelist, start=1):
        t = by_name.get(name.lower())
        if not t:
            print(f"[SCHEMA][WARNING] Whitelisted table '{name}' not found in metadata.")
            continue

        lines.append(f"{i}. {t.get('name')}")
        # Sort fields by their database position so the listing matches the table.
        fields = sorted(t.get("fields", []), key=lambda fld: fld.get("database_position", 0))

        # Columns known to exist in the DB but missing from this metadata snapshot.
        extras = (extra_map or {}).get(name.lower(), [])
        extra_names = {c for c, _ in extras}

        # If this table has a column allowlist, filter to it (and warn on misses).
        allowed = col_map_lower.get(name.lower())
        if allowed is not None:
            available = {fld.get("name", "") for fld in fields}
            missing = allowed - available - extra_names
            for m in sorted(missing):
                print(f"[SCHEMA][WARNING] Column '{m}' listed for table '{name}' "
                      f"not found in metadata — skipped.")
            fields = [fld for fld in fields if fld.get("name", "") in allowed]

        for fld in fields:
            col = fld.get("name", "")
            dbtype = fld.get("database_type", "")
            tags = []
            if fld.get("semantic_type") == "type/PK":
                tags.append("PK")
            if fld.get("fk_target_field_id") is not None:
                tags.append("FK")
            tag_str = f", {', '.join(tags)}" if tags else ""
            lines.append(f"   - {col} ({dbtype}{tag_str})")
        for col, dbtype in extras:
            lines.append(f"   - {col} ({dbtype})")
        lines.append("")  # blank line between tables

    return "\n".join(lines).strip() if lines else "(No matching tables found.)"


# Generate the schema text once at import.
SCHEMA_TEXT = _build_schema_text(SCHEMA_JSON_PATH, TABLE_WHITELIST, TABLE_COLUMNS, EXTRA_COLUMNS)
print(f"[SCHEMA] Loaded {len(TABLE_WHITELIST)} whitelisted table(s) from metadata.")


# What each table is FOR, in the words users ask in. The Metabase metadata has
# no descriptions, and column names alone match questions poorly ("QEC" never
# appears in case_precheck's columns). Keep these in step with
# the QUERY RULES when a table's meaning changes.
TABLE_DESCRIPTIONS = {
    "case_precheck": "Eligibility checks, i.e. QEC (quick eligibility check): QEC count, unique QEC per borrower mobile per month, QEC to disbursement conversion.",
    "client_status": "Borrower-level lender profile status by mobile number (green / amber / red).",
    "lending_case": "Loan applications: application count, status lifecycle (new, counselled, QEC, disbursed), counselling, pipeline, ref code, anchor, channel, amount required. Links borrowers, disbursals and all application-side tables.",
    "case_owner": "Which BD (business development executive, sales person) an application is assigned to; BD-wise performance.",
    "client_profile": "Borrowers, the person taking the loan / customer: name, mobile, gender, date of birth, age.",
    "provider_site": "Hospitals / partner clinics: hospital name, city, region (North, South, RoI), category, hospital type, subvention type, processing fee, agreement date. Hospital-wise breakdowns.",
    "staff_user": "Users and employees: BD name, username, employee code, sales team member.",
    "case_bill": "Loan amount details per application: loan amount requested, product type (medical loan, personal loan, IDL, merchant loan), department / speciality (cardiology, oncology, ortho, gynaec), disease type, patient name, bill amount, invoice, discharge, hospital, lead source.",
    "payout_event": "Disbursed loans, one row per disbursal: disbursal count, disbursed amount, GMV, ATS (average ticket size), DRR, settlement and settlement date, UTR number, disbursement or settlement data export, lender code (FNDB, FNDC, FNDA Alpha, FNDD), scheme, hospital name and city, Summit vs non-Summit, BD username.",
    "plan_template": "Loan schemes: scheme name, tenure, number of EMIs, advance EMI, interest rate ROI, IRR, processing fee, subvention, the lender offering it.",
    "plan_template_link": "Which loan schemes are enabled at which hospital: scheme-to-hospital mapping, scheme onboarding, scheme gap.",
    "funder": "Lenders / NBFC partners: lender name, display name and code (Bravo, Cobalt, Alpha, Delta).",
    "staff_target": "Monthly targets per BD, hospital and product: target vs achievement for QEC, DO count (disbursal count), DO amount (GMV) and attachment/VAS (cross-sell).",
    "case_lender_link": "An application sent to each lender: lender-wise RAG (green, amber, red, NOT_SENT_YET), lender response, lender-specific QEC status, live status, rejection reason.",
    "case_partner_ref": "External reference codes from third parties per application (used for the Alpha / FNDA RAG offer type).",
    "ref_partner": "Third-party integration master; codes for external reference codes.",
    "addon_sale": "Cross-sell / attachments: extra products (insurance etc.) sold alongside a loan, date of sale, attachment count.",
    "loan_account": "Loans linked to cross-sell records by external id; bridges cross-sell to applications.",
    "ref_partner_product": "Cross-sell product catalogue: product name, code, cost.",
    "client_cosigner": "Co-borrower, i.e. the PATIENT: patient name, patient date of birth, patient mobile, relation with borrower.",
    "client_invoice": "Borrower invoices: patient id, invoice number, final invoice number, bill amount, bill date.",
    "client_employment": "Borrower employment and income: monthly income, salaried vs self-employed, occupation, company / employer, salary medium, ITR.",
    "postal_address": "Where the borrower lives: residential / permanent address, address lines, pincode.",
    "ref_postcode": "Pincode master for borrower addresses; links to city.",
    "ref_city": "City / district master for borrower addresses.",
    "ref_region": "State master for borrower addresses.",
    "ref_product": "Product master for targets: medical loan, IDL (express discharge).",
    "case_disposition": "Counselling dispositions recorded by the BD; Express Discharge (ID / IDL) counselling done.",
    "rules_outcome": "Rule-engine (BRE) results per application; the ID Eligibility BRE (code IDEL) is the Express Discharge (ID / IDL) QEC, with its final_status.",
    "ref_rules_type": "BRE type master: IDEL = ID Eligibility (Express Discharge QEC).",
    "doc_file": "Uploaded documents of a borrower; Express Discharge (ID / IDL) interim delivery order (DO) and final delivery order (final disbursal), dated by created_at.",
    "doc_label": "Document labels: delivery_order (ID interim DO), delivery_order_final (ID final disbursal).",
    "provider_product_link": "Which products a hospital is switched on for (product via ref_product.code, e.g. idl): which hospitals are live on Express Discharge (ID).",
}


# Tables a query rule always needs together. Retrieval ranks tables one at a
# time, so it cannot know that the unique-QEC skeleton dedups on the borrower's
# mobile, or that the attachment skeleton walks to the BD and hospital. When the
# key table is picked, its companions come with it.
TABLE_COMPANIONS = {
    "case_precheck": ["lending_case", "client_profile"],
    "addon_sale": ["loan_account", "lending_case", "client_profile",
                       "case_owner", "staff_user",
                       "case_bill", "provider_site"],
    "staff_target": ["provider_site", "ref_product", "staff_user",
                           "case_precheck", "addon_sale",
                           "case_bill"],
    "case_lender_link": ["funder"],
    "case_partner_ref": ["ref_partner", "case_lender_link"],
    "case_owner": ["staff_user"],
    "client_cosigner": ["case_bill"],
    "client_employment": ["client_profile"],
    "postal_address": ["client_profile", "ref_postcode"],
    "rules_outcome": ["ref_rules_type", "lending_case"],
    "doc_file": ["doc_label", "lending_case"],
    "case_disposition": ["lending_case"],
    "provider_product_link": ["ref_product", "provider_site"],
}


def _split_schema_blocks(schema_text: str) -> dict:
    """{table: block} from SCHEMA_TEXT, dropping the "N. " list numbers (they
    would have gaps once only some tables are shown)."""
    blocks = {}
    for chunk in schema_text.split("\n\n"):
        m = re.match(r"\s*\d+\.\s+([A-Za-z_][A-Za-z0-9_]*)", chunk)
        if m:
            blocks[m.group(1).lower()] = re.sub(r"^\s*\d+\.\s+", "", chunk.strip())
    return blocks


_SCHEMA_BLOCKS = _split_schema_blocks(SCHEMA_TEXT)

# What sync_rag stores for each table (and the retriever indexes).
SCHEMA_DOCUMENTS = {t: schema_document(t, b, TABLE_DESCRIPTIONS.get(t, ""))
                    for t, b in _SCHEMA_BLOCKS.items()}
