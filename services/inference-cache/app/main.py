"""Opt-in, exact-match cache for local non-streaming Qwen inference."""

from contextlib import asynccontextmanager
import hashlib
import json
import logging
import os
import re
import socket
import time
import uuid

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
import httpx

LOG = logging.getLogger(__name__)
MODEL = "qwen-0.5b"
MAX_CACHE_BYTES = 131_072
CACHEABLE_FIELDS = {"model", "messages", "max_tokens", "temperature", "stream", "seed"}
CLIENT_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")


def cache_key(payload, client_id, model_revision):
    """Version and scope each exact JSON request; hashes contain no raw prompt."""
    canonical = json.dumps(
        [model_revision, client_id, payload],
        sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    )
    return "inference-cache:v1:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def cacheable(payload, client_id, authorization):
    temperature = payload.get("temperature")
    max_tokens = payload.get("max_tokens")
    messages = payload.get("messages")
    return (
        bool(client_id and CLIENT_ID.fullmatch(client_id))
        and not authorization
        and payload.get("model") == MODEL
        and set(payload) <= CACHEABLE_FIELDS
        and type(temperature) in (int, float) and temperature == 0
        and type(max_tokens) is int and 1 <= max_tokens <= 512
        and isinstance(messages, list) and bool(messages)
        and all(isinstance(m, dict) and set(m) == {"role", "content"}
                and m["role"] in ("system", "user", "assistant")
                and isinstance(m["content"], str) for m in messages)
        and payload.get("stream", False) is False
    )


def valid_completion(data):
    return (isinstance(data, dict) and data.get("model") == MODEL
            and data.get("object") == "chat.completion"
            and isinstance(data.get("choices"), list) and bool(data["choices"]))


def cached_response(data):
    # Return a new response identity; do not report old model execution timings.
    response = dict(data)
    response["id"] = "chatcmpl-" + uuid.uuid4().hex
    response["created"] = int(time.time())
    response.pop("timings", None)
    return response


def create_app(cache=None, upstream=None, ttl_seconds=None, model_revision=None):
    ttl = ttl_seconds if ttl_seconds is not None else int(os.getenv("CACHE_TTL_SECONDS", "300"))
    if ttl < 1:
        raise ValueError("CACHE_TTL_SECONDS must be positive")
    revision = model_revision or os.getenv("MODEL_REVISION", "qwen-0.5b-v1")
    replica = socket.gethostname()
    upstream_url = os.getenv("UPSTREAM_URL", "http://real-inference.default.svc.cluster.local:8080")
    redis_url = os.getenv("REDIS_URL", "redis://redis-cache.redis-system.svc.cluster.local:6379/0")

    @asynccontextmanager
    async def lifespan(api):
        if cache is None:
            from redis.asyncio import Redis
            api.state.cache = Redis.from_url(
                redis_url, decode_responses=True, socket_connect_timeout=0.2, socket_timeout=0.2,
            )
        else:
            api.state.cache = cache
        api.state.upstream = upstream or httpx.AsyncClient(
            base_url=upstream_url, timeout=httpx.Timeout(120.0, connect=2.0),
        )
        try:
            yield
        finally:
            if cache is None:
                await api.state.cache.aclose()
            if upstream is None:
                await api.state.upstream.aclose()

    api = FastAPI(title="Inference response cache", lifespan=lifespan)

    @api.get("/healthz")
    async def health():
        return {"status": "ok"}

    @api.get("/readyz")
    async def ready():
        # The cache is an optimization; Redis unavailability must not block fallback.
        return {"status": "ready"}

    @api.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        try:
            body = await request.body()
            if len(body) > MAX_CACHE_BYTES:
                raise HTTPException(413, "Request is too large")
            payload = json.loads(body)
            if not isinstance(payload, dict):
                raise ValueError("expected an object")
            json.dumps(payload, allow_nan=False)
        except (ValueError, UnicodeError):
            raise HTTPException(400, "Expected a valid JSON object")
        if payload.get("stream", False) is not False:
            raise HTTPException(400, "This cache route supports only non-streaming requests")

        client_id = request.headers.get("x-client-id")
        eligible = cacheable(payload, client_id, request.headers.get("authorization"))
        key = cache_key(payload, client_id, revision) if eligible else None
        state = "MISS" if eligible else "BYPASS"
        if key:
            try:
                value = await api.state.cache.get(key)
                if value is not None:
                    try:
                        data = json.loads(value)
                        if valid_completion(data):
                            return JSONResponse(cached_response(data), headers={
                                "X-Inference-Cache": "HIT", "X-Cache-Replica": replica,
                                "Cache-Control": "no-store",
                            })
                    except (ValueError, TypeError):
                        LOG.warning("Ignoring malformed cached inference response")
            except Exception as exc:
                # Restrict fallback to the Redis operation; never log client data or prompts.
                LOG.warning("Cache read unavailable: %s", type(exc).__name__)
                state, key = "BYPASS", None

        headers = {"X-Inference-Cache": state, "X-Cache-Replica": replica,
                   "Cache-Control": "no-store"}
        try:
            result = await api.state.upstream.post("/v1/chat/completions", json=payload)
        except httpx.TimeoutException:
            return JSONResponse({"detail": "Inference backend timed out"}, 504, headers=headers)
        except httpx.RequestError:
            return JSONResponse({"detail": "Inference backend unavailable"}, 502, headers=headers)

        if result.status_code != 200:
            return Response(content=result.content, status_code=result.status_code, headers={
                **headers, "Content-Type": result.headers.get("content-type", "application/json"),
            })
        try:
            data = result.json()
        except ValueError:
            return JSONResponse({"detail": "Invalid inference response"}, 502, headers=headers)
        if not valid_completion(data):
            return JSONResponse({"detail": "Invalid inference completion"}, 502, headers=headers)

        if key:
            try:
                encoded = json.dumps(data, allow_nan=False, separators=(",", ":"))
                if len(encoded.encode("utf-8")) <= MAX_CACHE_BYTES:
                    await api.state.cache.set(key, encoded, ex=ttl)
            except Exception as exc:
                LOG.warning("Cache write unavailable: %s", type(exc).__name__)
                headers["X-Cache-Write"] = "ERROR"

        return JSONResponse(data, headers=headers)

    return api


app = create_app()
