# Real inference backend

The Dockerfile extends the same pinned llama.cpp server image used in the standalone smoke test. For this local demo, the model is bundled into a dedicated image loaded into kind, which makes the Pod self-contained without modifying the existing cluster's mounts. Production deployments typically manage large model artifacts separately from runtime images.

The model must already be downloaded to `$HOME/.cache/inference-fleet/models/qwen.gguf`. See [model provenance and the Docker smoke test](../../docs/evidence/milestone-1.md#5-real-cpu-inference--standalone-docker-smoke-test).

From the repository root, build and load the image:

```sh
docker build -t real-inference:qwen-0.5b-v1 \
  -f services/real-inference/Dockerfile \
  "$HOME/.cache/inference-fleet/models"
kind load docker-image real-inference:qwen-0.5b-v1 --name inference-fleet
```

Deploy one real model replica and its private Service:

```sh
kubectl --context kind-inference-fleet apply \
  -f services/real-inference/deployment.yaml \
  -f services/real-inference/service.yaml
kubectl --context kind-inference-fleet rollout status deployment/real-inference --timeout=5m
kubectl --context kind-inference-fleet apply -f deploy/gateway/real-inference-route.yaml
```

The route selects real inference when the request includes `X-Inference-Backend: real`. Requests without this header continue to select the mock backend. This explicit selection is useful for testing; it is not yet weighted canary routing.

With the Envoy Service port-forward already running at localhost:8080:

```sh
curl -i http://localhost:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -H 'X-Inference-Backend: real' \
  -d '{"model":"qwen-0.5b","messages":[{"role":"user","content":"What is Kubernetes?"}],"max_tokens":100}'
```

The initial resource settings (1 CPU/1 GiB request, 4 CPU/2 GiB limit) are starting estimates for this single small CPU-backed replica. Validate them under load before tuning. Stop the standalone Docker server before testing in Kubernetes if it is still running to avoid competing for CPU and memory.
