"""Operational controls: the kill switch and the shared (Redis-backed) rate limits and token budgets.

Kill switch: stop all model/tool activity within one request, no redeploy.
Trip it with `touch .kill_switch` (or AGENT_KILL_SWITCH=true). See docs/RUNBOOK.md.

Limits: with one replica the in-process classes in guardrails/limits.py are enough. With more
than one, each replica would enforce its own limit (N replicas = N times the budget), so the same
interfaces are backed by Redis here. `build_limits()` picks the right pair from the settings.

Design choices worth knowing:
  * Time comes from the Redis server clock, so replicas with skewed clocks still agree.
  * The rate limiter is one atomic Lua script (sliding window), so concurrent replicas cannot
    both take the last slot.
  * The token budget is charged after a run, like the in-process one: a user can overshoot by
    at most one request's tokens. Hard per-request caps are in the graph (max_tokens_per_request).
  * If Redis is unreachable the limiter raises LimitsBackendError and the API fails closed
    (503) unless AGENT_LIMITS_FAIL_OPEN=true. Redis data loss resets counters: enable AOF.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, Protocol

from .config import Settings
from .guardrails.limits import RateLimiter, TokenBudget


def kill_switch_active(settings: Settings) -> bool:
    return settings.kill_switch or Path(settings.kill_switch_file).exists()


class LimitsBackendError(RuntimeError):
    """The shared limits store could not be reached or returned garbage."""


class Limiter(Protocol):
    def allow(self, key: str) -> bool: ...


class Budget(Protocol):
    def has_budget(self, key: str) -> bool: ...
    def charge(self, key: str, tokens: int) -> None: ...
    def used(self, key: str) -> int: ...


# Sliding window in a sorted set. Runs atomically inside Redis; uses the server clock.
_ALLOW_LUA = """
local t = redis.call('TIME')
local now = t[1] * 1000 + math.floor(t[2] / 1000)
local window = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, now - window)
if redis.call('ZCARD', KEYS[1]) >= limit then
  return 0
end
redis.call('ZADD', KEYS[1], now, ARGV[3])
redis.call('PEXPIRE', KEYS[1], window)
return 1
"""


def _client(url: str) -> Any:
    import redis  # pip install ".[redis]"

    # Short timeouts: a slow limiter must not stall every request for 30 s.
    return redis.Redis.from_url(url, socket_timeout=1.0, socket_connect_timeout=1.0, decode_responses=True)


def _guard(fn):
    """Turn any Redis/connection error into one exception type the API knows how to handle."""

    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except LimitsBackendError:
            raise
        except Exception as exc:  # noqa: BLE001 - redis raises several unrelated families
            raise LimitsBackendError(type(exc).__name__) from exc

    return wrapper


class RedisRateLimiter:
    """At most `limit` events per `window` seconds per key, shared by every replica."""

    def __init__(self, url: str, limit: int, window: float = 60.0, prefix: str = "ent:rl:", client: Any = None):
        self.limit, self.window, self.prefix = limit, window, prefix
        self._r = client or _client(url)
        self._script = self._r.register_script(_ALLOW_LUA)

    @_guard
    def allow(self, key: str) -> bool:
        res = self._script(keys=[self.prefix + key], args=[int(self.window * 1000), self.limit, uuid.uuid4().hex])
        return int(res) == 1


class RedisTokenBudget:
    """Daily token budget per key, shared by every replica. Counters expire on their own."""

    def __init__(self, url: str, daily_limit: int, prefix: str = "ent:tok:", client: Any = None):
        self.daily_limit, self.prefix = daily_limit, prefix
        self._r = client or _client(url)

    def _k(self, key: str) -> str:
        seconds = int(self._r.time()[0])
        return f"{self.prefix}{key}:{seconds // 86_400}"

    @_guard
    def has_budget(self, key: str) -> bool:
        return self.used(key) < self.daily_limit

    @_guard
    def charge(self, key: str, tokens: int) -> None:
        k = self._k(key)
        pipe = self._r.pipeline()
        pipe.incrby(k, max(0, int(tokens)))
        pipe.expire(k, 2 * 86_400)  # two days: covers the whole current day plus slack, then self-cleans
        pipe.execute()

    @_guard
    def used(self, key: str) -> int:
        return int(self._r.get(self._k(key)) or 0)


def build_limits(settings: Settings) -> tuple[Limiter, Budget]:
    if settings.redis_url:
        return (
            RedisRateLimiter(settings.redis_url, settings.rate_limit_per_minute),
            RedisTokenBudget(settings.redis_url, settings.daily_token_budget_per_user),
        )
    return RateLimiter(settings.rate_limit_per_minute), TokenBudget(settings.daily_token_budget_per_user)
