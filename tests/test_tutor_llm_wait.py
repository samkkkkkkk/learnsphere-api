# tests/test_tutor_llm_wait.py
"""LLM이 과부하이거나 멈췄을 때 튜터가 기다리는 시간과 재시도 횟수.

SDK가 실제로 몇 번 다시 보내는지 봐야 하므로, 가짜 모델 대신 로컬 HTTP 서버에 요청한다.
"""
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.agents import tutor_agent
from app.services import qdrant_service


@pytest.fixture()
def llm_server(monkeypatch):
    """behavior에 따라 503을 주거나, 응답 없이 멈추거나, 답변 도중에 멈추는 LLM 서버."""
    state = {"behavior": "503", "requests": 0}
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            state["requests"] += 1
            self.rfile.read(int(self.headers["Content-Length"]))
            if state["behavior"] == "503":
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if state["behavior"] == "stall_midway":
                chunk = {"id": "1", "object": "chat.completion.chunk", "created": 0, "model": "fake",
                         "choices": [{"index": 0, "delta": {"role": "assistant", "content": "앞부분"}}]}
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.flush()
            release.wait(10)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    monkeypatch.setenv("LLM_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setattr(qdrant_service, "search_similar", lambda *a, **k: [])
    monkeypatch.setattr(tutor_agent, "_llm", None)
    monkeypatch.setattr(tutor_agent, "_graph", None)
    yield state
    release.set()
    server.shutdown()
    server.server_close()


def ask():
    """스트리밍으로 질문하고 (받은 글자, 오류 종류)를 돌려준다."""
    received = []

    async def run():
        async for event in tutor_agent.astream_tutor("useState가 뭐야?"):
            if event["type"] == "token":
                received.append(event["content"])

    with pytest.raises(tutor_agent.TutorError) as error:
        asyncio.run(run())
    return "".join(received), error.value.kind


def test_overloaded_llm_is_retried_once(llm_server):
    assert ask() == ("", "overloaded")
    assert llm_server["requests"] == 2


def test_silent_llm_is_retried_once_then_times_out(llm_server, monkeypatch):
    monkeypatch.setattr(tutor_agent, "LLM_TIMEOUT_SECONDS", 0.3)
    llm_server["behavior"] = "stall"

    assert ask() == ("", "timeout")
    assert llm_server["requests"] == 2


def test_llm_stalling_midway_times_out_without_retry(llm_server, monkeypatch):
    """이미 보여준 글자가 있으므로 다시 보내지 않고, 늦어졌다고 안내한다."""
    monkeypatch.setattr(tutor_agent, "LLM_TIMEOUT_SECONDS", 0.3)
    llm_server["behavior"] = "stall_midway"

    assert ask() == ("앞부분", "timeout")
    assert llm_server["requests"] == 1


def test_tutor_wait_is_bounded(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setattr(tutor_agent, "_llm", None)
    model = tutor_agent._get_llm()
    assert (model.request_timeout, model.max_retries) == (20, 1)
