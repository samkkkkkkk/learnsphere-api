# tests/test_tutor_query.py
"""후속 질문의 검색 방식(C 규칙, D LLM) 테스트. 검색과 LLM은 가짜로 바꾼다."""
import asyncio

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from app.agents import tutor_agent, tutor_query
from app.api.chat_api import build_lesson_context
from app.core import llm
from app.schemas.chat import ChatTurn
from app.services import qdrant_service

LESSON = build_lesson_context({"title": "State As A Snapshot", "level": "중급",
                               "core_concepts": "state는 스냅샷처럼 동작한다."})


class _Response:
    def __init__(self, content):
        self.content = content


@pytest.fixture()
def tutor(monkeypatch):
    """검색어마다 돌려줄 점수를 정하고, 검색어와 LLM에 보낸 메시지를 기록한다."""
    record = {"scores": {}, "default": 0.1, "queries": [], "answer_messages": None,
              "rewrite_messages": None, "rewrite": '{"needs_search": true, "query": "고친 검색어"}'}

    def _search(query, top_k=5, level=None, max_per_source=None):
        record["queries"].append(query)
        score = record["scores"].get(query, record["default"])
        return [{"text": f"{query} 문서", "title": query, "source": f"/{query}", "score": score}]

    class _AnswerLLM:
        def invoke(self, messages):
            record["answer_messages"] = messages
            return _Response("답변")

    class _RewriteLLM:
        def invoke(self, messages):
            record["rewrite_messages"] = messages
            if isinstance(record["rewrite"], Exception):
                raise record["rewrite"]
            return _Response(record["rewrite"])

    monkeypatch.delenv("TUTOR_CONTEXT_BUDGET", raising=False)
    monkeypatch.delenv("TUTOR_RESEARCH_SCORE", raising=False)
    monkeypatch.setattr(qdrant_service, "search_similar", _search)
    monkeypatch.setattr(tutor_agent, "_get_llm", lambda: _AnswerLLM())
    monkeypatch.setattr(tutor_query, "_get_rewrite_llm", lambda: _RewriteLLM())
    monkeypatch.setattr(tutor_agent, "_graph", None)
    return record


@pytest.fixture()
def rule(monkeypatch):
    monkeypatch.setenv("TUTOR_QUERY_MODE", "rule")


@pytest.fixture()
def llm_mode(monkeypatch):
    monkeypatch.setenv("TUTOR_QUERY_MODE", "llm")


# --- 설정 ---

@pytest.mark.parametrize("value", [None, "", "off", "wrong"])
def test_search_is_unchanged_by_default(tutor, monkeypatch, value):
    """채택 전에는 B와 똑같이 질문 그대로 한 번 검색한다."""
    if value is None:
        monkeypatch.delenv("TUTOR_QUERY_MODE", raising=False)
    else:
        monkeypatch.setenv("TUTOR_QUERY_MODE", value)

    tutor_agent.run_tutor("안녕", lesson_context=LESSON)

    assert tutor["queries"] == ["안녕"]
    assert tutor["rewrite_messages"] is None


def test_lesson_title_is_read_from_lesson_context():
    assert tutor_query.lesson_title(LESSON) == "State As A Snapshot"
    with_parentheses = build_lesson_context({"title": "Hook (심화)", "level": "고급", "core_concepts": ""})
    assert tutor_query.lesson_title(with_parentheses) == "Hook (심화)"
    assert tutor_query.lesson_title(None) is None
    assert tutor_query.lesson_title("형식이 다른 본문") is None


# --- C: 규칙 ---

def test_rule_searches_again_with_lesson_title_when_score_is_low(tutor, rule):
    tutor["scores"] = {"어려워": 0.11, "State As A Snapshot 어려워": 0.43}

    _, sources = tutor_agent.run_tutor("어려워", lesson_context=LESSON)

    assert tutor["queries"] == ["어려워", "State As A Snapshot 어려워"]
    assert [s["title"] for s in sources] == ["State As A Snapshot 어려워"]
    assert tutor["answer_messages"][-1].content == "어려워"  # 답변에는 원래 질문을 보낸다


def test_rule_keeps_first_search_when_score_is_high_enough(tutor, rule):
    """레슨과 무관한 새 질문이 레슨 쪽으로 쏠리면 안 된다."""
    tutor["scores"] = {"useEffect가 뭐야?": 0.61}
    tutor_agent.run_tutor("useEffect가 뭐야?", lesson_context=LESSON)
    assert tutor["queries"] == ["useEffect가 뭐야?"]


def test_rule_cannot_search_again_without_lesson(tutor, rule):
    tutor_agent.run_tutor("어려워")
    assert tutor["queries"] == ["어려워"]


@pytest.mark.parametrize("question", ["안녕", "안녕하세요!", "고마워 이해됐어", "감사합니다 :)", "네 알겠어요 ㅋㅋ"])
def test_rule_skips_search_for_small_talk(tutor, rule, question):
    _, sources = tutor_agent.run_tutor(question, lesson_context=LESSON)
    assert tutor["queries"] == []
    assert sources == []


@pytest.mark.parametrize("question", [
    "안녕하세요, useState가 뭐예요?", "고마워 그럼 key는?", "어려워", "이해가 안 돼", "", "ㅋㅋ"])
def test_small_talk_needs_whole_message_to_match(question):
    assert tutor_query.is_small_talk(question) is False


# --- D: LLM ---

def test_llm_query_is_used_only_for_search(tutor, llm_mode):
    tutor["scores"] = {"고친 검색어": 0.6}
    history = [ChatTurn(role="user", content="Context가 뭐야?"), ChatTurn(role="assistant", content="가" * 5000)]

    _, sources = tutor_agent.run_tutor("그거 언제 써?", history=history, lesson_context=LESSON)

    assert tutor["queries"] == ["고친 검색어"]
    assert [s["title"] for s in sources] == ["고친 검색어"]
    assert tutor["answer_messages"][-1].content == "그거 언제 써?"
    sent = tutor["rewrite_messages"][-1].content
    assert "State As A Snapshot" in sent and "Context가 뭐야?" in sent and "그거 언제 써?" in sent
    assert len(sent) < 2000  # 긴 답변은 줄여서 보낸다


def test_llm_can_skip_search(tutor, llm_mode):
    tutor["rewrite"] = '```json\n{"needs_search": false, "query": ""}\n```'
    _, sources = tutor_agent.run_tutor("고마워", lesson_context=LESSON)
    assert tutor["queries"] == []
    assert sources == []


@pytest.mark.parametrize("output", [
    TimeoutError("시간 초과"), "", "검색어: key", '{"needs_search": "yes", "query": "key"}',
    '{"needs_search": true, "query": "  "}', '{"needs_search": true, '])
def test_failed_rewrite_falls_back_to_original_question(tutor, llm_mode, output):
    tutor["rewrite"] = output
    answer, _ = tutor_agent.run_tutor("그거 언제 써?")
    assert answer == "답변"
    assert tutor["queries"] == ["그거 언제 써?"]


def test_rewritten_query_is_not_streamed(tutor, llm_mode, monkeypatch):
    """실제 그래프로 스트리밍해, 검색어 수정의 출력이 화면으로 나가지 않는지 본다."""
    rewrite = '{"needs_search": true, "query": "고친 검색어"}'
    monkeypatch.setattr(tutor_query, "_get_rewrite_llm",
                        lambda: GenericFakeChatModel(messages=iter([AIMessage(content=rewrite)])))
    monkeypatch.setattr(tutor_agent, "_get_llm",
                        lambda: GenericFakeChatModel(messages=iter([AIMessage(content="진짜 답변")])))

    async def collect():
        return [e async for e in tutor_agent.astream_tutor("그거 언제 써?")]

    events = asyncio.run(collect())

    assert "".join(e["content"] for e in events if e["type"] == "token") == "진짜 답변"
    assert tutor["queries"] == ["고친 검색어"]


def test_rewrite_llm_is_quick_and_uses_the_same_model(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setattr(tutor_query, "_rewrite_llm", None)
    model = tutor_query._get_rewrite_llm()
    assert model.model_name == llm.chat_model_name()
    assert model.reasoning_effort == "low"
    assert model.request_timeout == tutor_query.REWRITE_TIMEOUT_SECONDS
    assert model.max_retries == 0
    monkeypatch.setattr(tutor_query, "_rewrite_llm", None)
