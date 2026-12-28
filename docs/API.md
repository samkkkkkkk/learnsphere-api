# API 문서

[← README로 돌아가기](../README.md)

서버를 실행하면 http://127.0.0.1:8000/docs 에서 직접 호출할 수 있습니다.

[레슨](#레슨) · [계정](#계정) · [튜터 챗](#튜터-챗) · [학습 관리](#학습-관리) · [관리자](#관리자)

## 인증

| 체계 | 헤더 | 적용 대상 |
|---|---|---|
| 학습자 | `Authorization: Bearer <JWT>` | `/chat/*`, `/learning/*`, `/auth/me` |
| 관리자 | `X-Admin-API-Key` (`.env`의 `ADMIN_API_KEY`) | `/admin/*`, `/webhooks/*` |

## 공통 오류

```json
{ "detail": "접근할 수 없는 대화입니다." }
```

| 상태 | 의미 |
|---|---|
| `401` | 인증 정보가 없거나 유효하지 않음 |
| `403` | 본인 소유가 아니거나 없는 대화·목표·일정 |
| `413` | 요청이 너무 큼 (일반 1MB, 문서 파일 20MB) |
| `422` | 필수 입력값이 없거나 형식에 맞지 않음 |
| `429` | 횟수 제한 초과 (`Retry-After` 헤더에 기다릴 시간(초)) |

---

## 레슨

| 메서드 | 경로 | 설명 | 응답 |
|---|---|---|---|
| GET | `/api/health` | 헬스 체크 | `200` `{ "status": "ok" }` |
| GET | `/api/v1/lessons` | 레벨별 레슨 목록 | `200` |
| GET | `/api/v1/lessons/{lesson_id}` | 레슨 상세 | `200`, `404` 레슨 없음 |
| GET | `/api/v1/contents/{subject_name}` | 과목별 콘텐츠 | `200` |

**응답: 레슨 목록**

```json
{
  "초급": [{ "id": 1, "title": "빠르게 시작하기", "number": 1 }],
  "고급": [{ "id": 42, "title": "Effect가 필요하지 않은 경우", "number": 1 }]
}
```

**응답: 레슨 상세**

```json
{
  "id": 42,
  "level": "고급",
  "title": "Effect가 필요하지 않은 경우",
  "core_concepts": "Effect는 React 바깥의 시스템과...",
  "code_examples": [{ "description": "렌더링 중에 계산하기", "code": "const fullName = ..." }],
  "quizzes": [{ "question": "...", "answer": "...", "explanation": "..." }],
  "version_id": 87,
  "updated_at": "2026-12-28T15:58:22.513810"
}
```

**응답: 과목별 콘텐츠**

```json
[{ "title": "Quick Start", "main_category": "학습 과정 (Learn)", "sub_category": "1단계: 사전 준비 ⚙️", "topic_group": null }]
```

---

## 계정

| 메서드 | 경로 | 설명 | 응답 |
|---|---|---|---|
| POST | `/api/v1/auth/signup` | 가입 | `201`, `409` 이미 가입된 이메일 |
| POST | `/api/v1/auth/login` | 로그인 | `200`, `401` 이메일 또는 비밀번호 오류 |
| GET | `/api/v1/auth/me` | 내 정보 (JWT 필요) | `200` |

**요청: 가입** (로그인은 `email`, `password`만)

```json
{
  "email": "learner@example.com",
  "password": "password123",
  "nickname": "학습자"
}
```

**응답: 가입, 로그인**

```json
{ "access_token": "eyJhbGciOiJIUzI1NiIs...", "token_type": "bearer" }
```

**응답: 내 정보**

```json
{ "id": 1, "email": "learner@example.com", "nickname": "학습자", "created_at": "2026-12-28T15:49:22.764965" }
```

---

## 튜터 챗

### 대화

| 메서드 | 경로 | 설명 | 응답 |
|---|---|---|---|
| POST | `/api/v1/chat/sessions` | 대화 생성 | `201`, `404` 레슨 없음 |
| GET | `/api/v1/chat/sessions` | 내 대화 목록 | `200` |
| DELETE | `/api/v1/chat/sessions/{session_id}` | 대화와 메시지 삭제 | `204` |

**요청: 대화 생성**

```json
{ "lesson_id": 42 }
```

**응답: 대화**

```json
{
  "id": 7,
  "title": null,
  "lesson_id": 42,
  "created_at": "2026-12-28T15:49:23.219363",
  "updated_at": "2026-12-28T15:49:23.219366"
}
```

### 메시지

| 메서드 | 경로 | 설명 | 응답 |
|---|---|---|---|
| POST | `/api/v1/chat/sessions/{session_id}/stream` | 질문 전송 (SSE) | `200` |
| POST | `/api/v1/chat/sessions/{session_id}/messages` | 질문 전송 (일반) | `200`, `502` 생성 실패 |
| GET | `/api/v1/chat/sessions/{session_id}/messages` | 메시지 목록 | `200` |

**요청: 질문 전송** (두 방식 공통, `message` 최대 2,000자)

```json
{ "message": "Effect는 언제 써?" }
```

**응답: 질문 전송 (SSE)**

```
data: {"type": "token", "content": "답변 조각"}
data: {"type": "done", "sources": [...]}
data: {"type": "error", "detail": "오류 안내"}
```

**응답: 질문 전송 (일반)**

```json
{
  "answer": "Effect는 외부 시스템과 동기화할 때 씁니다...",
  "sources": [
    { "title": "You Might Not Need an Effect", "lesson_id": 42, "level": "고급" },
    { "title": "useEffect", "lesson_id": null, "level": null }
  ]
}
```

**응답: 메시지 목록**

```json
[
  {
    "id": 2,
    "role": "assistant",
    "content": "Effect는 외부 시스템과 동기화할 때 씁니다...",
    "sources": [{ "title": "You Might Not Need an Effect", "lesson_id": 42, "level": "고급" }],
    "created_at": "2026-12-28T15:49:26.232568"
  }
]
```

---

## 학습 관리

### 목표

| 메서드 | 경로 | 설명 | 응답 |
|---|---|---|---|
| POST | `/api/v1/learning/goals` | 생성 | `201` |
| GET | `/api/v1/learning/goals` | 목록 | `200` |
| PATCH | `/api/v1/learning/goals/{goal_id}` | 수정 (바꿀 필드만 전송) | `200` |
| DELETE | `/api/v1/learning/goals/{goal_id}` | 목표와 일정 삭제 | `204` |

**요청: 목표 생성** (`description` 최대 2,000자)

```json
{
  "title": "React 고급 과정 끝내기",
  "category": "programming",
  "deadline": "2027-01-31",
  "daily_study_time": 60,
  "description": "퇴근 후 한 시간씩",
  "linked_level": "고급"
}
```

**응답: 목표**

```json
{
  "id": 3,
  "title": "React 고급 과정 끝내기",
  "category": "programming",
  "description": "퇴근 후 한 시간씩",
  "deadline": "2027-01-31",
  "daily_study_time": 60,
  "linked_level": "고급",
  "progress": 25.0,
  "progress_detail": { "schedule_done": 1, "schedule_total": 2, "lesson_done": 2, "lesson_total": 10 },
  "created_at": "2026-12-28T15:49:23.264725"
}
```

### 일정

| 메서드 | 경로 | 설명 | 응답 |
|---|---|---|---|
| POST | `/api/v1/learning/schedules` | 생성 | `201` |
| GET | `/api/v1/learning/schedules?start=2026-12-27&end=2027-01-02` | 목록 (`start`, `end`는 선택) | `200` |
| PATCH | `/api/v1/learning/schedules/{schedule_id}` | 수정 (바꿀 필드만 전송) | `200` |
| DELETE | `/api/v1/learning/schedules/{schedule_id}` | 삭제 | `204` |

**요청: 일정 생성**

```json
{
  "goal_id": 3,
  "date": "2026-12-28",
  "time": "20:00",
  "content": "Effect 복습",
  "duration_minutes": 60
}
```

**요청: 일정 수정** (`goal_id`를 제외한 생성 필드와 `completed`)

```json
{ "completed": true }
```

**응답: 일정**

```json
{
  "id": 11,
  "goal_id": 3,
  "date": "2026-12-28",
  "time": "20:00",
  "content": "Effect 복습",
  "duration_minutes": 60,
  "completed": false,
  "created_at": "2026-12-28T15:49:23.270911"
}
```

### 대시보드와 피드백

| 메서드 | 경로 | 설명 | 응답 |
|---|---|---|---|
| GET | `/api/v1/learning/dashboard` | 진도율과 통계 | `200` |
| POST | `/api/v1/learning/feedback` | AI 학습 피드백 | `200`, `502` 생성 실패 |

**응답: 대시보드**

```json
{
  "overall_progress": 42.5,
  "completed_goals": 1,
  "total_goals": 3,
  "weekly_hours": 3.5,
  "weekly_pattern": [0.0, 1.0, 0.5, 0.0, 2.0, 0.0, 0.0],
  "current_streak": 2,
  "best_streak": 5
}
```

**요청: 피드백**

```json
{ "feedback_type": "progress" }
```

**응답: 피드백**

```json
{ "answer": "## 진도 리포트\n\n..." }
```

### 레슨 진도

| 메서드 | 경로 | 설명 | 응답 |
|---|---|---|---|
| PUT | `/api/v1/learning/lesson-progress/{lesson_id}` | 기록 (있으면 덮어씀) | `200`, `404` 레슨 없음 |
| GET | `/api/v1/learning/lesson-progress` | 조회 | `200` |

**요청: 진도 기록**

```json
{
  "done": 3,
  "correct": 2,
  "total": 3,
  "completed": true
}
```

**응답: 진도**

```json
{ "lesson_id": 42, "done": 3, "correct": 2, "total": 3, "completed": true, "completed_at": "2026-12-28T15:49:23.283779" }
```

### 브라우저 기록 이관

| 메서드 | 경로 | 설명 | 응답 |
|---|---|---|---|
| POST | `/api/v1/learning/lesson-progress/import` | 퀴즈 기록 이관 | `200` |
| POST | `/api/v1/learning/import` | 목표·일정 이관 | `200` |

**요청: 퀴즈 기록 이관**

```json
{
  "items": [{ "lesson_id": 42, "done": 3, "correct": 2, "total": 3, "completed": true }]
}
```

**응답: 퀴즈 기록 이관**

```json
{ "created": 1, "updated": 0, "skipped": 0 }
```

**요청: 목표·일정 이관**

```json
{
  "goals": [
    { "local_id": 1, "title": "React 고급 과정 끝내기", "category": "programming", "deadline": "2027-01-31", "daily_study_time": 60 }
  ],
  "schedules": [
    { "local_goal_id": 1, "date": "2026-12-28", "time": "20:00", "content": "Effect 복습", "duration_minutes": 60, "completed": true }
  ]
}
```

**응답: 목표·일정 이관**

```json
{ "goals_created": 1, "schedules_created": 1, "schedules_skipped": 0 }
```

---

## 관리자

### 레슨 생성과 세대

| 메서드 | 경로 | 설명 | 응답 |
|---|---|---|---|
| POST | `/api/v1/admin/generate-all-content` | 전체 레슨 재생성 (백그라운드) | `200`, `409` 이미 실행 중 |
| POST | `/api/v1/webhooks/content-updated` | 원본 변경 알림을 받아 재생성 | `200`, `409` 이미 실행 중 |
| GET | `/api/v1/admin/generations` | 세대 목록 | `200` |
| GET | `/api/v1/admin/generations/{generation_id}` | 세대 상세 | `200`, `404` 세대 없음 |
| POST | `/api/v1/admin/generations/{generation_id}/activate` | 해당 세대로 전환 | `200`, `400` 전환할 버전 없음, `404` 세대 없음 |

요청 본문은 없습니다.

**응답: 레슨 재생성, 원본 변경 알림**

```json
{ "message": "전체 콘텐츠 생성 작업이 백그라운드에서 시작되었습니다. ...", "generation_id": 4 }
```

**응답: 세대** (`failed_topics`, `prompt`, `params`는 상세 조회에만 포함)

```json
{
  "id": 4,
  "source": "pipeline",
  "status": "completed",
  "created_by": "admin",
  "started_at": "2026-12-28T15:49:22.513304",
  "completed_at": "2026-12-28T16:20:10.514093",
  "total_topics": 47,
  "succeeded": 46,
  "failed_count": 1,
  "failed_topics": [{ "level": "초급", "topic": "Quick Start", "error": "실패 원인" }],
  "prompt": "[system]\nYou are a professional instructor who teaches React. ...",
  "params": {
    "model": "gemini-3.1-flash-lite",
    "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
    "max_completion_tokens": 16384,
    "reasoning_effort": "medium"
  }
}
```

**응답: 세대 전환, 버전 복원, 문서 삭제**

```json
{ "message": "generation 4의 레슨으로 전환했습니다." }
```

### 레슨 버전

| 메서드 | 경로 | 설명 | 응답 |
|---|---|---|---|
| GET | `/api/v1/admin/lessons/{lesson_id}/versions` | 버전 목록 | `200`, `404` 버전 없음 |
| POST | `/api/v1/admin/lessons/{lesson_id}/restore` | 특정 버전으로 복원 | `200`, `404` 버전 없음 |

**응답: 버전 목록**

```json
[
  {
    "version_id": 87,
    "generation_id": 4,
    "title": "Effect가 필요하지 않은 경우",
    "created_at": "2026-12-28T15:58:22.513810",
    "is_current": true,
    "source": "pipeline"
  }
]
```

**요청: 버전 복원**

```json
{
  "version_id": 41,
  "restored_by": "admin"
}
```

### 문서

| 메서드 | 경로 | 설명 | 응답 |
|---|---|---|---|
| POST | `/api/v1/admin/documents` | 업로드 (백그라운드 처리) | `202`, `400` 빈 파일·미지원 형식, `409` 같은 파일명, `413` 20MB 초과 |
| GET | `/api/v1/admin/documents` | 목록 | `200` |
| GET | `/api/v1/admin/documents/{document_id}` | 처리 상태 | `200`, `404` 문서 없음 |
| DELETE | `/api/v1/admin/documents/{document_id}` | 문서와 벡터 삭제 | `200`, `404` 문서 없음, `502` 벡터 삭제 실패 |

**요청: 업로드** (`multipart/form-data`, pdf·md·txt)

```bash
curl -X POST http://127.0.0.1:8000/api/v1/admin/documents \
  -H "X-Admin-API-Key: $ADMIN_API_KEY" -F "file=@guide.md"
```

**응답: 업로드**

```json
{ "message": "문서 인덱싱이 백그라운드에서 시작되었습니다.", "document_id": 5, "status": "pending" }
```

**응답: 문서**

```json
{
  "id": 5,
  "filename": "guide.md",
  "file_type": "md",
  "file_size": 18240,
  "status": "completed",
  "chunk_count": 3,
  "error": null,
  "created_at": "2026-12-28T15:49:23.370586",
  "started_at": "2026-12-28T15:49:23.410779",
  "completed_at": "2026-12-28T15:49:31.411285"
}
```
