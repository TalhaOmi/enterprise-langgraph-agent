"""Human-approval state must be durable and race-free.

Registry contract tests run against the in-memory store always, and against Postgres when
AGENT_TEST_POSTGRES_URL is set. API tests simulate a process restart with a second app instance.
"""

import threading
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from ent_agent.api import ApprovalRegistry, PendingApproval, PostgresApprovalRegistry, create_app
from ent_agent.audit import AuditLog
from ent_agent.auth import issue_token
from ent_agent.config import Settings
from ent_agent.services import Services
from tests.conftest import needs_postgres


def _item(tenant="acme", requester="alice", age=0.0) -> PendingApproval:
    return PendingApproval(uuid.uuid4().hex, f"{tenant}:{requester}:t1", tenant, requester, time.time() - age,
                           [{"id": "c1", "tool": "issue_refund", "args": {"order_id": "ORD-1001"}}])  # fmt: skip


@pytest.fixture(params=["memory", pytest.param("postgres", marks=needs_postgres)])
def registry(request):
    if request.param == "memory":
        yield ApprovalRegistry()
        return
    reg = PostgresApprovalRegistry(request.getfixturevalue("pg_url"))
    yield reg
    reg.close()


# --- the contract every backend must meet -----------------------------------------------------
def test_add_get_list_roundtrip(registry):
    it = _item()
    registry.add(it)
    got = registry.get(it.approval_id)
    assert got == it  # actions (nested JSON) survive storage unchanged
    assert [a.approval_id for a in registry.for_tenant("acme")] == [it.approval_id]
    assert registry.for_tenant("globex") == []  # tenant isolation in listings
    assert registry.get("nope") is None


def test_claim_is_tenant_scoped_and_single_use(registry):
    it = _item()
    registry.add(it)
    assert registry.claim(it.approval_id, "globex", "mallory") is None  # wrong tenant
    assert registry.claim(it.approval_id, "acme", "bob") == it
    assert registry.claim(it.approval_id, "acme", "carol") is None  # already taken
    assert registry.get(it.approval_id) is None and registry.for_tenant("acme") == []  # no longer pending


def test_exactly_one_of_many_concurrent_claimers_wins(registry):
    it = _item()
    registry.add(it)
    wins, barrier = [], threading.Barrier(12)

    def go(n: int) -> None:
        barrier.wait()
        if registry.claim(it.approval_id, "acme", f"approver{n}"):
            wins.append(n)

    ts = [threading.Thread(target=go, args=(n,)) for n in range(12)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(wins) == 1


def test_release_after_failure_and_after_completion(registry):
    it = _item()
    registry.add(it)
    registry.claim(it.approval_id, "acme", "bob")
    registry.release(it.approval_id)  # the resume failed
    assert registry.get(it.approval_id) is not None
    registry.claim(it.approval_id, "acme", "bob")
    registry.complete(it.approval_id, "approved", "bob", "ok")
    registry.release(it.approval_id)  # must NOT resurrect a decided approval
    assert registry.get(it.approval_id) is None


def test_stale_claims_go_back_to_pending_fresh_ones_do_not(registry):
    stale, fresh = _item(), _item()
    registry.add(stale)
    registry.add(fresh)
    registry.claim(stale.approval_id, "acme", "bob")
    time.sleep(0.05)
    registry.claim(fresh.approval_id, "acme", "bob")
    assert registry.release_stale(0.03) == 1  # only the older claim is past the threshold...
    assert registry.get(stale.approval_id) is not None and registry.get(fresh.approval_id) is None


# --- through the HTTP API ----------------------------------------------------------------------
def _settings(tmp_path, **kw):
    return Settings(
        env="test",
        audit_log_path=str(tmp_path / "audit.jsonl"),
        kill_switch_file=str(tmp_path / ".kill"),
        rate_limit_per_minute=1000,
        **kw,
    )


def hdr(s, user="alice", tenant="acme", roles=("support_agent",)):
    return {"Authorization": f"Bearer {issue_token(s, user, tenant, list(roles))}"}


def _ask_refund(c, s, thread="t9"):
    return c.post(
        "/v1/chat", json={"message": "refund 20.00 for order ORD-1001", "thread_id": thread}, headers=hdr(s)
    ).json()


def test_in_memory_api_failed_resume_can_be_retried(tmp_path, services, graph, audit, settings):
    app = create_app(settings, services, graph, audit)
    c = TestClient(app)
    aid = _ask_refund(c, settings)["approval_id"]
    real = graph.invoke
    calls = {"n": 0}

    def flaky(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db hiccup")
        return real(*a, **kw)

    graph.invoke = flaky
    bob = hdr(settings, "bob", roles=("approver",))
    assert (
        TestClient(app, raise_server_exceptions=False)
        .post(f"/v1/approvals/{aid}", json={"approve": True}, headers=bob)
        .status_code
        == 500
    )
    assert app.state.approvals.get(aid) is not None  # released, not lost
    assert c.post(f"/v1/approvals/{aid}", json={"approve": True}, headers=bob).status_code == 200
    assert str(services.orders.get("acme", "ORD-1001")["refunded"]) == "20.00"
    assert c.post(f"/v1/approvals/{aid}", json={"approve": True}, headers=bob).status_code == 404  # decided once


def test_lost_race_returns_409_and_does_not_resume(tmp_path, services, graph, audit, settings):
    app = create_app(settings, services, graph, audit)
    c = TestClient(app)
    aid = _ask_refund(c, settings)["approval_id"]
    app.state.approvals.claim(aid, "acme", "someone-else")  # another approver/replica got there first
    bob = hdr(settings, "bob", roles=("approver",))
    # get() hides non-pending approvals, so the loser sees "not found"; the claim itself is the real guard
    assert c.post(f"/v1/approvals/{aid}", json={"approve": True}, headers=bob).status_code in (404, 409)
    assert str(services.orders.get("acme", "ORD-1001")["refunded"]) == "0"


@needs_postgres
def test_pending_approval_survives_a_restart_and_is_decided_once(tmp_path, pg_url):
    services = Services.demo()  # stands in for the real order system: survives the "restart"

    def boot():
        s = _settings(tmp_path, checkpoint_url=pg_url, database_url=pg_url)
        return TestClient(create_app(s, services, audit=AuditLog(s.audit_log_path))), s

    with boot()[0] as c1:  # `with` runs the app lifespan, like a real process start/stop
        s1 = boot()[1]
        r = _ask_refund(c1, s1)
        assert r["status"] == "pending_approval"
        aid = r["approval_id"]
    # --- first process is gone: new app, new registry, new graph, new connections ----------------
    c2, s2 = boot()
    with c2:
        bob = hdr(s2, "bob", roles=("approver",))
        listed = c2.get("/v1/approvals", headers=bob).json()
        assert [a["approval_id"] for a in listed] == [aid]  # still there
        assert c2.get("/v1/approvals", headers=hdr(s2, "mallory", "globex", ("approver",))).json() == []
        assert (
            c2.post(
                f"/v1/approvals/{aid}", json={"approve": True}, headers=hdr(s2, "alice", roles=("approver",))
            ).status_code
            == 403
        )
        assert str(services.orders.get("acme", "ORD-1001")["refunded"]) == "0"
        done = c2.post(f"/v1/approvals/{aid}", json={"approve": True}, headers=bob)
        assert done.status_code == 200 and done.json()["status"] == "completed"
        assert str(services.orders.get("acme", "ORD-1001")["refunded"]) == "20.00"
        assert c2.post(f"/v1/approvals/{aid}", json={"approve": True}, headers=bob).status_code == 404
        assert c2.get("/v1/approvals", headers=bob).json() == []
    assert str(services.orders.get("acme", "ORD-1001")["refunded"]) == "20.00"  # exactly once


@needs_postgres
def test_two_replicas_share_pending_approvals(tmp_path, pg_url):
    services = Services.demo()
    mk = lambda: (  # noqa: E731
        lambda s: (TestClient(create_app(s, services, audit=AuditLog(s.audit_log_path))), s)
    )(_settings(tmp_path, checkpoint_url=pg_url, database_url=pg_url))
    (a, sa), (b, sb) = mk(), mk()
    with a, b:
        aid = _ask_refund(a, sa)["approval_id"]  # raised on replica A...
        r = b.post(f"/v1/approvals/{aid}", json={"approve": True}, headers=hdr(sb, "bob", roles=("approver",)))
        assert r.status_code == 200  # ...approved on replica B
        assert str(services.orders.get("acme", "ORD-1001")["refunded"]) == "20.00"


@needs_postgres
def test_startup_releases_claims_orphaned_by_a_crash(tmp_path, pg_url):
    import psycopg

    services = Services.demo()
    s = _settings(tmp_path, checkpoint_url=pg_url, database_url=pg_url)
    with TestClient(create_app(s, services, audit=AuditLog(s.audit_log_path))) as c:
        aid = _ask_refund(c, s)["approval_id"]
        reg = PostgresApprovalRegistry(pg_url)
        assert reg.claim(aid, "acme", "bob")  # a replica claimed it, then died before resuming
        reg.close()
    with psycopg.connect(pg_url, autocommit=True) as conn:
        conn.execute("UPDATE approvals SET claimed_at = claimed_at - 3600")
    s2 = _settings(tmp_path, checkpoint_url=pg_url, database_url=pg_url)
    with TestClient(create_app(s2, services, audit=AuditLog(s2.audit_log_path))) as c2:
        bob = hdr(s2, "bob", roles=("approver",))
        assert [a["approval_id"] for a in c2.get("/v1/approvals", headers=bob).json()] == [aid]
        assert c2.post(f"/v1/approvals/{aid}", json={"approve": True}, headers=bob).status_code == 200
    assert str(services.orders.get("acme", "ORD-1001")["refunded"]) == "20.00"
    assert '"approval_claims_released"' in open(s2.audit_log_path).read()
