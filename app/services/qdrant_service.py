# backend/app/services/qdrant_service.py

import os
from qdrant_client import QdrantClient
from qdrant_client.http import models as qmodels
from typing import Dict, List, Optional

from ..core.taxonomy import LEVEL_TO_SUBCATEGORIES
from . import embedding_service

# --- 설정 ---
# 기본값은 docker-compose.yml의 qdrant 서비스(셀프호스팅)다.
QDRANT_URL = os.getenv("QDRANT_URL") or "http://localhost:6333"
# 셀프호스팅은 인증 없이 띄울 수 있으므로 키는 선택이다. 빈 값이면 None으로
# 바꿔 api-key 헤더를 아예 보내지 않는다.
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY") or None
# 인덱싱 스크립트(index_data.py)와 동일한 환경 변수를 공유합니다.
# 기본값은 KURE-v3 임베딩(2048차원) 컬렉션. 
COLLECTION_NAME = os.getenv("QDRANT_COLLECTION", "react-docs-kure-v3")

# --- Qdrant 클라이언트 초기화 ---
qdrant_client = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)


def _level_filter(level: str) -> Optional[qmodels.Filter]:
    """레벨에 해당하는 sub_category 필터를 만든다. 알 수 없는 레벨이면 None."""
    target_sub_categories = LEVEL_TO_SUBCATEGORIES.get(level)
    if not target_sub_categories:
        return None

    return qmodels.Filter(
        must=[
            qmodels.FieldCondition(
                key="sub_category",
                match=qmodels.MatchAny(any=target_sub_categories),
            )
        ]
    )


# 문서당 상한이 있을 때 처음에 받아 올 조각 수의 배수 (top_k=4면 32개)
CAP_OVERFETCH = 8


def _query_points(vector: List[float], top_k: int,
                  query_filter: Optional[qmodels.Filter],
                  max_per_source: Optional[int]) -> list:
    """점수순 상위 조각을 top_k개 고른다. max_per_source가 있으면 문서당 그 개수까지만 담는다.

    상한 적용은 넉넉히 받아 직접 거르고, 모자라면 더 받는다. Qdrant의 그룹 검색
    (query_points_groups)도 결과는 같지만 이 컬렉션에서 p50 77ms로, 일반 검색(7ms)보다
    훨씬 느렸다.
    """
    limit = top_k if max_per_source is None else top_k * CAP_OVERFETCH
    while True:
        ranked = qdrant_client.query_points(
            collection_name=COLLECTION_NAME,
            query=vector,
            limit=limit,
            query_filter=query_filter,
            with_payload=True,
        ).points
        if max_per_source is None:
            return ranked

        picked, per_source = [], {}
        for point in ranked:
            source = (point.payload or {}).get("source")
            per_source[source] = per_source.get(source, 0) + 1
            if per_source[source] <= max_per_source:
                picked.append(point)
        # 다 찼거나, 컬렉션을 끝까지 봤으면(요청보다 적게 옴) 멈춘다
        if len(picked) >= top_k or len(ranked) < limit:
            return picked[:top_k]
        limit *= 4


def search_similar(query: str, top_k: int = 5,
                   level: Optional[str] = None,
                   max_per_source: Optional[int] = None) -> List[Dict]:
    """질문과 의미가 가까운 문서 조각을 top_k개 반환합니다.

    파이프라인이 쓰는 get_contexts_by_level이 레벨 전량을 훑는 것과 달리,
    이쪽은 질의 임베딩 기반의 유사도 검색입니다. 튜터 챗이 사용합니다.

    Args:
        query: 사용자 질문.
        top_k: 가져올 문서 조각 수.
        level: 지정하면 해당 레벨의 문서로만 한정합니다.
        max_per_source: 지정하면 같은 문서(source)의 조각을 이 개수까지만 담습니다.
            긴 문서 하나가 top_k를 독점해 다른 근거 문서가 밀려나는 것을 막습니다.

    Returns:
        [{'text', 'title', 'source', 'sub_category', 'score'}] — 점수 내림차순.
        실패 시 빈 리스트.
    """
    query_filter = None
    if level is not None:
        query_filter = _level_filter(level)
        if query_filter is None:
            print(f"  > [Qdrant] 오류: 유효하지 않은 레벨입니다: {level}")
            return []

    try:
        vector = embedding_service.embed_query(query)
        points = _query_points(vector, top_k, query_filter, max_per_source)
    except Exception as e:
        # 검색이 실패해도 챗 자체는 답변할 수 있어야 하므로 빈 결과로 축약한다.
        print(f"  > [Qdrant] 유사도 검색 실패: {e}")
        return []

    results = []
    for point in points:
        payload = point.payload or {}
        results.append({
            "text": payload.get("text", ""),
            "title": payload.get("title", ""),
            "source": payload.get("source", ""),
            "sub_category": payload.get("sub_category", ""),
            "score": point.score,
        })
    return results


def get_contexts_by_level(level: str) -> Dict[str, str]:
    """
    주어진 레벨에 해당하는 모든 토픽과 그 컨텍스트를 Qdrant에서 가져옵니다.

    Args:
        level (str): "초급", "중급", "고급" 중 하나.

    Returns:
        Dict[str, str]: {'토픽 제목': '관련 문서 내용 전체'} 형태의 딕셔너리.
    """
    print(f"  > [Qdrant] '{level}' 레벨의 모든 컨텍스트 검색 시작...")

    # sub_category를 서버 사이드에서 필터링하고, 페이지네이션으로 전체를 순회합니다.
    scroll_filter = _level_filter(level)

    if scroll_filter is None:
        print(f"  > [Qdrant] 오류: 유효하지 않은 레벨입니다: {level}")
        return {}

    try:
        lessons_by_title: Dict[str, list] = {}
        offset = None
        while True:
            points, offset = qdrant_client.scroll(
                collection_name=COLLECTION_NAME,
                scroll_filter=scroll_filter,
                limit=256,
                offset=offset,
                with_payload=True,
            )
            for point in points:
                payload = point.payload or {}
                title = payload.get('title')
                if title:
                    lessons_by_title.setdefault(title, []).append(payload.get('text', ''))
            if offset is None:
                break

        # 그룹화된 텍스트 조각들을 하나의 긴 컨텍스트 문자열로 합칩니다.
        final_contexts = {}
        for title, texts in lessons_by_title.items():
            final_contexts[title] = "\n\n---\n\n".join(texts)

        print(f"  > [Qdrant] '{level}' 레벨에서 {len(final_contexts)}개의 토픽 컨텍스트를 성공적으로 가져왔습니다.")
        return final_contexts

    except Exception as e:
        print(f"  > [Qdrant] 오류 발생: {e}")
        return {}
