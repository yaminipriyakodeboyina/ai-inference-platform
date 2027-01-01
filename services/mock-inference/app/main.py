"""An intentionally small, OpenAI-shaped mock inference API."""

import os
import socket
import time
import uuid
from asyncio import sleep
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str


class ChatRequest(BaseModel):
    model: str = Field(min_length=1)
    messages: list[ChatMessage] = Field(min_length=1)
    stream: bool = False


def create_app(
    delay_ms: Optional[int] = None,
    fail_requests: Optional[bool] = None,
    backend_id: Optional[str] = None,
) -> FastAPI:
    """Create one backend replica with deterministic, configurable behavior."""
    delay_ms = int(os.getenv("MOCK_DELAY_MS", "0")) if delay_ms is None else delay_ms
    if not 0 <= delay_ms <= 30_000:
        raise ValueError("MOCK_DELAY_MS must be between 0 and 30000")

    if fail_requests is None:
        fail_flag = os.getenv("MOCK_FAIL_REQUESTS", "0")
        if fail_flag not in {"0", "1"}:
            raise ValueError("MOCK_FAIL_REQUESTS must be 0 or 1")
        fail_requests = fail_flag == "1"

    backend_id = backend_id or os.getenv("HOSTNAME") or socket.gethostname()
    api = FastAPI(title="Mock AI Inference Service")

    @api.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @api.get("/readyz")
    async def readyz():
        # The mock has no model to load, so it is ready once it starts.
        return {"status": "ready"}

    @api.post("/v1/chat/completions")
    async def chat_completions(request: ChatRequest, response: Response):
        headers = {"X-Mock-Backend": backend_id}
        if request.stream:
            raise HTTPException(400, "Streaming is not supported by this mock", headers=headers)

        if delay_ms:
            # A non-blocking delay simulates model latency without blocking other requests.
            await sleep(delay_ms / 1000)

        if fail_requests:
            raise HTTPException(503, "Simulated inference failure", headers=headers)

        response.headers.update(headers)
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": request.model,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "Mock inference response (no model was executed).",
                    },
                    "finish_reason": "stop",
                }
            ],
        }

    return api


app = create_app()
