"""Persistent, structured audit storage in Postgres (needs AGENT_TEST_POSTGRES_URL)."""

import json
import threading

import psycopg
import pytest

from ent_agent.audit import AuditLog, main
from ent_agent.config import Settings
from tests.conftest import needs_postgres

pytestmark = needs_postgres


@pytest.fixture
def pg_audit(pg_url):
    log = AuditLog(database_url=pg_url)
    yield log
    log.close()


def _rows(url, sql="SELECT seq, event, tenant_id, user_id, request_id FROM audit_events ORDER BY seq"):
    with psycopg.connect(url, autocommit=True) as c:
        return c.execute(sql).fetchall()


def test_events_are_stored_with_queryable_columns_and_verify(pg_audit, pg_url):
    pg_audit.record("llm_call", request_id="r1", user_id="alice", tenant_id="acme", tokens=12)
    pg_audit.record("tool_denied", request_id="r1", user_id="alice", tenant_id="acme", tool="issue_refund")
    pg_audit.record("rate_limited", request_id="r2", user_id="mallory", tenant_id="globex")
    assert _rows(pg_url) == [
        (1, "llm_call", "acme", "alice", "r1"),
        (2, "tool_denied", "acme", "alice", "r1"),
        (3, "rate_limited", "globex", "mallory", "r2"),
    ]
    assert AuditLog.verify_postgres(pg_url) == (True, None)
    only_acme = _rows(pg_url, "SELECT count(*) FROM audit_events WHERE tenant_id = 'acme'")
    assert only_acme == [(2,)]


def test_one_chain_for_many_concurrent_writers_across_replicas(pg_url):
    replicas = [AuditLog(database_url=pg_url) for _ in range(3)]  # three processes sharing the database

    def go(n: int) -> None:
        for i in range(10):
            replicas[n % 3].record("llm_call", request_id=f"{n}-{i}", user_id="u", tenant_id="acme")

    ts = [threading.Thread(target=go, args=(n,)) for n in range(9)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    [r.close() for r in replicas]
    seqs = [r[0] for r in _rows(pg_url)]
    assert seqs == list(range(1, 91))  # no gaps, no duplicates, no forks
    assert AuditLog.verify_postgres(pg_url) == (True, None)


def test_chain_continues_after_a_restart(pg_url):
    a = AuditLog(database_url=pg_url)
    a.record("one", tenant_id="acme")
    a.close()
    b = AuditLog(database_url=pg_url)  # new process
    entry = b.record("two", tenant_id="acme")
    b.close()
    assert entry["seq"] == 2
    assert AuditLog.verify_postgres(pg_url) == (True, None)


def test_table_refuses_update_delete_and_truncate(pg_audit, pg_url):
    pg_audit.record("x", tenant_id="acme")
    with psycopg.connect(pg_url, autocommit=True) as c:
        for sql in ("UPDATE audit_events SET event = 'y'", "DELETE FROM audit_events", "TRUNCATE audit_events"):
            with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
                c.execute(sql)
    assert len(_rows(pg_url)) == 1


def _drop_guard(url):  # what a privileged insider (or a restored backup) could do
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("DROP TRIGGER audit_events_no_change ON audit_events")


def test_tampering_is_detected_even_if_the_guard_trigger_is_removed(pg_audit, pg_url):
    for i in range(4):
        pg_audit.record("llm_call", request_id=f"r{i}", user_id="alice", tenant_id="acme", tokens=i)
    _drop_guard(pg_url)
    with psycopg.connect(pg_url, autocommit=True) as c:  # 1. edit the signed entry
        raw = json.loads(c.execute("SELECT entry FROM audit_events WHERE seq = 3").fetchone()[0])
        raw["tokens"] = 0
        c.execute("UPDATE audit_events SET entry = %s WHERE seq = 3", (json.dumps(raw),))
    assert AuditLog.verify_postgres(pg_url) == (False, 3)


def test_editing_only_a_queryable_column_is_detected(pg_audit, pg_url):
    for i in range(3):
        pg_audit.record("llm_call", request_id=f"r{i}", user_id="alice", tenant_id="acme")
    _drop_guard(pg_url)
    with psycopg.connect(pg_url, autocommit=True) as c:  # pretend the event happened to another tenant
        c.execute("UPDATE audit_events SET tenant_id = 'globex' WHERE seq = 2")
    assert AuditLog.verify_postgres(pg_url) == (False, 2)


def test_deleting_a_row_is_detected(pg_audit, pg_url):
    for i in range(4):
        pg_audit.record("e", request_id=str(i), tenant_id="acme")
    _drop_guard(pg_url)
    with psycopg.connect(pg_url, autocommit=True) as c:
        c.execute("ALTER TABLE audit_events DISABLE TRIGGER USER")
        c.execute("DELETE FROM audit_events WHERE seq = 2")
    assert AuditLog.verify_postgres(pg_url) == (False, 3)


def test_backends_from_settings(tmp_path, pg_url):
    path = tmp_path / "a.jsonl"

    def s(backend):
        return Settings(env="test", audit_backend=backend, audit_log_path=str(path), database_url=pg_url)

    f = AuditLog.from_settings(s("file"))
    f.record("only_file", tenant_id="acme")
    assert path.exists() and _rows(pg_url, "SELECT 1 FROM pg_tables WHERE tablename='audit_events'") == []

    p = AuditLog.from_settings(s("postgres"))
    p.record("only_pg", tenant_id="acme")
    p.close()
    assert len(_rows(pg_url)) == 1 and len(path.read_text().splitlines()) == 1

    both = AuditLog.from_settings(s("both"))
    both.record("in_both", tenant_id="acme")
    both.close()
    assert len(_rows(pg_url)) == 2 and len(path.read_text().splitlines()) == 2
    assert AuditLog.verify(path) == (True, None) and AuditLog.verify_postgres(pg_url) == (True, None)

    with pytest.raises(ValueError, match="DATABASE_URL"):
        Settings(env="test", audit_backend="postgres")


def test_failed_database_write_fails_closed_and_leaves_no_file_line(tmp_path, pg_url):
    log = AuditLog(tmp_path / "a.jsonl", database_url=pg_url)
    log.record("ok", tenant_id="acme")
    log._pg._pool.close()  # database goes away
    with pytest.raises(Exception):  # noqa: B017 - any failure is acceptable; silently continuing is not
        log.record("must_not_be_lost_silently", tenant_id="acme")
    assert len((tmp_path / "a.jsonl").read_text().splitlines()) == 1


def test_verify_command(tmp_path, pg_url, capsys):
    p = tmp_path / "a.jsonl"
    both = AuditLog(p, database_url=pg_url)
    both.record("e", tenant_id="acme")
    both.close()
    assert main(["--file", str(p)]) == 0 and main(["--db", pg_url]) == 0
    assert capsys.readouterr().out.count("OK") == 2
    p.write_text(p.read_text().replace('"acme"', '"evil"'))
    assert main(["--file", str(p)]) == 1 and "TAMPERED" in capsys.readouterr().out
