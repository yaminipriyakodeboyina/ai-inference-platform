import copy
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import cache_key, create_app


BASE = {
    "model": "qwen-0.5b",
    "messages": [{"role": "user", "content": "Explain Kubernetes."}],
    "temperature": 0,
    "max_tokens": 64,
}
COMPLETE = {
    "id": "chatcmpl-upstream",
    "object": "chat.completion",
    "created": 10,
    "model": "qwen-0.5b",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "A system."}}],
    "timings": {"predicted_ms": 1200},
}
HEADER_A = {"X-Client-ID": "customer-a"}


class FakeRedis:
    def __init__(self):
        self.values = {}
        self.writes = []
        self.fail_get = False
        self.fail_set = False

    async def get(self, key):
        if self.fail_get:
            raise ConnectionError("unavailable")
        return self.values.get(key)

    async def set(self, key, value, ex):
        if self.fail_set:
            raise TimeoutError("unavailable")
        self.values[key] = value
        self.writes.append((key, ex))


class FakeUpstream:
    def __init__(self):
        self.calls = []
        self.status = 200
        self.timeout = False

    async def post(self, path, json):
        self.calls.append((path, copy.deepcopy(json)))
        if self.timeout:
            raise httpx.ReadTimeout("timeout")
        return httpx.Response(self.status, json=COMPLETE if self.status == 200 else {"error": "failure"})


@pytest.fixture
def setup():
    redis, upstream = FakeRedis(), FakeUpstream()
    with TestClient(create_app(redis, upstream, ttl_seconds=300, model_revision="test-v1")) as client:
        yield client, redis, upstream


def post(client, payload=BASE, headers=HEADER_A):
    return client.post("/v1/chat/completions", json=payload, headers=headers)


def test_identical_request_hits_without_inference(setup):
    client, redis, upstream = setup
    first = post(client)
    second = post(client)
    assert first.status_code == second.status_code == 200
    assert first.headers["X-Inference-Cache"] == "MISS"
    assert second.headers["X-Inference-Cache"] == "HIT"
    assert second.json()["choices"] == first.json()["choices"]
    assert second.json()["id"] != first.json()["id"]
    assert "timings" not in second.json()
    assert len(upstream.calls) == 1
    assert len(redis.writes) == 1 and redis.writes[0][1] == 300


def test_different_prompt_and_parameters_miss(setup):
    client, redis, upstream = setup
    post(client)
    changed = {**BASE, "messages": [{"role": "user", "content": "Explain Redis."}]}
    assert post(client, changed).headers["X-Inference-Cache"] == "MISS"
    assert post(client, {**BASE, "max_tokens": 32}).headers["X-Inference-Cache"] == "MISS"
    assert len(upstream.calls) == 3


def test_different_client_does_not_reuse_cache(setup):
    client, redis, upstream = setup
    assert post(client).headers["X-Inference-Cache"] == "MISS"
    assert post(client, headers={"X-Client-ID": "customer-b"}).headers["X-Inference-Cache"] == "MISS"
    assert post(client).headers["X-Inference-Cache"] == "HIT"
    assert len(upstream.calls) == 2


@pytest.mark.parametrize("payload,headers", [
    (BASE, {}),
    (BASE, {"X-Client-ID": "customer-a", "Authorization": "Bearer demo"}),
    ({**BASE, "temperature": 0.7}, HEADER_A),
    ({**BASE, "tools": []}, HEADER_A),
])
def test_ineligible_requests_bypass(setup, payload, headers):
    client, redis, upstream = setup
    assert post(client, payload, headers).headers["X-Inference-Cache"] == "BYPASS"
    assert post(client, payload, headers).headers["X-Inference-Cache"] == "BYPASS"
    assert len(upstream.calls) == 2 and not redis.writes


def test_redis_read_failure_falls_back(setup):
    client, redis, upstream = setup
    redis.fail_get = True
    response = post(client)
    assert response.status_code == 200 and response.headers["X-Inference-Cache"] == "BYPASS"
    assert len(upstream.calls) == 1


def test_redis_write_failure_falls_back(setup):
    client, redis, upstream = setup
    redis.fail_set = True
    response = post(client)
    assert response.status_code == 200 and response.headers["X-Cache-Write"] == "ERROR"
    assert len(upstream.calls) == 1


def test_backend_error_not_cached(setup):
    client, redis, upstream = setup
    upstream.status = 503
    assert post(client).status_code == 503
    assert not redis.writes
    upstream.status = 200
    assert post(client).headers["X-Inference-Cache"] == "MISS"


def test_upstream_timeout_not_cached(setup):
    client, redis, upstream = setup
    upstream.timeout = True
    assert post(client).status_code == 504
    assert not redis.writes


def test_streaming_not_supported(setup):
    client, redis, upstream = setup
    assert post(client, {**BASE, "stream": True}).status_code == 400
    assert not upstream.calls


def test_version_and_canonical_json_key():
    reordered = dict(reversed(list(BASE.items())))
    key = cache_key(BASE, "a", "v1")
    assert key == cache_key(reordered, "a", "v1")
    assert key != cache_key(BASE, "a", "v2")
    assert key != cache_key(BASE, "b", "v1")
    assert "Explain Kubernetes." not in key
