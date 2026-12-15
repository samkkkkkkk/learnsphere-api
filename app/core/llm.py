# app/core/llm.py
"""LLM 접속 설정. 튜터(tutor_agent)·피드백(feedback_agent)·레슨 생성(openai_service)이 공유한다.

Groq가 호스팅하는 gpt-oss-120b를 OpenAI 호환 API로 호출한다. 클라이언트는 OpenAI SDK와
LangChain ChatOpenAI를 그대로 쓰고, base_url과 키만 Groq 것으로 바꾼다.

환경 변수
- LLM_API_KEY          Groq API 키 (필수)
- LLM_BASE_URL         기본값 https://api.groq.com/openai/v1
- CHAT_MODEL           기본값 openai/gpt-oss-120b
- LLM_REASONING_EFFORT low | medium | high (기본 medium)

값은 호출 시점에 읽는다. .env 로드(app.core.database의 load_dotenv)보다 먼저 import돼도
설정이 빠지지 않게 하기 위해서다.
"""
import os

DEFAULT_BASE_URL = "https://api.groq.com/openai/v1"
DEFAULT_CHAT_MODEL = "openai/gpt-oss-120b"
DEFAULT_REASONING_EFFORT = "medium"
REASONING_EFFORTS = ("low", "medium", "high")


class LLMConfigError(Exception):
    """LLM 설정 누락·오류. 호출부가 각자의 도메인 예외(TutorError 등)로 감싼다."""


def chat_model_name() -> str:
    return os.getenv("CHAT_MODEL") or DEFAULT_CHAT_MODEL


def base_url() -> str:
    return os.getenv("LLM_BASE_URL") or DEFAULT_BASE_URL


def api_key() -> str:
    key = os.getenv("LLM_API_KEY")
    if not key:
        raise LLMConfigError("LLM_API_KEY가 설정되지 않았습니다 (.env에 Groq API 키를 넣으세요).")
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
      Groq가 아닌 OpenAI 호환 서버로 바꾸면 이 옵션을 지원하는지 확인해야 한다.
    """
    return {
        "max_completion_tokens": max_tokens,
        "reasoning_effort": reasoning_effort(),
        "extra_body": {"include_reasoning": False},
    }


def create_chat_model(max_tokens: int):
    """LangChain용 채팅 모델 (튜터·피드백)."""
    from langchain_openai import ChatOpenAI

    options = request_options(max_tokens)
    return ChatOpenAI(
        model=chat_model_name(),
        base_url=base_url(),
        api_key=api_key(),
        max_tokens=options["max_completion_tokens"],  # ChatOpenAI가 max_completion_tokens로 보낸다
        reasoning_effort=options["reasoning_effort"],
        extra_body=options["extra_body"],
    )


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
