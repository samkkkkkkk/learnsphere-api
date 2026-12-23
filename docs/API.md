# API 문서

[← README로 돌아가기](../README.md)

서버를 실행하면 http://127.0.0.1:8000/docs 에서 요청과 응답 스키마를 확인하고 직접 호출할 수 있습니다.

## 인증

| 체계 | 헤더 | 적용 대상 |
|---|---|---|
| 학습자 | `Authorization: Bearer <JWT>` | `/chat/*`, `/learning/*`, `/auth/me` |
| 관리자 | `X-Admin-API-Key` (`.env`의 `ADMIN_API_KEY`) | `/admin/*`, `/webhooks/*` |

레슨 조회, 가입, 로그인은 인증 없이 호출할 수 있습니다. 대화와 학습 기록은 본인 소유인지 확인합니다.

## 공개

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/api/health` | 헬스 체크 |
| GET | `/api/v1/lessons` | 레벨별 레슨 목록 |
| GET | `/api/v1/lessons/{lesson_id}` | 레슨 상세 (활성 버전) |
| GET | `/api/v1/contents/{subject_name}` | 과목별 콘텐츠 메타데이터 |
| POST | `/api/v1/auth/signup` | 가입 후 JWT 발급 |
| POST | `/api/v1/auth/login` | 로그인 후 JWT 발급 |

## 학습자

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/api/v1/auth/me` | 내 정보 |
| POST · GET | `/api/v1/chat/sessions` | 대화 생성(레슨 연결 가능) · 내 대화 목록 |
| DELETE | `/api/v1/chat/sessions/{id}` | 대화와 메시지 삭제 |
| GET | `/api/v1/chat/sessions/{id}/messages` | 메시지 목록 |
| POST | `/api/v1/chat/sessions/{id}/stream` | 질문 전송 (SSE 스트리밍) |
| POST | `/api/v1/chat/sessions/{id}/messages` | 질문 전송 (스트리밍 없음) |
| POST · GET · PATCH · DELETE | `/api/v1/learning/goals[/{id}]` | 학습 목표 |
| POST · GET · PATCH · DELETE | `/api/v1/learning/schedules[/{id}]` | 학습 일정 |
| GET | `/api/v1/learning/dashboard` | 진도율과 통계 |
| POST | `/api/v1/learning/feedback` | AI 학습 피드백 |
| PUT | `/api/v1/learning/lesson-progress/{lesson_id}` | 레슨 진도 기록 |
| GET | `/api/v1/learning/lesson-progress` | 레슨 진도 조회 |
| POST | `/api/v1/learning/lesson-progress/import` | 브라우저에 저장된 퀴즈 기록 이관 |
| POST | `/api/v1/learning/import` | 브라우저에 저장된 목표·일정 이관 |

## 관리자

| 메서드 | 경로 | 설명 |
|---|---|---|
| POST | `/api/v1/admin/generate-all-content` | 전체 레슨 재생성 (백그라운드, 이미 실행 중이면 409) |
| GET | `/api/v1/admin/generations` | 생성 세대 목록 |
| GET | `/api/v1/admin/generations/{id}` | 세대 상세 (실패 토픽, 프롬프트, 파라미터) |
| POST | `/api/v1/admin/generations/{id}/activate` | 해당 세대로 일괄 전환 |
| GET | `/api/v1/admin/lessons/{id}/versions` | 레슨 버전 목록 |
| POST | `/api/v1/admin/lessons/{id}/restore` | 특정 버전으로 복원 |
| POST | `/api/v1/admin/documents` | 문서 업로드 (202 응답 후 백그라운드 처리) |
| GET | `/api/v1/admin/documents` | 업로드 문서 목록 |
| GET | `/api/v1/admin/documents/{id}` | 문서 처리 상태 |
| DELETE | `/api/v1/admin/documents/{id}` | 문서와 벡터 삭제 |
| POST | `/api/v1/webhooks/content-updated` | 원본 변경 알림을 받아 전체 레슨 재생성 |

## 튜터 스트리밍 이벤트

`/stream`은 `text/event-stream`으로 세 종류의 이벤트를 보냅니다.

```
data: {"type": "token", "content": "답변 조각"}
data: {"type": "done", "sources": [...]}
data: {"type": "error", "detail": "오류 안내"}
```

## 답변 출처

`sources`는 객체 배열이며 일반 응답, 스트리밍, 메시지 목록에서 형식이 같습니다.

```json
{ "title": "You Might Not Need an Effect", "lesson_id": 42, "level": "고급" }
```

- 답변을 저장할 때 한 번 연결해 함께 저장합니다 (`crud_lessons.resolve_source_lessons`).
- 출처 제목을 `lessons.topic`과 먼저 비교하고, 없으면 원문 파일명을 `lessons.slug`와 비교합니다.
- 보관됐거나 활성 버전이 없는 레슨에는 연결하지 않습니다. 이때 `lesson_id`와 `level`은 `null`입니다.
- 이 형식을 쓰기 전에 저장된 문자열 출처는 읽을 때 `{ "title": ... }` 형태로 변환합니다.

## 문서 업로드

pdf, md, txt 파일을 올리면 백그라운드에서 청킹, 임베딩, Qdrant 인덱싱을 진행합니다.

```bash
curl -X POST http://127.0.0.1:8000/api/v1/admin/documents \
  -H "X-Admin-API-Key: $ADMIN_API_KEY" -F "file=@guide.md"
```

- 상태는 `pending → processing → completed` 또는 `failed`로 바뀝니다.
- 파일 크기는 20MB까지이고, 같은 파일명이 이미 있으면 409를 반환합니다.
- React 문서와 분리된 컬렉션(`QDRANT_DOCS_COLLECTION`)에 저장되어 기존 검색과 레슨 생성에 영향을 주지 않습니다.
