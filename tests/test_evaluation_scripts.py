# tests/test_evaluation_scripts.py
"""평가 스크립트의 집계 로직 (서버·모델·LLM 호출 없음)."""
import json

import pytest

from app.scripts import compare_embeddings as ce
from app.scripts import evaluate_retrieval_diversity as diversity
from app.scripts import evaluate_tutor_answers as tutor
from app.scripts import measure_sse_persistence as sse


MULTI_SOURCE_PATH = ce.DATASET_PATH.with_name("dataset_multi_v2_draft.jsonl")


def _needs(path):
    """평가 자료는 저장소에 올리지 않으므로, 파일이 있는 곳에서만 검사한다."""
    return pytest.mark.skipif(not path.exists(), reason=f"평가 자료 없음: {path.name}")


def _docs(*sources):
    return [{"source": s, "text": s} for s in sources]


def test_capped_keeps_order_and_limits_each_source():
    ranked = _docs("a", "a", "a", "b", "a", "c")
    assert [d["source"] for d in diversity.capped(ranked, 2)] == ["a", "a", "b", "c"]
    assert [d["source"] for d in diversity.capped(ranked, None)] == ["a", "a", "a", "b"]


def test_gold_groups_accept_any_alternative_but_need_every_group():
    item = {"id": "q", "category": "multi_source", "gold_sources": ["a", "a2", "b"],
            "gold_groups": [["a", "a2"], ["b"]]}
    assert diversity.score(item, _docs("a2", "x", "b", "x"))["all_gold"] is True
    assert diversity.score(item, _docs("a", "a2", "x", "x"))["all_gold"] is False


def test_gold_groups_default_requires_every_source():
    item = {"id": "q", "category": "multi_source", "gold_sources": ["a", "b"]}
    assert diversity.score(item, _docs("a", "a", "c", "d"))["all_gold"] is False


@_needs(MULTI_SOURCE_PATH)
def test_multi_source_draft_is_valid_and_marked_unreviewed_or_reviewed():
    items = ce.load_dataset(MULTI_SOURCE_PATH, {d["source_path"] for d in ce.load_corpus()})
    assert len(items) == 20
    for item in items:
        assert isinstance(item["reviewed"], bool)
        assert len(item["gold_groups"]) >= 2
        assert {s for g in item["gold_groups"] for s in g} == set(item["gold_sources"])


@_needs(tutor.FACTS_PATH)
def test_reference_facts_cover_every_question():
    facts = json.loads(tutor.FACTS_PATH.read_text(encoding="utf-8"))["facts"]
    assert [q["id"] for q in tutor.load_questions()] == list(facts)


def _grade(accuracy, unsupported, refused):
    return dict(zip(tutor.GRADE_COLUMNS[1:4], (accuracy, unsupported, refused)))


def test_grade_summary_separates_answerable_and_ignores_blank():
    questions = [{"id": "a", "answerable": True}, {"id": "b", "answerable": True},
                 {"id": "c", "answerable": False}, {"id": "d", "answerable": True}]
    grades = {"a": _grade("2", "0", "0"), "b": _grade("0", "1", "1"),
              "c": _grade("2", "0", "1"), "d": _grade("", "", "")}
    summary = tutor.grade_summary(questions, grades)
    assert summary == {"graded": 3, "total": 4, "answerable": 2, "fully_correct": 1,
                       "wrong": 1, "over_refused": 1, "unsupported_claim": 1,
                       "unanswerable": 1, "correctly_refused": 1}


def test_latency_summary_excludes_rate_limited_calls():
    rows = [{"sdk_retries": 0, "search_ms": 50, "first_token_ms": 900, "total_ms": 2000},
            {"sdk_retries": 1, "search_ms": 50, "first_token_ms": 30000, "total_ms": 40000}]
    summary = tutor.latency_summary(rows)
    assert summary["n"] == 1 and summary["excluded_rate_limited"] == 1
    assert summary["first_token_ms"]["max"] == 900


def test_sse_summary_counts_only_interrupted_in_total():
    def row(cut, saved, exact=True):
        return {"cut_point": cut, "saved": saved, "assistant_messages": int(saved),
                "shown_is_preserved": saved, "exact_match": saved and exact,
                "extra_tokens_saved": 0 if saved else None,
                "saved_within_ms": 10 if saved else None}

    total = sse.summarize([row("first_token", True), row("middle", False),
                           row("before_done", True, exact=False),
                           row("completed", True)])["interrupted_total"]
    assert (total["n"], total["saved"], total["exact_match"]) == (3, 2, 1)
