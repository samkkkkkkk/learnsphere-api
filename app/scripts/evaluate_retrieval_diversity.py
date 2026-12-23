# app/scripts/evaluate_retrieval_diversity.py
"""같은 문서의 청크 수를 제한했을 때(max_per_source) 검색 품질이 어떻게 바뀌는지 잰다.

운영 검색 함수(qdrant_service.search_similar)를 실제 Qdrant 컬렉션에 그대로 호출한다.
읽기만 하므로 컬렉션은 바뀌지 않는다.

사용법:
    uv run python -m app.scripts.evaluate_retrieval_diversity
    # 사람이 정답 문서를 확정한 추가 문항까지 함께 잴 때 (reviewed=true인 문항만 쓴다)
    uv run python -m app.scripts.evaluate_retrieval_diversity \
        --dataset evaluations/rag/dataset_v1.jsonl evaluations/rag/dataset_multi_v2_draft.jsonl --out v2
"""
import argparse
import json
import statistics
import time
from functools import lru_cache
from pathlib import Path

from app.agents.tutor_agent import TOP_K
from app.scripts.compare_embeddings import ROOT, load_corpus, load_dataset
from app.services import embedding_service, qdrant_service

CAPS = (None, 3, 2, 1)
OUT_DIR = ROOT / "evaluations" / "rag" / "results"


def gold_groups(item: dict) -> list:
    """모두 찾아야 하는 근거 묶음. 묶음 안의 문서는 서로 대신할 수 있다."""
    return item.get("gold_groups") or [[s] for s in item["gold_sources"]]


def score(item: dict, docs: list) -> dict:
    sources = [d["source"] for d in docs]
    gold = set(item["gold_sources"])
    ranking = list(dict.fromkeys(sources))
    return {
        "id": item["id"],
        "category": item["category"],
        "sources": sources,
        "hit": bool(gold & set(sources)),
        "all_gold": all(set(group) & set(sources) for group in gold_groups(item)),
        "first_gold_rank": next((i for i, s in enumerate(ranking, 1) if s in gold), None),
        "distinct_docs": len(ranking),
        "max_same_doc": max(map(sources.count, sources)),
        "context_tokens": sum(embedding_service.count_tokens(d["text"]) for d in docs),
    }


def summarize(rows: list) -> dict:
    multi = [r for r in rows if r["category"] == "multi_source"]
    return {
        "n": len(rows),
        "hit": sum(r["hit"] for r in rows),
        "rank1": sum(r["first_gold_rank"] == 1 for r in rows),
        "mrr_at_k": round(statistics.fmean(
            1 / r["first_gold_rank"] if r["first_gold_rank"] else 0 for r in rows), 4),
        "multi_n": len(multi),
        "multi_all_gold": sum(r["all_gold"] for r in multi),
        "one_doc_takes_3_or_more": sum(r["max_same_doc"] >= 3 for r in rows),
        "distinct_docs_mean": round(statistics.fmean(r["distinct_docs"] for r in rows), 2),
        "context_tokens_mean": round(statistics.fmean(r["context_tokens"] for r in rows)),
    }


def capped(ranked: list, cap: int | None) -> list:
    """전체 순위에서 직접 상한을 적용한 정답. Qdrant 그룹 검색 결과와 대조한다."""
    picked, counts = [], {}
    for doc in ranked:
        counts[doc["source"]] = counts.get(doc["source"], 0) + 1
        if cap is None or counts[doc["source"]] <= cap:
            picked.append(doc)
        if len(picked) == TOP_K:
            break
    return picked


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dataset", nargs="+", type=Path,
                        default=[ROOT / "evaluations" / "rag" / "dataset_v1.jsonl"])
    parser.add_argument("--out", default="v1", help="결과 파일 이름에 붙일 표시")
    args = parser.parse_args()

    corpus_sources = {d["source_path"] for d in load_corpus()}
    items, skipped = [], 0
    for path in args.dataset:
        for item in load_dataset(path, corpus_sources):
            if not item["answerable"]:
                continue
            if item.get("reviewed", True):
                items.append(item)
            else:
                skipped += 1
    if skipped:
        print(f"⚠️ 사람이 검토하지 않은 {skipped}문항은 제외했습니다.")

    # 같은 질문은 한 번만 임베딩해, 상한 값끼리 완전히 같은 질의 벡터로 비교한다
    embedding_service.embed_query = lru_cache(maxsize=None)(embedding_service.embed_query)
    total = qdrant_service.qdrant_client.count(qdrant_service.COLLECTION_NAME).count

    rows = {str(cap): [] for cap in CAPS}
    mismatched = 0
    for item in items:
        ranked = qdrant_service.search_similar(item["question"], top_k=total)
        for cap in CAPS:
            docs = qdrant_service.search_similar(
                item["question"], top_k=TOP_K, max_per_source=cap)
            if len(docs) != TOP_K:
                raise RuntimeError(f"{item['id']} cap={cap}: 결과가 {len(docs)}개입니다.")
            expected = [d["score"] for d in capped(ranked, cap)]
            mismatched += any(abs(d["score"] - e) > 1e-5 for d, e in zip(docs, expected))
            rows[str(cap)].append(score(item, docs))

    report = {"measured_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
              "collection": qdrant_service.COLLECTION_NAME, "points": total, "top_k": TOP_K,
              "datasets": [str(p.resolve().relative_to(ROOT)) for p in args.dataset],
              "mismatch_with_exact_ranking": mismatched,
              "summary": {cap: summarize(r) for cap, r in rows.items()}, "per_question": rows}
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"diversity_{args.out}.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")

    for cap, s in report["summary"].items():
        print(f"문서당 최대 {cap:>4}: {s}")
    print(f"전수 정렬과 불일치 {mismatched}건 → {out.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
