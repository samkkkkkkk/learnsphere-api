# tests/test_llm_config.py
"""LLM 접속 설정(Groq gpt-oss-120b)과 호출부 연결 테스트. 네트워크 호출 없음."""
from types import SimpleNamespace

import pytest

from app.core import llm
from app.agents import tutor_agent
from app.services import openai_service, qdrant_service


@pytest.fixture()
def groq_env(monkeypatch):
    for name in ("LLM_BASE_URL", "CHAT_MODEL", "LLM_REASONING_EFFORT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_API_KEY", "test-groq-key")


def test_defaults_point_to_groq_gpt_oss(groq_env):
    assert llm.base_url() == "https://api.groq.com/openai/v1"
    assert llm.chat_model_name() == "openai/gpt-oss-120b"
    assert llm.reasoning_effort() == "medium"


def test_missing_api_key_raises(monkeypatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    with pytest.raises(llm.LLMConfigError, match="LLM_API_KEY"):
        llm.api_key()


def test_invalid_reasoning_effort_raises(groq_env, monkeypatch):
    monkeypatch.setenv("LLM_REASONING_EFFORT", "xhigh")  # gpt-oss는 low/medium/high만 지원
    with pytest.raises(llm.LLMConfigError):
        llm.reasoning_effort()


def test_request_options(groq_env, monkeypatch):
    monkeypatch.setenv("LLM_REASONING_EFFORT", "low")
    assert llm.request_options(1234) == {
        "max_completion_tokens": 1234,
        "reasoning_effort": "low",
        "extra_body": {"include_reasoning": False},
    }


def test_groq_only_option_is_not_sent_to_openai(groq_env, monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("CHAT_MODEL", "gpt-6-luna")

    assert "extra_body" not in llm.request_options(1234)
    model = llm.create_chat_model(max_tokens=4096)
    assert model.model_name == "gpt-6-luna"
    assert not model.extra_body
    assert model.stream_usage is True  # OpenAI·Gemini는 요청해야 스트리밍 사용량을 보낸다


def test_chat_model_is_configured_for_groq(groq_env):
    model = llm.create_chat_model(max_tokens=4096)

    assert model.model_name == "openai/gpt-oss-120b"
    assert model.openai_api_base == "https://api.groq.com/openai/v1"
    assert model.max_tokens == 4096
    assert model.reasoning_effort == "medium"
    assert model.extra_body == {"include_reasoning": False}
    assert model.stream_usage is False  # 켜면 Groq 스트리밍 토큰이 2배로 기록된다


def test_sdk_client_uses_groq_base_url(groq_env):
    client = llm.create_client()
    assert str(client.base_url).rstrip("/") == "https://api.groq.com/openai/v1"


def test_tutor_reports_missing_key_as_tutor_error(monkeypatch):
    """키가 없으면 import 시점이 아니라 호출 시점에, 튜터 오류(502)로 드러나야 한다."""
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.setattr(qdrant_service, "search_similar", lambda *a, **k: [])
    monkeypatch.setattr(tutor_agent, "_llm", None)
    monkeypatch.setattr(tutor_agent, "_graph", None)

    with pytest.raises(tutor_agent.TutorError, match="LLM_API_KEY"):
        tutor_agent.run_tutor("useState가 뭐야?")


# --- 레슨 생성 ---

class _FakeCompletions:
    def __init__(self, content, finish_reason="stop"):
        self.kwargs = None
        self._choice = SimpleNamespace(
            message=SimpleNamespace(content=content), finish_reason=finish_reason)

    def create(self, **kwargs):
        self.kwargs = kwargs
        return SimpleNamespace(choices=[self._choice])


def _fake_client(completions):
    return SimpleNamespace(chat=SimpleNamespace(completions=completions))


LESSON_JSON = ('{"title": "useState", "level": "초급", "core_concepts": "state는 컴포넌트의 기억이다.",'
               ' "code_examples": [], "quizzes": []}')


def test_lesson_generation_uses_configured_model(groq_env, monkeypatch):
    completions = _FakeCompletions(LESSON_JSON)
    monkeypatch.setattr(openai_service, "_get_client", lambda: _fake_client(completions))

    lesson = openai_service.generate_lesson_with_llm("초급", "useState", "참고 문서")

    assert lesson["title"] == "useState"
    sent = completions.kwargs
    assert sent["model"] == "openai/gpt-oss-120b"  # 예전에는 gpt-4o-mini가 코드에 고정돼 있었다
    assert sent["response_format"] == {"type": "json_object"}
    assert sent["max_completion_tokens"] == openai_service.MAX_COMPLETION_TOKENS
    assert sent["extra_body"] == {"include_reasoning": False}


def test_lesson_generation_rejects_truncated_output(groq_env, monkeypatch):
    """토큰 한도에 걸려 잘린 JSON은 파싱 오류 대신 원인이 드러나는 오류로 막는다."""
    completions = _FakeCompletions('{"title": "useSt', finish_reason="length")
    monkeypatch.setattr(openai_service, "_get_client", lambda: _fake_client(completions))

    with pytest.raises(openai_service.LessonGenerationError, match="토큰 한도"):
        openai_service.generate_lesson_with_llm("초급", "useState", "참고 문서")


# --- 빈 응답 재시도 (gpt-oss가 드물게 추론만 하고 본문 없이 끝나는 경우) ---

class _SequenceLLM:
    """정해진 순서대로 본문을 돌려주는 가짜 채팅 모델."""

    def __init__(self, contents):
        self._contents = list(contents)
        self.calls = 0

    def invoke(self, messages):
        self.calls += 1
        content = self._contents.pop(0) if self._contents else ""
        return SimpleNamespace(content=content, response_metadata={"finish_reason": "stop"})


def test_invoke_chat_retries_once_on_empty():
    model = _SequenceLLM(["", "정상 답변"])
    assert llm.invoke_chat(model, []).content == "정상 답변"
    assert model.calls == 2


def test_invoke_chat_does_not_retry_on_text():
    model = _SequenceLLM(["정상 답변"])
    llm.invoke_chat(model, [])
    assert model.calls == 1


def test_feedback_fails_after_retry_with_diagnostics(monkeypatch):
    from app.agents import feedback_agent

    model = _SequenceLLM(["", "  "])
    monkeypatch.setattr(feedback_agent, "_get_llm", lambda: model)

    with pytest.raises(feedback_agent.FeedbackError, match="finish_reason=stop"):
        feedback_agent.run_feedback("motivation", "학습 현황")
    assert model.calls == 2


def test_tutor_recovers_from_one_empty_response(monkeypatch):
    model = _SequenceLLM(["", "cleanup은 다음 Effect 실행 전과 언마운트 때 실행됩니다."])
    monkeypatch.setattr(qdrant_service, "search_similar", lambda *a, **k: [])
    monkeypatch.setattr(tutor_agent, "_get_llm", lambda: model)
    monkeypatch.setattr(tutor_agent, "_graph", None)

    answer, _ = tutor_agent.run_tutor("cleanup은 언제 실행돼?")

    assert answer.startswith("cleanup은")
    assert model.calls == 2


def _chunk(text, usage=None):
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk

    return ChatGenerationChunk(message=AIMessageChunk(content=text, usage_metadata=usage))


def _usage(input_tokens, output_tokens):
    return {"input_tokens": input_tokens, "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens}


def _total_usage(chunks):
    message = chunks[0].message
    for chunk in chunks[1:]:
        message = message + chunk.message  # LangChain이 최종 사용량을 만드는 방식
    return message.content, message.usage_metadata


def test_cumulative_usage_is_recorded_once():
    """Gemini는 조각마다 누적 사용량을 보낸다. 더하지 않고 마지막 값만 남아야 한다."""
    gemini = [_chunk("가", _usage(11, 3)), _chunk("나", _usage(11, 29)),
              _chunk("다", _usage(11, 39)), _chunk("", _usage(11, 39))]

    content, usage = _total_usage(list(llm.keep_last_usage(gemini)))

    assert content == "가나다"
    assert (usage["input_tokens"], usage["output_tokens"]) == (11, 39)


def test_single_usage_chunk_is_unchanged():
    """Groq·OpenAI처럼 사용량을 한 번만 보내면 그대로다."""
    content, usage = _total_usage(list(llm.keep_last_usage(
        [_chunk("답"), _chunk("변"), _chunk("", _usage(100, 20))])))

    assert content == "답변"
    assert (usage["input_tokens"], usage["output_tokens"]) == (100, 20)


def test_async_cumulative_usage_is_recorded_once():
    import asyncio

    async def stream():
        for chunk in (_chunk("가", _usage(11, 3)), _chunk("나", _usage(11, 39))):
            yield chunk

    async def collect():
        return [chunk async for chunk in llm.akeep_last_usage(stream())]

    _, usage = _total_usage(asyncio.run(collect()))
    assert (usage["input_tokens"], usage["output_tokens"]) == (11, 39)


def test_chat_model_has_request_timeout(groq_env, monkeypatch):
    """SDK 기본값(10분) 대신 짧은 시간 제한을 둔다. 멈춘 요청에 학습자가 오래 묶이지 않게 한다."""
    assert llm.create_chat_model(max_tokens=100).request_timeout == llm.DEFAULT_TIMEOUT_SECONDS
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "30")
    assert llm.create_chat_model(max_tokens=100).request_timeout == 30
