.PHONY: install test test-services lint run up up-ollama integration trace audit-verify audit-verify-db tf-check
install:
	pip install -e ".[dev,postgres,redis,ollama,bedrock]"
test:
	python -m pytest -q
# Also runs the Postgres and Redis tests: start them first (e.g. `docker run -d -p 5432:5432 -e POSTGRES_USER=agent -e POSTGRES_PASSWORD=pw -e POSTGRES_DB=agent postgres:16` and `docker run -d -p 6379:6379 redis:7`)
test-services:
	AGENT_TEST_POSTGRES_URL=postgresql://agent:pw@localhost:5432/agent AGENT_TEST_REDIS_URL=redis://localhost:6379/0 python -m pytest -q
lint:
	ruff check . && ruff format --check .
run:
	uvicorn ent_agent.api:create_app --factory --reload --port 8000
up:
	docker compose up --build
up-ollama:
	docker compose --profile ollama up --build
integration:
	python scripts/integration_test.py http://127.0.0.1:8000 --restart "docker compose restart api" --rate-limit 5
trace:
	python -m pytest -q --junitxml=junit.xml && python scripts/trace_check.py --junit junit.xml
audit-verify:
	python -m ent_agent.audit --file audit.log.jsonl
audit-verify-db:
	python -m ent_agent.audit --db "$$AGENT_DATABASE_URL"
tf-check:
	cd infra/terraform && terraform fmt -check -recursive && terraform init -backend=false -input=false && terraform validate
