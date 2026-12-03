"""Integration test for the running stack (agent + PostgreSQL + Redis). Run it against `docker compose up`.

  python scripts/integration_test.py http://localhost:8000 --restart "docker compose restart api"

What it proves that unit tests cannot: state really lives in Postgres and Redis, not in the process.
  1. a refund pauses for approval and shows up in the approver's list
  2. the agent is RESTARTED (the command you pass); the pending approval is still there
  3. the approver decides it once; a second decision is refused
  4. the rate limit survives the restart (needs AGENT_RATE_LIMIT_PER_MINUTE=5 on the server)

Tokens come from env vars (use a user that no other test is using, because step 4 spends its quota):
  INT_USER_TOKEN       support_agent, tenant acme
  INT_APPROVER_TOKEN   a different user with the approver role, same tenant
Exit code 0 = all passed. Standard library only.
"""

from __future__ import annotations

import argparse
import os
import shlex
import subprocess  # noqa: S404 - runs the operator-supplied restart command, shell=False
import sys
import time

from smoke_test import call  # same folder; reuses the tiny HTTP helper


def wait_ready(base: str, seconds: int = 180) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        try:
            if call(base, "GET", "/readyz")[0] == 200:
                return True
        except OSError:
            pass
        time.sleep(2)
    return False


def run(
    base: str, user: str, approver: str, restart: list[str], expect_limit: int | None
) -> list[tuple[str, bool, str]]:
    base = base.rstrip("/")
    out: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        out.append((name, ok, detail))

    check("service is ready before the test", wait_ready(base, 60))
    s, d = call(
        base, "POST", "/v1/chat", user, {"message": "Please refund 20.00 for order ORD-1001", "thread_id": "int1"}
    )
    aid = d.get("approval_id", "")
    check(
        "refund pauses for approval",
        s == 200 and d.get("status") == "pending_approval" and bool(aid),
        f"{s} {d.get('status')}",
    )
    s, listed = call(base, "GET", "/v1/approvals", approver)
    ids = [a["approval_id"] for a in listed] if isinstance(listed, list) else []
    check("approver sees it before the restart", aid in ids, f"{s}")

    subprocess.run(restart, check=True, timeout=300)  # noqa: S603 - operator-supplied command, no shell
    check("service is ready after the restart", wait_ready(base))

    s, listed = call(base, "GET", "/v1/approvals", approver)
    ids = [a["approval_id"] for a in listed] if isinstance(listed, list) else []
    check("pending approval SURVIVED the restart", aid in ids, f"{s} {len(ids)} pending")
    s, d = call(base, "POST", f"/v1/approvals/{aid}", approver, {"approve": False, "reason": "integration test"})
    check(
        "approver decides it after the restart", s == 200 and d.get("status") == "completed", f"{s} {d.get('status')}"
    )
    s, _ = call(base, "POST", f"/v1/approvals/{aid}", approver, {"approve": False})
    check("deciding it twice is refused (404)", s == 404, str(s))

    if expect_limit:
        # Spend the whole quota across the restart. In-memory counters would reset and never reach 429.
        codes = []
        for i in range(expect_limit + 2):
            codes.append(call(base, "POST", "/v1/chat", user, {"message": f"What is the refund policy? {i}"})[0])
            if i == 1:
                subprocess.run(restart, check=True, timeout=300)  # noqa: S603
                wait_ready(base)
        check("rate limit survived the restart (got a 429)", 429 in codes, " ".join(map(str, codes)))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("base_url")
    ap.add_argument(
        "--restart", required=True, help='command that restarts the agent, e.g. "docker compose restart api"'
    )
    ap.add_argument("--rate-limit", type=int, default=0, help="server's AGENT_RATE_LIMIT_PER_MINUTE; 0 skips step 4")
    a = ap.parse_args()
    user, approver = os.environ.get("INT_USER_TOKEN", ""), os.environ.get("INT_APPROVER_TOKEN", "")
    if not user or not approver:
        print("Set INT_USER_TOKEN and INT_APPROVER_TOKEN first.")
        return 2
    results = run(a.base_url, user, approver, shlex.split(a.restart), a.rate_limit or None)
    for name, ok, detail in results:
        print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if not ok else ""))
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
