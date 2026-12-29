# tests/test_tutor_budget.py
"""튜터 토큰 예산(B)과 오류 종류 테스트. 검색과 LLM은 가짜로 바꾼다."""
import asyncio

import pytest

from app.agents import tutor_agent
from app.core import llm
from app.schemas.chat import ChatTurn
from app.services import qdrant_service


def doc(name, score, words=10):
    return {"text": " ".join([name] * words), "title": name, "source": f"/learn/{name}", "score": score}


class _FakeResponse:
    def __init__(self, content):
        self.content = content


@pytest.fixture()
def tutor(monkeypatch):
    """검색 결과를 정하고, LLM에 보낸 메시지와 검색 인자를 기록한다."""
    record = {"docs": [], "messages": None, "top_k": None}

    def _fake_search(query, top_k=5, level=None, max_per_source=None):
        record["top_k"] = top_k
        return record["docs"]

    class _FakeLLM:
        def invoke(self, messages):
            record["messages"] = messages
            return _FakeResponse("답변")

    monkeypatch.setattr(qdrant_service, "search_similar", _fake_search)
    monkeypatch.setattr(tutor_agent, "_get_llm", lambda: _FakeLLM())
    monkeypatch.setattr(tutor_agent, "_graph", None)
    return record


@pytest.fixture()
def budget_on(monkeypatch):
    monkeypatch.setenv("TUTOR_CONTEXT_BUDGET", "on")


def test_budget_is_on_by_default(tutor, monkeypatch):
    """A·B 비교에서 채택해 기본으로 켠다. 점수가 낮은 문서는 빠진다."""
    monkeypatch.delenv("TUTOR_CONTEXT_BUDGET", raising=False)
    tutor["docs"] = [doc("low", 0.05)]

    _, sources = tutor_agent.run_tutor("질문")

    assert tutor["top_k"] == tutor_agent.BUDGET_DEFAULTS["TUTOR_BUDGET_CANDIDATES"]
    assert sources == []


@pytest.mark.parametrize("value", ["off", "OFF", "false", "0"])
def test_budget_can_be_turned_off(tutor, monkeypatch, value):
    """끄면 예전 방식(A)과 똑같이 동작한다. A를 다시 잴 때 쓴다."""
    monkeypatch.setenv("TUTOR_CONTEXT_BUDGET", value)
    tutor["docs"] = [doc("low", 0.05)]

    _, sources = tutor_agent.run_tutor("질문")

    assert tutor["top_k"] == tutor_agent.TOP_K
    assert sources == [{"title": "low", "source": "/learn/low"}]


def test_low_score_documents_are_dropped_from_prompt_and_sources(tutor, budget_on):
    tutor["docs"] = [doc("relevant", 0.6), doc("noise", 0.11)]

    _, sources = tutor_agent.run_tutor("질문")

    assert tutor["top_k"] == tutor_agent.BUDGET_DEFAULTS["TUTOR_BUDGET_CANDIDATES"]
    assert sources == [{"title": "relevant", "source": "/learn/relevant"}]
    assert "noise" not in tutor["messages"][0].content


def test_lesson_only_answer_when_every_document_is_dropped(tutor, budget_on):
    tutor["docs"] = [doc("noise", 0.1)]

    _, sources = tutor_agent.run_tutor("어려워", lesson_context="제목: useState")

    assert sources == []
    system = tutor["messages"][0].content
    assert "[현재 학습 중인 레슨]" in system and "noise" not in system


def test_select_documents_skips_chunks_over_budget():
    big, small, mid = doc("big", 0.9, 300), doc("small", 0.5, 20), doc("mid", 0.7, 100)
    budget = llm.count_tokens(mid["text"]) + llm.count_tokens(small["text"])

    kept = tutor_agent.select_documents([small, big, mid], min_score=0.2, budget=budget)

    # 가장 높은 big은 예산을 넘어 건너뛰고, 그다음 조각들을 담는다
    assert [d["title"] for d in kept] == ["mid", "small"]


def test_select_history_keeps_recent_turns_within_budget():
    history = [ChatTurn(role="user", content="오래된 " * 200), ChatTurn(role="assistant", content="오래된 답 " * 200),
               ChatTurn(role="user", content="최근 질문"), ChatTurn(role="assistant", content="최근 답변")]

    kept = tutor_agent.select_history(history, budget=50)

    assert [t.content for t in kept] == ["최근 질문", "최근 답변"]


def test_select_history_truncates_last_answer_instead_of_dropping_it():
    long_answer = "useState 설명 " * 500
    kept = tutor_agent.select_history([ChatTurn(role="assistant", content=long_answer)], budget=100)

    assert len(kept) == 1
    assert kept[0].content.endswith(tutor_agent.TRUNCATED_MARK)
    assert llm.count_tokens(kept[0].content) <= 100


def test_total_limit_drops_lowest_score_documents_first(tutor, budget_on, monkeypatch):
    tutor["docs"] = [doc("first", 0.9, 200), doc("second", 0.8, 200), doc("third", 0.7, 200)]
    base = tutor_agent.estimate_tokens({"question": "질문", "history": [], "lesson_context": None,
                                        "retrieved": tutor["docs"][:2]})["total"]
    monkeypatch.setenv("TUTOR_MAX_INPUT_TOKENS", str(base))

    _, sources = tutor_agent.run_tutor("질문")

    assert [s["title"] for s in sources] == ["first", "second"]


def test_stream_sources_follow_budget_node(monkeypatch):
    """retrieve가 낸 문서를 budget이 모두 빼면 출처도 비어야 한다."""
    events = [
        {"event": "on_chain_end", "name": "retrieve", "data": {"output": {"retrieved": [doc("noise", 0.1)]}}},
        {"event": "on_chain_end", "name": "budget", "data": {"output": {"retrieved": [], "history": []}}},
    ]

    class _Graph:
        async def astream_events(self, _input, config=None, version=None):
            for event in events:
                yield event

    monkeypatch.setattr(tutor_agent, "_get_graph", lambda: _Graph())

    async def collect():
        return [e async for e in tutor_agent.astream_tutor("어려워")]

    assert asyncio.run(collect())[-1] == {"type": "sources", "sources": []}


class _StatusError(Exception):
    def __init__(self, status_code):
        super().__init__(f"Error code: {status_code}")
        self.status_code = status_code


@pytest.mark.parametrize("status, kind", [(413, "too_large"), (429, "rate_limited"),
                                          (503, "overloaded"), (500, "unknown")])
def test_llm_error_keeps_its_kind(tutor, status, kind, monkeypatch):
    class _BoomLLM:
        def invoke(self, messages):
            raise _StatusError(status)

    monkeypatch.setattr(tutor_agent, "_get_llm", lambda: _BoomLLM())

    with pytest.raises(tutor_agent.TutorError) as error:
        tutor_agent.run_tutor("질문")
    assert error.value.kind == kind


def test_timeout_has_its_own_kind():
    class APITimeoutError(Exception):
        pass

    assert tutor_agent.error_kind(APITimeoutError("Request timed out.")) == "timeout"
    assert tutor_agent.error_kind(TimeoutError()) == "timeout"


def test_answers_with_score_filter_when_tokens_cannot_be_counted(tutor, monkeypatch):
    """토큰을 세지 못해도 답변은 한다. 점수가 낮은 문서는 빼고, 예산을 끈 때의 개수까지만 보낸다."""
    def _boom(_text):
        raise OSError("인코딩 파일을 내려받지 못함")

    monkeypatch.delenv("TUTOR_CONTEXT_BUDGET", raising=False)
    monkeypatch.setattr(llm, "count_tokens", _boom)
    tutor["docs"] = [doc(f"d{i}", 0.9 - i * 0.1) for i in range(5)] + [doc("noise", 0.05)]

    answer, sources = tutor_agent.run_tutor("질문")

    assert answer == "답변"
    assert [s["title"] for s in sources] == ["d0", "d1", "d2", "d3"][:tutor_agent.TOP_K]
    assert "noise" not in tutor["messages"][0].content
