# tests/test_measure_tutor_variants.py
"""A~D 측정 스크립트의 집계 로직. 네트워크 호출 없음."""
import argparse
import asyncio
import json
import random

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk

from app.scripts import measure_tutor_variants as mv


def event(kind, node, name=None, **data):
    return {"event": kind, "name": name or node, "metadata": {"langgraph_node": node}, "data": data}


async def fake_events():
    yield event("on_chain_end", "retrieve", output={"retrieved": [
        {"title": "Updating Arrays", "source": "a.md", "score": 0.6}]})
    # D의 검색어 수정 호출: 화면 출력과 첫 글자 시간에 넣지 않는다
    yield event("on_chat_model_stream", "rewrite", name="UsageSafeChatOpenAI",
                chunk=AIMessageChunk(content="배열 삭제 filter"))
    yield event("on_chat_model_end", "rewrite", name="UsageSafeChatOpenAI", output=AIMessage(
        content="배열 삭제 filter", usage_metadata={"input_tokens": 50, "output_tokens": 5, "total_tokens": 55}))
    yield event("on_chain_end", "rewrite", output={"search_query": "배열 삭제 filter", "needs_search": True})
    yield event("on_chain_end", "budget", output={"retrieved": [], "history": ["최근 답변"],
                                                  "excluded_documents": 4, "trimmed_history": 2})
    yield event("on_chat_model_stream", "generate", name="UsageSafeChatOpenAI", chunk=AIMessageChunk(content=""))
    yield event("on_chat_model_stream", "generate", name="UsageSafeChatOpenAI", chunk=AIMessageChunk(content="답"))
    yield event("on_chat_model_stream", "generate", name="UsageSafeChatOpenAI", chunk=AIMessageChunk(content="변"))
    yield event("on_chat_model_end", "generate", name="UsageSafeChatOpenAI", output=AIMessage(
        content="답변", usage_metadata={"input_tokens": 3202, "output_tokens": 515, "total_tokens": 4055}))


def test_collect_counts_only_answer_node_output_and_all_llm_usage():
    import time

    got = asyncio.run(mv.collect(fake_events(), time.perf_counter()))

    assert got["answer"] == "답변"  # 고친 검색어는 답변에 섞이지 않는다
    assert got["first_token_ms"] is not None
    assert got["retrieved"] == []  # budget 노드가 뺀 결과가 최종이다
    assert got["history"] == ["최근 답변"]
    assert got["extra"] == {"search_query": "배열 삭제 filter", "needs_search": True,
                            "excluded_documents": 4, "trimmed_history": 2}
    assert got["calls"] == [{"node": "rewrite", "input": 50, "output": 5, "hidden": 0},
                            {"node": "generate", "input": 3202, "output": 515, "hidden": 338}]


def test_cost_counts_hidden_reasoning_tokens_as_output():
    calls = [{"input": 1_000_000, "output": 0, "hidden": 0},
             {"input": 0, "output": 500_000, "hidden": 500_000}]
    assert mv.cost_usd(calls, "gemini-3.1-flash-lite") == pytest.approx(0.25 + 1.50)
    assert mv.cost_usd(calls, "unknown-model") is None


ITEMS = {
    "fu-001": {"needs_search": True, "answerable": True, "gold_sources": ["a.md"]},
    "fu-007": {"needs_search": True, "answerable": True, "gold_sources": ["a.md"],
               "answer_in_context": "history"},
    "fu-025": {"needs_search": False, "answerable": False, "gold_sources": []},
}


@pytest.mark.parametrize("item_id, sources, expected", [
    ("fu-001", ["a.md", "b.md"], {"searched": True, "hit": True, "answer_in_context": False}),
    ("fu-001", ["b.md"], {"searched": True, "hit": False, "answer_in_context": False}),
    ("fu-007", [], {"searched": False, "hit": False, "answer_in_context": True}),
    ("fu-025", ["b.md"], {"searched": True, "unnecessary_search": True}),
    ("fu-025", [], {"searched": False, "unnecessary_search": False}),
])
def test_score_row(item_id, sources, expected):
    row = {"retrieved": [{"source": s} for s in sources]}
    assert mv.score_row(row, ITEMS[item_id]) == expected


def test_summarize_reports_rates_and_free_limit():
    def row(item_id, sources, total, error=None):
        return {"id": item_id, "error": error, "model": "gemini-3.1-flash-lite",
                "retrieved": [{"source": s} for s in sources], "first_token_ms": 2000,
                "token_estimate": {"total": total},
                "llm_calls": [{"input": total, "output": 100, "hidden": 0}]}

    summary = mv.summarize([row("fu-001", ["a.md"], 9000), row("fu-001", ["b.md"], 5000),
                            row("fu-025", ["b.md"], 4000), row("fu-025", [], 0, error="timeout")], ITEMS)

    assert (summary["runs"], summary["ok"], summary["failed"]) == (4, 3, 1)
    assert summary["hit"] == "1/2"
    assert summary["unnecessary_search"] == "1/1"
    assert summary["over_free_limit"] == "1/3"


def test_summarize_separates_items_answerable_without_search():
    """직전 답변에 답이 있어 검색을 건너뛴 문항이 전체 포함률에 묻히지 않는다."""
    def row(item_id, sources):
        return {"id": item_id, "error": None, "model": "gemini-3.1-flash-lite",
                "retrieved": [{"source": s} for s in sources], "first_token_ms": 1,
                "token_estimate": {"total": 1}, "llm_calls": []}

    summary = mv.summarize([row("fu-001", ["a.md"]), row("fu-007", [])], ITEMS)

    assert summary["hit"] == "1/2"
    assert summary["hit_search_required"] == "1/1"
    assert summary["hit_answer_in_context"] == "0/1"


def test_runs_fill_round_by_round():
    items = [{"id": "a", "split": "dev"}, {"id": "b", "split": "test"}]
    todo = mv.todo_items(items, done={("a", 1)}, runs=2, split="all")
    assert [(item["id"], run) for item, run in todo] == [("b", 1), ("a", 2), ("b", 2)]
    assert [(item["id"], run) for item, run in mv.todo_items(items, set(), 1, "test")] == [("b", 1)]


def test_run_refuses_before_gold_review():
    args = argparse.Namespace(gold_reviewed=False)
    with pytest.raises(SystemExit, match="정답 문서"):
        asyncio.run(mv.run(args))


@pytest.mark.parametrize("budget, hit, documents", [("off", 1, 2), ("on", 0, 1)])
def test_retrieval_counts_only_documents_sent_to_llm(monkeypatch, tmp_path, budget, hit, documents):
    """예산이 뺀 문서가 정답 문서 포함률에 들어가면 B가 실제보다 좋게 나온다."""
    from app.services import embedding_service, qdrant_service

    dataset = tmp_path / "dataset.jsonl"
    dataset.write_text(json.dumps({"id": "rag-001", "category": "single_source", "question": "질문",
                                   "answerable": True, "gold_sources": ["gold.md"]}) + "\n", encoding="utf-8")
    monkeypatch.setenv("TUTOR_CONTEXT_BUDGET", budget)
    monkeypatch.setattr(mv, "ROOT", tmp_path)
    monkeypatch.setattr(mv, "OUT_DIR", tmp_path)
    monkeypatch.setattr(mv, "EXISTING_PATH", dataset)
    monkeypatch.setattr(embedding_service, "warmup", lambda: None)
    monkeypatch.setattr(qdrant_service, "search_similar", lambda *a, **k: [
        {"text": "다른 문서", "title": "other", "source": "other.md", "score": 0.5},
        {"text": "정답 문서", "title": "gold", "source": "gold.md", "score": 0.1}])  # 기준 0.2 미만

    mv.retrieval(argparse.Namespace(variant="X"))

    result = json.loads((tmp_path / "retrieval_existing_X.json").read_text(encoding="utf-8"))
    assert (result["hit"], result["rows"][0]["documents"]) == (hit, documents)


def test_blind_key_hides_variant_and_keeps_every_answer():
    answers = {"fu-004": ["A-1", "A-2", "A-3", "B-1", "B-2", "B-3"]}
    key = mv.make_key(answers, random.Random(0))
    assert list(key["fu-004"]) == ["1", "2", "3", "4", "5", "6"]
    assert sorted(key["fu-004"].values()) == answers["fu-004"]


def test_item_is_correct_when_two_of_three_runs_score_two():
    def runs(*accuracy):
        return {n: {"accuracy": a, "unsupported": 0, "refused": 0} for n, a in enumerate(accuracy, 1)}
    assert mv.item_correct(runs(2, 2, 0)) is True
    assert mv.item_correct(runs(2, 1, 1)) is False


def test_grades_are_unblinded_and_counted_per_variant():
    key = {"fu-004": {"1": "B-1", "2": "A-1", "3": "A-2", "4": "B-2", "5": "A-3", "6": "B-3"}}
    accuracy = {"1": 2, "2": 2, "3": 1, "4": 2, "5": 1, "6": 0}  # A: 2,1,1 / B: 2,2,0
    rows = [{"id": "fu-004", "side": s, "accuracy": str(a), "unsupported": "1" if s == "1" else "0",
             "refused": "0"} for s, a in accuracy.items()]
    scores = mv.unblind(rows, key)
    items = {"fu-004": {"category": "history_dependent"}}
    a, b = mv.grade_summary(scores, items, "A"), mv.grade_summary(scores, items, "B")
    assert (a["correct"], a["accuracy_sum"], a["unsupported"]) == (0, 4, 0)
    assert (b["correct"], b["accuracy_sum"], b["unsupported"]) == (1, 4, 1)


def grade_row(side, accuracy="2", unsupported="0", refused="0", item_id="fu-004"):
    return {"id": item_id, "side": side, "accuracy": accuracy, "unsupported": unsupported, "refused": refused}


BLIND_KEY = {"fu-004": {"1": "A-1", "2": "B-1"}}


@pytest.mark.parametrize("rows, message", [
    ([grade_row("1", accuracy=""), grade_row("2")], "빈칸 1개: fu-004/1"),
    ([grade_row("1", accuracy="5"), grade_row("2")], "허용되지 않는 값.*accuracy=5"),
    ([grade_row("1"), grade_row("2", unsupported="2")], "허용되지 않는 값.*unsupported=2"),
    # 줄 수는 같지만 한 답변이 두 번 들어가고 다른 답변은 빠졌다
    ([grade_row("1"), grade_row("1", accuracy="0")], "중복된 답변 1개: fu-004/1\\n- 빠진 답변 1개: fu-004/2"),
    ([grade_row("1"), grade_row("2"), grade_row("1", item_id="fu-999")], "번호표에 없는 답변 1개: fu-999/1"),
])
def test_unblind_rejects_invalid_grade_table(rows, message):
    with pytest.raises(SystemExit, match=message):
        mv.unblind(rows, BLIND_KEY)


def test_unblind_accepts_complete_grade_table():
    scores = mv.unblind([grade_row("1", accuracy="1"), grade_row("2", refused="1")], BLIND_KEY)
    assert scores == {"fu-004": {"A": {1: {"accuracy": 1, "unsupported": 0, "refused": 0}},
                                 "B": {1: {"accuracy": 2, "unsupported": 0, "refused": 1}}}}


def test_missing_lesson_names_the_item(monkeypatch):
    from app.crud import crud_lessons

    monkeypatch.setattr(crud_lessons, "get_lesson_detail", lambda db, lesson_id: None)
    with pytest.raises(SystemExit, match="fu-004: 레슨 22을 찾을 수 없습니다"):
        mv.lesson_context_of({"id": "fu-004", "lesson": {"id": 22}}, db=None)
    assert mv.lesson_context_of({"id": "fu-025"}, db=None) is None


def test_sheet_needs_every_run():
    with pytest.raises(SystemExit, match="답변이 없습니다"):
        mv.answers_by_item(["no-such-variant"], ["fu-004"])
