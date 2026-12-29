# 운영 안내

[← README로 돌아가기](../README.md)

환경 변수 전체 목록과 기본값은 [ENV_EXAMPLE.txt](../ENV_EXAMPLE.txt)에 있습니다.

## 데이터 준비

처음 설치할 때 한 번 실행하는 작업입니다. 명령은 [빠른 시작](../README.md#빠른-시작)에 있습니다.

<a href="data-setup.png"><img src="data-setup.png" alt="React 문서 JSON을 인덱싱해 Qdrant에 넣고, 학습 콘텐츠와 레슨, 스키마를 PostgreSQL에 넣는 데이터 준비 흐름도" /></a>

- `react_complete_learning_data.json`은 저장소에 있으므로 `enrich_learning_data.py`는 실행하지 않아도 됩니다. 원본 문서나 분류를 바꿨을 때만 다시 실행하세요.
- `index_data.py`는 Qdrant의 React 문서 컬렉션을 지우고 새로 만듭니다.

## PostgreSQL

- 접속 정보는 `.env`의 `POSTGRES_*`로 바꿀 수 있으며 `DATABASE_URL`과 일치해야 합니다.
- Alembic 도입 전(`create_all` 사용 시절)에 만든 DB라면 처음 한 번 `uv run alembic stamp 0001`을 실행한 뒤 `upgrade head`를 실행하세요.

## Qdrant

- `127.0.0.1:6333`에 인증 없이 실행되므로 `QDRANT_API_KEY`는 비워 둡니다. 대시보드는 http://localhost:6333/dashboard 입니다.
- 벡터는 `learnsphere_qdrant_data` 볼륨에 저장됩니다.
- **`docker compose down -v`를 실행하면 벡터도 함께 지워집니다.** React 문서는 `index_data.py`로 다시 인덱싱할 수 있지만, 업로드 문서는 원본을 보관하지 않으므로 다시 올려야 합니다.

## 임베딩 (로컬 KURE-v3)

- 첫 실행 때 Hugging Face에서 모델(약 2.1GB)을 내려받습니다.
- 서버는 시작할 때 모델을 메모리(약 2.6GB)에 올립니다. `EMBEDDING_PRELOAD=false`로 끄면 첫 질문 때 불러옵니다.
- 토큰 수를 세는 tiktoken도 첫 실행 때 인코딩 파일을 내려받습니다.


## 튜터 설정

| 환경 변수 | 기본값 | 설명 |
|---|---|---|
| `TUTOR_CONTEXT_BUDGET` | `on` | 점수가 낮은 문서를 빼고 문서와 이전 대화를 정해진 토큰 안으로 줄입니다. `off`면 문서 4개와 이전 대화 10개를 그대로 보냅니다. |
| `TUTOR_QUERY_MODE` | `off` | 후속 질문을 검색하는 방식입니다. `off`는 질문 그대로 검색합니다. `rule`은 인사말이면 검색하지 않고, 점수가 낮으면 레슨 제목을 붙여 다시 검색합니다. `llm`은 LLM이 검색어를 고치므로 질문마다 호출이 한 번 늘어납니다. |

## 횟수 제한

넘으면 `429`로 거절합니다.

| 환경 변수 | 기본값 | 대상 |
|---|---|---|
| `LOGIN_FAILURE_LIMIT` | 10 | 같은 IP와 이메일의 로그인 실패 (15분) |
| `LOGIN_IP_LIMIT` | 50 | 같은 IP의 로그인 (15분) |
| `SIGNUP_IP_LIMIT` | 10 | 같은 IP의 가입 (1시간) |
| `ADMIN_KEY_FAILURE_LIMIT` | 10 | 같은 IP의 관리자 키 실패 (15분) |
| `PASSWORD_CHECK_CONCURRENCY` | 4 | 동시에 처리하는 비밀번호 확인 |
| `LLM_USER_MINUTE_LIMIT` | 5 | 한 사람의 튜터 질문과 학습 피드백 (1분) |
| `LLM_USER_DAILY_LIMIT` | 50 | 한 사람의 튜터 질문과 학습 피드백 (24시간) |
| `LLM_TOTAL_DAILY_LIMIT` | 400 | 모든 사람의 튜터 질문과 학습 피드백 (24시간) |

- LLM 사용량은 DB의 `llm_requests`에 기록합니다. 관리자의 레슨 생성은 세지 않습니다.
- 답변을 전혀 받지 못한 요청은 `LLM_USER_DAILY_LIMIT`에서 뺍니다. 1분 제한과 전체 한도에서는 그대로 셉니다.
- 나머지는 서버 메모리에서 세므로 서버를 다시 켜면 초기화됩니다.
- nginx 같은 프록시 뒤에서는 모든 사용자가 같은 IP로 보여 함께 막힙니다. uvicorn에 `--proxy-headers --forwarded-allow-ips=<프록시 주소>`를 넣으세요.

## Langfuse 추적 (선택)

튜터 요청마다 검색 문서와 점수, 구성별 토큰 추정치, 실제 사용량, 첫 글자까지 걸린 시간, 오류를 기록합니다.

- `.env`에 `LANGFUSE_PUBLIC_KEY`와 `LANGFUSE_SECRET_KEY`를 모두 넣으면 켜집니다. `LANGFUSE_TRACING_ENABLED=false`로 끌 수 있습니다.
- `LANGFUSE_BASE_URL`은 키를 발급받은 리전 주소여야 합니다. 비워 두면 EU 리전으로 전송됩니다.
- Langfuse에 연결할 수 없어도 튜터는 정상 응답합니다.
- **질문, 답변, 문서 원문이 그대로 전송됩니다.** 외부 사용자를 받기 전에 마스킹과 동의 안내를 추가해야 합니다. 사용자는 내부 번호로만 기록하고, Groq 조직 ID는 전송 전에 가립니다.
- 테스트에서는 항상 꺼집니다.
