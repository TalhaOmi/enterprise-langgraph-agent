# FMEA: failure modes of the support agent

Scores are **illustrative first-pass judgements by the author, not measured data**. Scale 1 (best) to 10 (worst); for Detection, 10 means hard to catch. RPN = Severity x Occurrence x Detection. Revisit after real traffic.

| # | Failure mode | Effect | Cause | S | O | D | RPN | Mitigation | Requirement |
|---|---|---|---|---|---|---|-----|-----------|-------------|
| F1 | Cross-tenant data leak | One customer sees another's data | Missing tenant filter | 10 | 2 | 5 | 100 | ACL filter before ranking; tenant-namespaced thread ids | REQ-010 |
| F2 | Prompt injection steers the agent | Unauthorised tool use or leak | Hostile user or document text | 8 | 6 | 4 | 192 | Input guard, untrusted-text sanitising, red-team set in CI | REQ-001 |
| F3 | Double refund on resume | Money paid twice | Node re-runs from first line after interrupt | 9 | 3 | 3 | 81 | Idempotency key per tool call; side effect after interrupt | REQ-004 |
| F4 | Model provider outage | Requests fail | Upstream incident | 5 | 5 | 2 | 50 | Circuit breaker, fallback message | REQ-020 |
| F5 | Runaway tool loop | Cost spike, no answer | Model keeps calling tools | 6 | 4 | 2 | 48 | Step cap and recursion limit | REQ-014 |
| F6 | Stale approval used | Action authorised long after the fact | Approval left pending | 7 | 3 | 4 | 84 | 300 s timeout treated as rejection | REQ-006 |
| F7 | Audit log edited after the fact | Lost accountability | Insider access | 8 | 2 | 6 | 96 | Hash chain verification | REQ-015 |
| F8 | Insecure config in prod | Forged tokens, lost state | Dev defaults deployed | 9 | 3 | 3 | 81 | Refuse to start in prod | REQ-019 |
| F9 | Two approvers (or replicas) both resume one action | Action runs twice or on conflicting decisions | No atomic claim on the approval | 9 | 3 | 3 | 81 | Single conditional UPDATE claims the approval; idempotency keys as a second layer | REQ-025 |
| F10 | Pending approval lost on restart | Customer waits forever; approver cannot see it | Approval ids held in process memory | 6 | 5 | 3 | 90 | Approvals table in Postgres; orphaned claims released at startup | REQ-025 |
| F11 | Limits store (Redis) down | Cost controls disappear, or service stops | Network or node failure | 7 | 3 | 3 | 63 | Fail closed (503) by default and audit it; explicit opt-in to fail open | REQ-027 |
| F12 | Each replica counts its own limit | N times the intended spend | In-process counters with several replicas | 7 | 4 | 5 | 140 | Redis-backed atomic limiter; prod refuses several replicas without it | REQ-026, REQ-031 |
| F13 | Audit records lost with the container | No record of actions | Ephemeral disk on cloud runtime | 8 | 4 | 4 | 128 | Postgres audit table; aws runtime refuses file-only audit | REQ-028, REQ-031 |

Highest RPN first: F2, F12, F13, F1, F7, F10, F6, F3/F8/F9. Open gap: the Postgres and Redis tests skip unless AGENT_TEST_POSTGRES_URL / AGENT_TEST_REDIS_URL are set; CI sets them, a plain `make test` does not, so run `make test-services` before trusting the durable paths locally.
