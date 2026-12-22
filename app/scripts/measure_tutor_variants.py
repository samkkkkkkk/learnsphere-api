# app/scripts/measure_tutor_variants.py
"""튜터 컨텍스트 방식(A~D)을 같은 조건으로 잰다.

    # 후속 질문 30문항을 문항마다 3번 실행한다 (LLM API를 실제로 호출한다)
    #   방식은 코드와 설정이 정한다. --variant는 결과에 붙일 이름표다.
    uv run python -m app.scripts.measure_tutor_variants run --variant A --gold-reviewed
    # 기존 30문항의 정답 문서 포함률 (검색만, LLM 호출 없음). B 채택 조건에 쓴다.
    uv run python -m app.scripts.measure_tutor_variants retrieval --variant A
    # 방식별 집계
    uv run python -m app.scripts.measure_tutor_variants report

측정 모델은 계획 문서 5.2절대로 .env의 LLM_* 설정을 따른다(Gemini 3.1 Flash-Lite).
결과는 방식마다 evaluations/rag/variants_v1/<방식>.jsonl에 한 줄씩 쌓이고, 다시 실행하면
성공한 (문항, 회차)는 건너뛴다. 계획과 선택 기준은 docs/TUTOR_CONTEXT_REVIEW.md 7·10장.
"""
import argparse
import asyncio
import json
import statistics
import time
from typing import AsyncIterator, Dict, List, Optional

from app.core import database, llm, tracing
from app.scripts.compare_embeddings import ROOT
from app.scripts.compare_models import append_jsonl, classify_error, git_commit, read_jsonl

RAG_DIR = ROOT / "evaluations" / "rag"
FOLLOWUP_PATH = RAG_DIR / "dataset_followup_v1.jsonl"
EXISTING_PATH = RAG_DIR / "dataset_v1.jsonl"
OUT_DIR = RAG_DIR / "variants_v1"
RESULT_PATH = RAG_DIR / "results" / "variants_v1.json"

RUNS = 3
DEFAULT_INTERVAL_SECONDS = 5  # Gemini 3.1 Flash-Lite 무료 분당 15건. D는 호출이 2번이라 늘린다.
REQUEST_TIMEOUT_SECONDS = 180
MAX_CONSECUTIVE_ERRORS = 3
# 안정성 지표: Groq 무료 한도(분당 8,000토큰)를 넘었을 요청의 비율 (10장)
FREE_TIER_LIMIT = 8000

# 100만 토큰당 달러. 실제로는 무료지만 비교를 위해 유료 단가로 환산한다 (5.2절).
PRICES = {
    "gemini-3.1-flash-lite": {"input": 0.25, "output": 1.50},
    "openai/gpt-oss-120b": {"input": 0.33, "output": 0.71},
}
# 답변을 만드는 그래프 노드. 첫 글자 시간은 이 노드의 출력만으로 잰다 (D의 검색어 수정은 제외).
ANSWER_NODE = "generate"
# C·D가 남길 수 있는 값. 노드 출력에 있으면 그대로 기록한다.
EXTRA_STATE_KEYS = ("search_query", "needs_search", "rewrite_failed", "excluded_documents",
                    "trimmed_history")


def out_path(variant: str):
    return OUT_DIR / f"{variant}.jsonl"


# --- 실행 ---

def build_state(item: Dict, db) -> Dict:
    from app.api.chat_api import build_lesson_context
    from app.crud import crud_lessons
    from app.schemas.chat import ChatTurn

    lesson_context = None
    if item.get("lesson"):
        detail = crud_lessons.get_lesson_detail(db, item["lesson"]["id"])
        if detail is None:
            raise SystemExit(f"{item['id']}: 레슨 {item['lesson']['id']}을 찾을 수 없습니다.")
        lesson_context = build_lesson_context(detail)
    return {"question": item["question"], "lesson_context": lesson_context,
            "history": [ChatTurn(**turn) for turn in item.get("history") or []]}


def usage_of(message) -> Dict[str, int]:
    """한 번의 LLM 호출 사용량. Gemini는 추론 토큰을 출력에 넣지 않고 합계에만 넣는다."""
    usage = getattr(message, "usage_metadata", None) or {}
    input_tokens, output_tokens = usage.get("input_tokens") or 0, usage.get("output_tokens") or 0
    total = usage.get("total_tokens") or input_tokens + output_tokens
    return {"input": input_tokens, "output": output_tokens,
            "hidden": max(0, total - input_tokens - output_tokens)}


async def collect(events: AsyncIterator[Dict], started: float) -> Dict:
    """그래프 이벤트에서 답변, 첫 글자 시간, 검색 결과, LLM 사용량을 모은다."""
    answer, first_token_ms, retrieved, extra, history = [], None, [], {}, None
    calls = []
    async for event in events:
        kind, node = event.get("event"), (event.get("metadata") or {}).get("langgraph_node")
        data = event.get("data") or {}
        if kind == "on_chat_model_stream" and node == ANSWER_NODE:
            content = getattr(data.get("chunk"), "content", "") or ""
            if content:
                if first_token_ms is None:
                    first_token_ms = round((time.perf_counter() - started) * 1000)
                answer.append(content)
        elif kind == "on_chat_model_end":
            calls.append({"node": node, **usage_of(data.get("output"))})
        elif kind == "on_chain_end" and node and event.get("name") == node:
            output = data.get("output")
            if isinstance(output, dict):
                if "retrieved" in output:
                    retrieved = output["retrieved"] or []
                if "history" in output:  # B의 budget 노드가 줄인 이전 대화
                    history = output["history"]
                extra.update({k: output[k] for k in EXTRA_STATE_KEYS if k in output})
    return {"answer": "".join(answer), "first_token_ms": first_token_ms,
            "retrieved": retrieved, "history": history, "extra": extra, "calls": calls}


async def run_one(item: Dict, state: Dict, variant: str, run: int, commit: Optional[str]) -> Dict:
    from app.agents import tutor_agent

    config = tracing.run_config("tutor-variant", metadata={
        "variant": variant, "item": item["id"], "run": str(run), "commit": commit or ""})
    started = time.perf_counter()
    events = tutor_agent._get_graph().astream_events(dict(state), config=config, version="v2")
    got = await collect(events, started)
    sent = {**state, "retrieved": got["retrieved"]}
    if got["history"] is not None:
        sent["history"] = got["history"]
    estimate = tutor_agent.estimate_tokens(sent)
    return {
        "answer": got["answer"], "first_token_ms": got["first_token_ms"],
        "total_ms": round((time.perf_counter() - started) * 1000),
        "retrieved": [{"title": d.get("title"), "source": d.get("source"),
                       "score": round(d.get("score", 0), 4)} for d in got["retrieved"]],
        "token_estimate": estimate, "llm_calls": got["calls"], **got["extra"],
    }


def todo_items(items: List[Dict], done: set, runs: int, split: str) -> List[tuple]:
    """회차를 바깥에 둔다. 중간에 멈춰도 모든 문항이 고르게 1회차부터 채워진다."""
    return [(item, run) for run in range(1, runs + 1) for item in items
            if (split == "all" or item["split"] == split) and (item["id"], run) not in done]


def successful(variant: str) -> Dict[tuple, Dict]:
    return {(r["id"], r["run"]): r for r in read_jsonl(out_path(variant)) if not r["error"]}


async def run(args) -> None:
    if not args.gold_reviewed:
        raise SystemExit("평가 문항의 정답 문서를 사람이 확인하기 전에는 측정하지 않습니다(8장). "
                         "확인했다면 --gold-reviewed를 붙이세요.")
    from app.agents import tutor_agent
    from app.services import embedding_service

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    items = read_jsonl(FOLLOWUP_PATH)
    path = out_path(args.variant)
    todo = todo_items(items, set(successful(args.variant)), args.runs, args.split)[:args.limit]
    commit = git_commit()
    print(f"방식 {args.variant}, 모델 {llm.chat_model_name()}, 커밋 {commit}: 이번 {len(todo)}건, "
          f"간격 {args.interval}초", flush=True)

    embedding_service.warmup()
    tutor_agent._get_llm()
    db = database.SessionLocal()
    next_start, errors_in_row = 0.0, 0
    try:
        for item, run_no in todo:
            await asyncio.sleep(max(0.0, next_start - time.monotonic()))
            next_start = time.monotonic() + args.interval
            state = build_state(item, db)
            try:
                row = {**await asyncio.wait_for(run_one(item, state, args.variant, run_no, commit),
                                                REQUEST_TIMEOUT_SECONDS), "error": None}
                if not row["answer"]:
                    row["error"] = "빈 응답"
            except Exception as e:
                kind = classify_error(e.__cause__ or e)
                if kind == "daily_limit":
                    print(f"{item['id']} {run_no}회차에서 하루 한도에 걸려 멈춥니다. 내일 같은 명령으로 이어서 실행하세요.",
                          flush=True)
                    break
                row = {"error": f"{kind}: {tracing._ORG_ID.sub('org_***', str(e))[:500]}"}
            append_jsonl(path, {
                "id": item["id"], "run": run_no, "variant": args.variant, "split": item["split"],
                "category": item["category"], "model": llm.chat_model_name(),
                "reasoning_effort": llm.reasoning_effort(), "commit": commit, **row,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            })
            calls = row.get("llm_calls") or []
            print(f"{item['id']} {run_no}회차 추정 {(row.get('token_estimate') or {}).get('total')} "
                  f"입력 {sum(c['input'] for c in calls)} 문서 {len(row.get('retrieved') or [])}개 "
                  f"첫글자 {row.get('first_token_ms')}ms {row['error'] or ''}", flush=True)
            errors_in_row = errors_in_row + 1 if row["error"] else 0
            if errors_in_row >= MAX_CONSECUTIVE_ERRORS:
                print(f"{MAX_CONSECUTIVE_ERRORS}번 연속 실패해 멈춥니다. 설정과 키를 확인하세요.", flush=True)
                break
    finally:
        db.close()
        if tracing._client is not None:
            tracing._client.flush()


# --- 기존 30문항 검색 (LLM 없음) ---

def retrieval(args) -> None:
    """B 채택 조건 1: 기존 30문항의 정답 문서 포함률이 유지되는가."""
    from app.agents import tutor_agent
    from app.services import embedding_service

    embedding_service.warmup()
    rows = []
    for item in read_jsonl(EXISTING_PATH):
        state = {"question": item["question"], "history": [], "lesson_context": None}
        docs = tutor_agent.retrieve(state).get("retrieved") or []
        sources = {d["source"] for d in docs}
        rows.append({"id": item["id"], "category": item["category"], "answerable": item["answerable"],
                     "hit": bool(set(item["gold_sources"]) & sources),
                     "documents": len(docs),
                     "document_tokens": sum(llm.count_tokens(d["text"]) for d in docs)})
    answerable = [r for r in rows if r["answerable"]]
    result = {"variant": args.variant, "commit": git_commit(),
              "measured_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
              "answerable": len(answerable), "hit": sum(r["hit"] for r in answerable),
              "avg_document_tokens": round(statistics.mean(r["document_tokens"] for r in rows)),
              "rows": rows}
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / f"retrieval_existing_{args.variant}.json"
    path.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"정답 문서 포함 {result['hit']}/{result['answerable']}, "
          f"평균 문서 토큰 {result['avg_document_tokens']} → {path.relative_to(ROOT)}")


# --- 집계 ---

def score_row(row: Dict, item: Dict) -> Dict:
    """한 번의 실행을 검색 지표로 바꾼다."""
    sources = {d["source"] for d in row.get("retrieved") or []}
    searched = bool(sources)
    out = {"searched": searched}
    if item["needs_search"] and item["answerable"]:
        out["hit"] = bool(set(item["gold_sources"]) & sources)
        # 직전 답변이나 레슨에 답이 있는 문항은 검색을 건너뛰는 것도 옳은 판단이라 따로 센다 (8장)
        out["answer_in_context"] = bool(item.get("answer_in_context"))
    if not item["needs_search"]:
        out["unnecessary_search"] = searched
    return out


def cost_usd(calls: List[Dict], model: str) -> Optional[float]:
    price = PRICES.get(model)
    if not price:
        return None
    return sum((c["input"] * price["input"] + (c["output"] + c["hidden"]) * price["output"]) / 1e6
               for c in calls)


def percentile(values: List[float], q: float) -> Optional[float]:
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    return values[min(len(values) - 1, int(len(values) * q))]


def rate(hits: List[bool]) -> Optional[str]:
    return f"{sum(hits)}/{len(hits)}" if hits else None


def summarize(rows: List[Dict], items: Dict[str, Dict]) -> Dict:
    ok = [r for r in rows if not r["error"]]
    scored = [(r, score_row(r, items[r["id"]])) for r in ok]
    hits = [s["hit"] for _, s in scored if "hit" in s]
    unnecessary = [s["unnecessary_search"] for _, s in scored if "unnecessary_search" in s]
    estimates = [r["token_estimate"]["total"] for r in ok]
    inputs = [sum(c["input"] for c in r["llm_calls"]) for r in ok]
    costs = [cost_usd(r["llm_calls"], r["model"]) for r in ok]
    return {
        "runs": len(rows), "ok": len(ok), "failed": len(rows) - len(ok),
        "models": sorted({r["model"] for r in rows}),
        "hit": rate(hits),
        "hit_search_required": rate([s["hit"] for _, s in scored if "hit" in s and not s["answer_in_context"]]),
        "hit_answer_in_context": rate([s["hit"] for _, s in scored if "hit" in s and s["answer_in_context"]]),
        "hit_rate": round(sum(hits) / len(hits), 3) if hits else None,
        "unnecessary_search": rate(unnecessary),
        "avg_estimated_tokens": round(statistics.mean(estimates)) if estimates else None,
        "avg_input_tokens": round(statistics.mean(inputs)) if inputs else None,
        "over_free_limit": f"{sum(e > FREE_TIER_LIMIT for e in estimates)}/{len(estimates)}" if estimates else None,
        "avg_cost_usd_if_paid": round(statistics.mean(costs), 6) if costs and None not in costs else None,
        "first_token_ms": {"p50": percentile([r["first_token_ms"] for r in ok], 0.5),
                           "p90": percentile([r["first_token_ms"] for r in ok], 0.9)},
    }


def report(_) -> None:
    items = {r["id"]: r for r in read_jsonl(FOLLOWUP_PATH)}
    variants = sorted(p.stem for p in OUT_DIR.glob("*.jsonl")) if OUT_DIR.exists() else []
    if not variants:
        raise SystemExit("아직 측정 결과가 없습니다.")
    result = {}
    for variant in variants:
        rows = read_jsonl(out_path(variant))
        groups = {}
        for field in ("split", "category"):
            for value in sorted({r[field] for r in rows}):
                groups[f"{field}={value}"] = summarize([r for r in rows if r[field] == value], items)
        result[variant] = {"overall": summarize(rows, items), "groups": groups}
        if len(result[variant]["overall"]["models"]) > 1:
            print(f"⚠️ {variant}: 모델이 섞여 있습니다 {result[variant]['overall']['models']}")
    RESULT_PATH.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({v: r["overall"] for v, r in result.items()}, ensure_ascii=False, indent=1))
    print(f"저장: {RESULT_PATH.relative_to(ROOT)}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    run_parser = sub.add_parser("run")
    run_parser.add_argument("--variant", required=True, help="결과에 붙일 이름표 (A, B, C, D)")
    run_parser.add_argument("--split", choices=("dev", "test", "all"), default="all")
    run_parser.add_argument("--runs", type=int, default=RUNS)
    run_parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_SECONDS)
    run_parser.add_argument("--limit", type=int, default=None, help="이번 실행에서 보낼 최대 건수")
    run_parser.add_argument("--gold-reviewed", action="store_true",
                            help="평가 문항의 정답 문서를 사람이 확인했음")
    retrieval_parser = sub.add_parser("retrieval")
    retrieval_parser.add_argument("--variant", required=True)
    sub.add_parser("report")
    args = parser.parse_args()
    if args.command == "run":
        asyncio.run(run(args))
    else:
        {"retrieval": retrieval, "report": report}[args.command](args)


if __name__ == "__main__":
    main()
