# app/scripts/compare_embeddings.py
"""임베딩 모델별 검색 품질 비교.

평가셋(evaluations/rag/dataset_v1.jsonl)의 질문으로, 각 임베딩 모델이 정답 문서를
얼마나 잘 찾는지 잰다. 임베딩 모델만 바꾸고 나머지는 운영 조건과 똑같이 고정한다.

- 청크: index_data.py와 같은 규칙 (소제목 분할 + 카테고리/제목 헤더 + tiktoken 2000토큰)
- 검색: 코사인 유사도 top-4 (tutor_agent.TOP_K와 같은 값)
- Qdrant 없이 numpy로 전수 비교한다. 청크가 수백 개라 이걸로 충분하다.

사용법:
    # 모델마다 별도 프로세스로 임베딩·채점한 뒤 비교표를 출력한다
    uv run python -m app.scripts.compare_embeddings run bge-m3 kure-v1 kure-v3

    # 저장된 결과로 비교표만 다시 만든다
    uv run python -m app.scripts.compare_embeddings report

    # 목록에 없는 Hugging Face 모델은 id를 그대로 넘기면 된다 (접두어는 모델 설정을 따름)
    uv run python -m app.scripts.compare_embeddings run intfloat/multilingual-e5-large

    # late-interaction(멀티벡터) 모델은 sentence-transformers 6.x가 필요하다.
    # 프로젝트는 5.x라서, 프로젝트 환경을 건드리지 않는 임시 환경으로 실행한다.
    uv run --frozen --with "sentence-transformers==6.3.0" python -m app.scripts.compare_embeddings run kure-v2

문서 벡터는 evaluations/embedding/cache/에 저장된다. 청크나 모델 설정이 그대로면
다시 임베딩하지 않으므로, 평가셋 질문만 고친 뒤 재실행하면 금방 끝난다.
"""
import argparse
import hashlib
import json
import os
import resource
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import NamedTuple

import numpy as np

# torch를 import하기 전에 설정해야 효과가 있다
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
# MPS가 지원하지 않는 연산은 CPU로 넘긴다 (새 아키텍처 모델에서 종종 필요)
os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")

ROOT = Path(__file__).resolve().parents[2]
CORPUS_PATH = ROOT / "react_complete_learning_data.json"
DATASET_PATH = ROOT / "evaluations" / "rag" / "dataset_v1.jsonl"
OUT_DIR = ROOT / "evaluations" / "embedding"
CACHE_DIR = OUT_DIR / "cache"
RESULTS_DIR = OUT_DIR / "results"
REPORT_PATH = OUT_DIR / "report.md"

TOP_K = 4               # app/agents/tutor_agent.py의 TOP_K와 맞춘다
MRR_DEPTH = 10
CHUNK_MAX_TOKENS = 2000  # index_data.py와 같은 값

# Qwen3-Embedding은 작업에 맞춘 영어 instruction을 질의 앞에 붙이길 권장한다
QWEN_QUERY_PROMPT = ("Instruct: Given a Korean question about React, retrieve "
                     "documentation passages that answer the question\nQuery: ")

MODELS = {
    "bge-m3": {"hf_id": "BAAI/bge-m3"},
    "kure-v1": {"hf_id": "nlpai-lab/KURE-v1"},
    # query:/passage: 접두어는 모델 설정에 들어 있어 encode_query/encode_document가 붙인다
    "kure-v3": {"hf_id": "nlpai-lab/KURE-v3"},
    "kure-v3-1024": {"hf_id": "nlpai-lab/KURE-v3", "truncate_dim": 1024},
    "qwen3-4b": {"hf_id": "Qwen/Qwen3-Embedding-4B",
                 "query_prompt": QWEN_QUERY_PROMPT, "batch_size": 2},
    # 토큰마다 128차원 벡터를 만들고 MaxSim으로 점수를 내는 late-interaction 모델.
    # [Q]/[D] 접두어와 질의 64토큰 확장은 모델 설정대로 MultiVectorEncoder가 처리한다.
    "kure-v2": {"hf_id": "nlpai-lab/KURE-v2", "multivector": True, "batch_size": 8},
}
DEFAULT_BATCH_SIZE = 4


# --- 데이터 ---

def load_corpus(path: Path = CORPUS_PATH) -> list:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def build_chunks(docs: list) -> list:
    """index_data.py와 같은 규칙으로 청크를 만든다.

    index_data.py는 모듈 최상위에서 바로 인덱싱을 실행해서 import할 수 없으므로
    로직을 옮겨 왔다. 저쪽 청킹을 바꾸면 여기도 같이 바꿔야 비교가 유효하다.
    """
    from app.services import embedding_service

    chunks = []
    for doc in docs:
        parts = doc["content"].split("---", 2)
        body = parts[2].strip() if len(parts) > 2 else doc["content"].strip()
        header = (
            f"카테고리: {doc.get('main_category', '')} > {doc.get('sub_category', '')}\n"
            f"제목: {doc.get('title', '')}\n\n"
        )
        budget = CHUNK_MAX_TOKENS - embedding_service.count_tokens(header)
        for i, section in enumerate(body.split("\n## ")):
            text = section.strip()
            if not text:
                continue
            if i > 0:
                text = f"## {text}"
            for part in embedding_service.split_text_by_tokens(text, budget):
                chunks.append({"text": header + part,
                               "source": doc.get("source_path", "")})
    return chunks


def load_dataset(path: Path, corpus_sources: set) -> list:
    """평가셋을 읽고, gold_sources 오타처럼 조용히 점수를 깎는 실수를 먼저 막는다."""
    items, seen = [], set()
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        item = json.loads(line)
        where = f"{path.name}:{line_no} ({item.get('id')})"
        if item["id"] in seen:
            raise ValueError(f"{where}: 중복 id")
        seen.add(item["id"])
        gold = item.get("gold_sources", [])
        if item.get("answerable") and not gold:
            raise ValueError(f"{where}: answerable인데 gold_sources가 비어 있음")
        missing = [s for s in gold if s not in corpus_sources]
        if missing:
            raise ValueError(f"{where}: 코퍼스에 없는 gold_sources {missing}")
        items.append(item)
    return items


def sha256_json(obj) -> str:
    return hashlib.sha256(
        json.dumps(obj, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def dataset_fingerprint(dataset: list) -> str:
    """채점에 영향을 주는 필드만으로 평가셋 지문을 만든다.

    notes·reference_facts 같은 메모를 고쳤다고 기존 결과가 '다른 평가셋'으로
    취급되지 않도록 한다.
    """
    keys = ("id", "category", "question", "answerable", "gold_sources")
    return sha256_json([{k: item.get(k) for k in keys} for item in dataset])


# --- 채점 ---

def score_question(item: dict, score_row: np.ndarray, chunk_sources: list) -> dict:
    """질문 하나의 검색 결과를 채점한다.

    - hit: 운영과 같은 top-4 청크 중 정답 문서의 청크가 하나라도 있는가
    - all_gold_hit: 정답 문서가 전부 top-4 청크에 들어왔는가 (복수 근거 문항용)
    - first_gold_doc_rank: 청크 점수로 문서 순위를 매겼을 때(문서당 최고 점수 청크 기준)
      첫 정답 문서의 순위. MRR_DEPTH 안에 없으면 None
    """
    order = np.argsort(-score_row, kind="stable")
    top_sources = [chunk_sources[i] for i in order[:TOP_K]]

    doc_ranking, seen = [], set()
    for i in order:
        source = chunk_sources[i]
        if source not in seen:
            seen.add(source)
            doc_ranking.append(source)
            if len(doc_ranking) == MRR_DEPTH:
                break

    gold = set(item.get("gold_sources", []))
    answerable = bool(item.get("answerable"))
    first_rank = next((rank for rank, s in enumerate(doc_ranking, 1) if s in gold), None)
    return {
        "id": item["id"],
        "category": item.get("category", ""),
        "answerable": answerable,
        "top1_score": round(float(score_row[order[0]]), 4),
        "top_k_sources": top_sources,
        "hit": bool(gold & set(top_sources)) if answerable else None,
        "all_gold_hit": gold <= set(top_sources) if answerable else None,
        "first_gold_doc_rank": first_rank if answerable else None,
    }


def summarize(rows: list) -> dict:
    answerable = [r for r in rows if r["answerable"]]
    multi = [r for r in answerable if r["category"] == "multi_source"]
    unanswerable = [r for r in rows if not r["answerable"]]

    def mean(values):
        values = list(values)
        return round(statistics.fmean(values), 4) if values else None

    by_category = {}
    for r in answerable:
        by_category.setdefault(r["category"], []).append(r["hit"])

    return {
        "n_answerable": len(answerable),
        "hit_at_k": mean(r["hit"] for r in answerable),
        "mrr": mean(1 / r["first_gold_doc_rank"] if r["first_gold_doc_rank"] else 0.0
                    for r in answerable),
        "multi_source_all_gold_at_k": mean(r["all_gold_hit"] for r in multi),
        "hit_at_k_by_category": {c: mean(v) for c, v in sorted(by_category.items())},
        # 점수 임계값(평가 계획 Phase 2)을 정할 때 참고: 두 값이 멀수록 걸러내기 쉽다.
        # 모델마다 점수 분포가 달라서 모델 간에 직접 비교하는 값은 아니다.
        "top1_score_answerable": mean(r["top1_score"] for r in answerable),
        "top1_score_unanswerable": mean(r["top1_score"] for r in unanswerable),
    }


# --- 문서 벡터: 단일 벡터(dense)와 토큰별 벡터(multi-vector) ---

class MultiVectors(NamedTuple):
    """late-interaction 모델의 문서 벡터. 문서마다 토큰 수가 달라서 전부 이어 붙이고
    offsets로 경계를 표시한다. 문서 i의 토큰은 tokens[offsets[i]:offsets[i + 1]]."""
    tokens: np.ndarray   # (전체 토큰 수, dim)
    offsets: np.ndarray  # (문서 수 + 1,)


def pack_multivectors(per_doc: list) -> MultiVectors:
    lengths = [len(e) for e in per_doc]
    if min(lengths) == 0:
        raise ValueError("토큰 벡터가 0개인 문서가 있습니다")
    offsets = np.concatenate([[0], np.cumsum(lengths)]).astype(np.int64)
    # 캐시 용량을 줄이려고 float16으로 저장한다. 새로 임베딩한 직후에도 같은 값으로
    # 채점하도록 여기서 바로 변환해, 캐시 사용 여부와 관계없이 점수가 같게 한다.
    return MultiVectors(np.concatenate(per_doc).astype(np.float16), offsets)


def maxsim_scores(queries: list, docs: MultiVectors) -> np.ndarray:
    """late-interaction(MaxSim) 점수: 질의 토큰마다 문서 토큰과의 최대 유사도를 구해 더한다."""
    tokens = docs.tokens.astype(np.float32)
    starts = docs.offsets[:-1]
    out = np.empty((len(queries), len(starts)), dtype=np.float32)
    for i, query in enumerate(queries):
        sims = np.asarray(query, dtype=np.float32) @ tokens.T  # (질의 토큰, 전체 문서 토큰)
        out[i] = np.maximum.reduceat(sims, starts, axis=1).sum(axis=0)
    return out


def score_all(query_vecs: list, doc_vecs) -> np.ndarray:
    """(질의 수, 청크 수) 점수 행렬."""
    if isinstance(doc_vecs, MultiVectors):
        return maxsim_scores(query_vecs, doc_vecs)
    return np.stack(query_vecs) @ doc_vecs.T  # 둘 다 정규화되어 있어 내적 = 코사인


def save_doc_vectors(path: Path, doc_vecs) -> None:
    if isinstance(doc_vecs, MultiVectors):
        np.savez(path, tokens=doc_vecs.tokens, offsets=doc_vecs.offsets)
    else:
        np.save(path, doc_vecs)


def load_doc_vectors(path: Path):
    if path.suffix == ".npz":
        data = np.load(path)
        return MultiVectors(data["tokens"], data["offsets"])
    return np.load(path)


def vector_stats(doc_vecs) -> dict:
    """벡터 DB에 저장될 벡터 수와 용량(float32 기준, Qdrant 기본 저장 형식)."""
    matrix = doc_vecs.tokens if isinstance(doc_vecs, MultiVectors) else doc_vecs
    count, dim = matrix.shape
    return {
        "vector_type": "multi" if isinstance(doc_vecs, MultiVectors) else "dense",
        "dim": int(dim),
        "stored_vectors": int(count),
        "vector_store_mb": round(count * dim * 4 / 2**20, 1),
    }


# --- 임베딩 백엔드 ---

def pick_device(requested: str) -> str:
    if requested != "auto":
        return requested
    import torch
    if torch.cuda.is_available():
        return "cuda"
    if torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def pick_dtype(requested: str, device: str) -> str:
    if requested != "auto":
        return requested
    return "float32" if device == "cpu" else "bfloat16"


class SentenceTransformerBackend:
    def __init__(self, spec: dict, device: str, dtype: str, batch_size: int | None):
        import torch
        from sentence_transformers import SentenceTransformer

        self.device = device
        self.query_prompt = spec.get("query_prompt")
        self.batch_size = batch_size or spec.get("batch_size", DEFAULT_BATCH_SIZE)
        self.model = SentenceTransformer(
            spec["hf_id"],
            device=device,
            model_kwargs={"dtype": getattr(torch, dtype)},
            truncate_dim=spec.get("truncate_dim"),
        )

    def encode_documents(self, texts: list) -> np.ndarray:
        return self.model.encode_document(
            texts, batch_size=self.batch_size, normalize_embeddings=True,
            convert_to_numpy=True, show_progress_bar=True)

    def encode_queries(self, texts: list) -> np.ndarray:
        kwargs = {"prompt": self.query_prompt} if self.query_prompt else {}
        return self.model.encode_query(
            texts, normalize_embeddings=True, convert_to_numpy=True, **kwargs)

    def truncation(self, texts: list) -> dict:
        """모델 입력 한도를 넘어 뒷부분이 잘리는 청크 수 (잘리면 비교가 불공정해진다)."""
        try:
            limit = self.model.max_seq_length
            lengths = [len(ids) for ids in self.model.tokenizer(texts)["input_ids"]]
        except Exception as e:  # 토크나이저 구조가 다른 모델은 건너뛴다
            return {"error": str(e)}
        return {
            "max_seq_length": limit,
            "longest_chunk_tokens": max(lengths),
            "truncated_chunks": sum(n > limit for n in lengths) if limit else 0,
        }

    def device_memory_mb(self) -> float | None:
        import torch
        if self.device == "mps":
            return round(torch.mps.driver_allocated_memory() / 2**20, 1)
        if self.device == "cuda":
            return round(torch.cuda.max_memory_allocated() / 2**20, 1)
        return None


class MultiVectorBackend(SentenceTransformerBackend):
    """late-interaction(ColBERT 계열) 모델. sentence-transformers 6.x의 MultiVectorEncoder가
    필요하다 (모듈 docstring의 임시 환경 실행 방법 참고). 출력 토큰 벡터는 이미 정규화되어 있다."""

    def __init__(self, spec: dict, device: str, dtype: str, batch_size: int | None):
        import torch
        try:
            from sentence_transformers import MultiVectorEncoder
        except ImportError:
            raise SystemExit(
                "MultiVectorEncoder가 없습니다 (sentence-transformers 6.x 필요). 다음처럼 실행하세요:\n"
                '  uv run --frozen --with "sentence-transformers==6.3.0" '
                "python -m app.scripts.compare_embeddings run " + spec["hf_id"])

        self.device = device
        self.query_prompt = None
        self.batch_size = batch_size or spec.get("batch_size", DEFAULT_BATCH_SIZE)
        self.model = MultiVectorEncoder(
            spec["hf_id"], device=device, model_kwargs={"dtype": getattr(torch, dtype)})

    def encode_documents(self, texts: list) -> MultiVectors:
        per_doc = self.model.encode_document(
            texts, batch_size=self.batch_size, convert_to_numpy=True, show_progress_bar=True)
        return pack_multivectors(per_doc)

    def encode_queries(self, texts: list) -> list:
        return self.model.encode_query(texts, convert_to_numpy=True)


def resolve_spec(name: str) -> dict:
    # 목록에 없는 이름은 Hugging Face 모델 id로 간주한다
    return dict(MODELS.get(name) or {"hf_id": name})


def safe_name(name: str) -> str:
    return name.replace("/", "__")


def library_versions() -> dict:
    """모델마다 실행 환경이 다를 수 있어(멀티벡터는 임시 환경) 결과에 함께 남긴다."""
    from importlib.metadata import PackageNotFoundError, version
    versions = {}
    for package in ("sentence-transformers", "transformers", "torch"):
        try:
            versions[package] = version(package)
        except PackageNotFoundError:
            versions[package] = None
    return versions


def peak_rss_mb() -> float:
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # macOS는 바이트, Linux는 킬로바이트 단위로 돌려준다
    return round(rss / 2**20 if sys.platform == "darwin" else rss / 2**10, 1)


# --- 명령 ---

def cmd_embed(args) -> None:
    """모델 하나를 임베딩하고 채점해 results/<모델>.json에 저장한다."""
    name = args.model
    spec = resolve_spec(name)

    docs = load_corpus()
    chunks = build_chunks(docs)
    dataset = load_dataset(Path(args.dataset), {d["source_path"] for d in docs})
    texts = [c["text"] for c in chunks]
    chunk_sources = [c["source"] for c in chunks]

    device = pick_device(args.device)
    dtype = pick_dtype(args.dtype, device)
    print(f"▶ {name}  device={device} dtype={dtype}  청크 {len(chunks)}개, 질문 {len(dataset)}개")

    started = time.perf_counter()
    if spec.get("multivector"):
        backend = MultiVectorBackend(spec, device, dtype, args.batch_size)
    else:
        backend = SentenceTransformerBackend(spec, device, dtype, args.batch_size)
    load_seconds = round(time.perf_counter() - started, 1)

    # 문서 벡터 캐시: 청크·모델 설정·dtype이 같으면 재사용한다
    chunks_sha = sha256_json(texts)
    cache_key = sha256_json({"spec": spec, "dtype": dtype, "chunks": chunks_sha})
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    suffix = ".npz" if spec.get("multivector") else ".npy"
    cache_vecs = CACHE_DIR / f"{safe_name(name)}{suffix}"
    cache_meta = CACHE_DIR / f"{safe_name(name)}.json"

    meta = json.loads(cache_meta.read_text()) if cache_meta.exists() else {}
    if meta.get("cache_key") == cache_key and cache_vecs.exists() and not args.no_cache:
        doc_vecs = load_doc_vectors(cache_vecs)
        index_seconds = meta["index_seconds"]
        print(f"  문서 벡터 캐시 사용 ({cache_vecs.name})")
    else:
        started = time.perf_counter()
        doc_vecs = backend.encode_documents(texts)
        index_seconds = round(time.perf_counter() - started, 1)
        save_doc_vectors(cache_vecs, doc_vecs)
        cache_meta.write_text(json.dumps(
            {"cache_key": cache_key, "index_seconds": index_seconds}, indent=2))
        print(f"  문서 임베딩 {index_seconds}s")

    # 운영처럼 질의를 1건씩 임베딩해 지연시간을 잰다. 첫 호출은 워밍업이라 제외한다.
    backend.encode_queries(["워밍업 질의"])
    query_vecs, latencies = [], []
    for item in dataset:
        started = time.perf_counter()
        query_vecs.append(backend.encode_queries([item["question"]])[0])
        latencies.append((time.perf_counter() - started) * 1000)
    scores = score_all(query_vecs, doc_vecs)

    rows = [score_question(item, scores[i], chunk_sources) for i, item in enumerate(dataset)]
    latencies.sort()
    result = {
        "model": name,
        "spec": spec,
        "device": device,
        "dtype": dtype,
        **vector_stats(doc_vecs),
        "n_chunks": len(chunks),
        "chunks_sha": chunks_sha,
        "dataset": os.path.relpath(Path(args.dataset).resolve(), ROOT),
        "dataset_sha": dataset_fingerprint(dataset),
        "top_k": TOP_K,
        "truncation": backend.truncation(texts),
        "load_seconds": load_seconds,
        "index_seconds": index_seconds,
        "query_latency_ms": {
            "p50": round(latencies[len(latencies) // 2], 1),
            "p95": round(latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))], 1),
        },
        "peak_rss_mb": peak_rss_mb(),
        "device_memory_mb": backend.device_memory_mb(),
        "metrics": summarize(rows),
        "per_question": rows,
        "library_versions": library_versions(),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    out = RESULTS_DIR / f"{safe_name(name)}.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    m = result["metrics"]
    print(f"  Hit@{TOP_K}={m['hit_at_k']}  MRR@{MRR_DEPTH}={m['mrr']}  → {out.relative_to(ROOT)}")


def cmd_run(args) -> None:
    """모델마다 새 프로세스로 embed를 실행한다. 한 프로세스에서 모델을 연달아 올리면
    이전 모델 메모리가 다 풀리지 않아 큰 모델(Qwen3-4B)에서 메모리가 모자랄 수 있다."""
    failed = []
    for name in args.models:
        cmd = [sys.executable, "-m", "app.scripts.compare_embeddings", "embed", name,
               "--device", args.device, "--dtype", args.dtype, "--dataset", args.dataset]
        if args.batch_size:
            cmd += ["--batch-size", str(args.batch_size)]
        if args.no_cache:
            cmd.append("--no-cache")
        if subprocess.run(cmd, cwd=ROOT).returncode != 0:
            print(f"⚠️  {name} 실패 — 다음 모델로 넘어갑니다")
            failed.append(name)
    cmd_report(argparse.Namespace(models=[m for m in args.models if m not in failed]))
    if failed:
        print(f"\n실패한 모델: {', '.join(failed)}")
        sys.exit(1)


def load_results(names: list | None) -> list:
    if names:
        paths = [RESULTS_DIR / f"{safe_name(n)}.json" for n in names]
        paths = [p for p in paths if p.exists()]
    else:
        paths = sorted(RESULTS_DIR.glob("*.json"))
    return [json.loads(p.read_text()) for p in paths]


def fmt(value, digits=3) -> str:
    if value is None:
        return "-"
    return f"{value:.{digits}f}" if isinstance(value, float) else str(value)


def build_report(results: list) -> str:
    results = sorted(results, key=lambda r: (r["metrics"]["hit_at_k"] or 0,
                                             r["metrics"]["mrr"] or 0), reverse=True)
    lines = []

    warnings = []
    for key, label in (("dataset_sha", "평가셋"), ("chunks_sha", "청크")):
        if len({r[key] for r in results}) > 1:
            warnings.append(f"> ⚠️ 모델마다 {label}이 다릅니다. 같은 조건으로 다시 실행해야 비교가 유효합니다.")
    if warnings:
        lines += warnings + [""]

    n = results[0]["metrics"]["n_answerable"]
    lines += [
        f"## 검색 품질 (답변 가능 {n}문항, 1문항 = {100 / n:.1f}%p)",
        "",
        f"| 모델 | Hit@{TOP_K} | MRR@{MRR_DEPTH} | 복수근거 전부@{TOP_K} | 정답 top1 점수 | 답변불가 top1 점수 |",
        "|---|---|---|---|---|---|",
    ]
    for r in results:
        m = r["metrics"]
        lines.append(
            f"| {r['model']} | {fmt(m['hit_at_k'])} | {fmt(m['mrr'])} "
            f"| {fmt(m['multi_source_all_gold_at_k'])} | {fmt(m['top1_score_answerable'])} "
            f"| {fmt(m['top1_score_unanswerable'])} |")

    categories = sorted({c for r in results for c in r["metrics"]["hit_at_k_by_category"]})
    lines += ["", f"## 유형별 Hit@{TOP_K}", "",
              "| 모델 | " + " | ".join(categories) + " |",
              "|---|" + "---|" * len(categories)]
    for r in results:
        by_cat = r["metrics"]["hit_at_k_by_category"]
        lines.append(f"| {r['model']} | " + " | ".join(fmt(by_cat.get(c)) for c in categories) + " |")

    lines += ["", "## 운영 비용", "",
              "벡터 용량은 Qdrant 기본 저장 형식(float32) 기준 추정치. "
              "멀티벡터는 청크마다 토큰 수만큼 벡터를 저장한다.", "",
              "| 모델 | 벡터 | 저장 벡터 수 | 벡터 용량(MB) | 로드(s) | 인덱싱(s) "
              "| 질의 p50/p95(ms) | RSS(MB) | GPU(MB) | 잘린 청크 |",
              "|---|---|---|---|---|---|---|---|---|---|"]
    for r in results:
        lat = r["query_latency_ms"]
        # 멀티벡터 지원 이전에 만든 결과는 단일 벡터 필드가 없으므로 청크 수로 계산한다
        stored = r.get("stored_vectors", r["n_chunks"])
        store_mb = r.get("vector_store_mb", round(stored * r["dim"] * 4 / 2**20, 1))
        kind = f"{r['dim']}/토큰" if r.get("vector_type") == "multi" else str(r["dim"])
        lines.append(
            f"| {r['model']} | {kind} | {stored:,} | {store_mb} "
            f"| {r['load_seconds']} | {r['index_seconds']} | {lat['p50']} / {lat['p95']} "
            f"| {fmt(r['peak_rss_mb'], 0)} | {fmt(r['device_memory_mb'], 0)} "
            f"| {r['truncation'].get('truncated_chunks', '?')} |")
    lines += ["", f"측정 환경: {results[0]['device']} / {results[0]['dtype']}. "
                  "질의 지연은 질의 임베딩 시간만 포함한다(검색 시간 제외)."]

    # 총점이 비슷할 때는 어느 문항에서 갈렸는지가 더 중요하다
    by_model = {r["model"]: {q["id"]: q for q in r["per_question"]} for r in results}
    ids = [q["id"] for q in results[0]["per_question"] if q["answerable"]]
    disagreements = [qid for qid in ids
                     if len({by_model[m][qid]["hit"] for m in by_model if qid in by_model[m]}) > 1]
    all_missed = [qid for qid in ids
                  if not any(by_model[m][qid]["hit"] for m in by_model if qid in by_model[m])]

    def cell(q):
        if q is None:
            return "-"
        rank = q["first_gold_doc_rank"]
        return ("✅" if q["hit"] else "❌") + (f" {rank}위" if rank else f" >{MRR_DEPTH}위")

    names = list(by_model)
    lines += ["", f"## 모델 간 결과가 갈린 문항 ({len(disagreements)}개)", "",
              "셀 = top-4 적중 여부 + 첫 정답 문서 순위", "",
              "| 문항 | " + " | ".join(names) + " |",
              "|---|" + "---|" * len(names)]
    for qid in disagreements:
        lines.append(f"| {qid} | " + " | ".join(cell(by_model[m].get(qid)) for m in names) + " |")
    if not disagreements:
        lines.append("| (없음) |" + " |" * len(names))
    if all_missed:
        who = "모든 모델이 놓친" if len(names) > 1 else "놓친"
        lines += ["", f"{who} 문항: {', '.join(all_missed)} "
                      "(gold_sources가 맞는지, 질문이 모호하지 않은지 먼저 확인)"]
    return "\n".join(lines) + "\n"


def cmd_report(args) -> None:
    results = load_results(getattr(args, "models", None))
    if not results:
        print(f"결과가 없습니다: {RESULTS_DIR.relative_to(ROOT)}")
        return
    report = "# 임베딩 모델 비교\n\n" + build_report(results)
    REPORT_PATH.write_text(report, encoding="utf-8")
    print("\n" + report)
    print(f"→ {REPORT_PATH.relative_to(ROOT)}")


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p):
        p.add_argument("--device", default="auto", help="auto | mps | cuda | cpu")
        p.add_argument("--dtype", default="auto",
                       help="auto(cpu는 float32, 그 외 bfloat16) | float32 | float16 | bfloat16")
        p.add_argument("--batch-size", type=int, default=None)
        p.add_argument("--dataset", default=str(DATASET_PATH))
        p.add_argument("--no-cache", action="store_true", help="문서 벡터 캐시 무시")

    p_run = sub.add_parser("run", help="여러 모델을 순서대로 비교")
    p_run.add_argument("models", nargs="+", help=f"{', '.join(MODELS)} 또는 HF 모델 id")
    add_common(p_run)
    p_run.set_defaults(func=cmd_run)

    p_embed = sub.add_parser("embed", help="모델 하나만 임베딩·채점 (run이 내부적으로 사용)")
    p_embed.add_argument("model")
    add_common(p_embed)
    p_embed.set_defaults(func=cmd_embed)

    p_report = sub.add_parser("report", help="저장된 결과로 비교표 생성")
    p_report.add_argument("models", nargs="*")
    p_report.set_defaults(func=cmd_report)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
