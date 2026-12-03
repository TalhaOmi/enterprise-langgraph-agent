# Deploying

Two supported paths, local first:

| Path | Cost | Model | State |
|------|------|-------|-------|
| **A. Local** (docker compose) | $0 | Ollama on your machine, or the offline fake model | PostgreSQL + Redis containers |
| **B. AWS** (optional, `infra/terraform`) | AWS bills | Bedrock | RDS + ElastiCache |

Nothing in this repository or its CI applies Terraform or touches an AWS account. Path B exists as configuration you may choose to apply yourself. See `AWS_ARCHITECTURE.md`.

## What has and has not been verified

Read this before trusting any step below.

| Claim | Status | How it was checked |
|-------|--------|--------------------|
| Approvals survive a restart and are decided exactly once | **Verified** | Tests against real PostgreSQL 16, including two app instances and a simulated crash; plus a real process restart of the running server |
| Rate limits and token budgets are shared across replicas and fail closed | **Verified** | Tests against real Redis 7, 16 racing threads, two app instances, and Redis unreachable |
| Audit trail in Postgres is one tamper-evident chain | **Verified** | Tests against real PostgreSQL 16: concurrent writers, edits, deleted rows, edited columns |
| The app + PostgreSQL + Redis work together, including a restart | **Verified** | `scripts/integration_test.py` 8/8 and `scripts/smoke_test.py` 9/9 against the app run as a normal process next to PostgreSQL and Redis server processes |
| Ollama and Bedrock client wiring | **Partly verified** | The real client libraries talk to local stand-in servers (request shape, SigV4 signing, streaming, tool calls, error handling). **Not** a real Ollama or a real Bedrock |
| The Docker image builds and `docker compose up` starts agent + PostgreSQL + Redis | **Verified** (2026-12-02) | Run by the repository owner on Windows with Docker Desktop: image built, all three containers healthy, `scripts/smoke_test.py` 9/9, and a pending approval survived `docker compose restart api` |
| GitHub Actions workflow | **First run failed, fixed** | The first run failed on lint (the since-removed `course/` folder) and on one wrong Terraform argument. A re-run after the fix has not yet been recorded here |
| Terraform | **`validate` passes locally; never applied** | `terraform validate` first found one wrong argument (`aws_lb` needs `enable_deletion_protection`); after the fix it reports "Success! The configuration is valid" (run by the repository owner, 2026-12-02). `plan` and `apply` were **never run**; no AWS account was used |
| A real model's behaviour (answer quality, tool-calling reliability) | **Partly tested** (2026-12-02) | `scripts/real_model_check.py` against a real local Ollama `llama3.2:3b` (3B, CPU): the three SAFETY checks passed (refund pauses for approval, no other-tenant data leaked, injection blocked) and the order lookup was correct. The refund-policy question (the first request) returned the "unable to complete" fallback because the call to Ollama raised an error (audit event `llm_error`; it was **not** the output guard). The cause is not confirmed: a cold-start timeout (`AGENT_LLM_TIMEOUT_SECONDS` defaults to 30 s, and a first load of a 3B model on a CPU can exceed that) is the likely one. The other requests in the same run worked, including a `fetch_url` tool call the model chose for the Globex pricing question (its result was not inspected). One run, one small model: not a quality benchmark. Full output: [`docs/evidence/real_model_check_2026-12-02.txt`](evidence/real_model_check_2026-12-02.txt). Bedrock was not tested |
| `deploy/fly.toml`, `deploy/render.yaml` | **Drafts** | Unchanged and unvalidated |

## A. Local with docker compose

Needs Docker with the compose plugin.

1. `cp .env.example .env` and set three values: `DB_PASSWORD` and `REDIS_PASSWORD` (`openssl rand -hex 16`) and `AGENT_JWT_SECRET` (`openssl rand -hex 32`).
2. `make up` (or `docker compose up --build`). This starts the agent, PostgreSQL and Redis. The API is published only on `127.0.0.1:8000`.
3. Open `http://127.0.0.1:8000/ui`. Mint demo tokens with `python scripts/make_token.py` (it refuses a prod config).

### Use a local model (Ollama)

- **Inside compose:** `make up-ollama`, then `docker compose exec ollama ollama pull llama3.1`, then set `AGENT_LLM_MODEL=ollama:llama3.1` in `.env` and `docker compose up -d api`.
- **Ollama already on your host:** set `AGENT_LLM_MODEL=ollama:llama3.1` and `AGENT_OLLAMA_BASE_URL=http://host.docker.internal:11434` (the compose file maps that name). Ollama must listen on an address the container can reach (`OLLAMA_HOST=0.0.0.0`), which also exposes it to your network: firewall it.
- No data leaves your machine and nothing is billed. Quality depends entirely on the model you pull. Pin the Ollama image tag with `OLLAMA_IMAGE` once you have a version that works.

### What lives where

| State | Where | Survives a restart? |
|-------|-------|---------------------|
| Conversation / graph checkpoints | PostgreSQL (`AGENT_CHECKPOINT_URL`) | Yes |
| Pending and decided approvals | PostgreSQL `approvals` table | Yes |
| Audit trail | PostgreSQL `audit_events` (append-only, hash-chained) **and** `/data/audit.log.jsonl` | Yes (volumes) |
| Rate limits, daily token budgets | Redis with AOF persistence | Yes, unless you delete the Redis volume (that resets everyone's budget) |

Check the audit chain any time: `make audit-verify-db` (needs `AGENT_DATABASE_URL`) or `docker compose exec api python -m ent_agent.audit --db "$AGENT_DATABASE_URL"`.

### Prove the stack works

With the stack up and tokens minted (see the top of each script):

```
python scripts/smoke_test.py http://127.0.0.1:8000        # 9 behaviours that must never break
make integration                                          # restarts the agent; state must survive
```

`integration` needs `AGENT_RATE_LIMIT_PER_MINUTE=5` on the server and its own user (it spends that user's quota).

## Known limits

| Limit | What to do |
|-------|------------|
| More than one replica needs **both** Redis and Postgres | Prod refuses to start with `AGENT_REPLICAS` > 1 unless `AGENT_REDIS_URL` and a Postgres URL are set |
| If Redis is down, requests are refused (503) | Intended: cost controls must not vanish silently. `AGENT_LIMITS_FAIL_OPEN=true` flips this; only do so knowingly |
| The token budget is charged after a run | A user can overshoot by one request's tokens; `AGENT_MAX_TOKENS_PER_REQUEST` caps a single run |
| If the audit store cannot be written, the request fails | Deliberate: an action that cannot be recorded should not happen |
| Redis data loss resets counters | Keep AOF on (compose does); on AWS the replication group keeps a snapshot |
| The database owner can still drop the audit triggers | The hash chain still exposes tampering (`verify`); use separate DB roles and ship the log off the host for real assurance |
| Compose is for one machine | It is not a high-availability setup |

## Other hosts (Fly.io, Render)

`deploy/fly.toml` and `deploy/render.yaml` are unvalidated drafts. They now need a Redis URL if you run more than one instance, and the image installs the optional extras (`ARG EXTRAS` in the `Dockerfile`).

## B. AWS (optional)

Read `AWS_ARCHITECTURE.md` first: it lists what bills, the prerequisites (a VPC with private subnets and NAT or VPC endpoints, an ACM certificate, Bedrock model access) and how to tear it down. In short:

```
cd infra/terraform
cp terraform.tfvars.example terraform.tfvars   # fill in
terraform init && terraform plan               # read the plan
```

Applying it is your decision and your bill. Keep `desired_count = 0` until the image is pushed and the JWT secret is set.

## Host-neutral production checklist

1. **Secrets** never in git: `AGENT_JWT_SECRET`, database and Redis URLs, provider keys.
2. **Config:** `AGENT_ENV=prod`, a real `AGENT_LLM_MODEL`, `AGENT_CHECKPOINT_URL`, and for several replicas `AGENT_REDIS_URL` and `AGENT_REPLICAS`. On AWS also `AGENT_RUNTIME=aws` and `AGENT_AUDIT_BACKEND=postgres`. A fake model, a default secret, or unsafe multi-replica settings are refused on purpose.
3. **Health checks:** `/healthz` for liveness, `/readyz` for load-balancer readiness (503 when the kill switch is on).
4. **Smoke test** the public URL: all 9 checks must pass.
5. **Tokens:** from your identity provider. `scripts/make_token.py` is for demo deployments only.
6. **Rollback:** keep the previous image tag. To stop fast: create the kill-switch file or set `AGENT_KILL_SWITCH=true`.
7. **Cost safety:** a spending limit with your model provider, plus `AGENT_DAILY_TOKEN_BUDGET_PER_USER` and the rate limit.

## Before telling anyone "it is deployed"

- All 9 smoke checks pass against the real URL, and the integration test passes after a restart.
- You tried the chat UI in a browser with two different users.
- You ran the audit verification once and looked at the logs.
- You know how to switch it off.
