# Interface control document

Each interface is written down, owned, and changed only through `CHANGE_CONTROL.md`. Owner is a role, not a person.

| ID | Interface | Provider -> Consumer | Contract | Owner role |
|----|-----------|----------------------|----------|-----------|
| IF-01 | HTTP API | Client -> `api.py` | `POST /v1/chat`, `POST /v1/approvals/{id}`; JWT bearer; message max 8000 chars; responses carry security headers | API owner |
| IF-02 | Graph state | `api.py` -> LangGraph | `messages`, `principal`, `request_id`; thread id `tenant:user:thread` | Agent owner |
| IF-03 | Tool registry | Graph -> `tools/registry.py` | Each tool has a pydantic args model (`extra=forbid`) and a risk tier READ/WRITE/HIGH | Policy owner |
| IF-04 | Knowledge store | Graph -> `rag/store.py` | Query returns only docs matching tenant and role, each with a hash and id for `[doc:id]` citations | Data owner |
| IF-05 | Model provider | `llm.py` -> provider | `get_llm()` returns a chat model; timeout 30 s; behind circuit breaker. Providers: Ollama (`/api/chat`), AWS Bedrock Converse (AWS credential chain only), others via `init_chat_model` | Platform owner |
| IF-06 | Audit sink | Graph and API -> `audit.py` | Hash-chained, fingerprints not raw prompts; JSONL file and/or Postgres `audit_events` (append-only, one chain, advisory-locked writers) | Security owner |
| IF-07 | Checkpointer | Graph -> Postgres | `PostgresSaver` in prod, in-memory only in dev/test | Platform owner |
| IF-08 | Shared limits | `api.py` -> Redis | Sliding-window rate limit (atomic Lua, server clock) and daily token counters; unreachable store => 503 unless `AGENT_LIMITS_FAIL_OPEN` | Platform owner |
| IF-09 | Approvals store | `api.py` -> Postgres | Table `approvals`; states pending, resuming, approved, denied, expired; claim is a single conditional UPDATE | Platform owner |
