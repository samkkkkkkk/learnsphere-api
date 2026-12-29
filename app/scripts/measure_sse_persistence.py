# app/scripts/measure_sse_persistence.py
"""SSE 스트리밍 중 연결이 끊겼을 때 부분 답변이 저장되는 비율을 잰다.

실제 uvicorn 서버에 HTTP로 접속해 토큰을 N개 받은 뒤 소켓을 닫고, 저장된 대화 이력을
API로 다시 읽어 화면에 보였던 내용과 비교한다. 인증·LangGraph·SSE·DB 저장은 운영 코드를
그대로 타고, 외부 의존인 LLM과 Qdrant 검색만 가짜로 바꾼다.

두 방식을 같은 조건에서 비교한다.
- finally         현재 운영 코드 (chat_api.answer_stream)
- on_completion   비교용 재현: 스트림이 정상 완료된 뒤에만 저장한다.
                  과거 커밋에 있던 코드가 아니라, 이 측정을 위해 만든 대조군이다.

사용법 (운영 DB를 건드리지 않도록 전용 DB 주소를 반드시 넘긴다):
    docker run -d --rm --name sse-eval-db -e POSTGRES_PASSWORD=eval -p 127.0.0.1:55432:5432 postgres:16-alpine
    uv run python -m app.scripts.measure_sse_persistence \
        --database-url postgresql://postgres:eval@127.0.0.1:55432/postgres
    docker stop sse-eval-db
"""
import argparse
import asyncio
import json
import os
import platform
import statistics
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Iterator, List, Optional

ROOT = Path(__file__).resolve().parents[2]
RESULT_PATH = ROOT / "evaluations" / "sse" / "results.json"

MODES = ("on_completion", "finally")
TOKENS = [f"토큰{i:02d} " for i in range(40)]
ANSWER = "".join(TOKENS)
TOKEN_INTERVAL = 0.02  # 초. 40토큰이면 답변 하나에 약 0.8초

# 끊는 시점: 화면에 토큰을 몇 개 받은 뒤 닫는가
CUT_POINTS = {"first_token": 1, "middle": 20, "before_done": 39}

# 끊은 직후에는 잠깐만 확인하고, 그때 저장돼 있지 않은 대화는 모든 시도가 끝난 뒤
# 한 번 더 확인한다. 재확인은 답변 전체 생성 시간(0.8초)보다 넉넉히 뒤여야
# "늦게 저장됨"을 "저장 안 됨"으로 잘못 세지 않는다.
QUICK_CHECK = 0.3
FINAL_CHECK_AFTER = 4.0


# --- 서버 쪽: 가짜 LLM·검색을 끼운 앱 ---

def create_app():
    """uvicorn --factory 진입점. SSE_EVAL_MODE로 저장 방식을 고른다."""
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage, AIMessageChunk
    from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult

    from app.agents import tutor_agent
    from app.api import chat_api
    from app.main import app
    from app.services import qdrant_service

    class SlowFakeChatModel(BaseChatModel):
        """정해진 토큰을 일정 간격으로 흘리는 모델."""

        @property
        def _llm_type(self) -> str:
            return "slow-fake"

        def _generate(self, messages, stop=None, run_manager=None, **kwargs: Any) -> ChatResult:
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=ANSWER))])

        def _stream(self, messages, stop=None, run_manager=None, **kwargs: Any
                    ) -> Iterator[ChatGenerationChunk]:
            for token in TOKENS:
                time.sleep(TOKEN_INTERVAL)
                chunk = ChatGenerationChunk(message=AIMessageChunk(content=token))
                if run_manager:
                    run_manager.on_llm_new_token(token, chunk=chunk)
                yield chunk

    tutor_agent._llm = SlowFakeChatModel()
    qdrant_service.search_similar = lambda *args, **kwargs: []

    mode = os.environ["SSE_EVAL_MODE"]
    if mode == "on_completion":
        chat_api.answer_stream = _answer_stream_saving_on_completion
    elif mode != "finally":
        raise ValueError(f"알 수 없는 모드: {mode}")
    return app


async def _answer_stream_saving_on_completion(question, history, lesson_context,
                                              session_id, user_id, session_scope):
    """대조군: 저장 위치만 finally → 스트림 정상 완료 직후로 옮긴 것."""
    from app.agents import tutor_agent
    from app.api.chat_api import GENERATION_ERROR_MESSAGE, _sse
    from app.crud import crud_chat, crud_lessons

    chunks, sources = [], []
    try:
        async for event in tutor_agent.astream_tutor(question, history, lesson_context):
            if event["type"] == "token":
                chunks.append(event["content"])
                yield _sse(event)
            elif event["type"] == "sources":
                with session_scope() as fresh_db:
                    sources = crud_lessons.resolve_source_lessons(fresh_db, event["sources"])
                yield _sse({"type": "done", "sources": sources})
    except tutor_agent.TutorError:
        yield _sse({"type": "error", "detail": GENERATION_ERROR_MESSAGE})
        return

    with session_scope() as fresh_db:
        stored = crud_chat.get_owned_session(fresh_db, session_id, user_id)
        if stored is not None:
            crud_chat.add_message(fresh_db, stored, "assistant", "".join(chunks), sources)


# --- 클라이언트 쪽 ---

async def saved_answers(client, session_id: int) -> List[str]:
    messages = (await client.get(
        f"/api/v1/chat/sessions/{session_id}/messages")).raise_for_status().json()
    return [m["content"] for m in messages if m["role"] == "assistant"]


async def run_trial(client, cut_point: str, stop_after: Optional[int]) -> dict:
    """대화 하나를 만들어 토큰을 stop_after개 받고 끊는다. None이면 끝까지 받는다(정상 완료)."""
    session_id = (await client.post("/api/v1/chat/sessions", json={})).raise_for_status().json()["id"]

    received: List[str] = []
    async with client.stream("POST", f"/api/v1/chat/sessions/{session_id}/stream",
                             json={"message": "측정용 질문"}) as response:
        response.raise_for_status()
        async for line in response.aiter_lines():
            if not line.startswith("data: "):
                continue
            event = json.loads(line[len("data: "):])
            if event["type"] == "token":
                received.append(event["content"])
                if len(received) == stop_after:
                    break  # with 블록을 나가면서 소켓이 닫힌다
            elif event["type"] == "error":
                raise RuntimeError(f"스트림 오류: {event}")

    closed_at = time.perf_counter()
    saved_within_ms = None
    while time.perf_counter() - closed_at < QUICK_CHECK:
        if await saved_answers(client, session_id):
            saved_within_ms = round((time.perf_counter() - closed_at) * 1000)
            break
        await asyncio.sleep(0.05)
    return {"cut_point": cut_point, "session_id": session_id, "shown": "".join(received),
            "saved_within_ms": saved_within_ms}


async def judge(client, trial: dict) -> dict:
    """마지막에 이력을 다시 읽어, 화면에 보였던 내용과 비교한다."""
    shown = trial["shown"]
    saved = await saved_answers(client, trial["session_id"])
    content = saved[0] if saved else ""
    return {
        "cut_point": trial["cut_point"],
        "shown_tokens": len(shown) // len(TOKENS[0]),
        "saved": bool(saved),
        "assistant_messages": len(saved),
        # 화면에 보였던 내용이 이력에 빠짐없이 있는가
        "shown_is_preserved": bool(saved) and content.startswith(shown),
        # 이력이 화면과 글자까지 같은가 (끊기는 사이 서버가 더 만든 토큰이 있으면 False)
        "exact_match": bool(saved) and content == shown,
        "extra_tokens_saved": (len(content) - len(shown)) // len(TOKENS[0]) if saved else None,
        "saved_within_ms": trial["saved_within_ms"],
    }


async def measure(base_url: str, trials: int, controls: int, concurrency: int) -> List[dict]:
    import httpx

    async with httpx.AsyncClient(base_url=base_url, timeout=30) as client:
        for _ in range(150):
            try:
                (await client.get("/api/health")).raise_for_status()
                break
            except httpx.TransportError:
                await asyncio.sleep(0.2)
        else:
            raise RuntimeError("서버가 뜨지 않았습니다.")

        signup = await client.post("/api/v1/auth/signup", json={
            "email": f"sse-{uuid.uuid4().hex[:12]}@example.com",
            "password": uuid.uuid4().hex, "nickname": "sse-eval"})
        client.headers["Authorization"] = f"Bearer {signup.raise_for_status().json()['access_token']}"

        gate = asyncio.Semaphore(concurrency)

        async def guarded(cut_point, stop_after):
            async with gate:
                return await run_trial(client, cut_point, stop_after)

        # 시점을 번갈아 섞어, 서버 상태가 특정 시점에만 유리하게 작용하지 않게 한다
        jobs = [(name, n) for _ in range(trials) for name, n in CUT_POINTS.items()]
        jobs += [("completed", None)] * controls
        finished = await asyncio.gather(*(guarded(*job) for job in jobs))

        await asyncio.sleep(FINAL_CHECK_AFTER)

        async def guarded_judge(trial):
            async with gate:
                return await judge(client, trial)

        return await asyncio.gather(*(guarded_judge(trial) for trial in finished))


def summarize(rows: List[dict]) -> dict:
    def stats(group):
        delays = sorted(r["saved_within_ms"] for r in group
                        if r["saved_within_ms"] is not None)
        return {
            "n": len(group),
            "saved": sum(r["saved"] for r in group),
            "shown_is_preserved": sum(r["shown_is_preserved"] for r in group),
            "exact_match": sum(r["exact_match"] for r in group),
            "duplicated": sum(r["assistant_messages"] > 1 for r in group),
            "max_extra_tokens": max((r["extra_tokens_saved"] for r in group if r["saved"]),
                                    default=None),
            "saved_within_ms_p50": statistics.median(delays) if delays else None,
            "saved_within_ms_max": delays[-1] if delays else None,
        }

    by_cut = {name: stats([r for r in rows if r["cut_point"] == name])
              for name in (*CUT_POINTS, "completed")}
    interrupted = [r for r in rows if r["cut_point"] != "completed"]
    return {"interrupted_total": stats(interrupted), "by_cut_point": by_cut}


async def run_mode(mode: str, port: int, args) -> List[dict]:
    env = {**os.environ, "DATABASE_URL": args.database_url, "SSE_EVAL_MODE": mode,
           "EMBEDDING_PRELOAD": "false", "LLM_API_KEY": "unused",
           "LANGFUSE_TRACING_ENABLED": "false",  # 가짜 LLM의 기록을 보내지 않는다
           "JWT_SECRET_KEY": "sse-eval-only-secret-0123456789abcdef",
           # 한 계정으로 질문을 연달아 보내므로 사용량 제한에 걸리지 않게 한다
           "LLM_USER_MINUTE_LIMIT": "1000000", "LLM_USER_DAILY_LIMIT": "1000000",
           "LLM_TOTAL_DAILY_LIMIT": "1000000"}
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.scripts.measure_sse_persistence:create_app",
         "--factory", "--port", str(port), "--log-level", "warning"], cwd=ROOT, env=env)
    try:
        return await measure(f"http://127.0.0.1:{port}", args.trials, args.controls,
                             args.concurrency)
    finally:
        server.terminate()
        server.wait(timeout=15)


async def run(args) -> None:
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT, check=True,
                   env={**os.environ, "DATABASE_URL": args.database_url})

    started = time.perf_counter()
    # 모드마다 서버와 사용자 계정이 따로라 서로 섞이지 않는다
    results = await asyncio.gather(*(
        run_mode(mode, args.port + i, args) for i, mode in enumerate(MODES)))

    commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT,
                            capture_output=True, text=True).stdout.strip()
    report = {
        "measured_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "commit": commit,
        "environment": f"{platform.system()} {platform.machine()}, Python {platform.python_version()}",
        "conditions": {"trials_per_cut_point": args.trials, "controls": args.controls,
                       "concurrency": args.concurrency, "answer_tokens": len(TOKENS),
                       "token_interval_ms": TOKEN_INTERVAL * 1000, "cut_points": CUT_POINTS,
                       "final_check_after_s": FINAL_CHECK_AFTER,
                       "faked": ["LLM", "Qdrant search"]},
        "elapsed_s": round(time.perf_counter() - started, 1),
        "summary": {mode: summarize(rows) for mode, rows in zip(MODES, results)},
        "trials": dict(zip(MODES, results)),
    }
    RESULT_PATH.parent.mkdir(parents=True, exist_ok=True)
    RESULT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")

    for mode, summary in report["summary"].items():
        print(f"\n[{mode}]")
        for name, s in {"interrupted_total": summary["interrupted_total"],
                        **summary["by_cut_point"]}.items():
            print(f"  {name:18} 저장 {s['saved']}/{s['n']}  화면내용 보존 {s['shown_is_preserved']}/{s['n']}"
                  f"  완전일치 {s['exact_match']}/{s['n']}  중복 {s['duplicated']}"
                  f"  추가토큰 최대 {s['max_extra_tokens']}  저장까지 p50/최대 "
                  f"{s['saved_within_ms_p50']}/{s['saved_within_ms_max']}ms")
    print(f"\n{report['elapsed_s']}초 → {RESULT_PATH.relative_to(ROOT)}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database-url", required=True,
                        help="측정 전용 DB. 운영 DB를 넘기지 않는다 (대화 이력이 쌓인다)")
    parser.add_argument("--trials", type=int, default=100, help="끊는 시점마다 반복 횟수")
    parser.add_argument("--controls", type=int, default=30, help="끝까지 받는 정상 완료 횟수")
    parser.add_argument("--concurrency", type=int, default=8,
                        help="모드당 동시 연결 수. SQLAlchemy 기본 풀(15)을 넘기지 않게 둔다")
    parser.add_argument("--port", type=int, default=8801)
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
