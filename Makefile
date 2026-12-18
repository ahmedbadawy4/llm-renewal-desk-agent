PYTHON ?= python3
POETRY ?= poetry
DOCKER_COMPOSE ?= docker compose -f infra/docker-compose.yml
HELM ?= helm
KUBECTL ?= kubectl
HELM_RELEASE ?= renewal-desk
HELM_NAMESPACE ?= renewal-desk
IMAGE_REPO ?= renewal-desk
IMAGE_TAG ?= local

# kind cluster to load the image into. Leave empty for other clusters.
KIND_CLUSTER ?=
# kubectl context to use. Set it so a target never runs against whatever
# context happens to be current. Leave empty to use the current one.
KUBE_CONTEXT ?=

HELM_API_BASE ?= http://localhost:30080
HELM_GRAFANA_URL ?= http://localhost:30030
HELM_UI_URL ?= http://localhost:30081
OLLAMA_BASE_URL ?= http://host.docker.internal:11434
VENDOR_ID ?= vendor_123
REQUESTS ?= 1000
SLEEP ?= 0.01

HELM_CMD := $(HELM) $(if $(KUBE_CONTEXT),--kube-context $(KUBE_CONTEXT))
KUBECTL_CMD := $(KUBECTL) $(if $(KUBE_CONTEXT),--context $(KUBE_CONTEXT))

.PHONY: install run-api lint type test format docker-up docker-down ingest-sample migrate
.PHONY: run-evals smoke-eval eval corpus-eval corpus-generate
.PHONY: helm-lint helm-install helm-install-ollama-external helm-uninstall helm-ingest-sample
.PHONY: helm-urls helm-port-forward helm-renewal-brief helm-traffic helm-restart-grafana

install:
	$(POETRY) install

run-api:
	uvicorn src.app.main:app --reload

lint:
	ruff check src tests

format:
	ruff format src tests

type:
	mypy src

test:
	pytest

# Applies the Alembic migrations to DATABASE_URL (default: the Compose Postgres on localhost:5432).
# alembic/env.py imports the app package, which lives under src/.
migrate:
	PYTHONPATH=src $(PYTHON) scripts/migrate.py

ingest-sample:
	@app_id="$$($(DOCKER_COMPOSE) ps -q app)"; \
	if [ -n "$$app_id" ]; then \
		$(DOCKER_COMPOSE) exec app python scripts/load_samples.py; \
	else \
		$(DOCKER_COMPOSE) run --rm app python scripts/load_samples.py; \
	fi

run-evals:
	$(PYTHON) eval/harness.py --cases eval/golden/cases.jsonl --expected eval/golden/expected.jsonl

smoke-eval:
	$(PYTHON) eval/harness.py --smoke

eval: run-evals

corpus-eval:
	LLM_PROVIDER=mock $(PYTHON) eval/corpus_eval.py --check

corpus-generate:
	$(PYTHON) eval/corpus/generate.py

docker-up:
	$(DOCKER_COMPOSE) up -d --build

docker-down:
	$(DOCKER_COMPOSE) down

# Static checks of the Helm chart. They render the templates and need no cluster.
helm-lint:
	$(HELM) lint charts/renewal-desk
	$(HELM) template $(HELM_RELEASE) charts/renewal-desk > /dev/null
	$(HELM) template $(HELM_RELEASE) charts/renewal-desk --set ingress.enabled=true > /dev/null
	$(HELM) template $(HELM_RELEASE) charts/renewal-desk --set mcp.enabled=true --set mcp.authToken=lint-only-token-0123456789 > /dev/null
	$(HELM) template $(HELM_RELEASE) charts/renewal-desk -f charts/renewal-desk/values-eks.yaml --set mcp.ingress.host=mcp.example.internal > /dev/null

helm-install:
	@TIMESTAMP=$$(date +%s); \
	echo "Building image with tag: $(IMAGE_TAG)"; \
	docker build -t $(IMAGE_REPO):$(IMAGE_TAG) .; \
	if [ -n "$(KIND_CLUSTER)" ]; then \
		kind load docker-image $(IMAGE_REPO):$(IMAGE_TAG) --name $(KIND_CLUSTER); \
	fi; \
	echo "Upgrading Helm release with timestamp annotation to force rollout..."; \
	$(HELM_CMD) upgrade --install $(HELM_RELEASE) charts/renewal-desk \
		--namespace $(HELM_NAMESPACE) --create-namespace \
		--set image.repository=$(IMAGE_REPO) \
		--set image.tag=$(IMAGE_TAG) \
		--set image.pullPolicy=IfNotPresent \
		--set ollama.enabled=true \
		--set-string app.deployTimestamp=$$TIMESTAMP; \
	echo "Forcing rollout restart to use new image..."; \
	$(KUBECTL_CMD) -n $(HELM_NAMESPACE) rollout restart deployment/$(HELM_RELEASE); \
	if $(KUBECTL_CMD) -n $(HELM_NAMESPACE) get deployment $(HELM_RELEASE)-ui >/dev/null 2>&1; then \
		$(KUBECTL_CMD) -n $(HELM_NAMESPACE) rollout restart deployment/$(HELM_RELEASE)-ui; \
	fi; \
	echo "Waiting for rollout to complete..."; \
	$(KUBECTL_CMD) -n $(HELM_NAMESPACE) rollout status deployment/$(HELM_RELEASE) --timeout=120s || true; \
	if $(KUBECTL_CMD) -n $(HELM_NAMESPACE) get deployment $(HELM_RELEASE)-ui >/dev/null 2>&1; then \
		$(KUBECTL_CMD) -n $(HELM_NAMESPACE) rollout status deployment/$(HELM_RELEASE)-ui --timeout=60s || true; \
	fi

helm-install-ollama-external:
	docker build -t $(IMAGE_REPO):$(IMAGE_TAG) .
	@if [ -n "$(KIND_CLUSTER)" ]; then \
		kind load docker-image $(IMAGE_REPO):$(IMAGE_TAG) --name $(KIND_CLUSTER); \
	fi
	$(HELM_CMD) upgrade --install $(HELM_RELEASE) charts/renewal-desk \
		--namespace $(HELM_NAMESPACE) --create-namespace \
		--set image.repository=$(IMAGE_REPO) \
		--set image.tag=$(IMAGE_TAG) \
		--set image.pullPolicy=IfNotPresent \
		--set app.llmProvider=ollama \
		--set app.ollamaBaseUrl=$(OLLAMA_BASE_URL)

helm-uninstall:
	$(HELM_CMD) uninstall $(HELM_RELEASE) --namespace $(HELM_NAMESPACE)

helm-ingest-sample:
	$(KUBECTL_CMD) -n $(HELM_NAMESPACE) exec deploy/$(HELM_RELEASE) -- python scripts/load_samples.py

helm-urls:
	@echo "API: $(HELM_API_BASE)"
	@echo "Grafana: $(HELM_GRAFANA_URL)"
	@echo "UI: $(HELM_UI_URL)"

helm-port-forward:
	@echo "Starting port-forward for API (8000)."
	@echo "API: http://localhost:8000"
	@echo "Press Ctrl+C to stop."
	$(KUBECTL_CMD) -n $(HELM_NAMESPACE) port-forward svc/$(HELM_RELEASE) 8000:8000

helm-renewal-brief:
	curl -sS -X POST "$(HELM_API_BASE)/renewal-brief?vendor_id=$(VENDOR_ID)" \
		-H "Content-Type: application/json" \
		-d '{"refresh": false}' | python3 -m json.tool

helm-traffic:
	@echo "Sending $(REQUESTS) requests to $(HELM_API_BASE)..."
	@for i in $$(seq 1 $(REQUESTS)); do \
		curl -sS -o /dev/null -X POST "$(HELM_API_BASE)/renewal-brief?vendor_id=$(VENDOR_ID)" \
			-H "Content-Type: application/json" \
			-d '{"refresh": false}'; \
		sleep $(SLEEP); \
	done

helm-restart-grafana:
	$(KUBECTL_CMD) -n $(HELM_NAMESPACE) rollout restart deploy/$(HELM_RELEASE)-grafana
