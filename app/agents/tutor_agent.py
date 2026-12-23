
from typing import AsyncIterator, Dict, List, Optional, Sequence, Tuple, TypedDict

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langgraph.graph import END, START, StateGraph

from ..core import llm, tracing
from ..core.taxonomy import LEVEL_TO_SUBCATEGORIES
from ..schemas.chat import ChatTurn
from ..services import qdrant_service

# 답변 + 추론 토큰 상한. gpt-oss는 추론 토큰도 이 한도에 포함된다.
MAX_COMPLETION_TOKENS = 4096

# LLM에 실어 보낼 이전 대화 최대 개수. 토큰 비용과 응답 지연을 억제한다.
MAX_HISTORY_TURNS = 10

# 질문 하나당 가져올 문서 조각 수.
TOP_K = 4

# 같은 문서에서 가져올 조각 수 상한. 긴 문서 하나가 TOP_K를 독점하면 "A와 B의 차이"처럼
# 문서 두 개가 필요한 질문에서 한쪽 근거가 빠진다.
MAX_CHUNKS_PER_SOURCE = 2

SYSTEM_PROMPT = (
    "당신은 React를 가르치는 한국어 튜터입니다.\n"
    "아래 '참고 문서'를 근거로 학습자의 질문에 정확하고 이해하기 쉽게 답하세요.\n"
    "참고 문서에 없는 내용은 지어내지 말고, 모르면 모른다고 말하세요.\n"
    "답변에 참고 문서의 제목을 쓰거나 '~문서에서는'처럼 출처를 언급하지 마세요. "
    "출처는 화면에 따로 표시됩니다.\n"
    "참고 문서의 레벨이 현재 레슨보다 높으면 학습자가 그 개념을 아직 모를 수 있습니다. "
    "그 개념을 쓸 때는 이미 안다고 가정하지 말고 한두 문장으로 풀어서 설명하세요.\n"
    "코드를 보여줄 때는 마크다운 코드 블록을 사용하세요."
)

# 검색 문서의 sub_category → 학습 레벨. 참고 문서 라벨에 레벨을 붙이는 데 쓴다.
_SUBCATEGORY_TO_LEVEL = {
    sub_category: level
    for level, sub_categories in LEVEL_TO_SUBCATEGORIES.items()
    for sub_category in sub_categories
}


class TutorError(Exception):
    """튜터 응답 생성 실패. API 레이어가 502로 변환한다."""


class TutorState(TypedDict, total=False):
    question: str
    history: List[ChatTurn]
    lesson_context: Optional[str]
    retrieved: List[Dict]
    token_estimate: Dict[str, int]
    answer: str


_llm: BaseChatModel | None = None


def _get_llm() -> BaseChatModel:
    """LLM 클라이언트를 지연 생성한다 (import 시점에 키를 요구하지 않도록)."""
    global _llm
    if _llm is None:
        _llm = llm.create_chat_model(max_tokens=MAX_COMPLETION_TOKENS)
    return _llm


def _doc_label(doc: Dict) -> str:
    """참고 문서 블록의 라벨. 학습 코스 문서면 레슨 컨텍스트와 같은 형식으로 레벨을 붙인다."""
    level = _SUBCATEGORY_TO_LEVEL.get(doc.get("sub_category", ""))
    return f"{doc['title']} (레벨: {level})" if level else doc["title"]


def _build_context(state: TutorState) -> str:
    """레슨 본문 + 검색 문서를 하나의 참고 자료 블록으로 조립한다.

    레슨 컨텍스트를 앞에 두어, 학습자가 보고 있는 레슨이 우선 근거가 되게 한다.
    """
    blocks: List[str] = []

    lesson_context = state.get("lesson_context")
    if lesson_context:
        blocks.append(f"[현재 학습 중인 레슨]\n{lesson_context}")

    for doc in state.get("retrieved") or []:
        blocks.append(f"[{_doc_label(doc)}]\n{doc['text']}")

    if not blocks:
        return "(참고 문서를 찾지 못했습니다. 일반적인 React 지식으로 답하되, 불확실하면 그렇다고 밝히세요.)"

    return "\n\n---\n\n".join(blocks)


def build_messages(state: TutorState) -> List[BaseMessage]:
    """시스템 프롬프트 + 참고 문서 + 최근 대화 + 이번 질문을 조립한다."""
    system = f"{SYSTEM_PROMPT}\n\n=== 참고 문서 ===\n{_build_context(state)}"
    messages: List[BaseMessage] = [SystemMessage(content=system)]

    for turn in list(state.get("history") or [])[-MAX_HISTORY_TURNS:]:
        if turn.role == "user":
            messages.append(HumanMessage(content=turn.content))
        else:
            messages.append(AIMessage(content=turn.content))

    messages.append(HumanMessage(content=state["question"]))
    return messages


# --- 노드 ---

def retrieve(state: TutorState) -> TutorState:
    """질문과 가까운 문서 조각을 검색한다."""
    docs = qdrant_service.search_similar(
        state["question"], top_k=TOP_K, max_per_source=MAX_CHUNKS_PER_SOURCE)
    return {"retrieved": docs}


def estimate_tokens(state: TutorState) -> Dict[str, int]:
    """요청을 구성별로 나눠 토큰을 추정한다. system은 안내문과 문서 제목 등 나머지다."""
    messages = build_messages(state)
    parts = {
        "lesson": llm.count_tokens(state.get("lesson_context") or ""),
        "documents": sum(llm.count_tokens(doc["text"])
                         for doc in state.get("retrieved") or []),
        "history": sum(llm.count_tokens(m.content) for m in messages[1:-1]),
        "question": llm.count_tokens(state["question"]),
    }
    system = llm.count_tokens(messages[0].content) - parts["lesson"] - parts["documents"]
    return {"system": system, **parts, "total": system + sum(parts.values())}


def measure(state: TutorState) -> TutorState:
    """보내기 전에 토큰 추정치를 추적 기록에 남긴다.

    413처럼 거부된 요청에는 실제 사용량이 없어서, 추정치가 있어야 원인을 알 수 있다.
    """
    if not tracing.is_enabled():
        return {}
    try:
        return {"token_estimate": estimate_tokens(state)}
    except Exception as e:
        print(f"  > [Tracing] 토큰 추정 실패: {e}")
        return {}


def generate(state: TutorState) -> TutorState:
    """참고 문서를 근거로 답변을 생성한다."""
    try:
        response = llm.invoke_chat(_get_llm(), build_messages(state))
    except Exception as e:
        raise TutorError(f"LLM 호출 중 오류: {e}") from e

    content = response.content
    if not content:
        raise TutorError(f"LLM 응답이 비어있습니다 ({llm.describe_response(response)}).")
    return {"answer": content}


def build_tutor_graph():
    """retrieve → measure → generate 선형 그래프를 만든다."""
    graph = StateGraph(TutorState)
    graph.add_node("retrieve", retrieve)
    graph.add_node("measure", measure)
    graph.add_node("generate", generate)
    graph.add_edge(START, "retrieve")
    graph.add_edge("retrieve", "measure")
    graph.add_edge("measure", "generate")
    graph.add_edge("generate", END)
    return graph.compile()


_graph = None


def _get_graph():
    global _graph
    if _graph is None:
        _graph = build_tutor_graph()
    return _graph


def _extract_sources(retrieved: Optional[Sequence[Dict]]) -> List[Dict]:
    """검색 결과에서 문서마다 출처 하나({'title', 'source'})를 뽑는다.

    원문 경로(source)는 API 레이어가 출처를 레슨에 연결할 때 쓴다.
    """
    sources: List[Dict] = []
    seen_titles = set()
    for doc in retrieved or []:
        title = doc.get("title")
        if title and title not in seen_titles:
            seen_titles.add(title)
            sources.append({"title": title, "source": doc.get("source", "")})
    return sources


def _graph_input(question: str, history: Sequence[ChatTurn],
                 lesson_context: Optional[str]) -> TutorState:
    return {
        "question": question,
        "history": list(history),
        "lesson_context": lesson_context,
    }


def run_tutor(question: str, history: Sequence[ChatTurn] = (),
              lesson_context: Optional[str] = None,
              trace: Optional[Dict] = None) -> Tuple[str, List[Dict]]:
    """질문에 대한 답변과 근거 문서 출처({'title', 'source'}) 목록을 반환한다.

    trace는 추적 기록에 붙일 값이다 (tracing.run_config의 user_id, session_id, metadata).
    """
    result = _get_graph().invoke(
        _graph_input(question, history, lesson_context),
        config=tracing.run_config("tutor", **(trace or {})))

    return result["answer"], _extract_sources(result.get("retrieved"))


async def astream_tutor(question: str, history: Sequence[ChatTurn] = (),
                        lesson_context: Optional[str] = None,
                        trace: Optional[Dict] = None) -> AsyncIterator[Dict]:
    """답변을 토큰 단위로 흘리고, 마지막에 근거 문서 목록을 낸다.

    yield 하는 값은 두 종류뿐이다.
      - `{"type": "token", "content": "..."}` — 답변 조각 (도착 순서대로)
      - `{"type": "sources", "sources": [...]}` — 스트림 끝. 정확히 한 번, 마지막에.

    LangGraph의 이벤트 이름·구조는 버전에 따라 바뀌므로, 그 의존을 이 함수 하나에
    가둔다. 호출부는 위 두 형태만 알면 된다.
    """
    retrieved: List[Dict] = []

    try:
        async for event in _get_graph().astream_events(
                _graph_input(question, history, lesson_context),
                config=tracing.run_config("tutor", **(trace or {})), version="v2"):
            kind = event.get("event")

            if kind == "on_chat_model_stream":
                chunk = event.get("data", {}).get("chunk")
                content = getattr(chunk, "content", "") or ""
                if content:
                    yield {"type": "token", "content": content}

            elif kind == "on_chain_end":
                # retrieve 노드(그리고 그래프 전체)의 출력에 검색 결과가 실려 온다.
                output = event.get("data", {}).get("output")
                if isinstance(output, dict) and output.get("retrieved"):
                    retrieved = output["retrieved"]
    except Exception as e:
        raise TutorError(f"LLM 스트리밍 중 오류: {e}") from e

    yield {"type": "sources", "sources": _extract_sources(retrieved)}
