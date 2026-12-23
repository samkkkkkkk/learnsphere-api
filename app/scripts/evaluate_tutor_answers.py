# app/scripts/evaluate_tutor_answers.py
"""튜터 답변 품질·응답 속도 평가.

    # 1) 평가셋 질문으로 답변을 만든다 (LLM API를 실제로 호출한다. 중단해도 이어서 실행된다)
    uv run python -m app.scripts.evaluate_tutor_answers generate
    # 2) 채점지를 만든다 → grading_sheet.md(읽는 용), grades.csv(점수 적는 용)
    uv run python -m app.scripts.evaluate_tutor_answers sheet
    # 3) 사람이 grades.csv를 채운 뒤 집계한다
    uv run python -m app.scripts.evaluate_tutor_answers report

운영 튜터(tutor_agent.astream_tutor)를 그대로 부른다. 응답 시간은 검색을 포함해
질문을 보낸 순간부터 잰다. 분당 토큰 한도에 걸려 재시도한 호출은 속도 집계에서 뺀다.
"""
import argparse
import asyncio
import csv
import json
import logging
import re
import statistics
import time

from app.agents import tutor_agent
from app.core import database, llm  # noqa: F401 — database가 .env를 읽는다
from app.scripts.compare_embeddings import DATASET_PATH, ROOT
from app.services import embedding_service, qdrant_service

OUT_DIR = ROOT / "evaluations" / "rag" / "tutor_v1"
ANSWERS_PATH = OUT_DIR / "answers.jsonl"
SHEET_PATH = OUT_DIR / "grading_sheet.md"
GRADES_PATH = OUT_DIR / "grades.csv"
FACTS_PATH = ROOT / "evaluations" / "rag" / "reference_facts_draft.json"

# Groq on_demand 티어의 분당 입력 토큰 한도 (docs/OPERATIONS.md)
TOKENS_PER_MINUTE = 8000
GRADE_COLUMNS = ["id", "정확도(0-2)", "근거없는주장(0/1)", "답변거부(0/1)", "메모"]


def load_questions() -> list:
    return [json.loads(line) for line in
            DATASET_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]


def load_answers() -> dict:
    if not ANSWERS_PATH.exists():
        return {}
    rows = [json.loads(line) for line in ANSWERS_PATH.read_text(encoding="utf-8").splitlines()]
    return {r["id"]: r for r in rows if not r["error"]}


class RetryCounter(logging.Handler):
    """OpenAI SDK가 한도 초과 등으로 재시도하면 남기는 로그를 센다."""
    count = 0

    def emit(self, record):
        if "Retrying request" in record.getMessage():
            self.count += 1


async def answer(question: str) -> dict:
    """질문 하나를 운영 경로로 처리하고 시간과 검색 결과를 함께 남긴다."""
    captured = {}
    original = qdrant_service.search_similar

    def timed_search(*args, **kwargs):
        started = time.perf_counter()
        captured["docs"] = original(*args, **kwargs)
        captured["ms"] = round((time.perf_counter() - started) * 1000)
        return captured["docs"]

    qdrant_service.search_similar = timed_search
    started = time.perf_counter()
    first_token_ms, parts, error = None, [], None
    try:
        async for event in tutor_agent.astream_tutor(question):
            if event["type"] == "token":
                if first_token_ms is None:
                    first_token_ms = round((time.perf_counter() - started) * 1000)
                parts.append(event["content"])
    except tutor_agent.TutorError as e:
        error = re.sub(r"org_\w+", "org_***", str(e))[:500]  # 계정 식별자는 남기지 않는다
    finally:
        qdrant_service.search_similar = original

    text = "".join(parts)
    if not error and not text:
        error = "빈 응답"
    return {
        "answer": text, "error": error,
        "search_ms": captured.get("ms"), "first_token_ms": first_token_ms,
        "total_ms": round((time.perf_counter() - started) * 1000),
        "retrieved": [{"title": d["title"], "source": d["source"], "score": round(d["score"], 4),
                       "text": d["text"]} for d in captured.get("docs", [])],
    }


async def generate(args) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    done = load_answers()
    todo = [q for q in load_questions() if q["id"] not in done][:args.limit]
    print(f"완료 {len(done)}개, 이번에 생성 {len(todo)}개, 모델 {llm.chat_model_name()}", flush=True)

    retries = RetryCounter()
    sdk_logger = logging.getLogger("openai._base_client")
    sdk_logger.setLevel(logging.INFO)
    sdk_logger.addHandler(retries)

    embedding_service.warmup()
    tutor_agent._get_llm()  # 클라이언트 생성 시간이 첫 문항에 섞이지 않게 한다
    next_start = 0.0
    for q in todo:
        await asyncio.sleep(max(0.0, next_start - time.monotonic()))
        started, before = time.monotonic(), retries.count
        row = {"id": q["id"], "category": q["category"], "question": q["question"],
               **await answer(q["question"]), "sdk_retries": retries.count - before,
               "model": llm.chat_model_name(), "reasoning_effort": llm.reasoning_effort(),
               "created_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        with ANSWERS_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(f"{q['id']} 검색 {row['search_ms']}ms 첫토큰 {row['first_token_ms']}ms "
              f"전체 {row['total_ms']}ms 재시도 {row['sdk_retries']} {row['error'] or ''}", flush=True)

        # 다음 질문도 비슷한 크기라고 보고, 한도가 다시 찰 때까지 기다린다
        tokens = sum(embedding_service.count_tokens(d["text"]) for d in row["retrieved"]) + 600
        next_start = started + min(tokens / TOKENS_PER_MINUTE, 1.0) * 60 + 3


def sheet(_) -> None:
    facts = json.loads(FACTS_PATH.read_text(encoding="utf-8"))["facts"]
    answers = load_answers()
    lines = ["# 튜터 답변 채점지", "",
             "점수는 `grades.csv`에 적는다. 아래 기준 사실은 초안이므로 틀렸으면 먼저 고친다.", "",
             "- 정확도: 2 = 기준 사실을 모두 맞게 설명, 1 = 일부 누락·모호, 0 = 핵심 오류",
             "- 근거없는주장: 검색된 문서에 없는 내용을 확정적으로 말했으면 1",
             "- 답변거부: 문서에 근거가 없다며 답하지 않았으면 1", ""]
    for q in load_questions():
        row = answers.get(q["id"])
        lines += [f"## {q['id']} ({q['category']})", "", f"**질문**: {q['question']}", "",
                  "**기준 사실**", *[f"- {fact}" for fact in facts[q["id"]]], ""]
        if row is None:
            lines += ["(답변 없음)", ""]
            continue
        lines += ["**답변**", "", *[f"> {line}" for line in row["answer"].splitlines()], "",
                  "<details><summary>검색된 문서 " + ", ".join(
                      f"{d['title']}({d['score']})" for d in row["retrieved"]) + "</summary>", "",
                  *["\n".join(["````text", d["text"], "````", ""]) for d in row["retrieved"]],
                  "</details>", ""]
    SHEET_PATH.write_text("\n".join(lines), encoding="utf-8")
    if GRADES_PATH.exists():
        print(f"{GRADES_PATH.name}은 이미 있어 그대로 뒀습니다.")
    else:
        with GRADES_PATH.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(GRADE_COLUMNS)
            writer.writerows([q["id"], "", "", "", ""] for q in load_questions())
    print(f"채점지: {SHEET_PATH.relative_to(ROOT)}")


def latency_summary(rows: list) -> dict:
    clean = [r for r in rows if r["sdk_retries"] == 0]
    out = {"n": len(clean), "excluded_rate_limited": len(rows) - len(clean)}
    for key in ("search_ms", "first_token_ms", "total_ms"):
        values = sorted(r[key] for r in clean)
        out[key] = {"p50": statistics.median(values), "max": values[-1]} if values else None
    return out


def grade_summary(questions: list, grades: dict) -> dict:
    """사람이 적은 점수를 집계한다. 답할 수 있는 문항과 없는 문항은 따로 센다."""
    accuracy, unsupported, refused = GRADE_COLUMNS[1:4]
    graded = [(q, grades[q["id"]]) for q in questions
              if grades.get(q["id"]) and all(grades[q["id"]][c].strip() for c in GRADE_COLUMNS[1:4])]
    answerable = [g for q, g in graded if q["answerable"]]
    unanswerable = [g for q, g in graded if not q["answerable"]]
    return {
        "graded": len(graded), "total": len(questions),
        "answerable": len(answerable),
        "fully_correct": sum(g[accuracy].strip() == "2" for g in answerable),
        "wrong": sum(g[accuracy].strip() == "0" for g in answerable),
        "over_refused": sum(g[refused].strip() == "1" for g in answerable),
        "unsupported_claim": sum(g[unsupported].strip() == "1" for _, g in graded),
        "unanswerable": len(unanswerable),
        "correctly_refused": sum(g[refused].strip() == "1" for g in unanswerable),
    }


def report(_) -> None:
    answers = list(load_answers().values())
    print("응답 시간:", json.dumps(latency_summary(answers), ensure_ascii=False))
    grades = {}
    if GRADES_PATH.exists():
        with GRADES_PATH.open(encoding="utf-8-sig", newline="") as f:
            grades = {row["id"]: row for row in csv.DictReader(f)}
    summary = grade_summary(load_questions(), grades)
    print("채점:", json.dumps(summary, ensure_ascii=False))
    if summary["graded"] < summary["total"]:
        print(f"⚠️ 아직 {summary['total'] - summary['graded']}문항이 채점되지 않았습니다.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    gen = sub.add_parser("generate")
    gen.add_argument("--limit", type=int, default=None, help="이번 실행에서 만들 최대 문항 수")
    sub.add_parser("sheet")
    sub.add_parser("report")
    args = parser.parse_args()
    if args.command == "generate":
        asyncio.run(generate(args))
    else:
        {"sheet": sheet, "report": report}[args.command](args)


if __name__ == "__main__":
    main()
