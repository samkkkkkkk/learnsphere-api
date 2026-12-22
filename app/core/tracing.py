
import os
import re
from typing import Dict, Optional

# Groq 오류 메시지에는 계정의 조직 ID가 들어 있다
_ORG_ID = re.compile(r"\borg_[0-9A-Za-z]{10,}")

_client = None


def is_enabled() -> bool:
    if os.getenv("LANGFUSE_TRACING_ENABLED", "true").lower() == "false":
        return False
    return bool(os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY"))


def mask_org_ids(*, params):
    """전송 직전에 모든 속성(오류 메시지 포함)에서 조직 ID를 가린다."""
    from langfuse.types import MaskOtelSpansResult, OtelSpanPatch

    patches = {}
    for identifier, span in params.spans.items():
        masked = {key: _ORG_ID.sub("org_***", value)
                  for key, value in span.attributes.items()
                  if isinstance(value, str) and _ORG_ID.search(value)}
        if masked:
            patches[identifier] = OtelSpanPatch(set_attributes=masked)
    return MaskOtelSpansResult(span_patches=patches)


def _init_client(**options) -> None:
    """클라이언트를 한 번만 만든다. CallbackHandler가 공개 키로 이 클라이언트를 찾아 쓴다."""
    global _client
    if _client is None:
        from langfuse import Langfuse

        _client = Langfuse(mask_otel_spans=mask_org_ids, **options)


def run_config(name: str, *, user_id: Optional[int] = None,
               session_id: Optional[int] = None,
               metadata: Optional[Dict[str, str]] = None) -> Optional[dict]:
    """그래프 실행에 넘길 LangChain config. 꺼져 있거나 준비에 실패하면 None.

    사용자는 내부 번호로만 구분한다. 이메일과 닉네임은 넘기지 않는다.
    """
    if not is_enabled():
        return None

    try:
        from langfuse.langchain import CallbackHandler

        _init_client()
        handler = CallbackHandler(public_key=os.environ["LANGFUSE_PUBLIC_KEY"])
    except Exception as e:
        print(f"  > [Tracing] Langfuse 준비 실패, 기록 없이 진행합니다: {e}")
        return None

    trace = {"langfuse_trace_name": name}
    if user_id is not None:
        trace["langfuse_user_id"] = str(user_id)
    if session_id is not None:
        trace["langfuse_session_id"] = f"chat-{session_id}"

    return {"callbacks": [handler], "run_name": name,
            "metadata": {**(metadata or {}), **trace}}
