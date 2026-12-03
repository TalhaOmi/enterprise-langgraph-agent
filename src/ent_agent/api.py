"""HTTP API (FastAPI). This is the enforcement perimeter around the graph.

Per request, in order: authenticate -> kill switch -> rate limit -> token budget -> run graph.
Approvals are a separate endpoint restricted to the `approver` role, same tenant, never the
requester (separation of duties), with an expiry.

Approval state is durable: with a Postgres URL configured, pending approvals live in the
`approvals` table, so they survive a restart and are visible to every replica. Deciding one is an
atomic claim (UPDATE ... WHERE status='pending'), so two approvers - or two replicas - can never both
resume the same action. Without a database (dev/tests) the same interface is held in memory.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import uuid
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from langgraph.types import Command
from pydantic import BaseModel, Field

from .audit import AuditLog
from .auth import AuthError, Principal, verify_token
from .config import Settings
from .controls import LimitsBackendError, build_limits, kill_switch_active
from .graph.builder import build_graph, make_checkpointer
from .graph.nodes import _text
from .logging_setup import configure_logging
from .services import Services

log = logging.getLogger("ent_agent.api")

_THREAD_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_STATIC = Path(__file__).parent / "static"
_UI_FILES = {
    "": ("chat.html", "text/html"),
    "/chat.js": ("chat.js", "text/javascript"),
    "/chat.css": ("chat.css", "text/css"),
}
# Strict CSP for the chat page: only our own script and styles, no inline code, no framing, same-origin requests only.
_UI_CSP = "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=20_000)
    thread_id: str | None = None


class ChatOut(BaseModel):
    request_id: str
    thread_id: str
    status: str  # completed | blocked | pending_approval
    answer: str | None = None
    approval_id: str | None = None
    actions: list[dict] | None = None


STALE_CLAIM_SECONDS = 120.0


class ApprovalIn(BaseModel):
    approve: bool
    reason: str = Field(default="", max_length=300)


@dataclass
class PendingApproval:
    approval_id: str
    thread_key: str
    tenant_id: str
    requester: str
    created_at: float
    actions: list[dict]


class ApprovalRegistry:
    """In-memory approvals (dev/tests, single process). Same interface as PostgresApprovalRegistry."""

    def __init__(self) -> None:
        self._items: dict[str, PendingApproval] = {}
        self._status: dict[str, tuple[str, float]] = {}  # approval_id -> (status, claimed_at)
        self._lock = threading.Lock()

    def add(self, item: PendingApproval) -> None:
        with self._lock:
            self._items[item.approval_id] = item
            self._status[item.approval_id] = ("pending", 0.0)

    def get(self, approval_id: str) -> PendingApproval | None:
        """Only an approval that is still waiting for a decision."""
        with self._lock:
            ok = self._status.get(approval_id, ("", 0))[0] == "pending"
            return self._items.get(approval_id) if ok else None

    def claim(self, approval_id: str, tenant_id: str, decided_by: str) -> PendingApproval | None:
        """Atomically take a pending approval. Exactly one caller gets it; everyone else gets None."""
        with self._lock:
            item = self._items.get(approval_id)
            if item is None or item.tenant_id != tenant_id or self._status[approval_id][0] != "pending":
                return None
            self._status[approval_id] = ("resuming", time.time())
            return item

    def complete(self, approval_id: str, status: str, decided_by: str, reason: str) -> None:
        with self._lock:
            self._status[approval_id] = (status, time.time())

    def release(self, approval_id: str) -> None:
        """The resume failed: put it back so someone can try again."""
        with self._lock:
            if self._status.get(approval_id, ("", 0))[0] == "resuming":  # never revive a decided one
                self._status[approval_id] = ("pending", 0.0)

    def release_stale(self, older_than_s: float) -> int:
        """A claim whose process died mid-resume goes back to pending. Resume is idempotent."""
        now, n = time.time(), 0
        with self._lock:
            for aid, (st, at) in self._status.items():
                if st == "resuming" and now - at > older_than_s:
                    self._status[aid] = ("pending", 0.0)
                    n += 1
        return n

    def for_tenant(self, tenant_id: str) -> list[PendingApproval]:
        with self._lock:
            return [
                i
                for i in self._items.values()
                if i.tenant_id == tenant_id and self._status[i.approval_id][0] == "pending"
            ]

    def close(self) -> None:
        pass


_APPROVALS_SCHEMA = """
CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    thread_key  TEXT NOT NULL,
    tenant_id   TEXT NOT NULL,
    requester   TEXT NOT NULL,
    created_at  DOUBLE PRECISION NOT NULL,
    actions     JSONB NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'resuming', 'approved', 'denied', 'expired')),
    claimed_at  DOUBLE PRECISION,
    decided_by  TEXT,
    decided_at  DOUBLE PRECISION,
    reason      TEXT
);
CREATE INDEX IF NOT EXISTS approvals_tenant_status ON approvals (tenant_id, status);
"""


def _row(r: tuple) -> PendingApproval:
    return PendingApproval(r[0], r[1], r[2], r[3], r[4], r[5])


class PostgresApprovalRegistry:
    """Durable approvals. Every method is one short transaction; the claim is a single UPDATE."""

    def __init__(self, url: str) -> None:
        from psycopg_pool import ConnectionPool  # pip install ".[postgres]"

        self._pool = ConnectionPool(url, min_size=1, max_size=4, open=True, kwargs={"autocommit": True})
        with self._pool.connection() as conn:
            conn.execute("SELECT pg_advisory_lock(7424002)")  # replicas booting together must not race on DDL
            try:
                conn.execute(_APPROVALS_SCHEMA)
            finally:
                conn.execute("SELECT pg_advisory_unlock(7424002)")

    def add(self, item: PendingApproval) -> None:
        from psycopg.types.json import Jsonb

        with self._pool.connection() as conn:
            conn.execute(
                "INSERT INTO approvals (approval_id, thread_key, tenant_id, requester, created_at, actions) VALUES (%s, %s, %s, %s, %s, %s)",
                (item.approval_id, item.thread_key, item.tenant_id, item.requester, item.created_at,
                 Jsonb(item.actions)),
            )  # fmt: skip

    def get(self, approval_id: str) -> PendingApproval | None:
        with self._pool.connection() as conn:
            r = conn.execute(
                "SELECT approval_id, thread_key, tenant_id, requester, created_at, actions FROM approvals WHERE approval_id = %s AND status = 'pending'",
                (approval_id,),
            ).fetchone()
        return _row(r) if r else None

    def claim(self, approval_id: str, tenant_id: str, decided_by: str) -> PendingApproval | None:
        with self._pool.connection() as conn:
            r = conn.execute(
                "UPDATE approvals SET status = 'resuming', claimed_at = %s, decided_by = %s"
                " WHERE approval_id = %s AND tenant_id = %s AND status = 'pending'"
                " RETURNING approval_id, thread_key, tenant_id, requester, created_at, actions",
                (time.time(), decided_by, approval_id, tenant_id),
            ).fetchone()
        return _row(r) if r else None

    def complete(self, approval_id: str, status: str, decided_by: str, reason: str) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                "UPDATE approvals SET status = %s, decided_by = %s, decided_at = %s, reason = %s"
                " WHERE approval_id = %s",
                (status, decided_by, time.time(), reason[:300], approval_id),
            )

    def release(self, approval_id: str) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                "UPDATE approvals SET status = 'pending', claimed_at = NULL, decided_by = NULL"
                " WHERE approval_id = %s AND status = 'resuming'",
                (approval_id,),
            )

    def release_stale(self, older_than_s: float) -> int:
        with self._pool.connection() as conn:
            cur = conn.execute(
                "UPDATE approvals SET status = 'pending', claimed_at = NULL, decided_by = NULL"
                " WHERE status = 'resuming' AND claimed_at < %s",
                (time.time() - older_than_s,),
            )
            return cur.rowcount

    def for_tenant(self, tenant_id: str) -> list[PendingApproval]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT approval_id, thread_key, tenant_id, requester, created_at, actions FROM approvals WHERE tenant_id = %s AND status = 'pending' ORDER BY created_at",
                (tenant_id,),
            ).fetchall()
        return [_row(r) for r in rows]

    def close(self) -> None:
        self._pool.close()


def build_approvals(settings: Settings) -> ApprovalRegistry | PostgresApprovalRegistry:
    return PostgresApprovalRegistry(settings.db_url) if settings.db_url else ApprovalRegistry()


def create_app(
    settings: Settings | None = None,
    services: Services | None = None,
    graph=None,
    audit: AuditLog | None = None,
) -> FastAPI:
    settings = settings or Settings()
    services = services or Services.demo()
    stack = ExitStack()
    if audit is None:
        audit = AuditLog.from_settings(settings)
        stack.callback(audit.close)
    graph = graph or build_graph(settings, services, audit, make_checkpointer(settings, stack))
    limiter, budget = build_limits(settings)
    approvals = build_approvals(settings)
    stack.callback(approvals.close)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        configure_logging()
        released = approvals.release_stale(STALE_CLAIM_SECONDS)  # claims orphaned by a crash mid-resume
        if released:
            audit.record("approval_claims_released", count=released)
        yield
        stack.close()

    app = FastAPI(title="Enterprise LangGraph Agent", version="0.1.0", lifespan=lifespan,
                  docs_url=None if settings.env == "prod" else "/docs", redoc_url=None)  # fmt: skip
    app.state.audit, app.state.settings, app.state.approvals = audit, settings, approvals

    # -- plumbing -------------------------------------------------------------------------
    @app.middleware("http")
    async def request_context(request: Request, call_next):
        request.state.request_id = uuid.uuid4().hex
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(Exception)
    async def unhandled(_: Request, __: Exception):
        # never leak stack traces / internals to clients; details are in server logs
        return JSONResponse({"detail": "internal error"}, status_code=500)

    def principal_dep(authorization: str | None = Header(default=None)) -> Principal:
        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(401, "missing bearer token")
        try:
            return verify_token(settings, authorization.split(" ", 1)[1])
        except AuthError:
            raise HTTPException(401, "invalid or expired token") from None

    def admit(principal: Principal, request_id: str) -> None:
        if kill_switch_active(settings):
            raise HTTPException(503, "service temporarily disabled")
        who = {"request_id": request_id, "user_id": principal.user_id, "tenant_id": principal.tenant_id}
        key = f"{principal.tenant_id}:{principal.user_id}"
        try:
            if not limiter.allow(key):
                audit.record("rate_limited", **who)
                raise HTTPException(429, "rate limit exceeded")
            if not budget.has_budget(key):
                audit.record("budget_exhausted", **who)
                raise HTTPException(429, "daily token budget exhausted")
        except LimitsBackendError as exc:
            audit.record("limits_backend_unavailable", **who, error=str(exc), fail_open=settings.limits_fail_open)
            if not settings.limits_fail_open:
                raise HTTPException(503, "service temporarily unavailable") from None

    def finish(config: dict, principal: Principal, thread_key: str, request_id: str, thread_id: str) -> ChatOut:
        snap = graph.get_state(config)
        values = snap.values
        try:
            budget.charge(f"{principal.tenant_id}:{principal.user_id}", values.get("tokens_used", 0))
        except LimitsBackendError as exc:  # the work is already done; do not throw the answer away
            audit.record("budget_charge_failed", request_id=request_id, tenant_id=principal.tenant_id,
                         user_id=principal.user_id, error=str(exc))  # fmt: skip
        interrupts = [i for t in snap.tasks for i in t.interrupts]
        if snap.next and interrupts:
            payload = interrupts[0].value
            approval_id = uuid.uuid4().hex
            approvals.add(
                PendingApproval(
                    approval_id, thread_key, principal.tenant_id, principal.user_id, time.time(), payload["actions"]
                )
            )
            return ChatOut(request_id=request_id, thread_id=thread_id, status="pending_approval",
                           approval_id=approval_id, actions=payload["actions"])  # fmt: skip
        answer = _text(values["messages"][-1].content)
        blocked = values.get("blocked")
        status = "blocked" if blocked and blocked != "output_retry" else "completed"
        return ChatOut(request_id=request_id, thread_id=thread_id, status=status, answer=answer)

    # -- chat UI (static files; the page itself holds no secrets and needs a bearer token to do anything) --
    def _ui(suffix: str) -> Response:
        name, ctype = _UI_FILES[suffix]
        return Response((_STATIC / name).read_bytes(), media_type=ctype, headers={"Content-Security-Policy": _UI_CSP})

    @app.get("/ui", include_in_schema=False)
    def ui_page() -> Response:
        return _ui("")

    @app.get("/ui/chat.js", include_in_schema=False)
    def ui_js() -> Response:
        return _ui("/chat.js")

    @app.get("/ui/chat.css", include_in_schema=False)
    def ui_css() -> Response:
        return _ui("/chat.css")

    # -- endpoints ------------------------------------------------------------------------
    @app.get("/healthz")
    def healthz() -> dict:
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz() -> dict:
        if kill_switch_active(settings):
            raise HTTPException(503, "kill switch active")
        return {"status": "ready"}

    @app.post("/v1/chat", response_model=ChatOut)
    def chat(body: ChatIn, request: Request, principal: Principal = Depends(principal_dep)) -> ChatOut:
        rid = request.state.request_id
        admit(principal, rid)
        thread_id = body.thread_id or uuid.uuid4().hex
        if not _THREAD_RE.match(thread_id):
            raise HTTPException(422, "invalid thread_id")
        # Namespace by tenant+user: a guessed thread id can never reach someone else's state.
        thread_key = f"{principal.tenant_id}:{principal.user_id}:{thread_id}"
        config = {"configurable": {"thread_id": thread_key}, "recursion_limit": 40}
        graph.invoke(
            {"messages": [("user", body.message)], "principal": principal.to_dict(), "request_id": rid},
            config,
        )
        return finish(config, principal, thread_key, rid, thread_id)

    @app.get("/v1/approvals")
    def list_approvals(principal: Principal = Depends(principal_dep)) -> list[dict]:
        if "approver" not in principal.roles:
            raise HTTPException(403, "approver role required")
        return [
            {
                "approval_id": a.approval_id,
                "requested_by": a.requester,
                "actions": a.actions,
                "age_s": int(time.time() - a.created_at),
            }
            for a in approvals.for_tenant(principal.tenant_id)
        ]

    @app.post("/v1/approvals/{approval_id}", response_model=ChatOut)
    def decide(
        approval_id: str, body: ApprovalIn, request: Request, principal: Principal = Depends(principal_dep)
    ) -> ChatOut:
        rid = request.state.request_id
        if "approver" not in principal.roles:
            raise HTTPException(403, "approver role required")
        item = approvals.get(approval_id)
        if item is None or item.tenant_id != principal.tenant_id:
            raise HTTPException(404, "approval not found")  # same answer for other tenants: no enumeration
        if item.requester == principal.user_id:
            audit.record(
                "approval_self_blocked", request_id=rid, user_id=principal.user_id, tenant_id=principal.tenant_id
            )
            raise HTTPException(403, "requester cannot approve their own action")
        if approvals.claim(approval_id, principal.tenant_id, principal.user_id) is None:
            raise HTTPException(409, "approval already being decided")  # lost the race to another approver
        expired = time.time() - item.created_at > settings.approval_timeout_seconds
        approve = body.approve and not expired
        reason = "expired" if expired else body.reason
        config = {"configurable": {"thread_id": item.thread_key}, "recursion_limit": 40}
        try:
            graph.invoke(Command(resume={"approved": approve, "approver": principal.user_id, "reason": reason}), config)
        except Exception:
            approvals.release(approval_id)  # nothing was decided; let someone retry
            raise
        approvals.complete(approval_id, "expired" if expired else ("approved" if approve else "denied"),
                           principal.user_id, reason)  # fmt: skip
        requester = Principal(item.requester, item.tenant_id, frozenset())
        thread_id = item.thread_key.rsplit(":", 1)[1]
        return finish(config, requester, item.thread_key, rid, thread_id)

    return app
