"""
Tests for schema retrieval (app/rag.py), sign-in tokens (app/auth.py),
dashboard chart settings (app/dashboards.py) and feature flags (app/flags.py).

No database or API key needed:
    pytest
"""
import json
import os
import tempfile
import unittest
from pathlib import Path

from app.rag import (
    KnowledgeCards, SchemaRetriever, VectorIndex, card_hash, doc_hash, load_cards,
    parse_join_edges, sync_cards, tables_in_sql,
)

CARDS_FILE = Path(__file__).resolve().parent.parent / "knowledge" / "cards.json"

BLOCKS = {
    "lending_case": "lending_case\n   - id (uuid, PK)\n   - case_ref (varchar)\n   - client_id (uuid, FK)",
    "client_profile": "client_profile\n   - id (uuid, PK)\n   - mobile (int8)\n   - gender (varchar)",
    "client_cosigner": "client_cosigner\n   - id (uuid, PK)\n   - application_id (uuid, FK)",
    "payout_event": "payout_event\n   - id (uuid, PK)\n   - case_ref (varchar)\n   - utr_number (varchar)",
    "case_precheck": "case_precheck\n   - id (uuid, PK)\n   - application_id (uuid, FK)",
    "ref_region": "ref_region\n   - id (int4, PK)\n   - name (varchar)",
}
DESCRIPTIONS = {
    "payout_event": "Disbursed loans: disbursal count, GMV, UTR number.",
    "client_cosigner": "Co-borrower, i.e. the PATIENT: patient name, patient date of birth.",
    "case_precheck": "Eligibility checks, i.e. QEC: unique QEC per borrower mobile.",
    "client_profile": "Borrowers: name, mobile, gender.",
}
JOINS = """
   - lending_case.case_ref = payout_event.case_ref
   - lending_case.client_id = client_profile.id
   - client_cosigner.application_id = lending_case.id
   - case_precheck.application_id = lending_case.id
   - client_status.mobile::bigint = client_profile.mobile   (cast needed)
"""


def make(**kw):
    kw.setdefault("core", ["payout_event"])
    return SchemaRetriever(BLOCKS, DESCRIPTIONS, parse_join_edges(JOINS), **kw)


class ParseTests(unittest.TestCase):
    def test_join_edges_include_casts(self):
        edges = parse_join_edges(JOINS)
        self.assertIn(("client_status", "client_profile"), edges)
        self.assertEqual(len(edges), 5)

    def test_tables_in_sql(self):
        sql = "SELECT * FROM payout_event ld LEFT JOIN lending_case aa ON aa.case_ref = ld.case_ref"
        self.assertEqual(tables_in_sql(sql, BLOCKS), {"payout_event", "lending_case"})


class RetrieveTests(unittest.TestCase):
    def test_core_always_included(self):
        tables, _ = make().retrieve("gender split")
        self.assertIn("payout_event", tables)
        self.assertIn("client_profile", tables)

    def test_second_topic_not_drowned_out(self):
        tables, _ = make().retrieve("patient name and UTR for disbursals")
        self.assertIn("client_cosigner", tables)

    def test_join_path_tables_are_added(self):
        # coborrower only reaches payout_event through lending_case.
        tables, info = make().retrieve("patient name and UTR for disbursals")
        self.assertIn("lending_case", tables)
        self.assertIn("lending_case", info["added_for_joins"])

    def test_companions_come_along(self):
        r = make(companions={"case_precheck": ["client_profile"]})
        tables, _ = r.retrieve("unique QEC count")
        self.assertIn("client_profile", tables)

    def test_sticky_tables_kept_for_follow_ups(self):
        tables, _ = make().retrieve("now split that by state", sticky={"client_cosigner"})
        self.assertIn("client_cosigner", tables)

    def test_table_named_outright(self):
        tables, _ = make().retrieve("count rows in ref_region")
        self.assertIn("ref_region", tables)

    def test_results_follow_display_order(self):
        tables, _ = make().retrieve("patient name and UTR for disbursals")
        self.assertEqual(tables, [t for t in BLOCKS if t in tables])

    def test_semantic_ranking_used_when_warm(self):
        # A fake embedder: "qec" text points one way, everything else another.
        def embed(texts):
            return [[1.0, 0.0] if "qec" in t.lower() else [0.0, 1.0] for t in texts]
        r = make(embed_fn=embed)
        self.assertTrue(r.warm())
        tables, info = r.retrieve("how many QEC")
        self.assertEqual(info["mode"], "semantic+keyword")
        self.assertIn("case_precheck", tables)

    def test_embedding_failure_falls_back_to_keywords(self):
        calls = {"n": 0}

        def embed(texts):
            calls["n"] += 1
            if calls["n"] > 1:
                raise RuntimeError("API down")
            return [[1.0, 0.0] for _ in texts]
        r = make(embed_fn=embed)
        r.warm()
        tables, info = r.retrieve("patient name")
        self.assertEqual(info["mode"], "keyword")
        self.assertIn("client_cosigner", tables)


CARDS = [
    {"id": "r1", "type": "rule", "title": "base", "text": "Always anchor."},
    {"id": "t1", "type": "term", "title": "disbursal count", "text": "COUNT DISTINCT mobile. Apply 'base'."},
    {"id": "t2", "type": "term", "title": "lender wise", "text": "Same as 'disbursal count', by lender."},
    {"id": "t3", "type": "term", "title": "qec count", "text": "Earliest check per application."},
]


class KnowledgeCardTests(unittest.TestCase):
    def test_expand_follows_references_but_not_rules(self):
        kb = KnowledgeCards(CARDS)
        self.assertEqual([c["id"] for c in kb.expand(["t2"])], ["t1", "t2"])

    def test_expand_ignores_unknown_ids(self):
        self.assertEqual(KnowledgeCards(CARDS).expand(["nope"]), [])

    def test_expand_does_not_follow_a_rules_citations(self):
        # A rule is in the prompt anyway; what it cites must not ride along with every term that cites the rule.
        cards = CARDS + [{"id": "r2", "type": "rule", "title": "other product", "text": "See 'qec count'."},
                         {"id": "t4", "type": "term", "title": "amount", "text": "Apply 'other product'."}]
        self.assertEqual([c["id"] for c in KnowledgeCards(cards).expand(["t4"])], ["t4"])

    def test_real_cards_keep_express_discharge_out_of_medical_loan_questions(self):
        kb = KnowledgeCards(load_cards(str(CARDS_FILE)))
        for term in ("term_disbursal_amount", "term_qec_count", "term_weekly_review"):
            got = {c["id"] for c in kb.expand([term])}
            self.assertFalse({c for c in got if c.startswith("term_idl")}, term)
        self.assertIn("term_idl_delivery_orders", {c["id"] for c in kb.expand(["term_idl_stages"])})   # ID still brings ID

    def test_load_rejects_bad_type_and_duplicates(self):
        for bad in ([{"id": "a", "type": "fact", "title": "x", "text": "y"}],
                    [CARDS[0], CARDS[0]],
                    [{"id": "a", "type": "rule", "title": "x"}]):
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
                json.dump(bad, f)
            try:
                with self.assertRaises(ValueError):
                    load_cards(f.name)
            finally:
                os.unlink(f.name)

    def test_real_cards_file_is_valid_and_references_resolve(self):
        kb = KnowledgeCards(load_cards(str(CARDS_FILE)))
        titles = {c["title"].lower() for c in kb.cards}
        for c in kb.cards:
            for ref in kb.refs[c["id"]]:
                self.assertIn(kb.by_id[ref]["title"].lower(), titles)
        self.assertTrue(kb.rules and kb.terms)
        self.assertFalse(any("settled_date" in c["text"] for c in kb.cards))


class _FakeCursor:
    def __init__(self, db):
        self.db, self.result = db, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.db.log.append(sql.split()[0].upper())
        if "to_regclass" in sql:
            self.result = [(True,)]
        elif sql.lstrip().startswith("SELECT id, content_hash"):
            self.result = list(self.db.rows.items())
        elif sql.lstrip().startswith("INSERT"):
            self.db.rows[params[0]] = params[5]
        elif sql.lstrip().startswith("DELETE"):
            for i in params[1]:
                self.db.rows.pop(i, None)

    def fetchone(self):
        return self.result[0]

    def fetchall(self):
        return self.result


class _FakeConn:
    def __init__(self, rows):
        self.rows, self.log, self.commits = dict(rows), [], 0

    def cursor(self):
        return _FakeCursor(self)

    def commit(self):
        self.commits += 1


class SyncTests(unittest.TestCase):
    def test_only_changed_cards_are_embedded_and_removed_ones_deleted(self):
        conn = _FakeConn({"t1": card_hash(CARDS[1]), "gone": "x"})
        embedded = []

        def embed(texts):
            embedded.extend(texts)
            return [[0.0] * 3 for _ in texts]
        out = sync_cards(conn, CARDS, embed)
        self.assertEqual(out["unchanged"], 1)
        self.assertEqual(sorted(out["upserted"]), ["r1", "t2", "t3"])
        self.assertEqual(out["deleted"], ["gone"])
        self.assertEqual(len(embedded), 3)
        self.assertNotIn("gone", conn.rows)
        self.assertEqual(conn.commits, 1)

    def test_dry_run_writes_nothing(self):
        conn = _FakeConn({})
        out = sync_cards(conn, CARDS, embed_fn=None, dry_run=True)
        self.assertEqual(len(out["upserted"]), 4)
        self.assertNotIn("INSERT", conn.log)
        self.assertNotIn("CREATE", conn.log)
        self.assertEqual(conn.commits, 0)


class VectorIndexTests(unittest.TestCase):
    DOCS = {"a": (doc_hash("t", "alpha"), "alpha"), "b": (doc_hash("t", "beta"), "beta")}

    def test_stored_vectors_are_reused_and_only_stale_ones_embedded(self):
        embedded = []

        def embed(texts):
            embedded.extend(texts)
            return [[0.0, 1.0] for _ in texts]
        stored = {"a": (self.DOCS["a"][0], [1.0, 0.0]), "b": ("old-hash", [9.0, 9.0])}
        idx = VectorIndex(self.DOCS, embed_fn=embed, load_stored=lambda: stored)
        self.assertTrue(idx.warm())
        self.assertEqual(embedded, ["beta"])
        self.assertEqual(idx.vectors["a"], [1.0, 0.0])
        self.assertEqual(idx.search([1.0, 0.0], 1), ["a"])

    def test_store_failure_still_warms_by_embedding(self):
        def broken():
            raise RuntimeError("Supabase down")
        idx = VectorIndex(self.DOCS, embed_fn=lambda texts: [[1.0] for _ in texts], load_stored=broken)
        self.assertTrue(idx.warm())
        self.assertEqual(set(idx.vectors), {"a", "b"})

    def test_search_before_warm_returns_none(self):
        self.assertIsNone(VectorIndex(self.DOCS, embed_fn=None).search([1.0], 1))


from app import auth, dashboards  # noqa: E402


class AuthTests(unittest.TestCase):
    def setUp(self):
        self._saved = auth.USERS
        auth.USERS = {"rh": {"password": "pw-1", "role": "RH"}}

    def tearDown(self):
        auth.USERS = self._saved

    def test_token_round_trip(self):
        token = auth.issue_token("rh", "RH", "pw-1")
        self.assertEqual(auth.check_token(token), {"username": "rh", "role": "RH"})

    def test_changed_password_signs_everyone_out(self):
        token = auth.issue_token("rh", "RH", "pw-1")
        auth.USERS["rh"]["password"] = "pw-2"
        self.assertIsNone(auth.check_token(token))

    def test_tampered_or_unknown_tokens_are_rejected(self):
        token = auth.issue_token("rh", "RH", "pw-1")
        self.assertIsNone(auth.check_token(token[:-2] + "xx"))
        self.assertIsNone(auth.check_token(auth.issue_token("ghost", "X", "pw-1")))
        self.assertIsNone(auth.check_token(""))
        self.assertIsNone(auth.check_token("not.a.jwt"))

    def test_role_comes_from_config_not_the_token(self):
        token = auth.issue_token("rh", "ADMIN", "pw-1")
        self.assertEqual(auth.check_token(token)["role"], "RH")

    def test_token_holds_no_plain_password_hash(self):
        import base64
        import hashlib
        payload = auth.issue_token("rh", "RH", "pw-1").split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        plain = hashlib.sha256(b"pw-1").hexdigest()
        self.assertNotIn(plain[:12], json.dumps(claims))
        self.assertNotIn("pw-1", json.dumps(claims))

    def test_verify_password(self):
        self.assertEqual(auth.verify_password(" rh ", "pw-1")["role"], "RH")
        self.assertIsNone(auth.verify_password("rh", "pw-2"))
        self.assertIsNone(auth.verify_password("ghost", "pw-1"))
        self.assertIsNone(auth.verify_password("rh", ""))


class DashboardSpecTests(unittest.TestCase):
    def test_chart_settings_keep_known_keys_only(self):
        self.assertEqual(dashboards._clean_spec({"type": "bar", "sql": "DROP", "top": 5}),
                         {"type": "bar", "top": 5})
        self.assertEqual(dashboards._clean_spec("nope"), {})
        kept = dashboards._clean_spec({"zoom": True, "exclude": {"lender": ["FNDC"]}})
        self.assertEqual(kept, {"zoom": True, "exclude": {"lender": ["FNDC"]}})


from app import flags  # noqa: E402


class FlagTests(unittest.TestCase):
    def setUp(self):
        self._saved = dict(flags.FLAGS)
        flags.FLAGS.clear()
        flags.DEPS.pool = None
        flags._cache.update(rollouts={}, checked=0.0)

    def tearDown(self):
        flags.FLAGS.clear()
        flags.FLAGS.update(self._saved)
        flags._cache.update(rollouts={}, checked=0.0)

    def test_parse_rollout(self):
        self.assertEqual(flags.parse_rollout("ON"), {"*"})
        self.assertEqual(flags.parse_rollout(" off "), set())
        self.assertEqual(flags.parse_rollout(None), set())
        self.assertEqual(flags.parse_rollout("tester, Admin"), {"TESTER", "ADMIN"})

    def test_new_flags_default_to_testers_only(self):
        flags.register("new_report")
        self.assertTrue(flags.enabled("NEW_REPORT", "TESTER"))
        self.assertFalse(flags.enabled("new_report", "ADMIN"))
        self.assertFalse(flags.enabled("NEW_REPORT"))
        flags.register("OLD_THING", default="on")
        self.assertTrue(flags.enabled("OLD_THING", "RH"))

    def test_rollout_by_role(self):
        flags.register("NEW_REPORT")
        flags._cache["rollouts"] = {"NEW_REPORT": "TESTER"}
        self.assertTrue(flags.enabled("NEW_REPORT", "TESTER"))
        self.assertTrue(flags.enabled("NEW_REPORT", "tester"))
        self.assertFalse(flags.enabled("NEW_REPORT", "ADMIN"))
        self.assertFalse(flags.enabled("NEW_REPORT", None))
        self.assertEqual(flags.for_role("TESTER"), {"NEW_REPORT": True})

    def test_unknown_flag_is_off(self):
        self.assertFalse(flags.enabled("NO_SUCH_FLAG", "ADMIN"))

    def test_failed_read_keeps_last_values(self):
        flags.register("NEW_REPORT")
        flags.DEPS.pool = object()
        flags._cache["rollouts"] = {"NEW_REPORT": "off"}
        original = flags._load_rollouts
        flags._load_rollouts = lambda: (_ for _ in ()).throw(RuntimeError("Supabase down"))
        try:
            self.assertFalse(flags.enabled("NEW_REPORT", "RH"))
        finally:
            flags._load_rollouts = original

    def test_rows_are_reread_after_cache_expires(self):
        flags.register("NEW_REPORT")
        flags.DEPS.pool = object()
        original = flags._load_rollouts
        flags._load_rollouts = lambda: {"new_report": "off"}
        try:
            self.assertFalse(flags.enabled("NEW_REPORT", "RH"))
            flags._load_rollouts = lambda: {"new_report": "on"}
            self.assertFalse(flags.enabled("NEW_REPORT", "RH"))   # still cached
            flags._cache["checked"] = 0.0
            self.assertTrue(flags.enabled("NEW_REPORT", "RH"))
        finally:
            flags._load_rollouts = original

    def test_required_hides_endpoint_when_off(self):
        from fastapi import Depends, FastAPI
        from fastapi.testclient import TestClient
        flags.register("NEW_REPORT")
        flags._cache["rollouts"] = {"NEW_REPORT": "TESTER"}
        api = FastAPI()

        @api.get("/x", dependencies=[Depends(flags.required("NEW_REPORT"))])
        def x():
            return "ok"
        saved = auth.USERS
        auth.USERS = {"t": {"password": "p", "role": "TESTER"}, "r": {"password": "p", "role": "RH"}}
        try:
            client = TestClient(api)
            bearer = lambda u: {"Authorization": "Bearer " + auth.issue_token(u, "", "p")}
            self.assertEqual(client.get("/x", headers=bearer("t")).status_code, 200)
            self.assertEqual(client.get("/x", headers=bearer("r")).status_code, 404)
            self.assertEqual(client.get("/x").status_code, 401)
        finally:
            auth.USERS = saved


if __name__ == "__main__":
    unittest.main()
