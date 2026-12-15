# app/services/embedding_service.py
"""로컬 임베딩 모델(KURE-v3)로 벡터를 만든다.

React 문서 인덱싱(index_data.py), 업로드 문서(document_service), 검색(qdrant_service)이
모두 이 모듈을 거친다.

- 문서와 질의를 다르게 임베딩한다. KURE-v3는 문서 앞에 "passage: ", 질의 앞에 "query: "가
  붙어야 제 성능이 나오며, sentence-transformers의 encode_document / encode_query가 모델
  설정대로 붙인다. 그래서 문서는 embed_texts, 질의는 embed_query로만 임베딩해야 한다.
- 청크 크기는 지금처럼 tiktoken(cl100k_base) 기준으로 센다. 
- 모델은 처음 쓸 때 한 번 메모리에 올린다(약 2.6GB, 수 초). 서버는 기동 시 warmup()으로
  미리 올려 첫 질문이 느려지지 않게 한다.
"""
import os
import threading
from typing import List, Sequence

import tiktoken

EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL") or "nlpai-lab/KURE-v3"

# KURE-v3의 출력 차원. Qdrant 컬렉션 생성 시 이 값을 쓴다.
# 다른 모델로 바꾸면 이 값도 바꿔야 하며, 다르면 모델 로드 시점에 오류를 낸다.
EMBEDDING_DIMENSION = 2048

# 비워 두면 cuda → mps(Apple GPU) → cpu 순으로 고른다.
EMBEDDING_DEVICE = os.getenv("EMBEDDING_DEVICE") or None
EMBEDDING_BATCH_SIZE = int(os.getenv("EMBEDDING_BATCH_SIZE") or 8)

# split_text_by_tokens의 기본 조각 크기(tiktoken 기준). 질의가 비정상적으로 길 때만 쓰인다.
MAX_TOKENS_PER_INPUT = 8000


class EmbeddingError(Exception):
    """임베딩 생성 실패."""


_model = None
_model_lock = threading.Lock()
_encoding: "tiktoken.Encoding | None" = None


# --- 모델 로드 ---

def _pick_device() -> str:
    if EMBEDDING_DEVICE:
        return EMBEDDING_DEVICE
    import torch
    if torch.cuda.is_available():
        return "cuda"
    if torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def _load_model():
    
    import torch
    from sentence_transformers import SentenceTransformer

    device = _pick_device()
    # 비교 평가와 같은 정밀도: GPU는 bfloat16, CPU는 float32(CPU의 bfloat16은 오히려 느리다)
    dtype = torch.float32 if device == "cpu" else torch.bfloat16
    try:
        model = SentenceTransformer(EMBEDDING_MODEL, device=device,
                                    model_kwargs={"dtype": dtype})
    except Exception as e:
        raise EmbeddingError(f"임베딩 모델 로드 실패({EMBEDDING_MODEL}): {e}") from e

    dimension = len(model.encode_query(["차원 확인"], convert_to_numpy=True)[0])
    if dimension != EMBEDDING_DIMENSION:
        raise EmbeddingError(
            f"{EMBEDDING_MODEL}의 출력 차원({dimension})이 EMBEDDING_DIMENSION"
            f"({EMBEDDING_DIMENSION})과 다릅니다. Qdrant 컬렉션 차원과 맞춰야 합니다.")
    return model


def _get_model():
    """모델을 한 번만 로드한다. 동시 요청이 와도 두 번 로드하지 않도록 잠근다."""
    global _model
    if _model is None:
        with _model_lock:
            if _model is None:
                _model = _load_model()
    return _model


def warmup() -> None:
    """서버 기동 시 모델을 미리 올린다."""
    _get_model()


# --- 토큰 계산 (청킹용) ---

def _get_encoding() -> "tiktoken.Encoding":
    global _encoding
    if _encoding is None:
        _encoding = tiktoken.get_encoding("cl100k_base")
    return _encoding


def count_tokens(text: str) -> int:
    return len(_get_encoding().encode(text))


def split_text_by_tokens(text: str,
                         max_tokens: int = MAX_TOKENS_PER_INPUT) -> List[str]:
    """텍스트를 max_tokens 이하 조각들로 나눈다.

    문단(빈 줄) 경계를 우선 지키고, 문단 하나가 한도를 넘을 때만 토큰 단위로
    강제 분할한다. 한도 이하면 원문을 그대로 담은 1개짜리 리스트를 반환한다.
    """
    if not text:
        return []
    if count_tokens(text) <= max_tokens:
        return [text]

    encoding = _get_encoding()
    separator = "\n\n"
    # 문단을 도로 이을 때 들어가는 구분자도 예산에 넣어야 한도가 보장된다
    separator_tokens = len(encoding.encode(separator))

    pieces: List[str] = []
    buffer: List[str] = []
    buffer_tokens = 0

    for paragraph in text.split(separator):
        paragraph_tokens = len(encoding.encode(paragraph))

        if paragraph_tokens > max_tokens:
            # 문단 하나로도 한도를 넘으면 토큰 단위로 잘라낸다
            if buffer:
                pieces.append(separator.join(buffer))
                buffer, buffer_tokens = [], 0
            tokens = encoding.encode(paragraph)
            for start in range(0, len(tokens), max_tokens):
                pieces.append(encoding.decode(tokens[start:start + max_tokens]))
            continue

        added_tokens = paragraph_tokens + (separator_tokens if buffer else 0)
        if buffer and buffer_tokens + added_tokens > max_tokens:
            pieces.append(separator.join(buffer))
            buffer, buffer_tokens = [], 0
            added_tokens = paragraph_tokens

        buffer.append(paragraph)
        buffer_tokens += added_tokens

    if buffer:
        pieces.append(separator.join(buffer))

    return pieces


# --- 임베딩 ---

def _check_model_limit(model, texts: Sequence[str]) -> None:
    """모델 입력 한도를 넘는 텍스트를 거부한다.

    sentence-transformers는 한도를 넘는 입력을 오류 없이 뒷부분을 잘라 버린다.
    그러면 청크 뒷부분이 검색에 반영되지 않으므로, 조용히 잘리기 전에 막는다.
    """
    limit = getattr(model, "max_seq_length", None)
    if not limit:
        return
    lengths = [len(ids) for ids in model.tokenizer(list(texts))["input_ids"]]
    longest = max(lengths)
    if longest > limit:
        raise EmbeddingError(
            f"입력 하나가 모델 한도({limit} 토큰)를 넘습니다({longest} 토큰). "
            "split_text_by_tokens()로 먼저 쪼개세요.")


def embed_texts(texts: Sequence[str], show_progress: bool = False) -> List[List[float]]:
    """문서(청크)들을 임베딩한다. 입력 순서가 그대로 유지된다."""
    if not texts:
        return []

    model = _get_model()
    _check_model_limit(model, texts)
    try:
        vectors = model.encode_document(
            list(texts), batch_size=EMBEDDING_BATCH_SIZE, normalize_embeddings=True,
            convert_to_numpy=True, show_progress_bar=show_progress)
    except Exception as e:
        raise EmbeddingError(f"임베딩 생성 중 오류: {e}") from e
    return vectors.tolist()


def embed_query(text: str) -> List[float]:
    """검색 질의 하나를 임베딩한다.

    질의가 한도를 넘는 경우는 사실상 없지만, 그럴 때 오류를 내기보다
    앞부분만 써서 검색을 계속하는 편이 낫다.
    """
    pieces = split_text_by_tokens(text)
    if not pieces:
        raise EmbeddingError("빈 질의는 임베딩할 수 없습니다.")

    model = _get_model()
    try:
        vectors = model.encode_query(
            pieces[:1], normalize_embeddings=True, convert_to_numpy=True)
    except Exception as e:
        raise EmbeddingError(f"질의 임베딩 중 오류: {e}") from e
    return vectors[0].tolist()
