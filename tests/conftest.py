import os
import uuid

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from ent_agent.audit import AuditLog
from ent_agent.auth import Principal
from ent_agent.config import Settings
from ent_agent.graph.builder import build_graph
from ent_agent.services import Services


@pytest.fixture
def settings(tmp_path):
    return Settings(
        env="test",
        audit_log_path=str(tmp_path / "audit.jsonl"),
        kill_switch_file=str(tmp_path / ".kill"),
        rate_limit_per_minute=1000,
    )


@pytest.fixture
def services():
    return Services.demo()


@pytest.fixture
def audit(settings):
    return AuditLog(settings.audit_log_path)


@pytest.fixture
def graph(settings, services, audit):
    return build_graph(settings, services, audit, InMemorySaver())


def agent_principal(user="alice", tenant="acme", roles=("support_agent",)):
    return Principal(user, tenant, frozenset(roles))


def run(graph, text, principal=None, thread="t1", rid="req-1"):
    principal = principal or agent_principal()
    cfg = {"configurable": {"thread_id": f"{principal.tenant_id}:{principal.user_id}:{thread}"}, "recursion_limit": 40}
    graph.invoke({"messages": [("user", text)], "principal": principal.to_dict(), "request_id": rid}, cfg)
    return cfg, graph.get_state(cfg)


def last_text(state):
    return str(state.values["messages"][-1].content)


# --- optional real services (CI provides them; locally set the env vars to run these tests) ------
# AGENT_TEST_POSTGRES_URL=postgresql://user:pass@localhost:5432/agent
# AGENT_TEST_REDIS_URL=redis://localhost:6379/0
needs_postgres = pytest.mark.skipif(
    not os.environ.get("AGENT_TEST_POSTGRES_URL"), reason="AGENT_TEST_POSTGRES_URL not set"
)
needs_redis = pytest.mark.skipif(not os.environ.get("AGENT_TEST_REDIS_URL"), reason="AGENT_TEST_REDIS_URL not set")


@pytest.fixture
def pg_url():
    """A throwaway schema per test, so tests never see each other's rows."""
    import psycopg

    base = os.environ["AGENT_TEST_POSTGRES_URL"]
    schema = "t_" + uuid.uuid4().hex[:12]
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
    sep = "&" if "?" in base else "?"
    yield f"{base}{sep}options=-csearch_path%3D{schema}"
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f'DROP SCHEMA "{schema}" CASCADE')


@pytest.fixture
def redis_url():
    import redis

    url = os.environ["AGENT_TEST_REDIS_URL"]
    yield url
    redis.Redis.from_url(url).close()
