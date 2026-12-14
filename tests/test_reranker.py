"""
Unit & Integration Tests for Two-Stage Hybrid Search & Cross-Encoder Re-ranking
"""
import pytest
from app.services.knowledge.rag_engine import (
    _compute_lexical_overlap,
    _compute_entity_alignment_boost,
    rerank_chunks,
    search_knowledge,
    warmup_rag
)
from app.services.ai.llm_service import _prepare_grounded_knowledge_context


def test_lexical_overlap_and_entity_boost():
    query_fee = "What is the fee structure for the digital marketing course?"
    relevant_doc = "The Digital Marketing Master Program fee is INR 45,000 including GST and certification charges."
    irrelevant_doc = "Our campus is located in Indore, Madhya Pradesh near C21 Mall."

    lex_rel = _compute_lexical_overlap(query_fee, relevant_doc)
    lex_irrel = _compute_lexical_overlap(query_fee, irrelevant_doc)
    assert lex_rel > lex_irrel, "Relevant doc should have higher lexical overlap"

    boost_rel = _compute_entity_alignment_boost(query_fee, relevant_doc)
    boost_irrel = _compute_entity_alignment_boost(query_fee, irrelevant_doc)
    assert boost_rel > 0.0, "Relevant fee doc should receive entity alignment boost"
    assert boost_irrel == 0.0, "Irrelevant doc should not receive fee boost"


def test_rerank_chunks_discriminates_accurate_facts():
    query = "What is the fee structure for the digital marketing course?"
    candidates = [
        {"chunk_id": "c1", "source_doc": "policy.pdf", "chunk_text": "iDigital Studies provides career counseling from 9 AM to 7 PM Monday to Saturday.", "score": 0.65},
        {"chunk_id": "c2", "source_doc": "courses.pdf", "chunk_text": "The Digital Marketing Master Program fee is INR 45,000 including GST and certification charges.", "score": 0.60},
        {"chunk_id": "c3", "source_doc": "about.pdf", "chunk_text": "Our state-of-the-art campus is located in Indore, MP.", "score": 0.50},
    ]

    reranked = rerank_chunks(query, candidates, top_k=3)
    assert len(reranked) == 3
    # The chunk with exact fee details must be re-ranked to #1 position
    assert reranked[0]["chunk_id"] == "c2", f"Expected c2 to be #1, got {reranked[0]['chunk_id']}"
    assert reranked[0]["composite_score"] > reranked[1]["composite_score"]
    assert "composite_score" in reranked[0]
    assert "neural_confidence" in reranked[0]


def test_search_knowledge_with_reranking():
    warmup_rag("cl_idigitalstudie_82d5")
    results = search_knowledge("cl_idigitalstudie_82d5", "How long is the digital marketing master course duration?", top_k=2)
    assert len(results) > 0
    # Top result should mention course duration / months
    top_text = results[0]["chunk_text"].lower()
    assert "duration" in top_text or "month" in top_text or "course" in top_text


def test_grounded_context_places_reranked_facts_at_top(monkeypatch):
    from app.services.ai import llm_service
    query = "What is the fee for the digital marketing course?"

    # Small knowledge base: sent whole, without repeating the re-ranked chunks (saves tokens per turn).
    # "Small" is set explicitly so the test doesn't depend on how much this tenant has uploaded.
    from app.services.ai import llm_service as _ls
    monkeypatch.setattr(_ls, "FULL_KB_MAX_CHARS", 10**9)
    small = _prepare_grounded_knowledge_context("cl_idigitalstudie_82d5", query)
    assert "=== TOP RE-RANKED VERIFIED FACTS SPECIFIC TO CALLER'S QUESTION ===" not in small

    # Large knowledge base: only the re-ranked facts are sent, not the whole base as well.
    monkeypatch.setattr(llm_service, "FULL_KB_MAX_CHARS", 0)
    large = _prepare_grounded_knowledge_context("cl_idigitalstudie_82d5", query)
    assert "=== TOP RE-RANKED VERIFIED FACTS SPECIFIC TO CALLER'S QUESTION ===" in large
    assert "=== COMPLETE APPROVED BUSINESS KNOWLEDGE BASE ===" not in large
    assert len(large) < len(small)

    # Hinglish and unsure questions are also narrowed, never the whole base.
    for q in ("course kitne mahine ka hai", "What tools will I learn?"):
        ctx = _prepare_grounded_knowledge_context("cl_idigitalstudie_82d5", q)
        assert "=== TOP RE-RANKED VERIFIED FACTS" in ctx and len(ctx) < len(small)


def test_hinglish_questions_are_searched_in_english():
    from app.services.knowledge.hinglish_query import to_search_english
    assert to_search_english("course kitne mahine ka hai") == "course how many months"
    assert to_search_english("refund milega agar cancel karu") == "refund get if cancel do"
    assert to_search_english("What is the fee?") == "What is the fee?"           # English: untouched
    assert to_search_english("Is the main campus open at this time?") == "Is the main campus open at this time?"
