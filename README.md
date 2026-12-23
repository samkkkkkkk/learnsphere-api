<div align="center">

<img src="assets/logo.svg" width="72" alt="LearnSphere 로고" />

# LearnSphere

**공식 문서를 근거로 답하는 AI 튜터와 함께 React를 배우는 학습 플랫폼**

<img src="https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11 이상" />
<img src="https://img.shields.io/badge/FastAPI-009688?style=flat-square&logo=fastapi&logoColor=white" alt="FastAPI" />
<img src="https://img.shields.io/badge/LangGraph-1C3C3C?style=flat-square&logo=langchain&logoColor=white" alt="LangGraph" />
<img src="https://img.shields.io/badge/PostgreSQL-16-4169E1?style=flat-square&logo=postgresql&logoColor=white" alt="PostgreSQL 16" />
<img src="https://img.shields.io/badge/Qdrant-1.18-DC244C?style=flat-square&logo=qdrant&logoColor=white" alt="Qdrant 1.18" />

[측정 결과](#측정-결과) · [빠른 시작](#빠른-시작) · [화면](#화면) · [동작 방식](#동작-방식) · [설계 결정](#설계-결정) · [문서](#문서) · [튜터 토큰 개선 기록](docs/TUTOR_TOKEN_REDUCTION.md) · [프론트엔드 저장소](https://github.com/samkkkkkkk/learnsphere-frontend)

<img src="assets/tutor-demo.gif" width="900" alt="조건부 렌더링 레슨에서 질문하면 튜터가 출처와 함께 답하고, 출처를 누르면 리스트 렌더링 레슨이 열리는 화면" />


</div>


LearnSphere는 프로그래밍 입문자가 수준에 맞는 레슨으로 React를 배우고, 막히는 부분을 AI 튜터에게 바로 질문하는 학습 플랫폼입니다.

---

## 측정 결과

| 항목 | 비교 기준 | 결과 | 근거 |
|---|---:|---:|---|
| 정답 문서를 1위로 찾은 질문 | bge-m3 16/25 | **KURE-v3 23/25** | [임베딩 비교](EMBEDDING_MODEL_COMPARISON.md) |
| 튜터의 평균 입력 토큰 | 개선 전 5,484 | **2,062** (62% 감소) | [설계 결정 3](#3-튜터-개선안-세-가지를-정확도와-토큰-사용량으로-비교해-골랐습니다) |
| 튜터가 맞힌 문항 | 개선 전 15/20 | **18/20** | [설계 결정 3](#3-튜터-개선안-세-가지를-정확도와-토큰-사용량으로-비교해-골랐습니다) |
| 연결이 끊겼을 때 답변 저장 | 완료 후 저장 1/300 | **300/300** | [측정 스크립트](app/scripts/measure_sse_persistence.py) |
| 한 문서가 검색 상위 4개 중 3개 이상 차지 | 제한 전 15/25 | **0/25** | [측정 스크립트](app/scripts/evaluate_retrieval_diversity.py) |

---

## 빠른 시작

**준비물**: [uv](https://docs.astral.sh/uv/), Docker, [Gemini API 키](https://aistudio.google.com/apikey), Node.js 20.19.3 이상

### 1. 백엔드

```bash
git clone https://github.com/samkkkkkkk/learnsphere-api.git && cd learnsphere-api

# 의존성과 환경 변수
uv sync
cp ENV_EXAMPLE.txt .env             # LLM_API_KEY, ADMIN_API_KEY, JWT_SECRET_KEY를 채우세요

# PostgreSQL, Qdrant 실행과 스키마 생성
docker compose up -d --wait
uv run alembic upgrade head

# 데이터 준비 (처음 한 번)
uv run python index_data.py         # React 문서 임베딩과 인덱싱 (Apple GPU 기준 약 12분)
uv run python -m app.scripts.seed   # 학습 콘텐츠 메타데이터

# 서버 실행
uv run uvicorn app.main:app --reload
```

첫 실행 때 임베딩 모델(약 2.1GB)을 내려받습니다. 서버가 켜지면 http://127.0.0.1:8000/docs 에서 API를 확인할 수 있습니다. 각 스크립트가 어떤 데이터를 만드는지는 [데이터 준비](docs/OPERATIONS.md#데이터-준비)에 정리했습니다.

### 2. 프론트엔드

```bash
git clone https://github.com/samkkkkkkk/learnsphere-frontend.git && cd learnsphere-frontend
npm install && npm run dev          # http://localhost:5173
```

### 레슨 채우기

여기까지 마치면 레슨 목록은 비어 있습니다. 둘 중 한 가지 방법으로 채우세요.

```bash
# 방법 1: LLM으로 생성 (서버가 실행 중이어야 합니다)
curl -X POST http://127.0.0.1:8000/api/v1/admin/generate-all-content \
  -H "X-Admin-API-Key: <ADMIN_API_KEY 값>"

# 방법 2: 가지고 있는 레슨 JSON 가져오기 (파일명: 레벨_번호_슬러그.json)
uv run python -m app.scripts.import_lessons_from_files --content-dir <폴더 경로>
```

---

## 화면

**레슨**

![레슨 목록과 본문, 코드 예시](assets/lesson.png)

**퀴즈**

![정답을 확인하고 스스로 채점하는 퀴즈](assets/quiz.png)

**진도 현황**

![주간 학습 패턴과 목표별 진도](assets/progress.png)

**AI 학습 피드백**

![학습 기록을 분석한 진도 리포트](assets/feedback.png)

### 주요 기능

- **AI 튜터**: 레슨 옆에서 질문하면 그 레슨을 우선 근거로 답합니다. 어느 화면에서든 새 대화를 시작하거나 이어갈 수 있습니다.
- **레슨과 퀴즈**: 초급, 중급, 고급으로 나뉘며 마지막으로 본 레슨부터 이어서 엽니다. 퀴즈는 정답을 보고 스스로 채점합니다.
- **학습 관리**: 목표와 일정을 세우고 진도를 확인합니다. 목표에 연결한 레벨의 퀴즈를 마치면 진도에 반영되고, 학습 기록을 바탕으로 AI 피드백을 받습니다.
- **관리자**: 레슨을 다시 생성하고, 버전을 전환하거나 복원하고, 문서(pdf, md, txt)를 올립니다.

---

## 동작 방식

<div align="center">

<img src="docs/architecture-overview.png" width="720" alt="브라우저가 Vite 개발 서버를 거쳐 FastAPI 백엔드를 호출하고, 백엔드가 PostgreSQL, Qdrant, Gemini API, Langfuse와 연결되는 전체 구성도" />

</div>

<details>
<summary>백엔드 모듈 구조</summary>

<br />

<a href="docs/architecture.png"><img src="docs/architecture.png" alt="API 라우터가 튜터, 피드백, 레슨 생성, 문서 업로드 모듈을 거쳐 PostgreSQL, Qdrant, Gemini API로 이어지는 모듈 구조도" /></a>

</details>

### 튜터가 답하는 과정

<div align="center">

<img src="docs/data-flow.png" width="560" alt="사용자 질문을 KURE-v3로 임베딩해 Qdrant에서 문서를 찾고, 레슨 본문과 최근 대화를 더해 Gemini가 답변을 스트리밍하는 흐름도" />

</div>

답변은 FastAPI를 거쳐 브라우저로 전달되고, 질문과 답변은 PostgreSQL에 저장됩니다.

<details>
<summary>저장 시점까지 포함한 상세 순서</summary>

<br />

<a href="docs/sequence.drawio.png"><img src="docs/sequence.drawio.png" alt="질문 전송부터 세션 확인, 질문 저장, 문서 검색, Gemini 답변 생성, SSE 스트리밍, 답변 저장, Langfuse 추적 전송까지 18단계를 나타낸 시퀀스 다이어그램" /></a>


- **Context 구성(11번)**: 점수가 낮은 문서를 빼고 토큰 예산에 맞춥니다.
- **답변 생성 실패**: `200 OK`를 이미 보낸 뒤이므로 상태 코드 대신 SSE `error` 이벤트로 알립니다.
- **답변 저장(17번)**: 중간에 끊겨도 그때까지 받은 답변을 저장합니다.

</details>

### 기술 스택

| 구분 | 기술 |
|---|---|
| 웹 · 인증 | FastAPI, Uvicorn, PyJWT (HS256), bcrypt |
| 데이터 | PostgreSQL 16, SQLAlchemy 2.0, Alembic, Qdrant |
| AI | LangGraph, LangChain Core, Google Gemini `gemini-3.1-flash-lite` (OpenAI 호환 API), `nlpai-lab/KURE-v3` (sentence-transformers) |
| 문서 처리 | pypdf, tiktoken |
| 추적 | Langfuse (선택) |
| 도구 | uv, pytest, Docker Compose |

---

## 설계 결정

### 1. 임베딩 모델을 직접 비교해 골랐습니다

임베딩을 OpenAI에서 로컬 모델로 바꾸면서 30문항 평가셋을 만들었습니다. 아래는 답변 가능한 25문항의 검색 결과입니다.

| 모델 | Hit@4 | MRR@10 | 정답이 1위 | GPU 메모리 | 벡터 용량 |
|---|---:|---:|---:|---:|---:|
| **KURE-v3 (선택)** | **1.00** | **0.960** | **23/25** | 2.6GB | 6.7MB |
| KURE-v2 | 1.00 | 0.840 | 18/25 | 3.1GB | 349.7MB |
| KURE-v1 | 0.92 | 0.810 | 17/25 | 1.1GB | 3.4MB |
| bge-m3 | 0.84 | 0.752 | 16/25 | 1.1GB | 3.4MB |

- **결정**: KURE-v3는 정답 문서를 1위로 찾은 문항이 가장 많았고, 기존 단일 벡터 구조를 그대로 쓸 수 있었습니다. 대신 bge-m3보다 메모리를 더 씁니다.

전체 분석은 [임베딩 비교 결과](EMBEDDING_MODEL_COMPARISON.md)에 있습니다.

### 2. 스트리밍이 끊겨도 받은 답변이 기록에 남습니다

- **문제**: 답변을 스트리밍이 끝난 뒤에 저장하면, 연결이 먼저 끊겼을 때 화면에서 본 답변이 대화 기록에 남지 않습니다.
- **해결**: 질문은 스트림을 시작하기 전에 저장합니다. 답변은 토큰을 모아 두었다가 `finally`에서 저장하므로 완료, 오류, 중도 종료를 모두 처리합니다.
- **주의한 점**: 요청에 묶인 DB 세션은 스트림보다 먼저 닫힐 수 있습니다. 그래서 별도의 짧은 세션을 열고 대화 소유권을 다시 확인한 뒤 저장합니다.
- **확인**: 첫 토큰, 중간, 완료 직전에 100번씩 연결을 끊었고, 300번 모두 화면에 보인 내용이 저장됐습니다.

### 3. 튜터 개선안 세 가지를 정확도와 토큰 사용량으로 비교해 골랐습니다

- **문제**: "어려워" 같은 후속 질문에 무관한 문서를 수천 토큰씩 붙였고, 요청 한 건이 당시 쓰던 Groq의 무료 한도(분당 8,000토큰)를 넘으면 튜터가 답하지 못했습니다.

| | A: 개선 전 | **B: 토큰 예산 (선택)** | C: B + 규칙으로 재검색 | D: B + LLM이 검색어 수정 |
|---|---:|---:|---:|---:|
| 평균 입력 토큰 | 5,484 | **2,062** | 3,598 | 4,272 |
| 건당 비용 (유료 단가 환산) | $0.0026 | **$0.0017** | $0.0021 | $0.0025 |
| 후속 질문에서 정답 문서를 찾음 | 27/72 | 24/72 | 60/72 | **67/72** |
| 맞힌 문항, 1차 채점 (A·B) | 15/20 | **18/20** | - | - |
| 맞힌 문항, 2차 채점 (B·C·D) | - | 17/20 | 16/20 | **18/20** |

- **결정**: B를 선택했습니다. D는 검색이 크게 좋아졌지만 맞힌 문항은 B보다 1개 많았고, 토큰은 2배 넘게 썼습니다. 
- **배운 점**: 정답 문서를 찾아도 답변이 나빠질 수 있습니다. "여기 나온 예제 더 쉽게 설명해줘"라는 질문에 C와 D는 레슨의 예제 대신 검색된 문서의 다른 예제를 설명했습니다.

<details>
<summary>"어려워"라는 질문 하나의 개선 전후 (Langfuse 기록)</summary>

<br />

<a href="assets/tutor-token-before-after.png"><img src="assets/tutor-token-before-after.png" alt="Langfuse에 기록된 구성별 토큰 추정치. 개선 전에는 문서 4,640토큰을 포함해 5,869토큰, 개선 후에는 문서가 0토큰이 되어 1,169토큰" /></a>

- **개선 전**: 질문과 관련 없는 문서 4개(유사도 0.07~0.11)가 요청의 79%를 차지했습니다.
- **개선 후**: 유사도 0.2 미만인 문서를 빼고 레슨과 이전 대화만 보냅니다.
- **실제 입력**: 6,135 → 1,169토큰입니다. 화면의 숫자는 보내기 전에 계산한 추정치입니다. 이 질문은 81% 줄었고, 30문항 평균으로는 62% 줄었습니다.

</details>

문제를 찾고 토큰을 줄인 전체 과정은 [튜터 토큰 개선 기록](docs/TUTOR_TOKEN_REDUCTION.md)에 있습니다.

---

## API와 테스트

| 그룹 | 경로 (`/api/v1`) | 인증 |
|---|---|---|
| 레슨 | `/lessons`, `/contents/{subject_name}` | 없음 |
| 계정 | `/auth/signup`, `/auth/login`, `/auth/me` | `/me`만 JWT |
| 튜터 챗 | `/chat/sessions`, `.../messages`, `.../stream` | JWT |
| 학습 관리 | `/learning/goals`, `schedules`, `dashboard`, `feedback`, `lesson-progress` | JWT |
| 문서 업로드 | `/admin/documents` | 관리자 키 |
| 콘텐츠 관리 | `/admin/generations`, `/admin/lessons/{id}/versions`, `/webhooks/content-updated` | 관리자 키 |

→ [전체 엔드포인트와 응답 형식](docs/API.md)

## 문서

| 주제 | 문서 |
|---|---|
| 엔드포인트, 인증, 스트리밍 이벤트 | [API 문서](docs/API.md) |
| 데이터 준비, DB, 임베딩, LLM 한도, 튜터 설정, 추적 | [운영 안내](docs/OPERATIONS.md) |
| 임베딩 모델 4종 비교 | [임베딩 비교 결과](EMBEDDING_MODEL_COMPARISON.md) |
| 튜터 입력 토큰을 줄인 과정 | [튜터 토큰 개선 기록](docs/TUTOR_TOKEN_REDUCTION.md) |
| 화면 실행, 라우트, 성능 개선 | [프론트엔드 저장소](https://github.com/samkkkkkkk/learnsphere-frontend) |

<details>
<summary>디렉터리 구조</summary>

```
learnsphere-api/
├── app/
│   ├── main.py           # 앱 진입점 (라우터, CORS, 웹훅)
│   ├── api/              # 라우터 (lesson, admin, auth, chat, learning, documents)
│   ├── agents/           # LangGraph RAG 튜터, AI 피드백
│   ├── core/             # DB 연결, 인증, LLM 접속 설정, 레벨 분류
│   ├── crud/             # 레슨 세대·버전, 출처 연결, 대화, 학습 기록
│   ├── models/           # SQLAlchemy 모델
│   ├── schemas/          # Pydantic 스키마
│   ├── services/         # 레슨 생성, 문서 인덱싱, 검색, 임베딩
│   └── scripts/          # 시딩, 레슨 가져오기, 임베딩 비교
├── alembic/              # DB 마이그레이션
├── assets/               # README 이미지
├── docs/                 # API 문서, 운영 안내, 구성도
├── evaluations/          # 평가셋과 임베딩 비교 결과
├── tests/
├── docker-compose.yml    # PostgreSQL 16, Qdrant
├── index_data.py         # React 문서 인덱싱
└── validated_json_server.py  # 검증된 레슨 전용 별도 서버 (포트 8001)
```

</details>

