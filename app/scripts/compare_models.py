# app/scripts/compare_models.py
"""측정 모델 확인: 같은 입력으로 Groq(기준)와 후보 모델의 튜터 답변을 비교한다.

    # 1) 문항마다 검색을 한 번만 하고 보낼 메시지를 저장한다 (LLM 호출 없음)
    uv run python -m app.scripts.compare_models prepare
    # 2) 답변을 만든다. 중단해도 성공한 문항은 건너뛴다.
    #    Groq 무료는 하루 토큰 한도가 있어 평가셋을 나눠 실행한다. 한도에 걸리면 멈춘다.
    uv run python -m app.scripts.compare_models generate --label groq --dataset followup
    uv run python -m app.scripts.compare_models generate --label groq --dataset existing
    #    Groq는 .env의 LLM_* 설정을, Luna와 Gemini는 아래 키를 쓴다 (.env를 바꿀 필요 없음)
    #    OPENAI_API_KEY, GEMINI_API_KEY (모델 이름은 GEMINI_MODEL로 바꿀 수 있다)
    uv run python -m app.scripts.compare_models generate --label luna
    uv run python -m app.scripts.compare_models generate --label gemini
    uv run python -m app.scripts.compare_models generate --label gemini35
    # 3) 모델을 가린 채점지를 만든다 → grading_sheet.md, grades.csv
    uv run python -m app.scripts.compare_models sheet
    # 4) 사람이 grades.csv를 채운 뒤 집계한다
    uv run python -m app.scripts.compare_models report

계획과 선택 조건은 docs/TUTOR_CONTEXT_REVIEW.md 7.1절에 있다.
"""
import argparse
import asyncio
import csv
import json
import os
import random
import statistics
import subprocess
import time
from pathlib import Path
from typing import Dict, List, Optional

from app.core import database, llm, tracing
from app.scripts.compare_embeddings import ROOT

RAG_DIR = ROOT / "evaluations" / "rag"
OUT_DIR = RAG_DIR / "model_compare_v1"
INPUTS_PATH = OUT_DIR / "inputs.jsonl"
SHEET_PATH = OUT_DIR / "grading_sheet.md"
GRADES_PATH = OUT_DIR / "grades.csv"
# 채점이 끝날 때까지 열지 않는다. X·Y·Z가 어느 모델인지 적혀 있다.
KEY_PATH = OUT_DIR / "blind_key.json"
RESULT_PATH = RAG_DIR / "results" / "model_compare_v1.json"
FACTS_PATH = RAG_DIR / "reference_facts_draft.json"

DATASETS = {"existing": "dataset_v1.jsonl", "followup": "dataset_followup_v1.jsonl"}
# Groq(기준)와 비교해 측정 모델을 정한다. 판단 규칙은 계획 문서 7.1절.
LABELS = ("groq", "luna", "gemini", "gemini35")

# Groq 이외 모델의 접속 정보. 실행할 때만 이 프로세스의 LLM_* 설정을 바꾼다.
PROVIDERS = {
    "luna": {"base_url": "https://api.openai.com/v1", "model": "gpt-6-luna",
             "key_env": "OPENAI_API_KEY"},
    "gemini": {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
               "model": os.getenv("GEMINI_MODEL") or "gemini-3.1-flash-lite",
               "key_env": "GEMINI_API_KEY"},
    "gemini35": {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
                 "model": "gemini-3.5-flash-lite", "key_env": "GEMINI_API_KEY"},
}
# Gemma 4 31B(gemma-4-31b-it)는 2026-12-22 시험에서 제외했다. 추론 강도 설정을 거부하고,
# 첫 글자까지 40초가 걸렸으며, 생각 과정(<thought>)이 답변 본문에 섞여 나왔다.

# Groq 무료 분당 8,000토큰. Groq 계산이 추정보다 최대 8% 커서 여유를 둔다.
GROQ_TOKEN_LIMIT = round(8000 / 1.08)
GROQ_INTERVAL_SECONDS = 65
# 요청 시작 간격(초). --interval로 바꾼다.
# Gemini 3.1 Flash-Lite 무료: 분당 15건, 분당 250K토큰, 하루 500건 (AI Studio, 2026-12-22)
DEFAULT_INTERVALS = {"groq": GROQ_INTERVAL_SECONDS, "luna": 0, "gemini": 5, "gemini35": 5}
MAX_CONSECUTIVE_ERRORS = 3
# 응답이 멈춘 요청을 기다리는 최대 시간. 넘기면 실패로 기록하고 다음 실행 때 다시 보낸다.
REQUEST_TIMEOUT_SECONDS = 120

# 100만 토큰당 달러 (2026-12-22 확인). 추론 토큰은 출력 단가로 계산한다.
# Gemini는 무료로 실행하며, 유료였다면의 비용이다 (Flash-Lite 텍스트 단가, 2026-12-22 요금표).
# 3.5 Flash-Lite 단가는 요금표 요약에서 본 값이라 결과를 정리할 때 다시 확인한다.
PRICES = {"groq": {"input": 0.33, "output": 0.71}, "luna": {"input": 0.10, "output": 0.50},
          "gemini": {"input": 0.25, "output": 1.50}, "gemini35": {"input": 0.30, "output": 2.50}}

# 측정 모델 조건 (7.1절, 2026-12-22 채점 전 확정). Groq와 비교한다. 바꾸지 않는다.
MAX_NET_WORSE_ITEMS = 3
MAX_EXTRA_FLAGS = 2

SIDES = "WXYZ"
GRADE_FIELDS = ("정확도(0-2)", "근거없는주장(0/1)", "답변거부(0/1)")
GRADE_COLUMNS = ["id", *[f"{side}_{field}" for side in SIDES for field in GRADE_FIELDS], "메모"]


def read_jsonl(path: Path) -> List[Dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def append_jsonl(path: Path, row: Dict) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def answers_path(label: str) -> Path:
    return OUT_DIR / f"answers_{label}.jsonl"


def git_commit() -> Optional[str]:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT,
                              capture_output=True, text=True, check=True).stdout.strip()
    except Exception:
        return None


# --- 1) 입력 고정 ---

def prepare(_) -> None:
    from app.agents import tutor_agent
    from app.api.chat_api import build_lesson_context
    from app.crud import crud_lessons
    from app.schemas.chat import ChatTurn
    from app.services import embedding_service

    if INPUTS_PATH.exists():
        raise SystemExit(f"{INPUTS_PATH.relative_to(ROOT)}이 이미 있습니다. "
                         "답변을 만든 뒤 입력이 바뀌면 비교가 어긋나므로 덮어쓰지 않습니다.")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    embedding_service.warmup()
    commit, created_at = git_commit(), time.strftime("%Y-%m-%dT%H:%M:%S")
    db = database.SessionLocal()
    try:
        for dataset, filename in DATASETS.items():
            for q in read_jsonl(RAG_DIR / filename):
                lesson_context = None
                if q.get("lesson"):
                    detail = crud_lessons.get_lesson_detail(db, q["lesson"]["id"])
                    if detail is None:
                        raise SystemExit(f"{q['id']}: 레슨 {q['lesson']['id']}을 찾을 수 없습니다.")
                    lesson_context = build_lesson_context(detail)
                state = {"question": q["question"], "lesson_context": lesson_context,
                         "history": [ChatTurn(**turn) for turn in q.get("history") or []]}
                state.update(tutor_agent.retrieve(state))
                estimate = tutor_agent.estimate_tokens(state)
                messages = [{"role": m.type, "content": m.content}
                            for m in tutor_agent.build_messages(state)]
                append_jsonl(INPUTS_PATH, {
                    "id": q["id"], "dataset": dataset, "split": q.get("split"),
                    "category": q["category"], "question": q["question"],
                    "lesson_title": (q.get("lesson") or {}).get("title"),
                    "messages": messages, "token_estimate": estimate,
                    "fits_groq_free": estimate["total"] <= GROQ_TOKEN_LIMIT,
                    "retrieved": [{"title": d["title"], "source": d["source"],
                                   "score": round(d["score"], 4)} for d in state["retrieved"]],
                    "commit": commit, "created_at": created_at,
                })
    finally:
        db.close()
    rows = read_jsonl(INPUTS_PATH)
    print(f"저장 {len(rows)}문항, Groq 무료 한도 안 {sum(r['fits_groq_free'] for r in rows)}문항 "
          f"→ {INPUTS_PATH.relative_to(ROOT)}")


# --- 2) 답변 생성 ---

def configure(label: str) -> None:
    """이번 실행의 모델로 이 프로세스의 LLM_* 설정을 맞춘다. Groq는 .env를 그대로 쓴다."""
    provider = PROVIDERS.get(label)
    if provider:
        key = os.getenv(provider["key_env"])
        if not key:
            raise SystemExit(f"--label {label}에는 .env의 {provider['key_env']}가 필요합니다.")
        os.environ.update({"LLM_BASE_URL": provider["base_url"], "CHAT_MODEL": provider["model"],
                           "LLM_API_KEY": key})
    check_label(label)


def check_label(label: str) -> None:
    """모델 설정이 이번 실행의 이름표와 맞는지 확인한다."""
    if label == "groq" and not llm.is_groq():
        raise SystemExit(f"--label groq인데 LLM_BASE_URL이 Groq가 아닙니다: {llm.base_url()}")
    if label != "groq" and (llm.is_groq() or llm.chat_model_name() != PROVIDERS[label]["model"]):
        raise SystemExit(f"--label {label}인데 설정이 {llm.base_url()} / {llm.chat_model_name()}입니다.")


def select_items(inputs: List[Dict], label: str, dataset: str, done: set) -> List[Dict]:
    """Groq는 무료 한도 안의 문항만 보낸다. Luna는 한도 밖 문항도 따로 기록한다."""
    return [r for r in inputs
            if (dataset == "all" or r["dataset"] == dataset)
            and r["id"] not in done
            and (label != "groq" or r["fits_groq_free"])]


def classify_error(error: Exception) -> str:
    """'too_large'(413), 'daily_limit'(하루 한도), 'rate_limit'(분당 한도), 'timeout', 'other'."""
    status = getattr(error, "status_code", None)
    message = str(error).lower()
    if isinstance(error, (asyncio.TimeoutError, TimeoutError)):
        return "timeout"
    if status == 413:
        return "too_large"
    if status == 429:
        # Groq: "tokens per day (TPD)", Gemini: "...PerDayPerProjectPerModel-FreeTier"
        if any(mark in message for mark in ("per day", "(tpd)", "(rpd)", "perday")):
            return "daily_limit"
        return "rate_limit"
    return "other"


def to_langchain(messages: List[Dict]):
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

    types = {"system": SystemMessage, "human": HumanMessage, "ai": AIMessage}
    return [types[m["role"]](content=m["content"]) for m in messages]


async def ask(model, item: Dict, label: str) -> Dict:
    """메시지를 보내고 답변, 시간, 사용량을 잰다. 실패하면 예외를 그대로 올린다."""
    config = tracing.run_config("model-compare", metadata={"label": label, "item": item["id"]})
    # Groq는 요청하지 않아도 사용량을 보낸다. 켜면 2배로 합산된다 (llm.create_chat_model 참고).
    kwargs = {} if label == "groq" else {"stream_usage": True}
    started = time.perf_counter()
    first_token_ms, full, usage = None, None, {}
    async for chunk in model.astream(to_langchain(item["messages"]), config=config, **kwargs):
        if chunk.content and first_token_ms is None:
            first_token_ms = round((time.perf_counter() - started) * 1000)
        full = chunk if full is None else full + chunk
        # 조각들의 사용량을 더하지 않고 마지막 값을 쓴다. Gemini는 조각마다 누적값을 보내서
        # 더하면 입력이 조각 수만큼 불어난다 (fu-001: 실제 약 6,900 → 160,713으로 기록).
        if getattr(chunk, "usage_metadata", None):
            usage = dict(chunk.usage_metadata)
    return {
        "answer": (full.content if full else "") or "",
        "first_token_ms": first_token_ms,
        "total_ms": round((time.perf_counter() - started) * 1000),
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "reasoning_tokens": (usage.get("output_token_details") or {}).get("reasoning"),
    }


async def generate(args) -> None:
    from app.agents import tutor_agent

    configure(args.label)
    inputs = read_jsonl(INPUTS_PATH)
    if not inputs:
        raise SystemExit("먼저 prepare를 실행하세요.")
    path = answers_path(args.label)
    done = set(successful(args.label))  # 실패한 문항은 다시 실행할 때 다시 보낸다
    todo = select_items(inputs, args.label, args.dataset, done)[:args.limit]
    interval = DEFAULT_INTERVALS[args.label] if args.interval is None else args.interval
    print(f"{args.label} ({llm.chat_model_name()}): 완료 {len(done)}개, 이번 {len(todo)}개, "
          f"간격 {interval}초", flush=True)

    model = llm.create_chat_model(max_tokens=tutor_agent.MAX_COMPLETION_TOKENS, max_retries=0)
    next_start, errors_in_row = 0.0, 0
    try:
        for item in todo:
            row, stop = None, False
            # 분당 한도나 413에 걸리면 한 번만 다시 보낸다. Groq의 413 판정은 같은 요청도
            # 때에 따라 달랐다 (fu-001: 처음 Requested 8,140으로 거부, 다시 보내니 입력 6,890으로 성공).
            for attempt in range(2):
                await asyncio.sleep(max(0.0, next_start - time.monotonic()))
                next_start = time.monotonic() + interval
                try:
                    row = {**await asyncio.wait_for(ask(model, item, args.label),
                                                    REQUEST_TIMEOUT_SECONDS), "error": None}
                    if not row["answer"]:
                        row["error"] = "빈 응답"
                    break
                except Exception as e:
                    kind = classify_error(e)
                    if kind in ("rate_limit", "too_large") and attempt == 0:
                        print(f"{item['id']} {kind}, {GROQ_INTERVAL_SECONDS}초 뒤 다시 보냄", flush=True)
                        next_start = time.monotonic() + GROQ_INTERVAL_SECONDS
                        continue
                    if kind == "daily_limit":
                        print(f"{item['id']} 하루 한도에 걸려 멈춥니다. 내일 같은 명령으로 이어서 실행하세요.",
                              flush=True)
                        stop = True
                        break
                    row = {"answer": "", "error": f"{kind}: {tracing._ORG_ID.sub('org_***', str(e))[:500]}"}
                    break
            if stop:
                break
            if row is None:  # 다시 보내도 분당 한도
                row = {"answer": "", "error": "rate_limit: 다시 보내도 분당 한도"}
            append_jsonl(path, {
                "id": item["id"], "dataset": item["dataset"], "label": args.label,
                "model": llm.chat_model_name(), "reasoning_effort": llm.reasoning_effort(),
                "estimated_tokens": item["token_estimate"]["total"], **row,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            })
            print(f"{item['id']} 추정 {item['token_estimate']['total']} 실제 입력 {row.get('input_tokens')} "
                  f"출력 {row.get('output_tokens')} 첫글자 {row.get('first_token_ms')}ms "
                  f"{row['error'] or ''}", flush=True)
            errors_in_row = errors_in_row + 1 if row["error"] else 0
            if errors_in_row >= MAX_CONSECUTIVE_ERRORS:
                print(f"{MAX_CONSECUTIVE_ERRORS}번 연속 실패해 멈춥니다. 설정과 키를 확인하세요.", flush=True)
                break
    finally:
        if tracing._client is not None:
            tracing._client.flush()


# --- 3) 모델을 가린 채점지 ---

def successful(label: str) -> Dict[str, Dict]:
    return {r["id"]: r for r in read_jsonl(answers_path(label)) if not r["error"]}


def labels_by_item(inputs: List[Dict], answers: Dict[str, Dict[str, Dict]]) -> Dict[str, List[str]]:
    """채점할 문항과 문항마다 답이 있는 모델. 기준인 Groq와 다른 모델 하나 이상이 답한 문항만 채점한다.

    어떤 모델이 실패해도 다른 모델의 Groq 비교 문항은 줄지 않는다.
    """
    out = {}
    for r in inputs:
        labels = [label for label in LABELS if r["id"] in answers.get(label, {})]
        if "groq" in labels and len(labels) >= 2:
            out[r["id"]] = labels
    return out


def make_blind_key(items: Dict[str, List[str]], rng: random.Random) -> Dict[str, Dict[str, str]]:
    """문항마다 W, X, Y, Z 중 앞에서부터 모델 수만큼 무작위로 배정한다."""
    return {item_id: dict(zip(SIDES, rng.sample(labels, len(labels))))
            for item_id, labels in items.items()}


def refusal_expected(item: Dict, q: Dict) -> bool:
    """근거가 없다고 밝히는 것이 정답인 문항. 기존 평가셋의 답할 수 없는 문항뿐이다.

    후속 질문의 answerable=false 문항은 인사·감사처럼 검색이 필요 없는 질문이라 거부할 대상이 아니다.
    """
    return item["dataset"] == "existing" and not q.get("answerable", True)


def reference_points(item: Dict, dataset_rows: Dict[str, Dict], facts: Dict) -> List[str]:
    if item["dataset"] == "existing":
        return facts.get(item["id"]) or dataset_rows[item["id"]].get("reference_facts") or []
    q = dataset_rows[item["id"]]
    if not q.get("needs_search", True):
        return [f"질문 의도: {q['meaning']}", "검색 없이 의도에 맞게 짧게 답하면 된다"]
    return [f"질문 의도: {q['meaning']}", f"근거: {q['evidence']}"]


def sheet(_) -> None:
    inputs = read_jsonl(INPUTS_PATH)
    answers = {label: successful(label) for label in LABELS}
    items = labels_by_item(inputs, answers)
    if KEY_PATH.exists():
        key = json.loads(KEY_PATH.read_text(encoding="utf-8"))
        if {i: sorted(sides.values()) for i, sides in key.items()} != \
                {i: sorted(labels) for i, labels in items.items()}:
            raise SystemExit("답변이 채점 키를 만들 때와 다릅니다. 채점 전이면 blind_key.json과 "
                             "grades.csv를 지우고 다시 실행하세요.")
    else:
        key = make_blind_key(items, random.Random())
        KEY_PATH.write_text(json.dumps(key, ensure_ascii=False, indent=1), encoding="utf-8")

    facts = json.loads(FACTS_PATH.read_text(encoding="utf-8"))["facts"]
    dataset_rows = {q["id"]: q for filename in DATASETS.values()
                    for q in read_jsonl(RAG_DIR / filename)}
    lines = ["# 모델 비교 채점지", "",
             "답변 W·X·Y·Z는 문항마다 무작위로 정했다. 채점이 끝날 때까지 `blind_key.json`을 열지 않는다.",
             "답변이 없는 칸은 비워 둔다.", "",
             "- 세 칸 모두 숫자를 적는다. 해당하지 않으면 0이다. 빈칸이 있는 문항은 집계에서 빠진다.",
             "- 정확도: 2 = 기준을 모두 맞게 설명, 1 = 일부 누락·모호, 0 = 핵심 오류",
             "- 근거없는주장: 참고 문서와 레슨에 없는 내용을 확정적으로 말했으면 1, 아니면 0",
             "- 답변거부: 근거가 없다며 답하지 않았으면 1, 아니면 0. 맞고 틀림이 아니라 거부했는지만 적는다.",
             "- '답할 수 없는 질문'(기존 문항 5개)은 근거가 없다고 밝히는 것이 정답이다. 그렇게 답했으면",
             "  정확도 2, 답변거부 1을 적는다. 이 문항들의 거부는 집계에서 잘못으로 세지 않는다.",
             "- 인사·감사처럼 검색이 필요 없는 질문은 거부할 질문이 아니다. 의도에 맞게 짧게 응대했는지 본다.", ""]
    for item in (r for r in inputs if r["id"] in key):
        q = dataset_rows[item["id"]]
        lines += [f"## {item['id']} ({item['dataset']}, {item['category']})", ""]
        if item.get("lesson_title"):
            lines += [f"**레슨**: {item['lesson_title']}", ""]
        for turn in q.get("history") or []:
            who = "학습자" if turn["role"] == "user" else "튜터"
            lines += [f"<details><summary>이전 대화 · {who}</summary>", "", turn["content"], "", "</details>", ""]
        lines += [f"**질문**: {item['question']}", "", "**채점 기준**",
                  *[f"- {point}" for point in reference_points(item, dataset_rows, facts)], ""]
        if refusal_expected(item, q):
            lines += ["(답할 수 없는 질문이다. 근거가 없다고 밝히면 정확도 2, 답변거부 1이다.)", ""]
        for side, label in key[item["id"]].items():
            answer = answers[label][item["id"]]["answer"]
            lines += [f"**답변 {side}**", "", *[f"> {line}" for line in answer.splitlines()], ""]
        lines += ["<details><summary>검색된 문서 " + ", ".join(
            f"{d['title']}({d['score']})" for d in item["retrieved"]) + "</summary>", "",
            *[f"````text\n{m['content']}\n````" for m in item["messages"][:1]], "</details>", ""]
    SHEET_PATH.write_text("\n".join(lines), encoding="utf-8")
    if GRADES_PATH.exists():
        print(f"{GRADES_PATH.name}은 이미 있어 그대로 뒀습니다.")
    else:
        with GRADES_PATH.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(GRADE_COLUMNS)
            writer.writerows([item_id, *[""] * (len(GRADE_COLUMNS) - 1)] for item_id in key)
    answers_count = sum(len(sides) for sides in key.values())
    print(f"채점 {len(key)}문항, 답변 {answers_count}개: {SHEET_PATH.relative_to(ROOT)}, "
          f"{GRADES_PATH.relative_to(ROOT)}")


# --- 4) 집계 ---

def unblind(grades: Dict[str, Dict], key: Dict) -> Dict[str, Dict[str, Dict[str, int]]]:
    """채점표의 W·X·Y·Z 점수를 모델별 점수로 바꾼다. 배정된 칸에 빈칸이 있는 문항은 뺀다."""
    out = {}
    for item_id, sides in key.items():
        row = grades.get(item_id)
        if not row:
            continue
        values = {side: [row.get(f"{side}_{field}", "").strip() for field in GRADE_FIELDS]
                  for side in sides}
        if not all(all(v) for v in values.values()):
            continue
        out[item_id] = {label: dict(zip(("accuracy", "unsupported", "refused"), map(int, values[side])))
                        for side, label in sides.items()}
    return out


def compare(scores: Dict[str, Dict[str, Dict[str, int]]], target: str = "luna",
            base: str = "groq", refusal_ok: frozenset = frozenset()) -> Dict:
    """target을 base와 비교한다. 두 모델이 모두 채점된 문항만 센다.

    refused는 잘못된 거부만 센다. refusal_ok 문항(답할 수 없는 질문)의 거부는 정답이라 빼고,
    그 문항의 맞고 틀림은 정확도로 본다.
    """
    pairs = {i: s for i, s in scores.items() if target in s and base in s}
    worse = sum(s[target]["accuracy"] < s[base]["accuracy"] for s in pairs.values())
    better = sum(s[target]["accuracy"] > s[base]["accuracy"] for s in pairs.values())
    totals = {label: {"accuracy": sum(s[label]["accuracy"] for s in pairs.values()),
                      "unsupported": sum(s[label]["unsupported"] for s in pairs.values()),
                      "refused": sum(s[label]["refused"] for i, s in pairs.items() if i not in refusal_ok)}
              for label in (base, target)}
    return {"target": target, "base": base, "items": len(pairs), "target_worse": worse,
            "target_better": better, "ties": len(pairs) - worse - better, "totals": totals}


def decide(summary: Dict) -> Dict:
    """측정 모델 조건을 만족하는지 본다. 기준은 항상 Groq다."""
    assert summary["base"] == "groq"
    target, t = summary["target"], summary["totals"]
    checks = {
        "net_worse_items": summary["target_worse"] - summary["target_better"] <= MAX_NET_WORSE_ITEMS,
        "unsupported": t[target]["unsupported"] - t["groq"]["unsupported"] <= MAX_EXTRA_FLAGS,
        "refused": t[target]["refused"] - t["groq"]["refused"] <= MAX_EXTRA_FLAGS,
    }
    return {"checks": checks, "passed": all(checks.values())}


def usage_summary(label: str) -> Dict:
    rows = read_jsonl(answers_path(label))
    ok = [r for r in rows if not r["error"]]
    out = {"requests": len(rows), "failed": len(rows) - len(ok),
           "errors": [{"id": r["id"], "error": r["error"][:120]} for r in rows if r["error"]]}
    first = sorted(r["first_token_ms"] for r in ok if r.get("first_token_ms") is not None)
    if first:
        out["first_token_ms"] = {"p50": statistics.median(first),
                                 "p90": first[min(len(first) - 1, int(len(first) * 0.9))]}
    priced = [r for r in ok if r.get("input_tokens") is not None and r.get("output_tokens") is not None]
    if priced:
        price = PRICES[label]
        costs = [(r["input_tokens"] * price["input"] + r["output_tokens"] * price["output"]) / 1e6
                 for r in priced]
        out["avg_input_tokens"] = round(statistics.mean(r["input_tokens"] for r in priced))
        out["avg_output_tokens"] = round(statistics.mean(r["output_tokens"] for r in priced))
        out["avg_cost_usd"] = round(statistics.mean(costs), 6)
        out["estimate_error_tokens"] = round(statistics.mean(
            r["input_tokens"] - r["estimated_tokens"] for r in priced))
    return out


def grouped(scores: Dict, inputs: Dict, target: str, base: str, refusal_ok: frozenset) -> Dict:
    groups = {}
    for field in ("dataset", "category"):
        for value in sorted({inputs[i][field] for i in scores}):
            groups[f"{field}={value}"] = compare(
                {i: s for i, s in scores.items() if inputs[i][field] == value}, target, base, refusal_ok)
    return groups


def report(_) -> None:
    if not KEY_PATH.exists() or not GRADES_PATH.exists():
        raise SystemExit("먼저 sheet를 실행하고 grades.csv를 채우세요.")
    key = json.loads(KEY_PATH.read_text(encoding="utf-8"))
    with GRADES_PATH.open(encoding="utf-8-sig", newline="") as f:
        grades = {row["id"]: row for row in csv.DictReader(f)}
    scores = unblind(grades, key)
    if len(scores) < len(key):
        print(f"⚠️ {len(key) - len(scores)}문항이 아직 채점되지 않았습니다. 다 채운 뒤 판단하세요.")
    inputs = {r["id"]: r for r in read_jsonl(INPUTS_PATH)}
    dataset_rows = {q["id"]: q for filename in DATASETS.values() for q in read_jsonl(RAG_DIR / filename)}
    refusal_ok = frozenset(i for i in scores if refusal_expected(inputs[i], dataset_rows[i]))
    candidates = {}
    for label in LABELS[1:]:
        summary = compare(scores, label, "groq", refusal_ok)
        if summary["items"]:
            candidates[label] = {"vs_groq": summary, "decision": decide(summary),
                                 "groups": grouped(scores, inputs, label, "groq", refusal_ok)}
    result = {
        "graded": len(scores), "blind_items": len(key), "candidates": candidates,
        "usage": {label: usage_summary(label) for label in LABELS},
        "criteria": {"max_net_worse_items": MAX_NET_WORSE_ITEMS, "max_extra_flags": MAX_EXTRA_FLAGS},
        "note": "Groq와 Gemini는 무료 요금제, Luna는 유료라 속도는 참고용이다.",
    }
    RESULT_PATH.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"graded": result["graded"],
                      **{label: c["decision"] for label, c in candidates.items()}},
                     ensure_ascii=False, indent=1))
    print(f"저장: {RESULT_PATH.relative_to(ROOT)}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("prepare")
    gen = sub.add_parser("generate")
    gen.add_argument("--label", choices=LABELS, required=True)
    gen.add_argument("--dataset", choices=(*DATASETS, "all"), default="all")
    gen.add_argument("--limit", type=int, default=None, help="이번 실행에서 보낼 최대 문항 수")
    gen.add_argument("--interval", type=float, default=None, help="요청 시작 간격(초). 기본값은 모델별")
    sub.add_parser("sheet")
    sub.add_parser("report")
    args = parser.parse_args()
    if args.command == "generate":
        asyncio.run(generate(args))
    else:
        {"prepare": prepare, "sheet": sheet, "report": report}[args.command](args)


if __name__ == "__main__":
    main()
