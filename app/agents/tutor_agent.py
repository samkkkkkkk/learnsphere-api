
import os
from typing import AsyncIterator, Dict, List, Optional, Sequence, Tuple, TypedDict

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langgraph.graph import END, START, StateGraph

from ..core import llm, tracing
from ..core.taxonomy import LEVEL_TO_SUBCATEGORIES
from ..schemas.chat import ChatTurn
from ..services import qdrant_service
from . import tutor_query

# 답변 + 추론 토큰 상한. gpt-oss는 추론 토큰도 이 한도에 포함된다.
MAX_COMPLETION_TOKENS = 4096

# 응답이 오지 않는 LLM 요청을 기다리는 시간(초)과, 실패했을 때 다시 보내는 횟수.
# 공통 설정(90초, 2회)으로는 Gemini가 과부하일 때 시도마다 기다린 시간이 더해져 최대 270초까지
# 걸릴 수 있었다(2026-12-29 측정에서 94초 뒤 실패). 지금은 20초씩 두 번, 약 40초다.
# (서버가 Retry-After로 기다릴 시간을 정해 주면 SDK가 그만큼 더 기다린다.)
# 스트리밍에서는 조각 사이의 대기 시간에 적용되므로 긴 답변을 자르지 않는다.
LLM_TIMEOUT_SECONDS = 20
LLM_MAX_RETRIES = 1

# LLM에 실어 보낼 이전 대화 최대 개수. 토큰 비용과 응답 지연을 억제한다.
MAX_HISTORY_TURNS = 10

# 질문 하나당 가져올 문서 조각 수.
TOP_K = 4

# --- 토큰 예산 (B, docs/TUTOR_CONTEXT_REVIEW.md 4.1~4.3) ---
# A·B 비교에서 채택해 기본으로 켠다(2026-12-23, docs/TUTOR_CONTEXT_REVIEW.md 11장).
# TUTOR_CONTEXT_BUDGET=off면 예산 없이 예전 방식(A)으로 동작한다.
# 숫자는 평가셋으로 정한 출발값이며 환경 변수로 바꿀 수 있다.
BUDGET_DEFAULTS = {
    "TUTOR_BUDGET_CANDIDATES": 6,       # 예산 안에서 고를 후보 조각 수
    "TUTOR_MIN_DOC_SCORE": 0.2,         # 이보다 낮은 점수의 문서는 보내지 않는다
    "TUTOR_DOC_TOKEN_BUDGET": 3500,     # 검색 문서 합계
    "TUTOR_HISTORY_TOKEN_BUDGET": 1500,  # 이전 대화 합계
    "TUTOR_MAX_INPUT_TOKENS": 7400,     # 요청 전체. Groq 무료 8,000에서 계산 차이 8%를 뺀 값
}
TRUNCATED_MARK = "\n…(이하 생략)"


def budget_enabled() -> bool:
    return os.getenv("TUTOR_CONTEXT_BUDGET", "on").strip().lower() not in ("off", "false", "0")


def budget_setting(name: str) -> float:
    value = os.getenv(name)
    return float(value) if value else BUDGET_DEFAULTS[name]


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
    """튜터 응답 생성 실패. API 레이어가 502로 변환한다.

    kind는 학습자에게 보여줄 안내를 고르는 데 쓴다 (4.5).
      - too_large: 요청이 모델 한도보다 크다 (413). 기다려도 해결되지 않는다.
      - rate_limited: 요청이 몰렸다 (429). 잠시 뒤 다시 보내면 된다.
      - overloaded: LLM 서버가 과부하다 (503). 우리 쪽 요청량과 상관없이 생긴다.
      - timeout: 응답이 정해진 시간 안에 오지 않았다 (LLM_TIMEOUT_SECONDS).
      - unknown: 그 밖의 오류.
    """

    def __init__(self, message: str, kind: str = "unknown"):
        super().__init__(message)
        self.kind = kind


def error_kind(error: BaseException) -> str:
    # 첫 조각이 오기 전에 멈추면 APITimeoutError(openai), 답변 도중에 멈추면 ReadTimeout(httpx)이 온다.
    if isinstance(error, TimeoutError) or type(error).__name__ in ("APITimeoutError", "ReadTimeout"):
        return "timeout"
    status = getattr(error, "status_code", None)
    if status == 413:
        return "too_large"
    if status == 429:
        return "rate_limited"
    if status == 503:
        return "overloaded"
    return "unknown"


class TutorState(TypedDict, total=False):
    question: str
    history: List[ChatTurn]
    lesson_context: Optional[str]
    needs_search: bool
    search_query: str
    rewrite_failed: bool
    retrieved: List[Dict]
    token_estimate: Dict[str, int]
    excluded_documents: int
    trimmed_history: int
    answer: str


_llm: BaseChatModel | None = None


def _get_llm() -> BaseChatModel:
    """LLM 클라이언트를 지연 생성한다 (import 시점에 키를 요구하지 않도록)."""
    global _llm
    if _llm is None:
        _llm = llm.create_chat_model(
            max_tokens=MAX_COMPLETION_TOKENS, max_retries=LLM_MAX_RETRIES,
            timeout=LLM_TIMEOUT_SECONDS)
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

def rewrite(state: TutorState) -> TutorState:
    """검색할지와 검색어를 정한다 (tutor_query). 꺼져 있으면 아무것도 바꾸지 않는다."""
    mode = tutor_query.query_mode()
    if mode == "rule" and tutor_query.is_small_talk(state["question"]):
        return {"needs_search": False}
    if mode == "llm":
        return tutor_query.rewrite_with_llm(
            state["question"], state.get("history") or [],
            tutor_query.lesson_title(state.get("lesson_context")))
    return {}


def _search(query: str) -> List[Dict]:
    """예산을 켜면 후보를 더 가져와 budget 노드가 고른다."""
    top_k = int(budget_setting("TUTOR_BUDGET_CANDIDATES")) if budget_enabled() else TOP_K
    return qdrant_service.search_similar(
        query, top_k=top_k, max_per_source=MAX_CHUNKS_PER_SOURCE)


def retrieve(state: TutorState) -> TutorState:
    """질문과 가까운 문서 조각을 검색한다.

    rewrite 노드가 검색이 필요 없다고 했으면 건너뛰고, 고친 검색어가 있으면 그것으로 검색한다.
    규칙 방식(C)은 점수가 낮을 때 레슨 제목을 붙여 한 번 더 검색한다.
    """
    if state.get("needs_search") is False:
        return {"retrieved": []}
    docs = _search(state.get("search_query") or state["question"])
    if tutor_query.query_mode() == "rule":
        title = tutor_query.lesson_title(state.get("lesson_context"))
        best = max((doc.get("score", 0) for doc in docs), default=0)
        if title and best < tutor_query.research_score():
            query = f"{title} {state['question']}"
            return {"retrieved": _search(query), "search_query": query}
    return {"retrieved": docs}


def select_documents(docs: Sequence[Dict], min_score: float, budget: int) -> List[Dict]:
    """점수가 기준 이상인 조각을 점수 순으로 예산까지 담는다.

    예산을 넘는 조각은 건너뛰고 다음 조각을 본다. 짧은 조각이 뒤에 있으면 담길 수 있다.
    """
    kept, used = [], 0
    for doc in sorted(docs, key=lambda d: d.get("score", 0), reverse=True):
        if doc.get("score", 0) < min_score:
            continue
        tokens = llm.count_tokens(doc["text"])
        if used + tokens <= budget:
            kept.append(doc)
            used += tokens
    return kept


def truncate_to_tokens(text: str, budget: int) -> str:
    """앞에서부터 budget 토큰만 남긴다. 잘렸다는 표시를 붙인다."""
    mark_tokens = llm.count_tokens(TRUNCATED_MARK)
    encoding = llm._encoding()
    tokens = encoding.encode(text, disallowed_special=())
    if len(tokens) <= budget:
        return text
    return encoding.decode(tokens[:max(0, budget - mark_tokens)]) + TRUNCATED_MARK


def select_history(history: Sequence[ChatTurn], budget: int) -> List[ChatTurn]:
    """최근 대화부터 예산까지 담는다.

    가장 최근 메시지(보통 직전 답변)가 예산보다 길면 빼지 않고 잘라서 넣는다.
    직전 답변이 없으면 "더 쉽게 설명해줘" 같은 후속 질문을 이해할 수 없기 때문이다.
    """
    recent = list(history)[-MAX_HISTORY_TURNS:]
    kept: List[ChatTurn] = []
    used = 0
    for turn in reversed(recent):
        tokens = llm.count_tokens(turn.content)
        if used + tokens <= budget:
            kept.append(turn)
            used += tokens
        elif not kept:
            kept.append(ChatTurn(role=turn.role, content=truncate_to_tokens(turn.content, budget)))
            break
        else:
            break
    return list(reversed(kept))


def budget(state: TutorState) -> TutorState:
    """문서와 이전 대화를 토큰 예산에 맞춘다. 꺼져 있으면 아무것도 바꾸지 않는다.

    마지막으로 전체 크기를 확인해, 넘으면 점수가 낮은 문서부터 뺀다.
    문서를 모두 빼도 넘으면(레슨이나 질문이 아주 긴 경우) 그대로 보낸다.
    토큰을 세지 못하면 답변을 막지 않고 점수 기준만 적용한다 (budget_without_tokens).
    """
    if not budget_enabled():
        return {}
    candidates = list(state.get("retrieved") or [])
    try:
        docs = select_documents(candidates, budget_setting("TUTOR_MIN_DOC_SCORE"),
                                int(budget_setting("TUTOR_DOC_TOKEN_BUDGET")))
        history = list(state.get("history") or [])
        kept_history = select_history(history, int(budget_setting("TUTOR_HISTORY_TOKEN_BUDGET")))

        limit = int(budget_setting("TUTOR_MAX_INPUT_TOKENS"))
        while docs and estimate_tokens({**state, "retrieved": docs, "history": kept_history})["total"] > limit:
            docs = docs[:-1]  # 점수 순으로 담았으므로 마지막이 가장 낮다
    except Exception as e:
        print(f"  > [Tutor] 토큰 예산을 적용하지 못해 점수 기준만 적용: {e}")
        return budget_without_tokens(candidates)

    return {"retrieved": docs, "history": kept_history,
            "excluded_documents": len(candidates) - len(docs),
            "trimmed_history": len(history[-MAX_HISTORY_TURNS:]) - len(kept_history)}


def budget_without_tokens(candidates: Sequence[Dict]) -> TutorState:
    """토큰을 세지 못할 때(인코딩 파일을 불러오지 못한 경우 등)의 대체 동작.

    점수가 낮은 문서는 빼고, 예산을 끈 때와 같은 개수(TOP_K)까지만 보낸다.
    후보를 더 가져오므로(TUTOR_BUDGET_CANDIDATES) 그대로 보내면 예산을 끈 때보다 요청이 커진다.
    이전 대화는 예산을 끈 때와 같다(최근 MAX_HISTORY_TURNS개).
    """
    min_score = BUDGET_DEFAULTS["TUTOR_MIN_DOC_SCORE"]
    try:
        min_score = budget_setting("TUTOR_MIN_DOC_SCORE")
    except ValueError:
        pass
    docs = sorted((d for d in candidates if d.get("score", 0) >= min_score),
                  key=lambda d: d.get("score", 0), reverse=True)[:TOP_K]
    return {"retrieved": docs, "excluded_documents": len(candidates) - len(docs)}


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
        raise TutorError(f"LLM 호출 중 오류: {e}", error_kind(e)) from e

    content = response.content
    if not content:
        raise TutorError(f"LLM 응답이 비어있습니다 ({llm.describe_response(response)}).")
    return {"answer": content}


def build_tutor_graph():
    """rewrite → retrieve → budget → measure → generate 선형 그래프를 만든다."""
    graph = StateGraph(TutorState)
    graph.add_node("rewrite", rewrite)
    graph.add_node("retrieve", retrieve)
    graph.add_node("budget", budget)
    graph.add_node("measure", measure)
    graph.add_node("generate", generate)
    graph.add_edge(START, "rewrite")
    graph.add_edge("rewrite", "retrieve")
    graph.add_edge("retrieve", "budget")
    graph.add_edge("budget", "measure")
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
                # 답변 노드의 출력만 보낸다. 검색어 수정(rewrite)의 출력이 화면에 나오면 안 된다.
                node = (event.get("metadata") or {}).get("langgraph_node")
                if node not in (None, "generate"):
                    continue
                chunk = event.get("data", {}).get("chunk")
                content = getattr(chunk, "content", "") or ""
                if content:
                    yield {"type": "token", "content": content}

            elif kind == "on_chain_end":
                # retrieve 노드(그리고 그래프 전체)의 출력에 검색 결과가 실려 온다.
                output = event.get("data", {}).get("output")
                # budget 노드가 문서를 모두 빼면 빈 목록이 온다. 그것도 반영해야 출처에서 빠진다.
                if isinstance(output, dict) and "retrieved" in output:
                    retrieved = output["retrieved"] or []
    except TutorError:
        raise
    except Exception as e:
        raise TutorError(f"LLM 스트리밍 중 오류: {e}", error_kind(e)) from e

    yield {"type": "sources", "sources": _extract_sources(retrieved)}
