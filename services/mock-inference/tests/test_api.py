import pytest
from fastapi.testclient import TestClient

from app.main import create_app


REQUEST = {"model": "mock-model", "messages": [{"role": "user", "content": "Hello"}]}


@pytest.fixture
def client():
    return TestClient(create_app(delay_ms=0, fail_requests=False, backend_id="mock-1"))


def test_health_and_readiness(client):
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").json() == {"status": "ready"}


def test_chat_completion_contract(client):
    response = client.post("/v1/chat/completions", json=REQUEST)
    assert response.status_code == 200
    assert response.headers["x-mock-backend"] == "mock-1"
    body = response.json()
    assert body["id"].startswith("chatcmpl-")
    assert body["object"] == "chat.completion"
    assert body["model"] == "mock-model"
    assert body["choices"][0]["message"]["role"] == "assistant"
    assert body["choices"][0]["finish_reason"] == "stop"


def test_streaming_is_unsupported(client):
    response = client.post("/v1/chat/completions", json={**REQUEST, "stream": True})
    assert response.status_code == 400


def test_invalid_request(client):
    response = client.post("/v1/chat/completions", json={"model": "mock-model", "messages": []})
    assert response.status_code == 422


def test_simulated_failure():
    client = TestClient(create_app(delay_ms=0, fail_requests=True, backend_id="mock-2"))
    response = client.post("/v1/chat/completions", json=REQUEST)
    assert response.status_code == 503
    assert response.headers["x-mock-backend"] == "mock-2"
    assert client.get("/readyz").status_code == 200


def test_configurable_delay(monkeypatch):
    delays = []

    async def fake_sleep(seconds):
        delays.append(seconds)

    monkeypatch.setattr("app.main.sleep", fake_sleep)
    client = TestClient(create_app(delay_ms=250, fail_requests=False))
    assert client.post("/v1/chat/completions", json=REQUEST).status_code == 200
    assert 0.25 in delays


def test_invalid_delay():
    with pytest.raises(ValueError):
        create_app(delay_ms=-1)
