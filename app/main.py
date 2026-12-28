# backend/app/main.py

import asyncio
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Depends, BackgroundTasks, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from typing import List
from fastapi.middleware.cors import CORSMiddleware

from .core.database import get_db
from .core.llm import LLMConfigError
from .core.security import verify_admin_key
from .models import models
from .schemas import schemas
from .crud import crud_content
from .services import content_pipeline_service, embedding_service

# --- API 라우터 임포트 ---
from .api import lesson_api, admin_api, chat_api, auth_api, learning_api, documents_api

# 데이터베이스 스키마는 alembic으로 관리한다. 서버 기동 전 `uv run alembic upgrade head` 실행.


@asynccontextmanager
async def lifespan(_: FastAPI):
    # 임베딩 모델(KURE-v3, 약 2.6GB)을 기동 시 미리 올려 첫 질문이 느려지지 않게 한다.
    # 로드에 실패하면(모델 이름 오류 등) 검색이 조용히 빈 결과를 내므로 기동을 멈춘다.
    # 테스트처럼 모델이 필요 없을 때는 EMBEDDING_PRELOAD=false로 끈다.
    if os.getenv("EMBEDDING_PRELOAD", "true").lower() not in ("0", "false", "no"):
        await asyncio.to_thread(embedding_service.warmup)
    yield


app = FastAPI(title="React Learning Platform API", lifespan=lifespan)

# --- (추가) CORS 미들웨어 설정 ---
# 프론트엔드 주소에서의 요청을 허용합니다.
origins = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- (수정) API 라우터 등록 ---
# lesson_api와 admin_api만 등록합니다.
app.include_router(lesson_api.router, prefix="/api/v1")
app.include_router(admin_api.router, prefix="/api/v1")
app.include_router(chat_api.router, prefix="/api/v1")
app.include_router(auth_api.router, prefix="/api/v1")
app.include_router(learning_api.router, prefix="/api/v1")
app.include_router(documents_api.router, prefix="/api/v1")


@app.exception_handler(LLMConfigError)
def handle_llm_config_error(_: Request, exc: LLMConfigError):
    """LLM 설정이 잘못되면 다른 설정 누락(ADMIN_API_KEY 등)과 같이 503으로 알린다."""
    return JSONResponse(status_code=503, content={"detail": str(exc)})


@app.get("/", tags=["Root"])
def read_root():
    return {"message": "Welcome to the Learning Platform API!"}

@app.get("/api/health", tags=["Health Check"])
def health_check():
    return {"status": "ok"}

# PostgreSQL DB에서 콘텐츠 목록을 가져오는 API
@app.get("/api/v1/contents/{subject_name}", response_model=List[schemas.LearningContentBase], tags=["Contents"])
def read_contents_by_subject(subject_name: str, db: Session = Depends(get_db)):
    contents = crud_content.get_contents_by_subject(db, subject_name=subject_name)
    return contents

# Qdrant DB 변경 시 호출되는 웹훅 (전체 재생성을 트리거하므로 관리자 키 인증 필요)
@app.post("/api/v1/webhooks/content-updated", tags=["Webhooks"], dependencies=[Depends(verify_admin_key)])
def handle_content_update(background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """
    Qdrant DB 변경과 같은 이벤트가 발생했을 때 호출되는 웹훅.
    실제 작업은 백그라운드로 넘기고 즉시 응답합니다.
    (현재는 전체 콘텐츠를 재생성하는 관리자 작업과 동일하게 동작합니다.)
    """
    generation = content_pipeline_service.request_full_generation(db, created_by='webhook')
    if generation is None:
        raise HTTPException(status_code=409, detail="이미 실행 중인 생성 작업이 있습니다.")

    print(f"웹훅 수신: 콘텐츠 업데이트 파이프라인을 백그라운드에서 시작합니다. (generation {generation.id})")
    background_tasks.add_task(
        content_pipeline_service.run_full_content_generation, generation.id)

    return {
        "message": "Content update pipeline accepted and running in the background.",
        "generation_id": generation.id,
    }
