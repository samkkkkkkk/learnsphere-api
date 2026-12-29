# 운영 서버용 API 이미지. 실행은 docker-compose.prod.yml이 한다.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.12.5 /uv /usr/local/bin/uv

# HF_HOME, TIKTOKEN_CACHE_DIR: 처음 실행할 때 내려받는 파일(임베딩 모델 약 2.1GB)을 볼륨에 보관한다.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    HF_HOME=/cache/huggingface \
    TIKTOKEN_CACHE_DIR=/cache/tiktoken

WORKDIR /app

# 의존성은 잘 바뀌지 않으므로 코드보다 먼저 설치해 다시 빌드할 때 재사용한다.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-cache

COPY alembic.ini ./
COPY alembic ./alembic
COPY app ./app

# 새로 만든 볼륨은 이미지에 있는 폴더의 소유자를 그대로 따른다.
RUN useradd --create-home app && mkdir /cache && chown app:app /cache
USER app

EXPOSE 8000

# 프로세스는 하나만 띄운다(--workers를 쓰지 않는다). 로그인 횟수를 메모리에서 세고,
# 시작할 때 진행 중이던 작업을 모두 실패로 바꾸기 때문이다.
# 끝나지 않은 답변은 20초까지 기다린 뒤 종료한다.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "20"]
