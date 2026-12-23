"""후속 질문의 검색 방식 (docs/TUTOR_CONTEXT_REVIEW.md 4.4, 7장).

"어려워", "그건 언제 써?"처럼 그 자체로 뜻이 없는 질문은 그대로 검색하면 무관한 문서가 나온다.
TUTOR_QUERY_MODE로 처리 방식을 고른다.

  - off  : 질문 그대로 검색한다 (B).
  - rule : LLM 없이 규칙으로 처리한다 (C). 인사·감사는 검색하지 않고, 점수가 낮으면
           레슨 제목을 붙여 다시 검색한다.
  - llm  : LLM이 검색이 필요한지와 검색어를 정한다 (D).

고친 검색어는 검색에만 쓴다. 답변 LLM에는 언제나 학습자의 원래 질문을 보낸다.
"""
import json
import os
import re
from typing import Dict, Optional, Sequence

from app.core import llm
from app.schemas.chat import ChatTurn

QUERY_MODES = ("off", "rule", "llm")


def query_mode() -> str:
    """비교가 끝나 채택하기 전까지는 기본으로 꺼 둔다."""
    value = os.getenv("TUTOR_QUERY_MODE", "off").strip().lower() or "off"
    if value not in QUERY_MODES:
        print(f"  > [Tutor] TUTOR_QUERY_MODE는 {', '.join(QUERY_MODES)} 중 하나여야 합니다. off로 동작합니다: {value!r}")
        return "off"
    return value


# --- 레슨 제목 ---

_TITLE_LINE = re.compile(r"제목: (.+) \(레벨: [^()]*\)")


def lesson_title(lesson_context: Optional[str]) -> Optional[str]:
    """레슨 컨텍스트의 첫 줄에서 제목을 꺼낸다 (chat_api.build_lesson_context의 형식)."""
    if not lesson_context:
        return None
    match = _TITLE_LINE.fullmatch(lesson_context.split("\n", 1)[0].strip())
    return match.group(1) if match else None


# --- C: 규칙 ---

# 원래 질문의 최고 점수가 이보다 낮으면 레슨 제목을 붙여 다시 검색한다. 조정용 10문항에서
# 정답 문서를 못 찾은 질문은 0.21 이하, 찾은 질문은 0.30 이상이라 그 사이로 정했다 (2026-12-23).
DEFAULT_RESEARCH_SCORE = 0.25

_SMALL_TALK_WORD = (
    r"안녕(?:하세요|하십니까)?|반가워요?|반갑습니다|하이|헬로|hi|hello"
    r"|고마워요?|고맙습니다|감사(?:합니다|해요)?|땡큐|thanks"
    r"|이해(?:했|됐|되었)(?:어요?|습니다|다)|알겠(?:어요?|습니다|다)|알았어요?"
    r"|네|넵|응|오케이|ok|okay|좋아요?|수고(?:하세요|했어요?|하셨습니다)"
)
_SMALL_TALK = re.compile(rf"(?:(?:{_SMALL_TALK_WORD})\s*)+")
_MAX_SMALL_TALK_LENGTH = 30


def research_score() -> float:
    value = os.getenv("TUTOR_RESEARCH_SCORE")
    return float(value) if value else DEFAULT_RESEARCH_SCORE


def is_small_talk(question: str) -> bool:
    """메시지 전체가 인사·감사·이해했다는 말로만 되어 있는가.

    일부만 맞으면 검색한다. "안녕하세요, useState가 뭐예요?"를 인사로 보면 안 된다.
    """
    text = re.sub(r"[^\w\s]|[ㄱ-ㅎㅏ-ㅣ]", " ", question.lower())
    text = " ".join(text.split())
    return 0 < len(text) <= _MAX_SMALL_TALK_LENGTH and bool(_SMALL_TALK.fullmatch(text))


# --- D: LLM ---

REWRITE_MAX_TOKENS = 1024   # 추론 토큰도 포함된다
REWRITE_EFFORT = "low"      # 답변보다 단순한 일이고, 첫 글자가 그만큼 늦어지므로 낮춘다
REWRITE_TIMEOUT_SECONDS = 10  # 넘으면 원래 질문으로 검색한다
REWRITE_HISTORY_MESSAGES = 4
REWRITE_MESSAGE_CHARS = 800

REWRITE_PROMPT = """당신은 React 학습 튜터의 검색 담당입니다. 학습자의 마지막 메시지에 답하기 위해 React 공식 문서를 검색해야 하는지와, 검색한다면 어떤 검색어를 쓸지 정하세요. 질문에 직접 답하지 마세요.

needs_search
- React 내용을 묻거나 설명해 달라는 메시지면 true입니다.
- 인사나 감사처럼 React 내용을 묻지 않는 메시지, 또는 최근 대화에 있는 내용만으로 충분히 답할 수 있는 메시지면 false입니다.
- 판단이 애매하면 true로 하세요.

query
- 이 검색어만 읽어도 무엇을 찾는지 알 수 있게 한국어 한 문장으로 쓰세요.
- "그거", "이 개념"처럼 가리키는 말은 최근 대화나 현재 레슨에 나온 실제 이름으로 바꾸세요. 최근 대화가 있으면 최근 대화를, 없으면 현재 레슨을 먼저 봅니다.
- 마지막 메시지가 최근 대화나 레슨과 상관없는 새 질문이면 그 질문의 내용만 쓰세요.
- API 이름은 그대로 쓰고, 학습자가 묻지 않은 내용은 더하지 마세요.
- needs_search가 false면 빈 문자열로 두세요.

다른 설명 없이 JSON 하나만 출력하세요.
{"needs_search": true, "query": "검색어"}"""

_rewrite_llm = None


def _get_rewrite_llm():
    """검색어 수정용 LLM. 답변과 같은 모델을 쓴다."""
    global _rewrite_llm
    if _rewrite_llm is None:
        _rewrite_llm = llm.create_chat_model(
            max_tokens=REWRITE_MAX_TOKENS, max_retries=0,
            effort=REWRITE_EFFORT, timeout=REWRITE_TIMEOUT_SECONDS)
    return _rewrite_llm


def _shorten(text: str) -> str:
    return text if len(text) <= REWRITE_MESSAGE_CHARS else text[:REWRITE_MESSAGE_CHARS] + "…"


def rewrite_input(question: str, history: Sequence[ChatTurn], title: Optional[str]) -> str:
    turns = [f"{'학습자' if t.role == 'user' else '튜터'}: {_shorten(t.content)}"
             for t in list(history)[-REWRITE_HISTORY_MESSAGES:]]
    return "\n\n".join([f"[현재 레슨]\n{title or '(없음)'}",
                        "[최근 대화]\n" + ("\n".join(turns) or "(없음)"),
                        f"[마지막 메시지]\n{_shorten(question)}"])


def parse_rewrite(content: str) -> Dict:
    """LLM 출력에서 {needs_search, query}를 꺼낸다. 형식이 잘못되면 ValueError."""
    match = re.search(r"\{.*\}", content or "", re.DOTALL)
    if not match:
        raise ValueError("JSON이 없습니다.")
    data = json.loads(match.group(0))
    needs_search, query = data.get("needs_search"), data.get("query")
    if not isinstance(needs_search, bool):
        raise ValueError("needs_search가 true/false가 아닙니다.")
    query = query.strip() if isinstance(query, str) else ""
    if needs_search and not query:
        raise ValueError("검색어가 비어 있습니다.")
    return {"needs_search": needs_search, "search_query": query if needs_search else ""}


def rewrite_with_llm(question: str, history: Sequence[ChatTurn], title: Optional[str]) -> Dict:
    """LLM으로 검색 필요 여부와 검색어를 정한다. 실패하면 원래 질문으로 검색하게 한다."""
    from langchain_core.messages import HumanMessage, SystemMessage

    try:
        response = _get_rewrite_llm().invoke([
            SystemMessage(content=REWRITE_PROMPT),
            HumanMessage(content=rewrite_input(question, history, title))])
        return {**parse_rewrite(response.content), "rewrite_failed": False}
    except Exception as e:
        print(f"  > [Tutor] 검색어 수정 실패, 원래 질문으로 검색: {type(e).__name__}: {e}")
        return {"needs_search": True, "search_query": question, "rewrite_failed": True}
