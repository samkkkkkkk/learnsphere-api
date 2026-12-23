# tests/test_embedding_service.py
"""임베딩 서비스 테스트. 실제 모델(KURE-v3, 약 2.6GB) 대신 가짜 모델을 쓴다."""
import numpy as np
import pytest

from app.services import embedding_service


class _FakeModel:
    """호출을 기록하는 가짜 SentenceTransformer.

    토크나이저는 공백 단위로 세고, 벡터는 [텍스트 길이, 0]이라 순서를 식별할 수 있다.
    """
    max_seq_length = 50

    def __init__(self):
        self.calls = []

    def tokenizer(self, texts):
        return {"input_ids": [text.split() for text in texts]}

    def _vectors(self, texts):
        return np.array([[float(len(text)), 0.0] for text in texts])

    def encode_document(self, texts, **kwargs):
        self.calls.append(("document", list(texts), kwargs))
        return self._vectors(texts)

    def encode_query(self, texts, **kwargs):
        self.calls.append(("query", list(texts), kwargs))
        return self._vectors(texts)


@pytest.fixture()
def model(monkeypatch):
    fake = _FakeModel()
    monkeypatch.setattr(embedding_service, "_model", fake)
    return fake


# --- 문서 / 질의 구분 (KURE-v3는 passage:/query: 접두어가 달라야 한다) ---

def test_embed_texts_uses_document_encoding(model):
    vectors = embedding_service.embed_texts(["a", "bb", "ccc"])

    kind, texts, kwargs = model.calls[0]
    assert kind == "document"
    assert texts == ["a", "bb", "ccc"]
    assert kwargs["normalize_embeddings"] is True
    # 순서 유지 + 직렬화 가능한 파이썬 리스트로 반환
    assert vectors == [[1.0, 0.0], [2.0, 0.0], [3.0, 0.0]]
    assert isinstance(vectors[0][0], float)


def test_embed_query_uses_query_encoding(model):
    vector = embedding_service.embed_query("useEffect 정리 함수")

    kind, texts, kwargs = model.calls[0]
    assert kind == "query"
    assert texts == ["useEffect 정리 함수"]
    assert kwargs["normalize_embeddings"] is True
    assert vector == [float(len("useEffect 정리 함수")), 0.0]


def test_embed_texts_empty_input_does_not_load_model(monkeypatch):
    monkeypatch.setattr(embedding_service, "_model", None)

    def _no_load():
        raise AssertionError("빈 입력에 모델을 로드하면 안 된다")

    monkeypatch.setattr(embedding_service, "_load_model", _no_load)
    assert embedding_service.embed_texts([]) == []


# --- 입력 한도 ---

def test_embed_texts_rejects_input_over_model_limit(model):
    """sentence-transformers는 한도를 넘으면 조용히 잘라내므로 그 전에 막는다."""
    too_long = "토큰 " * (_FakeModel.max_seq_length + 1)

    with pytest.raises(embedding_service.EmbeddingError, match="토큰"):
        embedding_service.embed_texts(["짧은 글", too_long])

    assert model.calls == []  # 모델을 호출하지 않는다


def test_embed_query_truncates_instead_of_failing(model):
    """질의가 한도를 넘어도 오류 대신 앞부분으로 검색을 이어간다."""
    huge_query = "리액트 " * 10000

    embedding_service.embed_query(huge_query)

    _, texts, _ = model.calls[0]
    assert len(texts) == 1
    assert embedding_service.count_tokens(texts[0]) <= embedding_service.MAX_TOKENS_PER_INPUT


def test_embed_texts_wraps_model_error(monkeypatch):
    class _BoomModel(_FakeModel):
        def encode_document(self, texts, **kwargs):
            raise RuntimeError("MPS out of memory")

    monkeypatch.setattr(embedding_service, "_model", _BoomModel())

    with pytest.raises(embedding_service.EmbeddingError, match="out of memory"):
        embedding_service.embed_texts(["x"])


# --- 모델 로드 ---

def test_model_is_loaded_once(monkeypatch):
    loads = []
    monkeypatch.setattr(embedding_service, "_model", None)
    monkeypatch.setattr(embedding_service, "_load_model",
                        lambda: loads.append(1) or _FakeModel())

    embedding_service.embed_query("a")
    embedding_service.embed_texts(["b"])

    assert len(loads) == 1


def test_dimension_mismatch_is_rejected(monkeypatch):
    """Qdrant 컬렉션 차원과 모델 출력 차원이 다르면 적재 단계가 아니라 로드 시점에 막는다."""
    import sentence_transformers

    class _SmallModel(_FakeModel):
        def __init__(self, *args, **kwargs):
            super().__init__()

    monkeypatch.setattr(sentence_transformers, "SentenceTransformer", _SmallModel)
    monkeypatch.setattr(embedding_service, "EMBEDDING_MODEL", "some/other-model")
    monkeypatch.setattr(embedding_service, "EMBEDDING_DEVICE", "cpu")

    with pytest.raises(embedding_service.EmbeddingError, match="차원"):
        embedding_service._load_model()


# --- 청킹용 토큰 분할 (tiktoken 기준) ---

def test_split_returns_original_when_within_limit():
    assert embedding_service.split_text_by_tokens("짧은 글") == ["짧은 글"]


def test_split_keeps_every_piece_within_limit():
    # 문단 여러 개로 이루어진 긴 텍스트
    text = "\n\n".join([f"문단 {i} " + "React 상태 관리 " * 50 for i in range(40)])

    pieces = embedding_service.split_text_by_tokens(text, max_tokens=500)

    assert len(pieces) > 1
    assert all(embedding_service.count_tokens(p) <= 500 for p in pieces)


def test_split_hard_splits_single_oversized_paragraph():
    """문단 경계가 없어도 한도를 지켜야 한다."""
    text = "리액트 " * 3000  # 빈 줄 없는 한 덩어리

    pieces = embedding_service.split_text_by_tokens(text, max_tokens=200)

    assert len(pieces) > 1
    assert all(embedding_service.count_tokens(p) <= 200 for p in pieces)


def test_split_counts_paragraph_separators():
    """문단을 도로 이을 때 들어가는 \\n\\n 토큰까지 예산에 넣어야 한도가 지켜진다."""
    # 짧은 문단이 많이 쌓이는 경우 — 구분자 누적을 빼먹으면 한도를 넘는다
    text = "\n\n".join("가" for _ in range(300))

    pieces = embedding_service.split_text_by_tokens(text, max_tokens=30)

    assert all(embedding_service.count_tokens(p) <= 30 for p in pieces)


def test_split_preserves_content():
    text = "\n\n".join(f"단락{i}" for i in range(200))

    joined = "".join(embedding_service.split_text_by_tokens(text, max_tokens=50))

    # 조각을 이으면 원문의 모든 단락이 남아 있어야 한다
    for i in range(200):
        assert f"단락{i}" in joined
