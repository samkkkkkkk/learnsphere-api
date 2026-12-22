# tests/test_measure_tutor_variants.py
"""A~D 측정 스크립트의 집계 로직. 네트워크 호출 없음."""
import argparse
import asyncio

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
