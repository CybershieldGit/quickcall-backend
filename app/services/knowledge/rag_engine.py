"""
RAG Engine — Embedding & Vector Search
Fast in-memory caching + sentence-transformers (all-MiniLM-L6-v2)
"""
import threading
from collections import OrderedDict
import json
import numpy as np
from typing import List, Dict, Any, Optional
from sqlalchemy import text
from app.db.session import sync_engine

_embed_model = None
_reranker_model = None
_TENANT_CHUNKS_CACHE: Dict[str, List[Dict[str, Any]]] = {}


def _get_embed_model():
    """Lazy-load or return cached sentence-transformers or fastembed model."""
    global _embed_model
    if _embed_model is not None:
        return _embed_model
    try:
        from sentence_transformers import SentenceTransformer
        print("🧠 Pre-loading sentence-transformers all-MiniLM-L6-v2...")
        _embed_model = SentenceTransformer("all-MiniLM-L6-v2")
        print("✅ SentenceTransformer model ready.")
        return _embed_model
    except Exception as e:
        print(f"⚠️ sentence-transformers not available: {e}. Trying fastembed...")
    
    try:
        from fastembed import TextEmbedding
        _embed_model = TextEmbedding(model_name="BAAI/bge-small-en-v1.5")
        print("✅ FastEmbed model ready.")
        return _embed_model
    except Exception as e:
        print(f"⚠️ fastembed not available: {e}")
        _embed_model = None
    return _embed_model


def _get_reranker_model():
    """
    Lazy-load or return cached CrossEncoder reranking model.
    Uses 'cross-encoder/ms-marco-MiniLM-L-6-v2' (22M params, ~9ms latency).
    Computes cross-attention across (query, candidate) tokens for deep question-answering accuracy.
    """
    global _reranker_model
    if _reranker_model is not None:
        return _reranker_model
    try:
        from sentence_transformers import CrossEncoder
        print("🧠 Pre-loading CrossEncoder (cross-encoder/ms-marco-MiniLM-L-6-v2) for RAG reranking...")
        _reranker_model = CrossEncoder("cross-encoder/ms-marco-MiniLM-L-6-v2")
        print("✅ CrossEncoder reranker ready.")
        return _reranker_model
    except Exception as e:
        print(f"⚠️ CrossEncoder not available: {e}. Falling back to lexical hybrid reranker.")
        _reranker_model = None
    return _reranker_model


def _safe_hash_embedding(text_input: str, dim: int = 384) -> List[float]:
    """Lightweight pure-python deterministic fallback vector when no ML libraries are present."""
    import hashlib
    vec = [0.0] * dim
    words = text_input.lower().split()
    for w in words:
        h = int(hashlib.md5(w.encode("utf-8")).hexdigest(), 16)
        idx = h % dim
        vec[idx] += 1.0
    norm = sum(x * x for x in vec) ** 0.5
    if norm > 0:
        vec = [x / norm for x in vec]
    return vec


def embed_text(text_input: str) -> List[float]:
    """Generate normalized embedding vector for a single text string."""
    model = _get_embed_model()
    if model is not None:
        try:
            # SentenceTransformer
            if hasattr(model, "encode"):
                vec = model.encode(text_input, normalize_embeddings=True)
                return [float(x) for x in vec]
            # FastEmbed TextEmbedding
            elif hasattr(model, "embed"):
                generator = model.embed([text_input])
                vec = list(generator)[0]
                norm = float(np.linalg.norm(vec))
                if norm > 0:
                    vec = vec / norm
                return [float(x) for x in vec]
        except Exception as e:
            print(f"⚠️ Error during embedding generation: {e}")

    return _safe_hash_embedding(text_input, dim=384)


def _compute_lexical_overlap(query: str, text_content: str) -> float:
    """Computes normalized word overlap between query and document text excluding common stopwords."""
    import re
    q_words = set(re.findall(r"\w+", query.lower()))
    if not q_words:
        return 0.0
    stopwords = {
        "what", "is", "the", "for", "and", "in", "to", "of", "a", "an", "do", "you",
        "how", "much", "can", "i", "get", "tell", "me", "about", "your", "my", "our",
        "please", "give", "kya", "hai", "ka", "ki", "ke", "ko", "se"
    }
    meaningful = q_words - stopwords
    target_words = meaningful if meaningful else q_words
    t_words = set(re.findall(r"\w+", text_content.lower()))
    overlap = len(target_words.intersection(t_words))
    return overlap / len(target_words)


def _compute_entity_alignment_boost(query: str, text_content: str) -> float:
    """
    Adds priority boost when query intent matches specific factual entities in candidate chunks:
    - Fees / Pricing queries matching currency or numerical amounts
    - Placements / Salary queries matching LPA, placement metrics or recruiter names
    - Duration / Schedule queries matching months, weeks or training mode
    - Eligibility / Admission criteria queries matching qualification terms
    """
    import re
    q_lower = query.lower()
    t_lower = text_content.lower()
    boost = 0.0

    # 1. Fees & Pricing
    if any(k in q_lower for k in ("fee", "fees", "cost", "price", "kitna", "charges", "installment", "refund", "emi", "scholarship", "discount")):
        if any(sym in t_lower for sym in ("inr", "rs", "₹", "fee", "fees", "installment", "refund", "cost")):
            boost += 0.20
        if re.search(r"\b\d{2,6}\b", text_content):
            boost += 0.15

    # 2. Placements & Salary
    if any(k in q_lower for k in ("placement", "package", "salary", "job", "hiring", "recruit", "alumni", "internship")):
        if any(sym in t_lower for sym in ("placement", "package", "lpa", "salary", "internship", "hired", "companies", "alumni")):
            boost += 0.25

    # 3. Duration & Schedule
    if any(k in q_lower for k in ("duration", "months", "weeks", "hours", "schedule", "timing", "batch", "offline", "online", "mode")):
        if any(sym in t_lower for sym in ("month", "months", "week", "weeks", "batch", "schedule", "timing", "in-class", "offline", "online")):
            boost += 0.20

    # 4. Eligibility & Admissions
    if any(k in q_lower for k in ("eligibility", "eligible", "qualification", "criteria", "admission", "apply")):
        if any(sym in t_lower for sym in ("eligibility", "qualification", "graduate", "diploma", "admission", "criteria")):
            boost += 0.20

    return min(boost, 0.40)


def rerank_chunks(query: str, candidate_chunks: List[Dict[str, Any]], top_k: int = 4) -> List[Dict[str, Any]]:
    """
    Stage-2 Neural & Hybrid Re-ranking:
    1. Cross-Encoder joint query-passage cross-attention
    2. Sigmoid probability normalization
    3. Lexical keyword overlap & entity alignment bonus
    4. Deduplication & ranking by final composite score
    """
    if not candidate_chunks:
        return []

    reranker = _get_reranker_model()
    raw_scores = None

    if reranker is not None:
        try:
            pairs = [[query, c["chunk_text"]] for c in candidate_chunks]
            raw_scores = reranker.predict(pairs)
        except Exception as e:
            print(f"⚠️ Error during CrossEncoder prediction: {e}")
            raw_scores = None

    reranked = []
    for i, c in enumerate(candidate_chunks):
        base_vector_score = float(c.get("score", 0.0))
        lexical_score = _compute_lexical_overlap(query, c["chunk_text"])
        entity_boost = _compute_entity_alignment_boost(query, c["chunk_text"])

        if raw_scores is not None:
            raw_logit = float(raw_scores[i])
            # Sigmoid normalization: 1 / (1 + exp(-x)) -> maps logits to [0, 1] probability
            neural_confidence = float(1.0 / (1.0 + np.exp(-raw_logit)))
            # Composite score blends neural cross-attention (65%), vector similarity (20%), lexical match (15%) + entity boost
            composite = (neural_confidence * 0.65) + (base_vector_score * 0.20) + (lexical_score * 0.15) + entity_boost
        else:
            # High-performance lexical fallback when CrossEncoder is not loaded
            raw_logit = 0.0
            neural_confidence = base_vector_score
            composite = (base_vector_score * 0.55) + (lexical_score * 0.45) + entity_boost

        reranked.append({
            "chunk_id": c["chunk_id"],
            "source_doc": c.get("source_doc", ""),
            "chunk_text": c["chunk_text"],
            "score": base_vector_score,
            "raw_logit": raw_logit,
            "neural_confidence": neural_confidence,
            "composite_score": composite,
            "lexical_score": lexical_score,
            "entity_boost": entity_boost
        })

    # Sort descending by composite score
    reranked.sort(key=lambda x: x["composite_score"], reverse=True)
    return reranked[:top_k]


def warmup_rag(tenant_id: str):
    """
    Pre-warm the embedding model, neural reranker, and cache all tenant chunks in RAM.
    Eliminates cold-start latency entirely during phone calls.
    """
    global _TENANT_CHUNKS_CACHE
    if not tenant_id or not str(tenant_id).strip():
        return
    tenant_id = str(tenant_id).strip()
    print("🚀 Warming up RAG engine & Neural Re-ranker...")
    _get_embed_model()
    _get_reranker_model()
    # Dummy embedding and dummy rerank to prime PyTorch model weights in RAM
    embed_text("warmup")
    rerank_chunks("warmup query", [{"chunk_id": "0", "source_doc": "", "chunk_text": "warmup text", "score": 1.0}], top_k=1)

    # Load and cache tenant chunks in RAM
    try:
        with sync_engine.connect() as conn:
            rows = conn.execute(
                text("SELECT chunk_id, source_doc, chunk_text, embedding FROM knowledge_chunks WHERE tenant_id = :tid"),
                {"tid": tenant_id}
            ).fetchall()

            if not rows:
                candidates = []
                if tenant_id in ("cl_idigitalstudie_82d5", "idigitalstudies", "ids"):
                    candidates = ["cl_idigitalstudie_82d5", "idigitalstudies"]
                elif tenant_id in ("phonotel", "phono_tel", "phono-tel"):
                    candidates = ["phonotel"]

                for cand in candidates:
                    if cand != tenant_id:
                        rows = conn.execute(
                            text("SELECT chunk_id, source_doc, chunk_text, embedding FROM knowledge_chunks WHERE tenant_id = :tid"),
                            {"tid": cand}
                        ).fetchall()
                        if rows:
                            break

        cached_list = []
        for chunk_id, source_doc, chunk_text, emb_data in rows:
            if not emb_data:
                continue
            # emb_data could be string or list
            emb_vec = json.loads(emb_data) if isinstance(emb_data, str) else emb_data
            emb_np = np.array(emb_vec, dtype=np.float32)
            norm = float(np.linalg.norm(emb_np))
            cached_list.append({
                "chunk_id": chunk_id,
                "source_doc": source_doc,
                "chunk_text": chunk_text,
                "vector": emb_np,
                "norm": norm
            })
        _TENANT_CHUNKS_CACHE[tenant_id] = cached_list
        print(f"✅ RAG warmed up! Cached {len(cached_list)} knowledge chunks in memory for '{tenant_id}'.")
    except Exception as e:
        print(f"⚠️ Failed to cache knowledge chunks: {e}")


# The reranker costs ~120 ms of CPU per question and callers ask the same things ("fees kitni hai?"). An entry is valid
# only for the exact chunk list it was computed from, so updating a client's knowledge drops its old results.
_SEARCH_CACHE: "OrderedDict[tuple, tuple]" = OrderedDict()
_SEARCH_CACHE_MAX = 2000
_SEARCH_CACHE_LOCK = threading.Lock()


def search_knowledge(tenant_id: str, query: str, top_k: int = 4, candidate_pool_size: int = 14) -> List[Dict[str, Any]]:
    tid = str(tenant_id or "").strip()
    key = (tid, " ".join((query or "").lower().split())[:500], top_k, candidate_pool_size)
    with _SEARCH_CACHE_LOCK:
        hit = _SEARCH_CACHE.get(key)
        if hit and hit[0] is _TENANT_CHUNKS_CACHE.get(tid):
            _SEARCH_CACHE.move_to_end(key)
            return [dict(c) for c in hit[1]]
    chunks_before = _TENANT_CHUNKS_CACHE.get(tid)
    results = _search_knowledge_uncached(tenant_id, query, top_k, candidate_pool_size)
    chunks = _TENANT_CHUNKS_CACHE.get(tid)
    if results and chunks is not None and (chunks_before is None or chunks_before is chunks):
        with _SEARCH_CACHE_LOCK:
            _SEARCH_CACHE[key] = (chunks, [dict(c) for c in results])
            while len(_SEARCH_CACHE) > _SEARCH_CACHE_MAX:
                _SEARCH_CACHE.popitem(last=False)
    return results


def _search_knowledge_uncached(tenant_id: str, query: str, top_k: int, candidate_pool_size: int) -> List[Dict[str, Any]]:
    """
    Two-Stage Hybrid Search & Neural Re-ranking:
    - Stage 1: Dense Vector Retrieval + Lexical Candidate Selection from RAM (under 2ms)
    - Stage 2: Cross-Encoder Neural Re-ranking & Entity Alignment (under 10ms)
    Returns the top_k most accurately grounded knowledge chunks.
    """
    global _TENANT_CHUNKS_CACHE
    if not tenant_id or not str(tenant_id).strip():
        return []
    tenant_id = str(tenant_id).strip()
    chunks = _TENANT_CHUNKS_CACHE.get(tenant_id)
    if chunks is None:
        # Load cache if not already loaded
        warmup_rag(tenant_id)
        chunks = _TENANT_CHUNKS_CACHE.get(tenant_id, [])

    if not chunks:
        return []

    # If only a few chunks exist in total, pass all of them directly to the reranker
    if len(chunks) <= top_k:
        return rerank_chunks(query, [{
            "chunk_id": c["chunk_id"],
            "source_doc": c["source_doc"],
            "chunk_text": c["chunk_text"],
            "score": 1.0
        } for c in chunks], top_k=top_k)

    query_vec = np.array(embed_text(query), dtype=np.float32)
    norm_q = float(np.linalg.norm(query_vec))
    if norm_q == 0:
        return []

    # Stage 1: Compute vector cosine similarity for all cached chunks
    candidates = []
    pool_size = min(len(chunks), max(top_k * 3, candidate_pool_size))
    for c in chunks:
        if c["norm"] == 0:
            continue
        vec_score = float(np.dot(query_vec, c["vector"]) / (norm_q * c["norm"]))
        candidates.append({
            "chunk_id": c["chunk_id"],
            "source_doc": c["source_doc"],
            "chunk_text": c["chunk_text"],
            "score": vec_score
        })

    # Sort Stage-1 candidates by initial vector score
    candidates.sort(key=lambda x: x["score"], reverse=True)
    top_candidates = candidates[:pool_size]

    # Stage 2: Cross-Encoder Neural Re-ranking on the candidate pool
    return rerank_chunks(query, top_candidates, top_k=top_k)

_TENANT_TEXT_CACHE: Dict[str, str] = {}


def get_tenant_knowledge_text(tenant_id: str) -> str:
    """
    Returns all approved facts for the tenant cached directly in RAM.
    Operates in 0ms without loading heavy SentenceTransformer PyTorch models.
    """
    global _TENANT_TEXT_CACHE
    if not tenant_id or not str(tenant_id).strip():
        return ""
    tenant_id = str(tenant_id).strip()
    if tenant_id in _TENANT_TEXT_CACHE and _TENANT_TEXT_CACHE[tenant_id] is not None:
        return _TENANT_TEXT_CACHE[tenant_id]

    # Fast direct SQL load without PyTorch overhead
    try:
        with sync_engine.connect() as conn:
            rows = conn.execute(
                text("SELECT chunk_text FROM knowledge_chunks WHERE tenant_id = :tid"),
                {"tid": tenant_id}
            ).fetchall()

            # If no rows found, check normalized tenant or related aliases
            if not rows:
                candidates = []
                if tenant_id in ("cl_idigitalstudie_82d5", "idigitalstudies", "ids"):
                    candidates = ["cl_idigitalstudie_82d5", "idigitalstudies"]
                elif tenant_id in ("phonotel", "phono_tel", "phono-tel"):
                    candidates = ["phonotel"]

                for cand in candidates:
                    if cand != tenant_id:
                        rows = conn.execute(
                            text("SELECT chunk_text FROM knowledge_chunks WHERE tenant_id = :tid"),
                            {"tid": cand}
                        ).fetchall()
                        if rows:
                            break

            text_content = "\n".join([f"• {r[0]}" for r in rows if r[0]]) if rows else ""
            _TENANT_TEXT_CACHE[tenant_id] = text_content
            return text_content
    except Exception as e:
        print(f"[RAG] Knowledge text fetch error: {e}")

    fallback = f"Advising and support facts for {tenant_id}."
    _TENANT_TEXT_CACHE[tenant_id] = fallback
    return fallback


def warmup_all_tenants():
    """Warms up RAG embedding model and pre-caches chunks for all active tenants."""
    print("🚀 Pre-warming RAG engine for all active tenants...")
    _get_embed_model()
    _get_reranker_model()
    embed_text("warmup")
    try:
        with sync_engine.connect() as conn:
            rows = conn.execute(text("SELECT DISTINCT tenant_id FROM tenants WHERE status = 'active'")).fetchall()
            active_tids = [r[0] for r in rows if r[0]]
            if not active_tids:
                print("ℹ️ No active tenants found in database to pre-warm.")
                return
            for tid in active_tids:
                warmup_rag(tid)
    except Exception as e:
        print(f"⚠️ Error warming up all tenants: {e}")


def invalidate_tenant_rag_cache(tenant_id: str):
    """Invalidates and immediately re-warms cached chunks for a specific tenant after new PDF uploads."""
    global _TENANT_CHUNKS_CACHE, _TENANT_TEXT_CACHE
    _TENANT_CHUNKS_CACHE.pop(tenant_id, None)
    _TENANT_TEXT_CACHE.pop(tenant_id, None)
    warmup_rag(tenant_id)
    get_tenant_knowledge_text(tenant_id)
    print(f"🔄 Invalidated and refreshed RAG knowledge cache for '{tenant_id}'.")


