"""
Schema retrieval (RAG) for the loan agent.

Instead of handing the agent every whitelisted table's columns on every
question, pick the handful of tables the question is about and show only
those. The retriever is deliberately generic — documents in, ranked names out —
so the same machinery can later index the QUERY RULES or worked question->SQL
examples.

How a question is matched to tables:
  1. SEMANTIC: the question is embedded (OpenAI text-embedding-3-small) and
     compared with an embedding of each table's description + column names.
  2. KEYWORD: words in the question that appear in a table's name, columns or
     description add a boost. This is also the whole ranking when embeddings
     are unavailable (no key, API down, index still warming).
  3. ALWAYS-ON: the configured core tables, any table named outright in the
     question, and the tables the previous answer's SQL used (so "now split
     that by city" keeps its tables).
  4. JOIN CLOSURE: the picked tables are connected through the documented join
     graph, adding any in-between table the joins need. Without this the agent
     could be shown two tables it has no way to join.

Where vectors live: Supabase's rag_documents table (pgvector) is the store for
both table and card embeddings; `python scripts/sync_rag.py` writes it. The app
reads every vector ONCE at startup, in a background thread, and ranks in memory,
so answering a question costs one embedding call and no database round trip.
A document whose text changed since the last sync is embedded in memory at
startup (and a reminder to run sync_rag is logged), so a stale store never
means a stale answer.
"""

import hashlib
import json
import math
import os
import re
import threading
import time
from collections import deque

EMBED_MODEL = os.getenv("RAG_EMBED_MODEL", "text-embedding-3-small")

# A join line in the prompt looks like "a_table.col = b_table.col", optionally
# with a cast ("client_status.mobile::bigint = client_profile.mobile").
_JOIN_RE = re.compile(r"\b([a-z_][a-z0-9_]*)\.[a-z_][a-z0-9_]*(?:::[a-z]+)?\s*=\s*([a-z_][a-z0-9_]*)\.[a-z_][a-z0-9_]*")
_WORD_RE = re.compile(r"[a-z0-9]+")

# Words too common in loan questions to say anything about which table is meant.
_STOPWORDS = {
    "the", "and", "for", "with", "from", "what", "which", "how", "many", "much",
    "show", "list", "give", "get", "find", "all", "per", "wise", "this", "that",
    "last", "month", "year", "week", "today", "total", "count", "number", "data",
    "of", "in", "on", "by", "to", "is", "are", "was", "me", "my", "a", "an",
    "id", "active", "created", "updated", "at", "name", "type", "status",
    "vs", "no", "or", "as", "be", "it", "do", "up", "we", "us", "if", "so",
}


def parse_join_edges(text: str):
    """Return [(table_a, table_b), ...] for every join line in text."""
    return [(a, b) for a, b in _JOIN_RE.findall(text.lower()) if a != b]


def tables_in_sql(sql: str, known) -> set:
    """Whitelisted table names that appear in a SQL string."""
    if not sql:
        return set()
    words = set(re.findall(r"[a-z_][a-z0-9_]*", sql.lower()))
    return {t for t in known if t in words}


def _tokens(text: str) -> set:
    out = set()
    for w in _WORD_RE.findall(text.lower()):
        if len(w) < 2 or w in _STOPWORDS:          # 2 letters keeps "bd"
            continue
        out.add(w)
        if w.endswith("s") and len(w) > 4:
            out.add(w[:-1])          # "disbursals" -> "disbursal"
    return out


def _cosine(u, v) -> float:
    dot = sum(a * b for a, b in zip(u, v))
    nu = math.sqrt(sum(a * a for a in u))
    nv = math.sqrt(sum(b * b for b in v))
    return dot / (nu * nv) if nu and nv else 0.0


def openai_embedder(model: str = EMBED_MODEL, timeout: float = 8.0):
    """Return embed(texts) -> list of vectors, backed by the OpenAI API."""
    from openai import OpenAI
    client = OpenAI(timeout=timeout, max_retries=1)

    def embed(texts):
        resp = client.embeddings.create(model=model, input=list(texts))
        return [d.embedding for d in resp.data]
    return embed


def doc_hash(doc_type: str, text: str) -> str:
    """Identifies one embedding: the model, the kind of document and its text."""
    return hashlib.sha256(f"{EMBED_MODEL}\n{doc_type}\n{text}".encode("utf-8")).hexdigest()


def schema_document(table: str, block: str, description: str = "") -> str:
    """The text embedded for a table: its description plus its column names."""
    cols = re.findall(r"^\s*-\s*([a-z_][a-z0-9_]*)", block, re.M)
    return f"Table {table}: {description}\nColumns: {', '.join(cols)}"


class VectorIndex:
    """In-memory vectors for a fixed set of documents.

    docs:        {key: (hash, text)} — what should be indexed right now.
    load_stored: callable -> {key: (hash, vector)} from the store (Supabase),
                 or None. Stored vectors are reused when the hash matches;
                 anything missing or stale is embedded in memory.
    """

    def __init__(self, docs: dict, embed_fn=None, load_stored=None, label: str = "document(s)"):
        self.docs = dict(docs)
        self.embed_fn = embed_fn
        self.load_stored = load_stored
        self.label = label
        self.vectors = None
        self._lock = threading.Lock()

    def warm(self) -> bool:
        """Load (and if needed, embed) every vector. True when ready."""
        if self.embed_fn is None:
            return False
        with self._lock:
            if self.vectors is not None:
                return True
            stored = {}
            if self.load_stored is not None:
                try:
                    stored = self.load_stored() or {}
                except Exception as e:
                    print(f"[RAG][WARNING] Could not read {self.label} from the database: {str(e)[:160]}")
            vectors, stale = {}, []
            for key, (h, _text) in self.docs.items():
                hit = stored.get(key)
                if hit and hit[0] == h:
                    vectors[key] = hit[1]
                else:
                    stale.append(key)
            if stale:
                try:
                    t0 = time.time()
                    for key, v in zip(stale, self.embed_fn([self.docs[k][1] for k in stale])):
                        vectors[key] = v
                    print(f"[RAG] {len(stale)} {self.label} missing or changed in the database; embedded "
                          f"in memory in {time.time() - t0:.1f}s. Run: python scripts/sync_rag.py")
                except Exception as e:
                    print(f"[RAG][WARNING] Embedding {self.label} failed: {e}")
                    return False
            self.vectors = vectors
            print(f"[RAG] {len(vectors)} {self.label} ready ({len(vectors) - len(stale)} from the database).")
            return True

    def warm_in_background(self):
        threading.Thread(target=self.warm, name=f"rag-warm-{self.label}", daemon=True).start()

    def scores(self, query_vector, keys=None) -> dict:
        """{key: cosine similarity} — empty until warm."""
        if self.vectors is None or query_vector is None:
            return {}
        return {k: _cosine(query_vector, self.vectors[k])
                for k in (keys if keys is not None else self.vectors)}

    def search(self, query_vector, k: int, keys=None):
        """The k nearest keys, or None when the index is not ready."""
        if self.vectors is None or query_vector is None:
            return None
        sc = self.scores(query_vector, keys)
        return sorted(sc, key=lambda key: -sc[key])[:k]


class SchemaRetriever:
    """Rank whitelisted tables against a question.

    table_blocks: {table_name: "column listing text"}, in display order.
    descriptions: {table_name: "plain-English description"}; tables missing
                  here are still indexed, on their name and columns alone.
    join_edges:   [(table_a, table_b), ...] from the documented JOINS.
    core:         tables that are always included.
    companions:   {table: [tables]} — when a table is picked, these come with
                  it, because a query rule for it always needs them (e.g. the
                  unique-QEC dedup needs client_profile for the mobile).
    embed_fn:     embed(list_of_texts) -> list_of_vectors, or None for
                  keyword-only ranking.
    load_stored:  callable -> {table: (hash, vector)} from Supabase.
    """

    def __init__(self, table_blocks: dict, descriptions: dict, join_edges,
                 core=(), top_k: int = 6, embed_fn=None, load_stored=None,
                 companions: dict = None):
        self.order = list(table_blocks)
        self.blocks = dict(table_blocks)
        self.core = [t for t in core if t in self.blocks]
        self.top_k = top_k
        self.embed_fn = embed_fn
        self.companions = {k: [t for t in v if t in self.blocks]
                           for k, v in (companions or {}).items()}

        self.docs = {}
        self.name_tokens = {}
        self.doc_tokens = {}
        self.desc_tf = {}
        for t in self.order:
            cols = re.findall(r"^\s*-\s*([a-z_][a-z0-9_]*)", self.blocks[t], re.M)
            desc = (descriptions or {}).get(t, "")
            self.docs[t] = schema_document(t, self.blocks[t], desc)
            self.name_tokens[t] = _tokens(t.replace("_", " "))
            self.doc_tokens[t] = _tokens(desc + " " + " ".join(c.replace("_", " ") for c in cols))
            words = _WORD_RE.findall(desc.lower())
            self.desc_tf[t] = {w: words.count(w) for w in set(words)}

        self.graph = {t: set() for t in self.order}
        for a, b in join_edges:
            if a in self.graph and b in self.graph:
                self.graph[a].add(b)
                self.graph[b].add(a)

        self.index = VectorIndex(
            {t: (doc_hash("table", self.docs[t]), self.docs[t]) for t in self.order},
            embed_fn=embed_fn, load_stored=load_stored, label="table(s)")

    def warm(self) -> bool:
        return self.index.warm()

    def warm_in_background(self):
        self.index.warm_in_background()

    # ── retrieval ───────────────────────────────────────────────────────
    def _connect(self, picked):
        """Add the in-between tables needed so every picked table that CAN be
        joined to the others is joined (shortest path in the join graph)."""
        if not picked:
            return []
        connected = [picked[0]]
        for t in picked[1:]:
            if t in connected:
                continue
            # BFS from t to the nearest table already in the connected set.
            prev = {t: None}
            queue = deque([t])
            hit = None
            while queue:
                cur = queue.popleft()
                if cur in connected:
                    hit = cur
                    break
                for nb in self.graph.get(cur, ()):
                    if nb not in prev:
                        prev[nb] = cur
                        queue.append(nb)
            if hit is None:
                connected.append(t)          # no join path; include it alone
                continue
            node = prev[hit]
            while node is not None:
                if node not in connected:
                    connected.append(node)
                node = prev[node]
        return connected

    def retrieve(self, question: str, context_text: str = "", sticky=(), query_vector=None):
        """Return (tables_in_display_order, info_dict).

        question:     the user's question (scored at full weight).
        context_text: e.g. the previous question; added to the semantic query
                      so a terse follow-up still lands on the right tables.
        sticky:       tables that must be kept (e.g. from the previous SQL).
        query_vector: the question's embedding, when the caller already has
                      it (it is shared with knowledge-card retrieval).
        """
        q_tokens = _tokens(question)
        q_lower = question.lower()

        scores = {}
        for t in self.order:
            kw = 1.0 * len(q_tokens & self.name_tokens[t]) + 0.5 * len(q_tokens & self.doc_tokens[t])
            scores[t] = 0.08 * min(kw, 4.0)

        mode = "keyword"
        if self.index.vectors is not None and self.embed_fn is not None:
            try:
                qv = query_vector
                if qv is None:
                    query = question if not context_text else f"{context_text}\n{question}"
                    qv = self.embed_fn([query])[0]
                sem = self.index.scores(qv, self.order)
                for t in self.order:
                    scores[t] += sem[t]
                mode = "semantic+keyword"
            except Exception as e:
                print(f"[RAG][WARNING] Question embedding failed, keyword-only: {e}")

        ranked = sorted(self.order, key=lambda t: -scores[t])
        # Keep a table only if it scores close to the best one: a single shared
        # word ("GMV" in the targets description) must not drag in a far table
        # plus every table needed to join it.
        best = scores[ranked[0]] if ranked else 0.0
        cutoff = 0.75 * best if mode != "keyword" else max(0.04, 0.5 * best)
        top = [t for t in ranked[:self.top_k] if scores[t] >= cutoff]

        # Every DISTINCTIVE word in the question (found in at most 3 tables)
        # brings its best table, so a second topic is not drowned out by the
        # first: in "patient name and UTR for disbursals", payout_event tops
        # the ranking but "patient" must still bring client_cosigner. The
        # winner is the table whose name has the word, else the one whose
        # description dwells on it most, else the higher-scoring one.
        covered = []
        for w in q_tokens:
            cands = [t for t in self.order if w in self.name_tokens[t] or w in self.doc_tokens[t]]
            if 1 <= len(cands) <= 3:
                covered.append(max(cands, key=lambda t: (
                    w in self.name_tokens[t], self.desc_tf[t].get(w, 0), scores[t])))

        named = [t for t in self.order if t in q_lower]
        must = list(dict.fromkeys(self.core + named + [t for t in sticky if t in self.blocks]))
        picked = list(dict.fromkeys(must + top + covered))
        i = 0
        while i < len(picked):                  # companions, transitively
            for c in self.companions.get(picked[i], ()):
                if c not in picked:
                    picked.append(c)
            i += 1
        final = set(self._connect(picked))
        tables = [t for t in self.order if t in final]
        info = {
            "mode": mode,
            "top": top,
            "covered": [t for t in dict.fromkeys(covered) if t not in top],
            "always": must,
            "added_for_joins": [t for t in tables if t not in picked],
            "scores": {t: round(scores[t], 3) for t in ranked[:self.top_k + 3]},
        }
        return tables, info

    def render(self, tables) -> str:
        return "\n\n".join(self.blocks[t] for t in tables if t in self.blocks)


# ======================================================================
#  KNOWLEDGE CARDS — business definitions, retrieved per question.
# ----------------------------------------------------------------------
#  knowledge/cards.json is the source of truth (edit it, then run
#  `python scripts/sync_rag.py`). Each card is {id, type, title, text}:
#    type "rule" — base conditions every query needs; always in the prompt.
#    type "term" — one definition ("disbursal count"); retrieved by similarity,
#                  using the vectors stored in Supabase's rag_documents table.
#  A card that names another card in quotes ('qec count') pulls that card in
#  too, so a retrieved definition never arrives without the build it cites.
# ======================================================================

RAG_TABLE = "rag_documents"

# Row Level Security with no policies: Supabase's public REST API (anon key)
# can neither read nor write the table; the app's direct Postgres login, which
# owns the table, is unaffected.
RAG_TABLE_DDL = f"""
CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS {RAG_TABLE} (
    id           text PRIMARY KEY,
    kind         text NOT NULL,
    doc_type     text,
    title        text NOT NULL,
    content      text NOT NULL,
    content_hash text NOT NULL,
    embedding    vector(1536) NOT NULL,
    updated_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS {RAG_TABLE}_kind_idx ON {RAG_TABLE} (kind, doc_type);
ALTER TABLE {RAG_TABLE} ENABLE ROW LEVEL SECURITY;
"""

_CARD_REF_RE = re.compile(r"'([^']+)'")


def load_cards(path: str) -> list:
    """Read and validate the cards file. Raises on anything malformed: the
    prompt's definitions live here, so a broken file must not pass silently."""
    with open(path, "r", encoding="utf-8") as f:
        cards = json.load(f)
    seen = set()
    for c in cards:
        missing = {"id", "type", "title", "text"} - set(c)
        if missing:
            raise ValueError(f"card {c.get('id', '?')} is missing {sorted(missing)}")
        if c["type"] not in ("rule", "term"):
            raise ValueError(f"card {c['id']} has type {c['type']!r}; use 'rule' or 'term'")
        if c["id"] in seen:
            raise ValueError(f"duplicate card id {c['id']}")
        seen.add(c["id"])
    return cards


def card_document(card: dict) -> str:
    """The text that is embedded and stored for a card."""
    return f"{card['title']}: {card['text']}"


def card_hash(card: dict) -> str:
    return doc_hash(card["type"], card_document(card))


def vector_literal(vec) -> str:
    """pgvector's text form, so no pgvector Python package is needed."""
    return "[" + ",".join(f"{x:.6f}" for x in vec) + "]"


class KnowledgeCards:
    def __init__(self, cards: list):
        self.cards = list(cards)
        self.by_id = {c["id"]: c for c in self.cards}
        by_title = {c["title"].lower(): c["id"] for c in self.cards}
        self.rules = [c for c in self.cards if c["type"] == "rule"]
        self.terms = [c for c in self.cards if c["type"] == "term"]
        self.refs = {
            c["id"]: [by_title[t.lower()] for t in _CARD_REF_RE.findall(c["text"])
                      if t.lower() in by_title and by_title[t.lower()] != c["id"]]
            for c in self.cards
        }

    def expand(self, ids) -> list:
        """The given term cards plus every term card they cite, transitively,
        in file order. Rule cards are left out, and so are their citations:
        rules are always in the prompt whole, and following through them put
        unrelated cards into every question (each medical-loan question got
        the Express Discharge cards through 'medical loan base conditions')."""
        is_term = lambda i: i in self.by_id and self.by_id[i]["type"] == "term"   # noqa: E731
        keep, stack = set(), [i for i in ids if is_term(i)]
        while stack:
            i = stack.pop()
            if i in keep:
                continue
            keep.add(i)
            stack.extend(r for r in self.refs.get(i, ()) if is_term(r))
        return [c for c in self.terms if c["id"] in keep]

    @staticmethod
    def render(cards) -> str:
        return "\n\n".join(f"[{c['title']}]\n{c['text']}" for c in cards)


def sync_documents(conn, kind: str, docs: list, embed_fn, dry_run: bool = False) -> dict:
    """Make the rag_documents rows of one kind match docs: create the table if
    needed, embed and upsert new or changed documents, delete removed ones.
    Unchanged documents cost no embedding call.

    docs: [{"id", "doc_type", "title", "content", "text"}] — text is what is
          embedded; content is what is stored for people to read.
    """
    with conn.cursor() as cur:
        if not dry_run:
            cur.execute(RAG_TABLE_DDL)
        cur.execute("SELECT to_regclass(%s)", (RAG_TABLE,))
        exists = cur.fetchone()[0] is not None
        stored = {}
        if exists:
            cur.execute(f"SELECT id, content_hash FROM {RAG_TABLE} WHERE kind = %s", (kind,))
            stored = dict(cur.fetchall())
    hashes = {d["id"]: doc_hash(d["doc_type"], d["text"]) for d in docs}
    changed = [d for d in docs if stored.get(d["id"]) != hashes[d["id"]]]
    removed = sorted(set(stored) - set(hashes))
    summary = {"kind": kind, "total": len(docs), "unchanged": len(docs) - len(changed),
               "upserted": [d["id"] for d in changed], "deleted": removed}
    if dry_run:
        return summary
    vectors = embed_fn([d["text"] for d in changed]) if changed else []
    with conn.cursor() as cur:
        for d, v in zip(changed, vectors):
            cur.execute(
                f"""INSERT INTO {RAG_TABLE}
                        (id, kind, doc_type, title, content, content_hash, embedding, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s::vector, now())
                    ON CONFLICT (id) DO UPDATE SET
                        kind = EXCLUDED.kind, doc_type = EXCLUDED.doc_type, title = EXCLUDED.title,
                        content = EXCLUDED.content, content_hash = EXCLUDED.content_hash,
                        embedding = EXCLUDED.embedding, updated_at = now()""",
                (d["id"], kind, d["doc_type"], d["title"], d["content"], hashes[d["id"]],
                 vector_literal(v)))
        if removed:
            cur.execute(f"DELETE FROM {RAG_TABLE} WHERE kind = %s AND id = ANY(%s)", (kind, removed))
    conn.commit()
    return summary


def card_rows(cards: list) -> list:
    return [{"id": c["id"], "doc_type": c["type"], "title": c["title"],
             "content": c["text"], "text": card_document(c)} for c in cards]


def schema_rows(documents: dict) -> list:
    """documents: {table: schema_document text}. Ids carry a "table:" prefix so
    they can never collide with a card id."""
    return [{"id": f"table:{t}", "doc_type": "table", "title": t,
             "content": text, "text": text} for t, text in documents.items()]


def sync_cards(conn, cards: list, embed_fn, dry_run: bool = False) -> dict:
    return sync_documents(conn, "card", card_rows(cards), embed_fn, dry_run)


def load_documents(conn, kind: str, strip_prefix: str = "") -> dict:
    """{id: (content_hash, vector)} for every stored document of one kind."""
    with conn.cursor() as cur:
        cur.execute(f"SELECT id, content_hash, embedding::text FROM {RAG_TABLE} WHERE kind = %s",
                    (kind,))
        rows = cur.fetchall()
    return {(i[len(strip_prefix):] if strip_prefix and i.startswith(strip_prefix) else i):
            (h, json.loads(v)) for i, h, v in rows}
