"""Run fixed RTS-01 tasks in a local process with renewable leases."""

from __future__ import annotations

import argparse
import json
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

from . import rts01_contract as contract


class LeaseLost(contract.ContractError):
    """The worker no longer owns a live lease."""


class RecoveryConflict(contract.ContractError):
    """The requested task cannot be recovered."""


class RunnerFailure(contract.ContractError):
    def __init__(self, phase: str, code: str):
        super().__init__("local runner failed")
        self.phase = phase
        self.code = code


@dataclass(frozen=True)
class Lease:
    task: dict[str, Any]
    owner_id: str
    token: str = field(repr=False)
    seconds: float


@contextmanager
def _transaction(root: Path) -> Iterator[sqlite3.Connection]:
    with contract._database(contract._queue_path(root), contract._QUEUE_SCHEMA, create=False) as db:
        db.execute("BEGIN IMMEDIATE")
        yield db


def enqueue(root: Path) -> dict[str, Any]:
    task = contract._new_task()
    task["route"] = contract.PROCESS_ROUTE
    contract._enqueue(root, task)
    return task


def _claim(root: Path, task_id: str, seconds: float) -> Lease:
    if not 2 <= seconds <= 300:
        raise ValueError("lease duration must be between 2 and 300 seconds")
    owner_id, token = f"local-owner-{uuid4().hex}", secrets.token_hex(32)
    with _transaction(root) as db:
        changed = db.execute(
            """UPDATE tasks SET status = 'claimed', executor_id = ?
               WHERE task_id = ? AND status = 'queued' AND route = ? AND operation = ?""",
            (contract.PROCESS_EXECUTOR_ID, task_id, contract.PROCESS_ROUTE, contract.OPERATION),
        ).rowcount
        if changed != 1:
            raise contract.ClaimConflict("task cannot be claimed by the local process runner")
        task = dict(db.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone())
        now = time.time()
        db.execute(
            """INSERT INTO task_leases
               (task_id, run_id, runner_id, token, acquired_at, heartbeat_at, expires_at, state,
                owner_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)""",
            (task_id, task["run_id"], contract.PROCESS_EXECUTOR_ID, token,
             now, now, now + seconds, owner_id),
        )
        contract._append_event(db, task, "task_claimed")
    return Lease(task, owner_id, token, seconds)


def _require_lease(db: sqlite3.Connection, lease: Lease) -> sqlite3.Row:
    row = db.execute(
        """SELECT l.*, t.status, t.route, t.operation, t.executor_id, t.trace_id,
                  t.run_id AS task_run_id
           FROM task_leases l JOIN tasks t ON t.task_id = l.task_id WHERE l.task_id = ?""",
        (lease.task["task_id"],),
    ).fetchone()
    now = time.time()
    if not row or (
        row["run_id"] != lease.task["run_id"]
        or row["task_run_id"] != lease.task["run_id"]
        or row["trace_id"] != lease.task["trace_id"]
        or row["runner_id"] != contract.PROCESS_EXECUTOR_ID
        or row["executor_id"] != contract.PROCESS_EXECUTOR_ID
        or row["owner_id"] != lease.owner_id
        or row["token"] != lease.token
        or row["state"] != "active"
        or row["status"] != "claimed"
        or row["route"] != contract.PROCESS_ROUTE
        or row["operation"] != contract.OPERATION
        or not row["heartbeat_at"] <= now < row["expires_at"]
    ):
        raise LeaseLost("local runner lease is no longer active")
    return row


def _renew(root: Path, lease: Lease) -> None:
    with _transaction(root) as db:
        row = _require_lease(db, lease)
        now = time.time()
        if not row["heartbeat_at"] <= now < row["expires_at"]:
            raise LeaseLost("lease expired before renewal")
        db.execute(
            """UPDATE task_leases SET heartbeat_at = ?, expires_at = ?
               WHERE task_id = ? AND token = ?""",
            (now, now + lease.seconds, lease.task["task_id"], lease.token),
        )
        if time.time() >= row["expires_at"]:
            raise LeaseLost("lease expired before renewal commit")


def _event(
    root: Path, lease: Lease, event_type: str,
    digest: str | None = None, revision: int | None = None,
) -> None:
    with _transaction(root) as db:
        _require_lease(db, lease)
        contract._append_event(db, lease.task, event_type, digest=digest, revision=revision)
        _require_lease(db, lease)


def _publish(root: Path, lease: Lease, result: dict[str, Any]) -> tuple[str, int]:
    # Blobs are immutable staging. The indexed revision and its event commit
    # with the lease check in one SQLite transaction across both local files.
    with _transaction(root) as db:
        _require_lease(db, lease)
    if (
        result.get("task_id") != lease.task["task_id"]
        or result.get("run_id") != lease.task["run_id"]
        or result.get("trace_id") != lease.task["trace_id"]
        or result.get("correlation_id") != lease.task["correlation_id"]
        or result.get("executor_id") != contract.PROCESS_EXECUTOR_ID
        or result.get("operation") != contract.OPERATION
        or result.get("schema") != "rts01.synthetic.result.v1"
        or result.get("status") != "validated"
        or not contract._valid_output(result.get("output"))
    ):
        raise contract.VerificationError("result does not match the leased task")
    payload = contract._canonical(result)
    digest = contract._store_blob(root / "results", payload)
    contract._store_blob(root / "remote-mirror" / "results", payload)
    index = contract._publication_path(root)
    with contract._database(index, contract._PUBLICATION_SCHEMA):
        pass
    with _transaction(root) as db:
        _require_lease(db, lease)
        db.execute("ATTACH DATABASE ? AS mirror", (str(index.resolve()),))
        for database in ("main", "mirror"):
            mode = db.execute(f"PRAGMA {database}.journal_mode").fetchone()[0]
            sync = db.execute(f"PRAGMA {database}.synchronous").fetchone()[0]
            if mode.lower() != "delete" or sync < 2:
                raise contract.ContractError("atomic publication requires durable DELETE journals")
        identity = (result["task_id"], result["correlation_id"], result["run_id"], digest)
        for _ in range(2):
            db.execute(
                """INSERT OR IGNORE INTO mirror.publications
                   (task_id, correlation_id, run_id, digest, revision) VALUES (?, ?, ?, ?, 1)""",
                identity,
            )
            row = db.execute(
                """SELECT correlation_id, run_id, digest, revision
                   FROM mirror.publications WHERE task_id = ?""", (result["task_id"],)
            ).fetchone()
            if not row or tuple(row) != (*identity[1:], 1):
                raise contract.PublicationConflict("publication revision changed")
        _require_lease(db, lease)
        contract._append_event(
            db, lease.task, "publication_succeeded", digest=digest, revision=1
        )
        _require_lease(db, lease)
    return digest, 1


def _readback(
    root: Path, lease: Lease, result: dict[str, Any], digest: str, revision: int
) -> None:
    with _transaction(root) as db:
        _require_lease(db, lease)
        contract._readback(root, result, digest, revision)
        _require_lease(db, lease)
        contract._append_event(
            db, lease.task, "readback_succeeded", digest=digest, revision=revision
        )
        _require_lease(db, lease)


def _close(
    root: Path, lease: Lease, status: str,
    phase: str = "unknown", code: str = "TASK_FAILED",
) -> None:
    if status not in ("verified", "failed"):
        raise ValueError("unsupported terminal status")
    with _transaction(root) as db:
        row = _require_lease(db, lease)
        now = time.time()
        db.execute("UPDATE tasks SET status = ? WHERE task_id = ?", (status, lease.task["task_id"]))
        db.execute(
            "UPDATE task_leases SET state = ?, closed_at = ? WHERE task_id = ? AND token = ?",
            ("released" if status == "verified" else "failed", now, lease.task["task_id"], lease.token),
        )
        if status == "verified":
            contract._append_event(db, lease.task, "task_verified")
        else:
            contract._append_event(db, lease.task, "task_failed", phase, code)
        if time.time() >= row["expires_at"]:
            raise LeaseLost("lease expired before terminal commit")


class _Heartbeat:
    def __init__(self, root: Path, lease: Lease):
        self.root, self.lease = root, lease
        self.stop = threading.Event()
        self.lost = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self) -> None:
        while not self.stop.wait(self.lease.seconds / 3):
            try:
                _renew(self.root, self.lease)
            except Exception:
                self.lost.set()
                return

    def check(self) -> None:
        if self.lost.is_set():
            raise LeaseLost("lease heartbeat failed")

    def close(self) -> None:
        self.stop.set()
        self.thread.join()


def run_task(
    root: Path, task_id: str, lease_seconds: float = 15, step_delay: float = 0
) -> dict[str, Any]:
    if not 0 <= step_delay <= 30:
        raise ValueError("step delay must be between 0 and 30 seconds")
    lease = _claim(root, task_id, lease_seconds)
    heartbeat = _Heartbeat(root, lease)
    heartbeat.thread.start()
    phase = "execution"
    try:
        _event(root, lease, "execution_started")
        if heartbeat.lost.wait(step_delay):
            raise LeaseLost("lease heartbeat failed")
        output = contract._transform_fixture()
        heartbeat.check()
        _event(root, lease, "execution_completed")
        phase = "validation"
        if not contract._valid_output(output):
            raise contract.VerificationError("synthetic output failed validation")
        _event(root, lease, "validation_passed")
        result = {
            "schema": "rts01.synthetic.result.v1",
            "task_id": task_id,
            "correlation_id": lease.task["correlation_id"],
            "run_id": lease.task["run_id"],
            "trace_id": lease.task["trace_id"],
            "executor_id": contract.PROCESS_EXECUTOR_ID,
            "operation": contract.OPERATION,
            "output": output,
            "status": "validated",
        }
        phase = "publication"
        heartbeat.check()
        digest, revision = _publish(root, lease, result)
        phase = "readback"
        _readback(root, lease, result, digest, revision)
        phase = "finalization"
        heartbeat.check()
        _close(root, lease, "verified")
    except LeaseLost:
        raise
    except Exception as error:
        code = contract._failure_code(phase, error)
        _close(root, lease, "failed", phase, code)
        raise RunnerFailure(phase, code) from error
    finally:
        heartbeat.close()
    return {
        "task_id": task_id, "run_id": lease.task["run_id"], "status": "verified",
        "result_sha256": digest, "revision": revision,
    }


def _next_queued(root: Path) -> str | None:
    queue = contract._queue_path(root)
    if not queue.is_file():
        return None
    with contract._read_database(queue) as db:
        row = db.execute(
            """SELECT task_id FROM tasks WHERE status = 'queued' AND route = ?
               AND operation = ? ORDER BY rowid LIMIT 1""",
            (contract.PROCESS_ROUTE, contract.OPERATION),
        ).fetchone()
    return row["task_id"] if row else None


def work(
    root: Path, max_tasks: int = 1, idle_timeout: float = 5,
    lease_seconds: float = 15, step_delay: float = 0,
) -> dict[str, Any]:
    """Process a bounded number of compatible queued tasks."""
    if not 1 <= max_tasks <= 1000 or not 0 <= idle_timeout <= 300:
        raise ValueError("invalid worker limits")
    if not 2 <= lease_seconds <= 300 or not 0 <= step_delay <= 30:
        raise ValueError("invalid worker lease or delay")
    outcomes = []
    deadline = time.monotonic() + idle_timeout
    while len(outcomes) < max_tasks:
        task_id = _next_queued(root)
        if task_id is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.2, remaining))
            continue
        try:
            outcomes.append(run_task(root, task_id, lease_seconds, step_delay))
        except contract.ClaimConflict:
            continue
        except RunnerFailure as error:
            outcomes.append({
                "task_id": task_id, "status": "failed", "phase": error.phase, "code": error.code,
            })
        except LeaseLost:
            outcomes.append({"task_id": task_id, "status": "blocked", "code": "LEASE_LOST"})
        deadline = time.monotonic() + idle_timeout
    status = "idle" if not outcomes else (
        "incomplete" if any(item["status"] != "verified" for item in outcomes) else "verified"
    )
    return {"status": status, "outcomes": outcomes}


def recover(root: Path, task_id: str) -> dict[str, Any]:
    """Expire an abandoned claim and enqueue one linked successor."""
    with _transaction(root) as db:
        existing = db.execute(
            "SELECT successor_task_id FROM task_recoveries WHERE parent_task_id = ?", (task_id,)
        ).fetchone()
        if existing:
            return {"task_id": task_id, "successor_task_id": existing[0], "reused": True}
        row = db.execute(
            """SELECT t.*, l.state AS lease_state, l.expires_at, l.run_id AS lease_run_id,
                      l.runner_id
               FROM tasks t JOIN task_leases l ON t.task_id = l.task_id WHERE t.task_id = ?""",
            (task_id,),
        ).fetchone()
        now = time.time()
        if not row or (
            row["status"] != "claimed" or row["route"] != contract.PROCESS_ROUTE
            or row["operation"] != contract.OPERATION
            or row["executor_id"] != contract.PROCESS_EXECUTOR_ID
            or row["runner_id"] != contract.PROCESS_EXECUTOR_ID
            or row["run_id"] != row["lease_run_id"]
            or row["lease_state"] != "active" or row["expires_at"] > now
        ):
            raise RecoveryConflict("task does not have an expired active lease")
        parent = dict(row)
        successor = contract._new_task()
        successor["route"] = contract.PROCESS_ROUTE
        db.execute("UPDATE tasks SET status = 'failed' WHERE task_id = ?", (task_id,))
        db.execute(
            "UPDATE task_leases SET state = 'expired', closed_at = ? WHERE task_id = ?",
            (now, task_id),
        )
        contract._append_event(db, parent, "task_failed", "recovery", "LEASE_EXPIRED")
        contract._insert_task(db, successor)
        db.execute(
            """INSERT INTO task_recoveries (parent_task_id, successor_task_id, recovered_at)
               VALUES (?, ?, ?)""",
            (task_id, successor["task_id"], now),
        )
    return {"task_id": task_id, "successor_task_id": successor["task_id"], "reused": False}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("enqueue", "run", "worker", "recover"):
        command = commands.add_parser(name)
        command.add_argument("--workdir", type=Path, default=Path(".rts01-synthetic-run"))
        if name in ("run", "recover"):
            command.add_argument("--task-id", required=True)
        if name in ("run", "worker"):
            command.add_argument("--lease-seconds", type=float, default=15)
            command.add_argument("--step-delay", type=float, default=0)
        if name == "worker":
            command.add_argument("--max-tasks", type=int, default=1)
            command.add_argument("--idle-timeout", type=float, default=5)
    args = parser.parse_args()
    try:
        if args.command == "enqueue":
            task = enqueue(args.workdir)
            result = {"task_id": task["task_id"], "run_id": task["run_id"], "status": "queued"}
        elif args.command == "recover":
            result = recover(args.workdir, args.task_id)
        elif args.command == "worker":
            result = work(
                args.workdir, args.max_tasks, args.idle_timeout,
                args.lease_seconds, args.step_delay,
            )
        else:
            result = run_task(args.workdir, args.task_id, args.lease_seconds, args.step_delay)
    except Exception as error:
        if isinstance(error, RunnerFailure):
            result = {"status": "failed", "phase": error.phase, "code": error.code}
        elif isinstance(error, LeaseLost):
            result = {"status": "blocked", "code": "LEASE_LOST"}
        elif isinstance(error, RecoveryConflict):
            result = {"status": "blocked", "code": "RECOVERY_CONFLICT"}
        elif isinstance(error, contract.ClaimConflict):
            result = {"status": "blocked", "code": "CLAIM_CONFLICT"}
        elif isinstance(error, ValueError):
            result = {"status": "blocked", "code": "INVALID_ARGUMENT"}
        else:
            result = {"status": "blocked", "code": "RUNNER_ERROR"}
        print(json.dumps(result, sort_keys=True))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 1 if result.get("status") == "incomplete" else 0


if __name__ == "__main__":
    raise SystemExit(main())
