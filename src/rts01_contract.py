"""Run the local RTS-01 synthetic queue-to-readback contract."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

STAGES = [
    "queue",
    "claim",
    "bounded_execution",
    "cas_writeback",
    "remote_readback",
]
CORRELATION_ID = "synthetic-rts01-fixture"
EXECUTOR_ID = "synthetic-runner"
PROCESS_EXECUTOR_ID = "local-process-runner"
PROCESS_ROUTE = "local-process"
OPERATION = "fixture.transform"

_QUEUE_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    correlation_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    trace_id TEXT NOT NULL,
    route TEXT NOT NULL,
    operation TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'claimed', 'verified', 'failed')),
    executor_id TEXT
);
CREATE TABLE IF NOT EXISTS execution_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    trace_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    phase TEXT NOT NULL,
    code TEXT NOT NULL,
    result_digest TEXT,
    revision INTEGER,
    recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS execution_events_task
    ON execution_events (task_id, event_id);
CREATE TABLE IF NOT EXISTS task_leases (
    task_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    runner_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    token TEXT NOT NULL,
    acquired_at REAL NOT NULL,
    heartbeat_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    closed_at REAL,
    state TEXT NOT NULL CHECK (state IN ('active', 'released', 'failed', 'expired'))
);
CREATE TABLE IF NOT EXISTS task_recoveries (
    parent_task_id TEXT PRIMARY KEY,
    successor_task_id TEXT NOT NULL UNIQUE,
    recovered_at REAL NOT NULL
);
"""
_PUBLICATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS publications (
    task_id TEXT PRIMARY KEY,
    correlation_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    digest TEXT NOT NULL
);
"""


class ContractError(RuntimeError):
    """A required stage could not be established."""


class ClaimConflict(ContractError):
    """The task is missing, incompatible or already claimed."""


class PublicationConflict(ContractError):
    """The expected publication revision is no longer current."""


class VerificationError(ContractError):
    """Observed evidence does not match the expected contract."""


class EvidenceWriteError(ContractError):
    """An execution event could not be persisted."""


_EVENT_PHASES = {
    "task_queued": "queue",
    "task_claimed": "claim",
    "execution_started": "execution",
    "execution_completed": "execution",
    "validation_passed": "validation",
    "publication_succeeded": "publication",
    "readback_succeeded": "readback",
    "task_verified": "finalization",
}
_EVENT_NEXT = {
    None: {"task_queued"},
    "task_queued": {"task_claimed"},
    "task_claimed": {"execution_started", "task_failed"},
    "execution_started": {"execution_completed", "task_failed"},
    "execution_completed": {"validation_passed", "task_failed"},
    "validation_passed": {"publication_succeeded", "task_failed"},
    "publication_succeeded": {"readback_succeeded", "task_failed"},
    "readback_succeeded": {"task_verified", "task_failed"},
    "task_verified": set(),
    "task_failed": set(),
}
_FAILURE_CODES = {
    "unknown": {"TASK_FAILED"},
    "execution": {"EXECUTION_ERROR", "EVENT_WRITE_FAILED"},
    "validation": {"OUTPUT_INVALID", "VALIDATION_ERROR", "EVENT_WRITE_FAILED"},
    "publication": {"PUBLICATION_CONFLICT", "PUBLICATION_ERROR", "EVENT_WRITE_FAILED"},
    "readback": {"READBACK_MISMATCH", "READBACK_ERROR", "EVENT_WRITE_FAILED"},
    "finalization": {"FINALIZATION_ERROR", "EVENT_WRITE_FAILED"},
    "recovery": {"LEASE_EXPIRED"},
}
_FAILURE_PREVIOUS = {
    "unknown": {"task_claimed", "execution_started", "execution_completed",
                "validation_passed", "publication_succeeded", "readback_succeeded"},
    "execution": {"task_claimed", "execution_started", "execution_completed"},
    "validation": {"execution_completed", "validation_passed"},
    "publication": {"validation_passed", "publication_succeeded"},
    "readback": {"publication_succeeded", "readback_succeeded"},
    "finalization": {"readback_succeeded"},
    "recovery": {"task_claimed", "execution_started", "execution_completed",
                 "validation_passed", "publication_succeeded", "readback_succeeded"},
}


def _valid_event(event_type: str, phase: str, code: str) -> bool:
    if event_type == "task_failed":
        return code in _FAILURE_CODES.get(phase, set())
    return event_type in _EVENT_PHASES and _EVENT_PHASES[event_type] == phase and code == "OK"


def _valid_event_reference(event_type: str, digest: str | None, revision: int | None) -> bool:
    if event_type in ("publication_succeeded", "readback_succeeded"):
        return (
            isinstance(digest, str)
            and len(digest) == 64
            and all(char in "0123456789abcdef" for char in digest)
            and type(revision) is int
            and revision > 0
        )
    return digest is None and revision is None


def _valid_transition(previous: str | None, event_type: str, phase: str) -> bool:
    return (
        event_type in _EVENT_NEXT.get(previous, set())
        and (event_type != "task_failed" or previous in _FAILURE_PREVIOUS.get(phase, set()))
    )


def _append_event(
    db: sqlite3.Connection,
    task: dict[str, Any],
    event_type: str,
    phase: str | None = None,
    code: str = "OK",
    digest: str | None = None,
    revision: int | None = None,
) -> None:
    phase = phase if phase is not None else _EVENT_PHASES.get(event_type, "")
    if not _valid_event(event_type, phase, code) or not _valid_event_reference(
        event_type, digest, revision
    ):
        raise ContractError("invalid execution event")
    previous = db.execute(
        """SELECT event_type, run_id, trace_id, result_digest, revision FROM execution_events
           WHERE task_id = ? ORDER BY event_id DESC LIMIT 1""",
        (task["task_id"],),
    ).fetchone()
    if previous and (previous["run_id"], previous["trace_id"]) != (
        task["run_id"], task["trace_id"]
    ):
        raise ContractError("execution event identity differs")
    last = previous["event_type"] if previous else None
    if not _valid_transition(last, event_type, phase):
        raise ContractError("invalid execution event transition")
    if event_type == "readback_succeeded" and (
        previous["result_digest"], previous["revision"]
    ) != (digest, revision):
        raise ContractError("readback event differs from publication")
    db.execute(
        """INSERT INTO execution_events
           (task_id, run_id, trace_id, event_type, phase, code, result_digest, revision, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            task["task_id"], task["run_id"], task["trace_id"], event_type, phase, code,
            digest, revision,
            datetime.now(timezone.utc).isoformat(),
        ),
    )


def _record_event(
    root: Path,
    task: dict[str, Any],
    event_type: str,
    digest: str | None = None,
    revision: int | None = None,
) -> None:
    try:
        with _database(_queue_path(root), _QUEUE_SCHEMA, create=False) as db:
            db.execute("BEGIN IMMEDIATE")
            owner = db.execute(
                """SELECT run_id, trace_id, executor_id, status, route FROM tasks
                   WHERE task_id = ?""",
                (task["task_id"],),
            ).fetchone()
            if not owner or owner["route"] != "synthetic" or (
                owner["run_id"], owner["trace_id"], owner["executor_id"], owner["status"]
            ) != (task["run_id"], task["trace_id"], task["executor_id"], "claimed"):
                raise ClaimConflict("execution event does not belong to the active claim")
            _append_event(db, task, event_type, digest=digest, revision=revision)
    except (OSError, sqlite3.Error) as error:
        raise EvidenceWriteError("could not persist execution event") from error


@contextmanager
def _database(
    path: Path, schema: str, *, create: bool = True
) -> Iterator[sqlite3.Connection]:
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(path, timeout=10)
    else:
        connection = sqlite3.connect(
            f"{path.resolve().as_uri()}?mode=rw", uri=True, timeout=10
        )
    connection.row_factory = sqlite3.Row
    try:
        if create:
            connection.executescript(schema)
        with connection:
            yield connection
    finally:
        connection.close()


@contextmanager
def _read_database(path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
    finally:
        connection.close()


def _canonical(value: dict[str, Any]) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _store_blob(directory: Path, payload: bytes) -> str:
    digest = hashlib.sha256(payload).hexdigest()
    destination = directory / f"{digest}.json"
    if destination.exists():
        if destination.read_bytes() != payload:
            raise VerificationError("content-addressed blob differs")
    else:
        _atomic_write(destination, payload)
    return digest


def _new_task() -> dict[str, Any]:
    suffix = uuid4().hex
    return {
        "task_id": f"synthetic-rts01-task-{suffix}",
        "correlation_id": CORRELATION_ID,
        "run_id": f"synthetic-rts01-run-{suffix}",
        "trace_id": f"synthetic-rts01-trace-{suffix}",
        "route": "synthetic",
        "operation": OPERATION,
        "status": "queued",
        "executor_id": None,
    }


def _queue_path(root: Path) -> Path:
    return root / "queue" / "tasks.sqlite3"


def _insert_task(db: sqlite3.Connection, task: dict[str, Any]) -> None:
    db.execute(
        """INSERT INTO tasks
           (task_id, correlation_id, run_id, trace_id, route, operation, status)
           VALUES (:task_id, :correlation_id, :run_id, :trace_id, :route,
                   :operation, 'queued')""",
        task,
    )
    _append_event(db, task, "task_queued")


def _enqueue(root: Path, task: dict[str, Any]) -> None:
    with _database(_queue_path(root), _QUEUE_SCHEMA) as db:
        _insert_task(db, task)


def _get_task(root: Path, task_id: str) -> dict[str, Any]:
    if not _queue_path(root).is_file():
        raise VerificationError("queue is missing")
    with _read_database(_queue_path(root)) as db:
        row = db.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if row is None:
        raise VerificationError("task is missing")
    return dict(row)


def _claim(root: Path, task_id: str) -> dict[str, Any]:
    with _database(_queue_path(root), _QUEUE_SCHEMA, create=False) as db:
        changed = db.execute(
            """UPDATE tasks SET status = 'claimed', executor_id = ?
               WHERE task_id = ? AND status = 'queued'
                 AND route = 'synthetic' AND operation = ?""",
            (EXECUTOR_ID, task_id, OPERATION),
        ).rowcount
        if changed != 1:
            raise ClaimConflict("task cannot be claimed by the synthetic runner")
        row = db.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        claimed = dict(row)
        _append_event(db, claimed, "task_claimed")
    return claimed


def _finish(
    root: Path,
    task: dict[str, Any],
    status: str,
    failure_phase: str = "unknown",
    failure_code: str = "TASK_FAILED",
) -> None:
    if status not in ("verified", "failed"):
        raise ValueError("unsupported terminal status")
    with _database(_queue_path(root), _QUEUE_SCHEMA, create=False) as db:
        changed = db.execute(
            """UPDATE tasks SET status = ?
               WHERE task_id = ? AND run_id = ? AND status = 'claimed'
                 AND executor_id = ? AND route = 'synthetic'""",
            (status, task["task_id"], task["run_id"], task["executor_id"]),
        ).rowcount
        if changed != 1:
            raise ClaimConflict("claim no longer belongs to this run")
        if status == "verified":
            _append_event(db, task, "task_verified")
        else:
            _append_event(db, task, "task_failed", failure_phase, failure_code)


def _transform_fixture() -> dict[str, Any]:
    fixture = "  RTS-01  "
    value = fixture.strip()
    return {"value": value, "transformed": value != fixture}


def _execute(root: Path, task: dict[str, Any]) -> dict[str, Any]:
    if (
        task["status"] != "claimed"
        or task["executor_id"] != EXECUTOR_ID
        or task["route"] != "synthetic"
        or task["operation"] != OPERATION
    ):
        raise ContractError("task is outside the synthetic execution contract")
    _record_event(root, task, "execution_started")
    output = _transform_fixture()
    _record_event(root, task, "execution_completed")
    return output


def _valid_output(output: Any) -> bool:
    return (
        isinstance(output, dict)
        and set(output) == {"value", "transformed"}
        and output["value"] == "RTS-01"
        and output["transformed"] is True
    )


def _publication_path(root: Path) -> Path:
    return root / "remote-mirror" / "index.sqlite3"


def _publish(
    root: Path, result: dict[str, Any], expected_revision: int
) -> tuple[str, int]:
    """Publish a revision, allowing an identical retry of the same revision."""
    if expected_revision < 0:
        raise ValueError("expected revision must be nonnegative")
    payload = _canonical(result)
    digest = _store_blob(root / "results", payload)
    _store_blob(root / "remote-mirror" / "results", payload)
    identity = (result["correlation_id"], result["run_id"], digest)
    with _database(_publication_path(root), _PUBLICATION_SCHEMA) as db:
        if expected_revision == 0:
            changed = db.execute(
                """INSERT OR IGNORE INTO publications
                   (task_id, correlation_id, run_id, digest, revision)
                   VALUES (?, ?, ?, ?, 1)""",
                (result["task_id"], *identity),
            ).rowcount
        else:
            changed = db.execute(
                """UPDATE publications
                   SET correlation_id = ?, run_id = ?, digest = ?, revision = revision + 1
                   WHERE task_id = ? AND revision = ?""",
                (*identity, result["task_id"], expected_revision),
            ).rowcount
        if changed != 1:
            row = db.execute(
                "SELECT * FROM publications WHERE task_id = ?", (result["task_id"],)
            ).fetchone()
            if not (
                row
                and row["revision"] == expected_revision + 1
                and (row["correlation_id"], row["run_id"], row["digest"]) == identity
            ):
                raise PublicationConflict("publication revision changed")
    return digest, expected_revision + 1


def _readback(
    root: Path, result: dict[str, Any], digest: str, revision: int
) -> dict[str, bool]:
    if not _publication_path(root).is_file():
        raise VerificationError("publication index is missing")
    with _read_database(_publication_path(root)) as db:
        row = db.execute(
            "SELECT * FROM publications WHERE task_id = ?", (result["task_id"],)
        ).fetchone()
    if row is None:
        raise VerificationError("publication is missing")
    matches = {
        "matches_correlation": row["correlation_id"] == result["correlation_id"],
        "matches_run": row["run_id"] == result["run_id"],
        "matches_revision": row["revision"] == revision,
    }
    if not all(matches.values()) or row["digest"] != digest:
        raise VerificationError("publication metadata differs")
    blob = root / "remote-mirror" / "results" / f"{digest}.json"
    if not blob.is_file():
        raise VerificationError("published blob is missing")
    payload = blob.read_bytes()
    if hashlib.sha256(payload).hexdigest() != digest or payload != _canonical(result):
        raise VerificationError("published blob differs")
    return matches


def _failure_code(phase: str, error: Exception) -> str:
    if isinstance(error, EvidenceWriteError):
        return "EVENT_WRITE_FAILED"
    if phase == "publication" and isinstance(error, PublicationConflict):
        return "PUBLICATION_CONFLICT"
    if phase == "validation" and isinstance(error, VerificationError):
        return "OUTPUT_INVALID"
    if phase == "readback" and isinstance(error, VerificationError):
        return "READBACK_MISMATCH"
    return {
        "execution": "EXECUTION_ERROR",
        "validation": "VALIDATION_ERROR",
        "publication": "PUBLICATION_ERROR",
        "readback": "READBACK_ERROR",
        "finalization": "FINALIZATION_ERROR",
    }[phase]


def run_contract(root: Path) -> dict[str, Any]:
    """Execute a fresh synthetic task and return evidence from this run.

    The queue and remote mirror are local to *root*. No network, shell or
    credentials are used. Each invocation creates a new task and run.
    """
    task = _new_task()
    _enqueue(root, task)
    queued = _get_task(root, task["task_id"])
    queue_ok = queued == task
    if not queue_ok:
        raise VerificationError("queued task differs")
    claimed = _claim(root, task["task_id"])
    phase = "execution"
    try:
        claim_ok = claimed == {**queued, "status": "claimed", "executor_id": EXECUTOR_ID}
        if not claim_ok:
            raise VerificationError("claimed task differs")
        output = _execute(root, claimed)
        phase = "validation"
        bounded_ok = _valid_output(output)
        if not bounded_ok:
            raise VerificationError("synthetic output failed validation")
        _record_event(root, claimed, "validation_passed")
        result = {
            "schema": "rts01.synthetic.result.v1",
            "task_id": claimed["task_id"],
            "correlation_id": claimed["correlation_id"],
            "run_id": claimed["run_id"],
            "trace_id": claimed["trace_id"],
            "executor_id": claimed["executor_id"],
            "operation": claimed["operation"],
            "output": output,
            "status": "validated",
        }
        phase = "publication"
        digest, revision = _publish(root, result, expected_revision=0)
        retry = _publish(root, result, expected_revision=0)
        cas_ok = retry == (digest, revision)
        if not cas_ok:
            raise VerificationError("publication retry differs")
        _record_event(root, claimed, "publication_succeeded", digest, revision)
        phase = "readback"
        readback = _readback(root, result, digest, revision)
        _record_event(root, claimed, "readback_succeeded", digest, revision)
        phase = "finalization"
        _finish(root, claimed, "verified")
    except Exception as error:
        try:
            _finish(root, claimed, "failed", phase, _failure_code(phase, error))
        except (ContractError, OSError, sqlite3.Error):
            raise ContractError("could not record the failed task status") from error
        raise

    status = {
        "queue": queue_ok,
        "claim": claim_ok,
        "bounded_execution": bounded_ok,
        "cas_writeback": cas_ok,
        "remote_readback": all(readback.values()),
    }
    return {
        "contract": "RTS-01 synthetic queue-to-readback",
        "stages": list(STAGES),
        "status": status,
        "task_id": task["task_id"],
        "correlation_id": task["correlation_id"],
        "run_id": task["run_id"],
        "trace_id": task["trace_id"],
        "claim": {"executor_id": claimed["executor_id"]},
        "bounded_execution": {"bounded": bounded_ok, "operation": claimed["operation"]},
        "cas_writeback": {
            "result_sha256": digest,
            "revision": revision,
            "idempotent": cas_ok,
        },
        "remote_readback": readback,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", type=Path, default=Path(".rts01-synthetic-run"))
    args = parser.parse_args()
    try:
        evidence = run_contract(args.workdir)
    except Exception as error:
        category = (
            type(error).__name__
            if isinstance(error, (ContractError, OSError, sqlite3.Error, ValueError))
            else "UnexpectedError"
        )
        print(
            json.dumps({"error": "contract_failed", "category": category}),
            file=sys.stderr,
        )
        return 1
    print(json.dumps(evidence, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
