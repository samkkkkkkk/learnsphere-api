# tests/test_compare_embeddings.py
"""임베딩 비교 스크립트의 채점 로직과 평가셋 무결성 (모델 로드 없음)."""
import json

import numpy as np
import pytest

from app.scripts import compare_embeddings as ce
from app.services import embedding_service

SOURCES = ["a.md", "a.md", "b.md", "c.md", "d.md", "e.md"]


def _item(gold, category="single_source", answerable=True):
    return {"id": "q", "category": category, "answerable": answerable, "gold_sources": gold}


def test_hit_when_gold_chunk_in_top_k():
    scores = np.array([0.9, 0.8, 0.7, 0.6, 0.5, 0.4])  # top-4 = a, a, b, c
    row = ce.score_question(_item(["c.md"]), scores, SOURCES)
    assert row["hit"] is True
    assert row["top_k_sources"] == ["a.md", "a.md", "b.md", "c.md"]
    # 문서 순위는 중복 제거 기준: a(1) b(2) c(3)
    assert row["first_gold_doc_rank"] == 3


def test_miss_when_gold_only_below_top_k():
    scores = np.array([0.9, 0.8, 0.7, 0.6, 0.5, 0.4])
    row = ce.score_question(_item(["d.md"]), scores, SOURCES)
    assert row["hit"] is False
    assert row["first_gold_doc_rank"] == 4  # MRR에는 반영된다


def test_all_gold_hit_requires_every_gold_source():
    scores = np.array([0.9, 0.8, 0.7, 0.6, 0.5, 0.4])
    assert ce.score_question(_item(["a.md", "b.md"]), scores, SOURCES)["all_gold_hit"] is True
    row = ce.score_question(_item(["a.md", "e.md"]), scores, SOURCES)
    assert row["hit"] is True and row["all_gold_hit"] is False


def test_unanswerable_rows_are_not_scored_for_hit():
    scores = np.array([0.9, 0.8, 0.7, 0.6, 0.5, 0.4])
    row = ce.score_question(_item([], category="unanswerable", answerable=False), scores, SOURCES)
    assert row["hit"] is None and row["first_gold_doc_rank"] is None
    assert row["top1_score"] == pytest.approx(0.9)


def test_summarize_mrr_and_multi_source():
    rows = [
        {"category": "single_source", "answerable": True, "hit": True,
         "all_gold_hit": True, "first_gold_doc_rank": 1, "top1_score": 0.8},
        {"category": "single_source", "answerable": True, "hit": False,
         "all_gold_hit": False, "first_gold_doc_rank": None, "top1_score": 0.6},
        {"category": "multi_source", "answerable": True, "hit": True,
         "all_gold_hit": False, "first_gold_doc_rank": 2, "top1_score": 0.7},
        {"category": "unanswerable", "answerable": False, "hit": None,
         "all_gold_hit": None, "first_gold_doc_rank": None, "top1_score": 0.3},
    ]
    m = ce.summarize(rows)
    assert m["n_answerable"] == 3
    assert m["hit_at_k"] == pytest.approx(2 / 3, abs=1e-4)
    assert m["mrr"] == pytest.approx((1 + 0 + 0.5) / 3, abs=1e-4)
    assert m["multi_source_all_gold_at_k"] == 0.0
    assert m["top1_score_unanswerable"] == pytest.approx(0.3)


def _unit(rows):
    rows = np.asarray(rows, dtype=np.float32)
    return rows / np.linalg.norm(rows, axis=1, keepdims=True)


def test_maxsim_matches_brute_force():
    rng = np.random.default_rng(0)
    per_doc = [_unit(rng.normal(size=(n, 8))) for n in (3, 1, 5)]
    queries = [_unit(rng.normal(size=(4, 8))), _unit(rng.normal(size=(2, 8)))]
    packed = ce.pack_multivectors(per_doc)

    got = ce.score_all(queries, packed)

    # 채점은 float16으로 저장된 값으로 하므로 정답도 같은 값으로 계산한다
    stored = [d.astype(np.float16).astype(np.float32) for d in per_doc]
    expected = np.array([[(q @ d.T).max(axis=1).sum() for d in stored] for q in queries])
    assert got.shape == (2, 3)
    np.testing.assert_allclose(got, expected, rtol=1e-5, atol=1e-5)


def test_multivector_cache_roundtrip(tmp_path):
    packed = ce.pack_multivectors([_unit([[1, 0], [0, 1]]), _unit([[1, 1]])])
    path = tmp_path / "m.npz"
    ce.save_doc_vectors(path, packed)
    loaded = ce.load_doc_vectors(path)
    assert isinstance(loaded, ce.MultiVectors)
    np.testing.assert_array_equal(loaded.offsets, [0, 2, 3])
    assert ce.vector_stats(loaded) == {"vector_type": "multi", "dim": 2,
                                       "stored_vectors": 3, "vector_store_mb": 0.0}


def test_load_dataset_rejects_unknown_gold_source(tmp_path):
    path = tmp_path / "d.jsonl"
    path.write_text(json.dumps({"id": "x", "question": "?", "answerable": True,
                                "gold_sources": ["typo.md"]}) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="코퍼스에 없는"):
        ce.load_dataset(path, {"real.md"})


def test_dataset_v1_matches_corpus():
    """평가셋을 고칠 때 gold_sources 오타가 들어가면 여기서 잡힌다."""
    corpus = ce.load_corpus()
    items = ce.load_dataset(ce.DATASET_PATH, {d["source_path"] for d in corpus})
    assert len(items) == 30
    assert sum(i["answerable"] for i in items) == 25


def test_chunks_respect_token_budget():
    chunks = ce.build_chunks(ce.load_corpus())
    assert chunks
    assert max(embedding_service.count_tokens(c["text"]) for c in chunks) <= ce.CHUNK_MAX_TOKENS
