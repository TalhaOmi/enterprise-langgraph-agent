"""Tamper-evident audit trail (EU AI Act Art. 12 record-keeping, SOC 2, GDPR accountability).

* Every entry embeds the hash of the previous entry (hash chain), so edits, deletions and
  reordering are detectable by `verify`.
* Stores fingerprints of user content, never raw prompts/PII.
* Two stores, chosen with AGENT_AUDIT_BACKEND:
    file      append-only JSONL, one chain per process. Simple, fine for one local instance.
    postgres  the `audit_events` table: structured, queryable columns plus the exact signed entry.
              One chain for the whole fleet (writers are serialised with an advisory lock) and the
              table refuses UPDATE/DELETE/TRUNCATE. This is the one to use with several replicas.
    both      Postgres is authoritative, the local file is a second copy with its own chain.
* If the audit store cannot be written, the error propagates and the request fails: an action that
  cannot be recorded should not happen. (Ship Postgres/the file to your SIEM or WORM storage too.)

Verify from the command line:
    python -m ent_agent.audit --file audit.log.jsonl
    python -m ent_agent.audit --db postgresql://user:pass@host/db
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .config import Settings

log = logging.getLogger("ent_agent.audit")
GENESIS = "0" * 64
_LOCK_KEY = 7_424_001  # arbitrary constant: all writers (and the table setup) take this advisory lock

_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_events (
    seq        BIGINT PRIMARY KEY,
    ts         DOUBLE PRECISION NOT NULL,
    event      TEXT NOT NULL,
    tenant_id  TEXT,
    user_id    TEXT,
    request_id TEXT,
    entry      TEXT NOT NULL,   -- the exact JSON that was hashed; verify() recomputes from this
    prev       TEXT NOT NULL,
    hash       TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS audit_events_tenant_ts ON audit_events (tenant_id, ts);
CREATE INDEX IF NOT EXISTS audit_events_request ON audit_events (request_id);
CREATE INDEX IF NOT EXISTS audit_events_event_ts ON audit_events (event, ts);
CREATE OR REPLACE FUNCTION audit_events_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_events is append-only';
END;
$$ LANGUAGE plpgsql;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'audit_events_no_change' AND tgrelid = 'audit_events'::regclass) THEN
        CREATE TRIGGER audit_events_no_change BEFORE UPDATE OR DELETE ON audit_events
            FOR EACH ROW EXECUTE FUNCTION audit_events_append_only();
        CREATE TRIGGER audit_events_no_truncate BEFORE TRUNCATE ON audit_events
            FOR EACH STATEMENT EXECUTE FUNCTION audit_events_append_only();
    END IF;
END
$$;
"""


def fingerprint(text: str) -> str:
    """Short stable hash so events are correlatable without storing content."""
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def _digest(entry: dict[str, Any]) -> str:
    body = {k: v for k, v in entry.items() if k != "hash"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


def _make_entry(seq: int, prev: str, event: str, fields: dict[str, Any]) -> dict[str, Any]:
    entry = {"seq": seq, "ts": time.time(), "event": event, **fields, "prev": prev}
    entry["hash"] = _digest(entry)
    return entry


class _PostgresSink:
    """Append-only table; one global chain; safe with many writers."""

    def __init__(self, url: str):
        from psycopg_pool import ConnectionPool  # pip install ".[postgres]"

        self._pool = ConnectionPool(url, min_size=1, max_size=4, open=True, kwargs={"autocommit": False})
        with self._pool.connection() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_KEY,))  # two replicas booting together
            conn.execute(_SCHEMA)

    def append(self, event: str, fields: dict[str, Any]) -> dict[str, Any]:
        with self._pool.connection() as conn:  # one transaction: commit on exit, roll back on error
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_KEY,))
            row = conn.execute("SELECT seq, hash FROM audit_events ORDER BY seq DESC LIMIT 1").fetchone()
            seq, prev = (row[0] + 1, row[1]) if row else (1, GENESIS)
            entry = _make_entry(seq, prev, event, fields)
            conn.execute(
                "INSERT INTO audit_events (seq, ts, event, tenant_id, user_id, request_id, entry, prev, hash)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    seq,
                    entry["ts"],
                    event,
                    fields.get("tenant_id"),
                    fields.get("user_id"),
                    fields.get("request_id"),
                    json.dumps(entry, default=str),
                    prev,
                    entry["hash"],
                ),
            )
        return entry

    def close(self) -> None:
        self._pool.close()


class AuditLog:
    def __init__(self, path: str | Path | None = None, *, database_url: str | None = None):
        """path only => file backend (the original behaviour); database_url only => Postgres only."""
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        self._seq = 0
        self._prev = GENESIS
        self._pg = _PostgresSink(database_url) if database_url else None
        if self.path is None and self._pg is None:
            raise ValueError("AuditLog needs a file path, a database_url, or both")
        if self.path is not None and self.path.exists():
            last = None
            with self.path.open(encoding="utf-8") as fh:
                for line in fh:
                    if line.strip():
                        last = json.loads(line)
            if last:
                self._seq, self._prev = last["seq"], last["hash"]

    @classmethod
    def from_settings(cls, settings: Settings) -> AuditLog:
        backend = settings.audit_backend
        return cls(
            settings.audit_log_path if backend in ("file", "both") else None,
            database_url=settings.db_url if backend in ("postgres", "both") else None,
        )

    def record(self, event: str, **fields: Any) -> dict[str, Any]:
        with self._lock:
            entry = self._pg.append(event, fields) if self._pg else None  # authoritative store first
            if self.path is not None:
                self._seq += 1
                file_entry = _make_entry(self._seq, self._prev, event, fields)
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(file_entry, default=str) + "\n")
                self._prev = file_entry["hash"]
                entry = entry or file_entry
        log.info("audit %s", event, extra={"audit": entry})
        return entry  # type: ignore[return-value]

    def close(self) -> None:
        if self._pg:
            self._pg.close()

    # -- verification -------------------------------------------------------------------------
    @staticmethod
    def _check_chain(entries: Iterator[dict[str, Any]]) -> tuple[bool, int | None]:
        prev, expected_seq = GENESIS, 1
        for entry in entries:
            if entry.get("prev") != prev or entry.get("seq") != expected_seq:
                return False, entry.get("seq")
            if _digest(entry) != entry.get("hash"):
                return False, entry.get("seq")
            prev, expected_seq = entry["hash"], expected_seq + 1
        return True, None

    @staticmethod
    def verify(path: str | Path) -> tuple[bool, int | None]:
        """Return (ok, first_bad_seq). Detects edits, deletions and reordering."""
        lines = Path(path).read_text(encoding="utf-8").splitlines()
        return AuditLog._check_chain(json.loads(line) for line in lines if line.strip())

    @staticmethod
    def verify_postgres(url: str) -> tuple[bool, int | None]:
        """Same check on the table, and the queryable columns must agree with the signed entry."""
        import psycopg

        def rows() -> Iterator[dict[str, Any]]:
            with psycopg.connect(url) as conn, conn.cursor(name="audit_verify") as cur:
                cur.execute("SELECT seq, event, tenant_id, user_id, request_id, entry FROM audit_events ORDER BY seq")
                for seq, event, tenant, user, request, raw in cur:
                    entry = json.loads(raw)
                    same = (entry.get("event"), entry.get("tenant_id"), entry.get("user_id"), entry.get("request_id"))
                    if entry.get("seq") != seq or same != (event, tenant, user, request):
                        entry = {**entry, "hash": "column-mismatch"}  # forces a failure at this seq
                    yield entry

        return AuditLog._check_chain(rows())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ent_agent.audit", description="Verify the audit hash chain.")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--file", help="path to the JSONL audit log")
    src.add_argument("--db", help="postgresql:// URL of the database holding audit_events")
    args = ap.parse_args(argv)
    ok, bad = AuditLog.verify(args.file) if args.file else AuditLog.verify_postgres(args.db)
    print("OK" if ok else f"TAMPERED at seq {bad}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
