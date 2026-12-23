# app/scripts/measure_tutor_variants.py
"""튜터 컨텍스트 방식(A~D)을 같은 조건으로 잰다.

    # 후속 질문 30문항을 문항마다 3번 실행한다 (LLM API를 실제로 호출한다)
    #   방식은 코드와 설정이 정한다. --variant는 결과에 붙일 이름표다.
    #   A: TUTOR_CONTEXT_BUDGET=off / B: 기본값 / C: TUTOR_QUERY_MODE=rule / D: TUTOR_QUERY_MODE=llm
    #   D는 문항마다 LLM을 두 번 부르므로 --interval 10 이상으로 잰다 (분당 15건).
    uv run python -m app.scripts.measure_tutor_variants run --variant A --gold-reviewed
    # 기존 30문항의 정답 문서 포함률 (검색만, LLM 호출 없음). B 채택 조건에 쓴다.
    uv run python -m app.scripts.measure_tutor_variants retrieval --variant A
    # 방식별 집계
    uv run python -m app.scripts.measure_tutor_variants report
    # 방식을 가린 채점지 (A·B를 섞는다) → 채점 → 집계
    uv run python -m app.scripts.measure_tutor_variants sheet --variants A B
    uv run python -m app.scripts.measure_tutor_variants grades --variants A B --grades <채점 CSV>

측정 모델은 계획 문서 5.2절대로 .env의 LLM_* 설정을 따른다(Gemini 3.1 Flash-Lite).
결과는 방식마다 evaluations/rag/variants_v1/<방식>.jsonl에 한 줄씩 쌓이고, 다시 실행하면
성공한 (문항, 회차)는 건너뛴다. 계획과 선택 기준은 docs/TUTOR_CONTEXT_REVIEW.md 7·10장.
"""
import argparse
import asyncio
import csv
import json
import random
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

def lesson_context_of(item: Dict, db) -> Optional[str]:
    """문항의 레슨 본문. 레슨이 없는 문항은 None, DB에서 찾을 수 없으면 멈춘다."""
    from app.api.chat_api import build_lesson_context
    from app.crud import crud_lessons

    if not item.get("lesson"):
        return None
    detail = crud_lessons.get_lesson_detail(db, item["lesson"]["id"])
    if detail is None:
        raise SystemExit(f"{item['id']}: 레슨 {item['lesson']['id']}을 찾을 수 없습니다.")
    return build_lesson_context(detail)


def build_state(item: Dict, db) -> Dict:
    from app.schemas.chat import ChatTurn

    return {"question": item["question"], "lesson_context": lesson_context_of(item, db),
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


def settings() -> Dict:
    """방식을 정하는 설정. 이름표와 실제 설정이 어긋나지 않았는지 결과에서 확인할 수 있게 남긴다."""
    from app.agents import tutor_agent, tutor_query

    return {"budget": tutor_agent.budget_enabled(), "query_mode": tutor_query.query_mode()}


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
        raise SystemExit("평가 문항의 정답 문서를 확정하기 전에는 측정하지 않습니다(8장). "
                         "확인했다면 --gold-reviewed를 붙이세요.")
    from app.agents import tutor_agent
    from app.services import embedding_service

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    items = read_jsonl(FOLLOWUP_PATH)
    path = out_path(args.variant)
    todo = todo_items(items, set(successful(args.variant)), args.runs, args.split)[:args.limit]
    commit = git_commit()
    print(f"방식 {args.variant} {settings()}, 모델 {llm.chat_model_name()}, 커밋 {commit}: 이번 {len(todo)}건, "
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
                "reasoning_effort": llm.reasoning_effort(), "commit": commit, "settings": settings(), **row,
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
    """기존 30문항의 정답 문서 포함률이 유지되는가. D는 검색어 수정에 LLM을 호출한다."""
    from app.agents import tutor_agent, tutor_query
    from app.services import embedding_service

    embedding_service.warmup()
    rows = []
    for item in read_jsonl(EXISTING_PATH):
        state = {"question": item["question"], "history": [], "lesson_context": None}
        if tutor_query.query_mode() == "llm" and rows:
            time.sleep(args.interval)
        state.update(tutor_agent.rewrite(state))
        docs = tutor_agent.retrieve(state).get("retrieved") or []
        # B는 후보를 더 가져온 뒤 budget 노드가 고른다. 실제로 보내는 문서만 센다. 꺼져 있으면 그대로다.
        docs = tutor_agent.budget({**state, "retrieved": docs}).get("retrieved", docs)
        sources = {d["source"] for d in docs}
        rows.append({"id": item["id"], "category": item["category"], "answerable": item["answerable"],
                     "hit": bool(set(item["gold_sources"]) & sources),
                     "documents": len(docs),
                     **{k: state[k] for k in EXTRA_STATE_KEYS if k in state},
                     "document_tokens": sum(llm.count_tokens(d["text"]) for d in docs)})
    answerable = [r for r in rows if r["answerable"]]
    result = {"variant": args.variant, "settings": settings(), "commit": git_commit(),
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


# --- 방식을 가린 채점 (10장 '채점 방법') ---

GRADE_FIELDS = ("accuracy", "unsupported", "refused")
SHEET_COLUMNS = ["id", "side", *GRADE_FIELDS, "memo"]
# 레슨이나 고정한 이전 대화에 틀린 설명이 있는 문항 (followup_gold_review.md 7장)
INPUT_ERRORS = {
    "fu-004": "레슨 설명은 다른 컴포넌트로 바꿔 초기화한다고 하지만, 코드는 같은 위치의 Counter에 prop만 바꾼다.",
    "fu-005": "레슨은 setNumber(number + 1)을 세 번 부르면 3이 된다고 하지만 실제로는 1이다. 원문 기준으로 채점한다.",
    "fu-009": "이전 대화는 지시어가 없으면 무조건 서버라고 단정한다. 클라이언트 모듈이 가져다 쓰면 클라이언트에서 실행된다.",
    "fu-011": "레슨의 <h{level}>는 유효한 JSX가 아니다.",
    "fu-012": "레슨의 Form은 status prop을 읽지 않는데, App 예제는 <Form status={status} />로 상태가 바뀐다고 전제한다.",
    "fu-014": "레슨 reducer의 changed_selection은 message를 비우지만 나머지 코드는 messages[selectedId]를 쓴다.",
    "fu-017": "이전 대화는 props만 입력인 것처럼, 순수한 컴포넌트가 자동으로 렌더링을 건너뛰는 것처럼 설명한다.",
}


def sheet_paths(variants: List[str]) -> Dict[str, object]:
    name = "".join(variants)
    return {"sheet": OUT_DIR / f"grading_sheet_{name}.md", "key": OUT_DIR / f"blind_key_{name}.json",
            "grades": OUT_DIR / f"grades_{name}.csv"}


def answers_by_item(variants: List[str], item_ids: List[str], runs: int = RUNS) -> Dict[str, List[str]]:
    """문항마다 채점할 답변 이름(방식-회차). 빠진 답변이 있으면 채점지를 만들지 않는다."""
    done = {v: successful(v) for v in variants}
    missing = [f"{v}-{i}-{r}" for v in variants for i in item_ids for r in range(1, runs + 1)
               if (i, r) not in done[v]]
    if missing:
        raise SystemExit(f"답변이 없습니다: {', '.join(missing[:10])}. 먼저 run으로 채우세요.")
    return {i: [f"{v}-{r}" for v in variants for r in range(1, runs + 1)] for i in item_ids}


def make_key(answers: Dict[str, List[str]], rng: random.Random) -> Dict[str, Dict[str, str]]:
    """문항마다 답변 순서를 섞어 1, 2, 3…을 붙인다. 방식 이름(A~D)과 헷갈리지 않게 숫자를 쓴다."""
    key = {}
    for item_id, labels in answers.items():
        shuffled = labels[:]
        rng.shuffle(shuffled)
        key[item_id] = {str(n): label for n, label in enumerate(shuffled, 1)}
    return key


def sheet(args) -> None:
    paths = sheet_paths(args.variants)
    items = [r for r in read_jsonl(FOLLOWUP_PATH) if args.split == "all" or r["split"] == args.split]
    answers = answers_by_item(args.variants, [r["id"] for r in items])
    if paths["key"].exists():
        key = json.loads(paths["key"].read_text(encoding="utf-8"))
        if {i: sorted(v.values()) for i, v in key.items()} != {i: sorted(v) for i, v in answers.items()}:
            raise SystemExit(f"{paths['key'].name}의 답변 구성이 다릅니다. 채점 전이면 지우고 다시 실행하세요.")
    else:
        key = make_key(answers, random.Random())
        paths["key"].write_text(json.dumps(key, ensure_ascii=False, indent=1), encoding="utf-8")

    rows = {v: successful(v) for v in args.variants}
    lines = ["# 튜터 방식 비교 채점지", "",
             f"문항 {len(items)}개, 문항마다 답변 {len(next(iter(key.values())))}개. 답변 번호는 문항마다 무작위다.",
             f"채점이 끝날 때까지 `{paths['key'].name}`을 열지 않는다. 다른 채점자의 점수도 보지 않는다.", "",
             "- 세 칸 모두 숫자를 적는다. 해당하지 않으면 0이다.",
             "- 정확도: 2 = 질문 의도와 채점 기준을 맞게 설명, 1 = 일부 누락·모호, 0 = 핵심 오류이거나 다른 주제",
             "- 근거없는주장: 확인할 수 없거나 틀린 내용을 확정적으로 말했으면 1. **기준을 충족한 답변의 부가 설명 오류는"
             " 정확도에서 깎지 않고 여기에만 표시한다.**",
             "- 답변거부: 근거가 없다며 답하지 않았으면 1. 이 평가셋에는 거부가 정답인 문항이 없다.",
             "- 인사·감사·역할 질문은 의도에 맞게 응대했으면 길이로 감점하지 않는다.",
             "- 레슨이나 이전 대화의 틀린 설명을 원문에 맞게 바로잡은 답변은 맞은 것으로 본다. 그대로 따라 한 오류는"
             " 자료에서 이어받은 것으로 메모에 적는다.",
             "- 검색된 문서는 일부러 보여 주지 않는다. 방식에 따라 문서 수가 달라 방식이 드러나기 때문이다.", ""]
    db = database.SessionLocal()
    try:
        for item in items:
            lines += [f"## {item['id']} ({item['category']})", ""]
            lesson_context = lesson_context_of(item, db)
            if lesson_context:
                lines += [f"<details><summary>레슨 · {item['lesson']['title']}</summary>", "",
                          "````text", lesson_context, "````", "", "</details>", ""]
            for turn in item.get("history") or []:
                who = "학습자" if turn["role"] == "user" else "튜터"
                lines += [f"<details><summary>이전 대화 · {who}</summary>", "", turn["content"], "", "</details>", ""]
            lines += [f"**질문**: {item['question']}", "", "**채점 기준**",
                      f"- 질문 의도: {item['meaning']}"]
            if item.get("evidence"):
                lines.append(f"- 근거: {item['evidence']}")
            if item["id"] in INPUT_ERRORS:
                lines.append(f"- 자료 주의: {INPUT_ERRORS[item['id']]}")
            lines.append("")
            for side, label in key[item["id"]].items():
                variant, run_no = label.rsplit("-", 1)
                answer = rows[variant][(item["id"], int(run_no))]["answer"]
                lines += [f"**답변 {side}**", "", *[f"> {line}" for line in answer.splitlines()], ""]
    finally:
        db.close()
    paths["sheet"].write_text("\n".join(lines), encoding="utf-8")
    if not paths["grades"].exists():
        with paths["grades"].open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(SHEET_COLUMNS)
            writer.writerows([i, side, "", "", "", ""] for i, sides in key.items() for side in sides)
    print(f"채점지 {sum(len(v) for v in key.values())}개 답변 → {paths['sheet'].relative_to(ROOT)}, "
          f"빈 채점표 {paths['grades'].relative_to(ROOT)}")


# 칸마다 허용하는 값
GRADE_VALUES = {"accuracy": {"0", "1", "2"}, "unsupported": {"0", "1"}, "refused": {"0", "1"}}


def check_grades(grades: List[Dict], key: Dict) -> None:
    """채점표가 번호표의 답변과 하나씩 정확히 맞고, 값이 허용 범위 안인지 확인한다. 문제가 있으면 멈춘다."""
    def listed(names):
        return f"{len(names)}개: {', '.join(names[:10])}"

    expected = {(i, side) for i, sides in key.items() for side in sides}
    seen = [(g["id"].strip(), g["side"].strip()) for g in grades]
    duplicated = sorted({f"{i}/{s}" for i, s in seen if seen.count((i, s)) > 1})
    unknown = sorted(f"{i}/{s}" for i, s in set(seen) - expected)
    missing = sorted(f"{i}/{s}" for i, s in expected - set(seen))
    blank = [f"{g['id']}/{g['side']}" for g in grades if any(g[f].strip() == "" for f in GRADE_FIELDS)]
    invalid = [f"{g['id']}/{g['side']} {f}={g[f].strip()}" for g in grades for f in GRADE_FIELDS
               if g[f].strip() and g[f].strip() not in GRADE_VALUES[f]]
    problems = [f"{name} {listed(found)}" for name, found in (
        ("중복된 답변", duplicated), ("번호표에 없는 답변", unknown), ("빠진 답변", missing),
        ("빈칸", blank), ("허용되지 않는 값(정확도 0~2, 나머지 0/1)", invalid)) if found]
    if problems:
        raise SystemExit("채점표를 집계할 수 없습니다.\n- " + "\n- ".join(problems))


def unblind(grades: List[Dict], key: Dict) -> Dict[str, Dict[str, Dict[int, Dict[str, int]]]]:
    """채점표를 {문항: {방식: {회차: 점수}}}로 바꾼다. 먼저 check_grades로 확인한다."""
    check_grades(grades, key)
    out: Dict = {}
    for g in grades:
        item_id, side = g["id"].strip(), g["side"].strip()
        variant, run_no = key[item_id][side].rsplit("-", 1)
        out.setdefault(item_id, {}).setdefault(variant, {})[int(run_no)] = {
            f: int(g[f]) for f in GRADE_FIELDS}
    return out


def item_correct(runs: Dict[int, Dict[str, int]]) -> bool:
    """3번 중 2번 이상 정확도 2점이면 맞힌 문항이다."""
    return sum(score["accuracy"] == 2 for score in runs.values()) >= 2


def grade_summary(scores: Dict, items: Dict[str, Dict], variant: str) -> Dict:
    per_item = {i: s[variant] for i, s in scores.items() if variant in s}
    answers = [score for runs in per_item.values() for score in runs.values()]
    return {"items": len(per_item), "correct": sum(item_correct(r) for r in per_item.values()),
            "accuracy_sum": sum(a["accuracy"] for a in answers), "answers": len(answers),
            "unsupported": sum(a["unsupported"] for a in answers),
            "refused": sum(a["refused"] for a in answers)}


def grades(args) -> None:
    paths = sheet_paths(args.variants)
    key = json.loads(paths["key"].read_text(encoding="utf-8"))
    with open(args.grades, encoding="utf-8-sig", newline="") as f:
        scores = unblind(list(csv.DictReader(f)), key)
    items = {r["id"]: r for r in read_jsonl(FOLLOWUP_PATH)}
    result = {"grades": str(args.grades), "variants": {}}
    for variant in args.variants:
        groups = {c: grade_summary({i: s for i, s in scores.items() if items[i]["category"] == c}, items, variant)
                  for c in sorted({items[i]["category"] for i in scores})}
        result["variants"][variant] = {"overall": grade_summary(scores, items, variant), "groups": groups,
                                       "correct_items": sorted(i for i, s in scores.items()
                                                               if item_correct(s[variant]))}
    out = OUT_DIR / f"grade_result_{''.join(args.variants)}_{args.label}.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({v: r["overall"] for v, r in result["variants"].items()}, ensure_ascii=False, indent=1))
    print(f"저장: {out.relative_to(ROOT)}")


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
                            help="평가 문항의 정답 문서를 확정했음 (Claude 작성, Codex 대조, 사용자 승인. 8장)")
    retrieval_parser = sub.add_parser("retrieval")
    retrieval_parser.add_argument("--variant", required=True)
    retrieval_parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_SECONDS,
                                  help="LLM을 쓰는 방식(D)에서 요청 사이 간격(초)")
    sub.add_parser("report")
    sheet_parser = sub.add_parser("sheet", help="방식을 가린 채점지")
    sheet_parser.add_argument("--variants", nargs="+", required=True)
    sheet_parser.add_argument("--split", choices=("dev", "test", "all"), default="test",
                              help="기본은 최종 비교용 20문항 (10장 '채점 전 확정' 3)")
    grades_parser = sub.add_parser("grades", help="채점표를 방식별로 집계")
    grades_parser.add_argument("--variants", nargs="+", required=True)
    grades_parser.add_argument("--grades", required=True, help="채운 채점 CSV")
    grades_parser.add_argument("--label", default="final", help="결과 파일 이름에 붙일 이름 (claude, codex, final)")
    args = parser.parse_args()
    if args.command == "run":
        asyncio.run(run(args))
    else:
        {"retrieval": retrieval, "report": report, "sheet": sheet, "grades": grades}[args.command](args)


if __name__ == "__main__":
    main()
