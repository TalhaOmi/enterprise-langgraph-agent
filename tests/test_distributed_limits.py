"""Rate limits and token budgets must hold across replicas (Redis) and fail closed when Redis is gone.

In-process behaviour is covered in test_platform.py; here the same interfaces are exercised through
Redis when AGENT_TEST_REDIS_URL is set. The no-Redis tests always run.
"""

import threading
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from ent_agent.api import create_app
from ent_agent.auth import issue_token
from ent_agent.config import Settings
from ent_agent.controls import LimitsBackendError, RedisRateLimiter, RedisTokenBudget, build_limits
from ent_agent.guardrails.limits import RateLimiter, TokenBudget
from tests.conftest import needs_redis

DEAD_REDIS = "redis://127.0.0.1:9/0"  # nothing listens on the discard port


def _prefix() -> str:
    return f"test:{uuid.uuid4().hex}:"  # every test gets its own key space


# --- always-on: wiring and failure behaviour ---------------------------------------------------
def test_build_limits_picks_backend_from_settings():
    limiter, budget = build_limits(Settings(env="test"))
    assert isinstance(limiter, RateLimiter) and isinstance(budget, TokenBudget)
    limiter, budget = build_limits(Settings(env="test", redis_url=DEAD_REDIS))
    assert isinstance(limiter, RedisRateLimiter) and isinstance(budget, RedisTokenBudget)


def test_prod_with_several_replicas_requires_shared_state():
    base = dict(env="prod", jwt_secret="x" * 40, llm_model="ollama:llama3.1", checkpoint_url="postgresql://u:p@h/db")
    Settings(**base)  # one replica: fine
    with pytest.raises(ValueError, match="AGENT_REDIS_URL is required"):
        Settings(**base, replicas=2)
    Settings(**base, replicas=2, redis_url="redis://r:6379/0")
    with pytest.raises(ValueError, match="redis"):
        Settings(env="test", redis_url="http://not-redis")


def test_unreachable_redis_raises_one_clear_error():
    with pytest.raises(LimitsBackendError):
        RedisRateLimiter(DEAD_REDIS, 5).allow("k")
    with pytest.raises(LimitsBackendError):
        RedisTokenBudget(DEAD_REDIS, 100).has_budget("k")


def _api(tmp_path, services, graph, audit, **kw):
    s = Settings(
        env="test",
        audit_log_path=str(tmp_path / "audit.jsonl"),
        kill_switch_file=str(tmp_path / ".kill"),
        redis_url=DEAD_REDIS,
        **kw,
    )
    h = {"Authorization": f"Bearer {issue_token(s, 'alice', 'acme', ['support_agent'])}"}
    return TestClient(create_app(s, services, graph, audit)), h, s


def test_api_fails_closed_when_the_limit_store_is_down(tmp_path, services, graph, audit):
    c, h, s = _api(tmp_path, services, graph, audit)
    r = c.post("/v1/chat", json={"message": "status of order ORD-1001"}, headers=h)
    assert r.status_code == 503 and "redis" not in r.text.lower()  # no internals leaked
    assert '"limits_backend_unavailable"' in open(s.audit_log_path).read()


def test_api_can_be_told_to_fail_open(tmp_path, services, graph, audit):
    c, h, s = _api(tmp_path, services, graph, audit, limits_fail_open=True)
    r = c.post("/v1/chat", json={"message": "status of order ORD-1001"}, headers=h)
    assert r.status_code == 200 and r.json()["status"] == "completed"  # the answer is not thrown away either
    log = open(s.audit_log_path).read()
    assert '"fail_open": true' in log and '"budget_charge_failed"' in log


# --- against a real Redis ----------------------------------------------------------------------
@needs_redis
def test_two_replicas_share_one_rate_limit(redis_url):
    a, b = (RedisRateLimiter(redis_url, 5, prefix=_prefix()) for _ in range(2))
    b.prefix = a.prefix  # same key space, separate objects, like two processes
    results = [(a if i % 2 == 0 else b).allow("acme:alice") for i in range(8)]
    assert results == [True] * 5 + [False] * 3
    assert a.allow("acme:bob")  # other users are unaffected


@needs_redis
def test_window_slides(redis_url):
    lim = RedisRateLimiter(redis_url, 2, window=0.4, prefix=_prefix())
    assert [lim.allow("k") for _ in range(3)] == [True, True, False]
    time.sleep(0.5)
    assert lim.allow("k")


@needs_redis
def test_concurrent_callers_cannot_exceed_the_limit(redis_url):
    p = _prefix()
    limiters = [RedisRateLimiter(redis_url, 50, prefix=p) for _ in range(2)]
    allowed, lock = [], threading.Lock()

    def worker(n: int) -> None:
        for _ in range(10):
            ok = limiters[n % 2].allow("hot")
            with lock:
                allowed.append(ok)

    ts = [threading.Thread(target=worker, args=(n,)) for n in range(16)]  # 160 attempts for 50 slots
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sum(allowed) == 50


@needs_redis
def test_token_budget_is_shared_and_expires(redis_url):
    p = _prefix()
    a, b = RedisTokenBudget(redis_url, 100, prefix=p), RedisTokenBudget(redis_url, 100, prefix=p)
    assert a.has_budget("u") and a.used("u") == 0
    a.charge("u", 60)
    b.charge("u", 50)
    assert a.used("u") == 110 and not a.has_budget("u") and not b.has_budget("u")
    assert b.has_budget("someone-else")
    a.charge("u", -5)  # negative charges are ignored, never a refund
    assert a.used("u") == 110
    ttl = a._r.ttl(a._k("u"))
    assert 0 < ttl <= 2 * 86_400  # counters clean themselves up


@needs_redis
def test_budget_resets_on_a_new_day(redis_url):
    p = _prefix()
    b = RedisTokenBudget(redis_url, 10, prefix=p)
    b.charge("u", 10)
    assert not b.has_budget("u")
    real_time = b._r.time
    b._r = _TimeShift(b._r, real_time()[0] + 86_400)  # the Redis clock says: tomorrow
    assert b.has_budget("u") and b.used("u") == 0


class _TimeShift:
    """Wrap a redis client so TIME reports a chosen moment; everything else passes through."""

    def __init__(self, inner, now: int):
        self._inner, self._now = inner, now

    def time(self):
        return (self._now, 0)

    def __getattr__(self, name):
        return getattr(self._inner, name)


@needs_redis
def test_api_replicas_share_limits_and_budget(tmp_path, services, audit, redis_url):
    from langgraph.checkpoint.memory import InMemorySaver

    from ent_agent.graph.builder import build_graph

    def replica(**kw):
        s = Settings(env="test", audit_log_path=str(tmp_path / "audit.jsonl"),
                     kill_switch_file=str(tmp_path / ".kill"), redis_url=redis_url, **kw)  # fmt: skip
        g = build_graph(s, services, audit, InMemorySaver())
        return TestClient(create_app(s, services, g, audit)), s

    # unique identity per test run so earlier runs cannot interfere
    tenant = "t" + uuid.uuid4().hex[:8]
    (c1, s1), (c2, _) = replica(rate_limit_per_minute=3), replica(rate_limit_per_minute=3)
    h = {"Authorization": f"Bearer {issue_token(s1, 'alice', tenant, ['support_agent'])}"}
    body = {"message": "What is the refund policy?"}
    codes = [(c1, c2)[i % 2].post("/v1/chat", json=body, headers=h).status_code for i in range(5)]
    assert codes == [200, 200, 200, 429, 429]  # the 4th request is refused no matter which replica gets it

    tenant2 = "t" + uuid.uuid4().hex[:8]
    (c3, s3), (c4, _) = replica(daily_token_budget_per_user=1), replica(daily_token_budget_per_user=1)
    h2 = {"Authorization": f"Bearer {issue_token(s3, 'alice', tenant2, ['support_agent'])}"}
    assert c3.post("/v1/chat", json=body, headers=h2).status_code == 200  # spends > 1 token on replica 3
    r = c4.post("/v1/chat", json=body, headers=h2)  # replica 4 knows about it
    assert r.status_code == 429 and "budget" in r.json()["detail"]
