# app/core/body_limit.py
"""요청 본문 크기 제한.

FastAPI는 인증을 확인하기 전에 본문을 모두 읽는다. 그래서 로그인하지 않은 사람도 큰 요청으로
서버 메모리를 채울 수 있다. 라우터보다 앞에서 크기를 재고, 넘으면 413으로 거절한다.
"""
from fastapi import HTTPException
from fastapi.responses import JSONResponse

MB = 1024 * 1024
DEFAULT_LIMIT = MB
DEFAULT_MESSAGE = f"요청이 너무 큽니다. 최대 {DEFAULT_LIMIT // MB}MB."


class BodySizeLimitMiddleware:
    """path_limits: 기본 제한 대신 쓸 {경로: (바이트, 안내 문구)}.

    BaseHTTPMiddleware가 아닌 ASGI 미들웨어로 만들어 SSE 응답을 그대로 흘려보낸다.
    """

    def __init__(self, app, path_limits: dict[str, tuple[int, str]] | None = None):
        self.app = app
        self.path_limits = path_limits or {}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit, message = self.path_limits.get(scope["path"], (DEFAULT_LIMIT, DEFAULT_MESSAGE))

        # 크기를 미리 알린 요청은 본문을 읽지 않고 거절한다
        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > limit:
            await JSONResponse({"detail": message}, status_code=413)(scope, receive, send)
            return

        # 크기를 알리지 않은 요청(chunked)은 읽으면서 센다
        received = 0

        async def limited_receive():
            nonlocal received
            event = await receive()
            if event["type"] == "http.request":
                received += len(event.get("body", b""))
                if received > limit:
                    raise HTTPException(status_code=413, detail=message)
            return event

        await self.app(scope, limited_receive, send)
