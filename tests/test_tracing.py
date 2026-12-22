# tests/test_tracing.py
"""Langfuse 추적 테스트. 기록은 메모리로만 내보내고 네트워크를 쓰지 않는다."""
import asyncio
import json
import uuid

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.agents import tutor_agent
from app.core import llm, tracing
from app.schemas.chat import ChatTurn
from app.services import qdrant_service

DOC = {"text": "state는 컴포넌트의 기억입니다.", "title": "State",
       "source": "/learn/state", "score": 0.5}
ORG_ID = "org_01abcdefghij0123456789"


class _BoomChatModel(GenericFakeChatModel):
    def _generate(self, *args, **kwargs):
        raise RuntimeError(f"413 Request too large in organization `{ORG_ID}`")

    def _stream(self, *args, **kwargs):
        raise RuntimeError(f"413 Request too large in organization `{ORG_ID}`")
        yield  # pragma: no cover


def use_model(monkeypatch, model):
    monkeypatch.setattr(tutor_agent, "_get_llm", lambda: model)


@pytest.fixture()
def tutor(monkeypatch):
    """검색과 LLM만 가짜이고 그래프는 실제로 실행된다."""
    monkeypatch.setattr(qdrant_service, "search_similar", lambda *a, **k: [DOC])
    monkeypatch.setattr(tutor_agent, "_graph", None)
    use_model(monkeypatch, GenericFakeChatModel(
        messages=iter([AIMessage(content="state는 기억입니다.")])))


@pytest.fixture()
def exported(monkeypatch, tutor):
    """추적을 켜고, 내보낸 기록을 이름으로 찾는 함수를 준다."""
    # SDK는 공개 키마다 클라이언트를 재사용하므로 테스트마다 다른 키를 쓴다
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", f"pk-lf-{uuid.uuid4()}")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "true")
    monkeypatch.setattr(tracing, "_client", None)
    exporter = InMemorySpanExporter()
    tracing._init_client(span_exporter=exporter)
    client = tracing._client

    def _spans() -> dict:
        client.flush()
        return {span.name: dict(span.attributes) for span in exporter.get_finished_spans()}

    yield _spans
    client.shutdown()


async def collect(agen):
    return [item async for item in agen]


def output(span: dict) -> dict:
    return json.loads(span["langfuse.observation.output"])


@pytest.mark.parametrize("missing", ["LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"])
def test_disabled_without_keys(monkeypatch, tutor, missing):
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk")
    monkeypatch.delenv(missing)

    assert tracing.run_config("tutor") is None
    assert tutor_agent.run_tutor("state가 뭐야?")[0] == "state는 기억입니다."


def test_setup_failure_does_not_break_tutor(monkeypatch, tutor):
    def _boom():
        raise RuntimeError("Langfuse 초기화 실패")

    monkeypatch.setattr(tracing, "is_enabled", lambda: True)
    monkeypatch.setattr(tracing, "_init_client", _boom)

    assert tutor_agent.run_tutor("state가 뭐야?")[0] == "state는 기억입니다."


def test_token_estimate_failure_does_not_break_tutor(monkeypatch, exported):
    def _boom(_text):
        raise OSError("인코딩 파일을 내려받지 못함")

    monkeypatch.setattr(llm, "count_tokens", _boom)

    assert tutor_agent.run_tutor("state가 뭐야?")[0] == "state는 기억입니다."


def test_unreachable_server_does_not_break_tutor(monkeypatch, tutor):
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", f"pk-lf-{uuid.uuid4()}")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://127.0.0.1:9")  # 아무도 듣지 않는 포트
    monkeypatch.setenv("LANGFUSE_TIMEOUT", "1")
    monkeypatch.setattr(tracing, "_client", None)

    answer, sources = tutor_agent.run_tutor("state가 뭐야?")

    assert answer == "state는 기억입니다."
    assert sources == [{"title": "State", "source": "/learn/state"}]
    tracing._client.shutdown()


def test_stream_records_search_estimate_and_generation(exported):
    events = asyncio.run(collect(tutor_agent.astream_tutor(
        "state가 뭐야?", trace={"user_id": 7, "session_id": 3,
                              "metadata": {"variant": "A"}})))
    spans = exported()

    assert "".join(e["content"] for e in events if e["type"] == "token") == "state는 기억입니다."
    assert {"tutor", "retrieve", "measure", "generate"} <= set(spans)
    assert output(spans["retrieve"])["retrieved"][0]["score"] == 0.5
    assert output(spans["measure"])["token_estimate"]["documents"] > 0

    generation = spans["GenericFakeChatModel"]
    assert generation["langfuse.observation.type"] == "generation"
    assert "langfuse.observation.completion_start_time" in generation  # 첫 글자까지 걸린 시간
    # 사용자·세션·실험 정보로 묶어 볼 수 있도록 모든 단계에 같은 값이 붙는다
    for name in ("tutor", "measure", "GenericFakeChatModel"):
        assert spans[name]["user.id"] == "7"
        assert spans[name]["session.id"] == "chat-3"
    assert json.loads(spans["tutor"]["langfuse.trace.metadata.variant"]) == "A"


def test_rejected_request_keeps_estimate_and_hides_org_id(monkeypatch, exported):
    use_model(monkeypatch, _BoomChatModel(messages=iter([])))

    with pytest.raises(tutor_agent.TutorError):
        asyncio.run(collect(tutor_agent.astream_tutor("state가 뭐야?")))
    spans = exported()

    assert output(spans["measure"])["token_estimate"]["total"] > 0
    failed = spans["_BoomChatModel"]
    assert failed["langfuse.observation.level"] == "ERROR"
    assert "413 Request too large" in failed["langfuse.observation.status_message"]
    assert ORG_ID not in str(spans)


def test_early_disconnect_still_records_trace(exported):
    async def _first_token_then_close():
        stream = tutor_agent.astream_tutor("state가 뭐야?")
        await stream.__anext__()
        await stream.aclose()

    asyncio.run(_first_token_then_close())

    assert "tutor" in exported()


def test_token_estimate_adds_up_to_request_size():
    state = {
        "question": "그건 언제 써?",
        "history": [ChatTurn(role="user", content="state가 뭐야?"),
                    ChatTurn(role="assistant", content="컴포넌트의 기억입니다.")],
        "lesson_context": "이 레슨은 state를 다룹니다.",
        "retrieved": [DOC],
    }
    estimate = tutor_agent.estimate_tokens(state)
    sent = sum(llm.count_tokens(m.content) for m in tutor_agent.build_messages(state))

    assert estimate["total"] == sent
    assert estimate["total"] == sum(v for k, v in estimate.items() if k != "total")
    assert all(value > 0 for value in estimate.values())


def test_count_tokens_accepts_special_token_text():
    # 사용자가 특수 토큰 문자열을 입력해도 오류가 나지 않아야 한다
    assert llm.count_tokens("<|endoftext|>") > 0
