# Mock inference service

This service simulates a non-streaming model backend using FastAPI. It does not load any model or calculate token usage.

| Endpoint | Behavior |
| --- | --- |
| `GET /healthz` | Confirms the application is alive. |
| `GET /readyz` | Confirms the application has started. |
| `POST /v1/chat/completions` | Returns a mock chat completion and identifies the responding backend in an `X-Mock-Backend` header. |

Example request after starting the server:

```sh
curl -i http://127.0.0.1:8000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"mock-model","messages":[{"role":"user","content":"Hello"}]}'
```

## Simulating failures and latency

Environment variables are read at service startup:

| Variable | Default | Meaning |
| --- | --- | --- |
| `MOCK_DELAY_MS` | `0` | Non-blocking simulated inference delay (0–30000 ms). |
| `MOCK_FAIL_REQUESTS` | `0` | Set to `1` to return HTTP 503 on supported inference requests. |
| `HOSTNAME` | System hostname | Identifies each backend replica in response headers. |

Readiness deliberately remains healthy during request-level failure injection so the test can exercise gateway retry and failover behavior. This is not a simulation of model startup or Pod readiness failure.

The API currently accepts text messages only, rejects streaming requests and is not a complete OpenAI API implementation.
