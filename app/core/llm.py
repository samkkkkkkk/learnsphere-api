
import os
from functools import lru_cache

DEFAULT_BASE_URL = "https://api.groq.com/openai/v1"
DEFAULT_CHAT_MODEL = "openai/gpt-oss-120b"
DEFAULT_REASONING_EFFORT = "medium"
REASONING_EFFORTS = ("low", "medium", "high")
# 응답이 멈춘 요청을 기다리는 최대 시간(초). SDK 기본값은 10분이라, 학습자가 그만큼 기다리게 된다.
# Gemini 무료에서 응답 없이 멈춘 요청이 실제로 있었다 (2026-12-22, 비교 1건과 확인 요청 1건).
# 스트리밍에서는 조각 사이의 대기 시간에 적용되므로 긴 답변을 자르지 않는다.
DEFAULT_TIMEOUT_SECONDS = 90


class LLMConfigError(Exception):
    """LLM 설정 누락·오류. 호출부가 각자의 도메인 예외(TutorError 등)로 감싼다."""


def chat_model_name() -> str:
    return os.getenv("CHAT_MODEL") or DEFAULT_CHAT_MODEL


def base_url() -> str:
    return os.getenv("LLM_BASE_URL") or DEFAULT_BASE_URL


def api_key() -> str:
    key = os.getenv("LLM_API_KEY")
    if not key:
        raise LLMConfigError("LLM_API_KEY가 설정되지 않았습니다 (.env에 LLM 제공자의 API 키를 넣으세요).")
    return key


def reasoning_effort() -> str:
    """gpt-oss는 답하기 전에 추론한다. 높을수록 정확하지만 첫 토큰까지 오래 걸린다."""
    value = os.getenv("LLM_REASONING_EFFORT") or DEFAULT_REASONING_EFFORT
    if value not in REASONING_EFFORTS:
        raise LLMConfigError(
            f"LLM_REASONING_EFFORT는 {', '.join(REASONING_EFFORTS)} 중 하나여야 합니다: {value!r}")
    return value


def request_options(max_tokens: int) -> dict:
    """chat.completions 요청에 공통으로 붙일 옵션.

    - max_completion_tokens: 추론 토큰도 이 한도에 포함되므로 넉넉히 잡는다.
      지정하지 않으면 제공자 기본값이 작아 답변이 잘릴 수 있다.
    - include_reasoning=False: Groq 전용 옵션. 추론 과정을 응답에서 빼서 전송량을 줄인다.
      (기본값에서도 추론은 content가 아닌 별도 필드로 오지만, 받을 이유가 없다.)
      OpenAI 등 다른 서버는 모르는 필드를 거부할 수 있어 Groq 주소일 때만 보낸다.
    """
    options = {
        "max_completion_tokens": max_tokens,
        "reasoning_effort": reasoning_effort(),
    }
    if is_groq():
        options["extra_body"] = {"include_reasoning": False}
    return options


def request_timeout() -> float:
    value = os.getenv("LLM_TIMEOUT_SECONDS")
    return float(value) if value else DEFAULT_TIMEOUT_SECONDS


def is_groq() -> bool:
    return "groq.com" in base_url()


def keep_last_usage(chunks):
    """스트리밍 조각의 사용량을 떼어 두었다가, 마지막 값 하나만 끝에 붙인다.

    LangChain은 조각들의 usage_metadata를 더해 최종 사용량을 만든다. 그런데 Gemini는
    조각마다 그때까지의 누적값을 보내서, 더하면 입력이 조각 수만큼 불어난다
    (6,890토큰 요청이 160,713으로 기록됨). 사용량을 한 번만 보내는 Groq·OpenAI도
    마지막 값이 곧 전체라서 결과가 같다.
    """
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk

    last = None
    for chunk in chunks:
        if chunk.message.usage_metadata:
            last = chunk.message.usage_metadata
            chunk.message = chunk.message.model_copy(update={"usage_metadata": None})
        yield chunk
    if last:
        yield ChatGenerationChunk(message=AIMessageChunk(content="", usage_metadata=last))


async def akeep_last_usage(chunks):
    """keep_last_usage의 비동기판."""
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk

    last = None
    async for chunk in chunks:
        if chunk.message.usage_metadata:
            last = chunk.message.usage_metadata
            chunk.message = chunk.message.model_copy(update={"usage_metadata": None})
        yield chunk
    if last:
        yield ChatGenerationChunk(message=AIMessageChunk(content="", usage_metadata=last))


@lru_cache(maxsize=1)
def _chat_model_class():
    from langchain_openai import ChatOpenAI

    class UsageSafeChatOpenAI(ChatOpenAI):
        """스트리밍 사용량을 마지막 값으로 기록하는 ChatOpenAI (keep_last_usage 참고)."""

        def _stream(self, *args, **kwargs):
            yield from keep_last_usage(super()._stream(*args, **kwargs))

        async def _astream(self, *args, **kwargs):
            async for chunk in akeep_last_usage(super()._astream(*args, **kwargs)):
                yield chunk

    return UsageSafeChatOpenAI


def create_chat_model(max_tokens: int, max_retries: int = 2,
                      effort: str | None = None, timeout: float | None = None):
    """LangChain용 채팅 모델 (튜터·피드백).

    max_retries: 한도 초과 등에서 SDK가 다시 보내는 횟수. 하루 한도를 재는 평가 스크립트는 0으로 둔다.
    stream_usage: Groq는 요청하지 않아도 사용량을 보내고, 켜면 한 번 더 보낸다. Gemini·OpenAI는
      요청해야 보낸다. 그래서 Groq가 아닐 때만 켠다.
    effort, timeout: 지정하지 않으면 공통 설정을 따른다. 튜터 답변과 검색어 수정처럼 학습자가
      화면 앞에서 기다리는 호출은 더 짧은 시간을 넘긴다.
    """
    options = request_options(max_tokens)
    return _chat_model_class()(
        max_retries=max_retries,
        timeout=timeout or request_timeout(),
        model=chat_model_name(),
        base_url=base_url(),
        api_key=api_key(),
        max_tokens=options["max_completion_tokens"],  # ChatOpenAI가 max_completion_tokens로 보낸다
        reasoning_effort=effort or options["reasoning_effort"],
        extra_body=options.get("extra_body"),
        stream_usage=not is_groq(),
    )


@lru_cache(maxsize=1)
def _encoding():
    import tiktoken

    return tiktoken.get_encoding("o200k_base")


def count_tokens(text: str) -> int:
    """LLM에 보낼 토큰 수를 추정한다. 청킹용 embedding_service.count_tokens와 인코딩이 다르다."""
    return len(_encoding().encode(text, disallowed_special=()))


def _has_text(response) -> bool:
    content = getattr(response, "content", None)
    return isinstance(content, str) and bool(content.strip())


def invoke_chat(model, messages, retries_on_empty: int = 1):
    """채팅 모델을 호출하고, 본문이 비어 오면 한 번 더 요청한다.

    gpt-oss는 드물게 추론만 하고 최종 답을 쓰지 않아 본문이 빈 채로 끝난다
    (Groq 연결 확인 중 피드백 7회 중 1회 발생, 재현은 안 됨). 같은 요청을 다시 보내면
    대부분 정상 응답이 오므로 오류를 내기 전에 한 번 재시도한다.
    재시도 후에도 비어 있으면 그 응답을 그대로 돌려주고, 판단은 호출부에 맡긴다.
    """
    response = model.invoke(messages)
    for _ in range(retries_on_empty):
        if _has_text(response):
            break
        response = model.invoke(messages)
    return response


def describe_response(response) -> str:
    """빈 응답 오류 메시지에 붙일 진단 정보."""
    metadata = getattr(response, "response_metadata", None) or {}
    return f"finish_reason={metadata.get('finish_reason')}"


def create_client():
    """OpenAI SDK 클라이언트 (레슨 생성처럼 SDK를 직접 쓰는 곳)."""
    from openai import OpenAI

    return OpenAI(base_url=base_url(), api_key=api_key())
