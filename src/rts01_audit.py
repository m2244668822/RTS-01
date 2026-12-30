"""Independently inspect stored local-process runner evidence, read-only."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_TASK = re.compile(r"synthetic-rts01-task-([0-9a-f]{32})")
_SHA = re.compile(r"[0-9a-f]{64}")
_OWNER = re.compile(r"local-owner-[0-9a-f]{32}")
_RUNNER = "local-process-runner"
_SUCCESS = (
    ("task_queued", "queue"),
    ("task_claimed", "claim"),
    ("execution_started", "execution"),
    ("execution_completed", "execution"),
    ("validation_passed", "validation"),
    ("publication_succeeded", "publication"),
    ("readback_succeeded", "readback"),
    ("task_verified", "finalization"),
)
_FAILURES = {
    "execution": {"EXECUTION_ERROR", "EVENT_WRITE_FAILED"},
    "validation": {"OUTPUT_INVALID", "VALIDATION_ERROR", "EVENT_WRITE_FAILED"},
    "publication": {"PUBLICATION_CONFLICT", "PUBLICATION_ERROR", "EVENT_WRITE_FAILED"},
    "readback": {"READBACK_MISMATCH", "READBACK_ERROR", "EVENT_WRITE_FAILED"},
    "finalization": {"FINALIZATION_ERROR", "EVENT_WRITE_FAILED"},
    "recovery": {"LEASE_EXPIRED"},
}
_FAILURE_AFTER = {
    "execution": {2, 3, 4},
    "validation": {4, 5},
    "publication": {5, 6},
    "readback": {6, 7},
    "finalization": {7},
    "recovery": set(range(2, 8)),
}


class AuditError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _require(condition: bool, code: str) -> None:
    if not condition:
        raise AuditError(code)


def _number(value: Any) -> bool:
    return type(value) in (float, int) and math.isfinite(value)


def _open_readonly(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    connection.row_factory = sqlite3.Row
    return connection


def _identity(task: dict[str, Any]) -> None:
    match = _TASK.fullmatch(task["task_id"]) if isinstance(task["task_id"], str) else None
    _require(match is not None, "TASK_ID_INVALID")
    suffix = match.group(1)
    _require(
        task["run_id"] == f"synthetic-rts01-run-{suffix}"
        and task["trace_id"] == f"synthetic-rts01-trace-{suffix}"
        and task["correlation_id"] == "synthetic-rts01-fixture"
        and task["route"] == "local-process"
        and task["operation"] == "fixture.transform",
        "TASK_IDENTITY_MISMATCH",
    )


def _check_events(task: dict[str, Any], events: list[dict[str, Any]]) -> dict[str, Any] | None:
    _require(bool(events) and len(events) <= len(_SUCCESS), "EVENT_COUNT_INVALID")
    publication = None
    previous_id = 0
    failure = None
    for index, event in enumerate(events):
        _require(
            event["event_id"] > previous_id
            and event["task_id"] == task["task_id"]
            and event["run_id"] == task["run_id"]
            and event["trace_id"] == task["trace_id"],
            "EVENT_IDENTITY_MISMATCH",
        )
        previous_id = event["event_id"]
        try:
            timestamp = datetime.fromisoformat(event["recorded_at"])
            _require(timestamp.utcoffset() == timezone.utc.utcoffset(timestamp), "EVENT_TIME_INVALID")
        except (TypeError, ValueError):
            raise AuditError("EVENT_TIME_INVALID") from None
        if event["event_type"] == "task_failed":
            phase = event["phase"]
            _require(
                index == len(events) - 1
                and index in _FAILURE_AFTER.get(phase, set())
                and event["code"] in _FAILURES.get(phase, set())
                and event["result_digest"] is None and event["revision"] is None,
                "FAILURE_EVENT_INVALID",
            )
            failure = {"phase": phase, "code": event["code"]}
            continue
        _require(index < len(_SUCCESS), "EVENT_ORDER_INVALID")
        kind, phase = _SUCCESS[index]
        _require(
            (event["event_type"], event["phase"], event["code"]) == (kind, phase, "OK"),
            "EVENT_ORDER_INVALID",
        )
        if kind in ("publication_succeeded", "readback_succeeded"):
            digest, revision = event["result_digest"], event["revision"]
            _require(
                isinstance(digest, str) and bool(_SHA.fullmatch(digest))
                and type(revision) is int and revision > 0,
                "EVENT_REFERENCE_INVALID",
            )
            reference = {"digest": digest, "revision": revision}
            if kind == "publication_succeeded":
                publication = reference
            else:
                _require(reference == publication, "READBACK_REFERENCE_MISMATCH")
        else:
            _require(
                event["result_digest"] is None and event["revision"] is None,
                "EVENT_REFERENCE_INVALID",
            )
    last = events[-1]["event_type"]
    state = task["status"]
    _require(
        (state == "queued" and last == "task_queued")
        or (state == "claimed" and last in {kind for kind, _ in _SUCCESS[1:-1]})
        or (state == "verified" and last == "task_verified")
        or (state == "failed" and last == "task_failed"),
        "TASK_EVENT_STATE_MISMATCH",
    )
    return publication


def _check_lease(task: dict[str, Any], lease: dict[str, Any] | None, failure: Any) -> None:
    if task["status"] == "queued":
        _require(lease is None and task["executor_id"] is None, "QUEUED_LEASE_INVALID")
        return
    _require(lease is not None, "LEASE_MISSING")
    _require(
        task["executor_id"] == _RUNNER
        and lease["runner_id"] == _RUNNER
        and lease["run_id"] == task["run_id"]
        and isinstance(lease["owner_id"], str) and bool(_OWNER.fullmatch(lease["owner_id"]))
        and all(_number(lease[k]) for k in ("acquired_at", "heartbeat_at", "expires_at"))
        and lease["acquired_at"] <= lease["heartbeat_at"] < lease["expires_at"],
        "LEASE_IDENTITY_OR_TIME_INVALID",
    )
    state, closed = lease["state"], lease["closed_at"]
    if task["status"] == "claimed":
        _require(state == "active" and closed is None, "ACTIVE_LEASE_INVALID")
    elif task["status"] == "verified":
        _require(
            state == "released" and _number(closed)
            and lease["heartbeat_at"] <= closed < lease["expires_at"],
            "RELEASED_LEASE_INVALID",
        )
    elif task["status"] == "failed":
        _require(_number(closed) and closed >= lease["heartbeat_at"], "CLOSED_LEASE_INVALID")
        if state == "expired":
            _require(
                closed >= lease["expires_at"] and failure == {"phase": "recovery", "code": "LEASE_EXPIRED"},
                "EXPIRED_LEASE_INVALID",
            )
        else:
            _require(
                state == "failed" and closed < lease["expires_at"]
                and failure is not None and failure["phase"] != "recovery",
                "FAILED_LEASE_INVALID",
            )
    else:
        raise AuditError("TASK_STATUS_INVALID")


def _check_result(
    root: Path, task: dict[str, Any], reference: dict[str, Any] | None
) -> tuple[dict[str, Any] | None, str | None]:
    index = root / "remote-mirror" / "index.sqlite3"
    publication = None
    if index.is_file():
        with closing(_open_readonly(index)) as db:
            row = db.execute(
                """SELECT task_id, correlation_id, run_id, revision, digest
                   FROM publications WHERE task_id = ?""", (task["task_id"],)
            ).fetchone()
            publication = dict(row) if row else None
    _require(bool(publication) == bool(reference), "UNRECORDED_OR_MISSING_PUBLICATION")
    if not publication:
        return None, None
    digest, revision = publication["digest"], publication["revision"]
    _require(
        publication["correlation_id"] == task["correlation_id"]
        and publication["run_id"] == task["run_id"]
        and isinstance(digest, str) and bool(_SHA.fullmatch(digest))
        and type(revision) is int and revision == 1
        and reference == {"digest": digest, "revision": revision},
        "PUBLICATION_REFERENCE_MISMATCH",
    )
    local = (root / "results" / f"{digest}.json").read_bytes()
    remote = (root / "remote-mirror" / "results" / f"{digest}.json").read_bytes()
    _require(local == remote and hashlib.sha256(remote).hexdigest() == digest, "RESULT_DIGEST_MISMATCH")
    result = json.loads(remote)
    _require(
        isinstance(result, dict)
        and set(result) == {
            "schema", "task_id", "run_id", "trace_id", "correlation_id",
            "executor_id", "operation", "output", "status",
        }
        and json.dumps(result, sort_keys=True, separators=(",", ":")).encode("utf-8") == remote
        and result.get("schema") == "rts01.synthetic.result.v1"
        and result.get("task_id") == task["task_id"]
        and result.get("run_id") == task["run_id"]
        and result.get("trace_id") == task["trace_id"]
        and result.get("correlation_id") == task["correlation_id"]
        and result.get("executor_id") == _RUNNER
        and result.get("operation") == "fixture.transform"
        and result.get("status") == "validated",
        "RESULT_IDENTITY_MISMATCH",
    )
    output = result.get("output")
    _require(
        isinstance(output, dict) and set(output) == {"value", "transformed"}
        and output["value"] == "RTS-01" and output["transformed"] is True,
        "RESULT_VALIDATION_FAILED",
    )
    return publication, hashlib.sha256(remote).hexdigest()


def _lineage(db: sqlite3.Connection, task: dict[str, Any]) -> list[dict[str, Any]]:
    links = [
        dict(row) for row in db.execute(
            """SELECT parent_task_id, successor_task_id, recovered_at FROM task_recoveries
               WHERE parent_task_id = ? OR successor_task_id = ? ORDER BY parent_task_id""",
            (task["task_id"], task["task_id"]),
        )
    ]
    for link in links:
        parent_id, child_id = link["parent_task_id"], link["successor_task_id"]
        _require(parent_id != child_id and _number(link["recovered_at"]), "RECOVERY_LINK_INVALID")
        parent = db.execute("SELECT * FROM tasks WHERE task_id = ?", (parent_id,)).fetchone()
        child = db.execute("SELECT * FROM tasks WHERE task_id = ?", (child_id,)).fetchone()
        lease = db.execute(
            """SELECT state, closed_at, expires_at, run_id, runner_id
               FROM task_leases WHERE task_id = ?""",
            (parent_id,),
        ).fetchone()
        last = db.execute(
            """SELECT event_type, phase, code, run_id, trace_id
               FROM execution_events WHERE task_id = ?
               ORDER BY event_id DESC LIMIT 1""", (parent_id,)
        ).fetchone()
        _require(parent is not None and child is not None and lease is not None and last is not None,
                 "RECOVERY_LINK_MISSING")
        _identity(dict(parent))
        _identity(dict(child))
        _require(
            parent["status"] == "failed" and lease["state"] == "expired"
            and lease["run_id"] == parent["run_id"] and lease["runner_id"] == _RUNNER
            and _number(lease["closed_at"]) and _number(lease["expires_at"])
            and link["recovered_at"] == lease["closed_at"] >= lease["expires_at"]
            and tuple(last) == (
                "task_failed", "recovery", "LEASE_EXPIRED", parent["run_id"], parent["trace_id"]
            )
            and parent["run_id"] != child["run_id"]
            and parent["trace_id"] != child["trace_id"]
            and parent["correlation_id"] == child["correlation_id"],
            "RECOVERY_LINK_INVALID",
        )
    return links


def audit(root: Path, task_id: str, expected_sha256: str | None = None) -> dict[str, Any]:
    """Verify a stored process-runner snapshot using an independent reader."""
    try:
        _require(isinstance(task_id, str) and bool(_TASK.fullmatch(task_id)), "TASK_ID_INVALID")
        if expected_sha256 is not None:
            _require(bool(_SHA.fullmatch(expected_sha256)), "RECEIPT_PIN_INVALID")
        queue = root / "queue" / "tasks.sqlite3"
        _require(queue.is_file(), "QUEUE_MISSING")
        with closing(_open_readonly(queue)) as db:
            db.execute("BEGIN")
            row = db.execute(
                """SELECT task_id, correlation_id, run_id, trace_id, route, operation, status,
                          executor_id FROM tasks WHERE task_id = ?""", (task_id,)
            ).fetchone()
            _require(row is not None, "TASK_MISSING")
            task = dict(row)
            _identity(task)
            lease_row = db.execute(
                """SELECT task_id, run_id, runner_id, owner_id, acquired_at, heartbeat_at,
                          expires_at, closed_at, state FROM task_leases WHERE task_id = ?""",
                (task_id,),
            ).fetchone()
            lease = dict(lease_row) if lease_row else None
            events = [
                dict(event) for event in db.execute(
                    """SELECT event_id, task_id, run_id, trace_id, event_type, phase, code,
                              result_digest, revision, recorded_at
                       FROM execution_events WHERE task_id = ? ORDER BY event_id LIMIT 10""",
                    (task_id,),
                )
            ]
            reference = _check_events(task, events)
            failure = None
            if events[-1]["event_type"] == "task_failed":
                failure = {"phase": events[-1]["phase"], "code": events[-1]["code"]}
            _check_lease(task, lease, failure)
            links = _lineage(db, task)
            if failure and failure["phase"] == "recovery":
                _require(any(link["parent_task_id"] == task_id for link in links), "RECOVERY_LINK_MISSING")
            publication, blob_digest = _check_result(root, task, reference)
            receipt = hashlib.sha256(json.dumps(
                {"schema": "rts01.audit.receipt.v1", "task": task, "lease": lease,
                 "events": events, "publication": publication, "blob_sha256": blob_digest,
                 "recovery_links": links},
                sort_keys=True, separators=(",", ":"), allow_nan=False,
            ).encode("utf-8")).hexdigest()
        if expected_sha256 is not None:
            _require(hmac.compare_digest(receipt, expected_sha256), "RECEIPT_MISMATCH")
        partial = task["status"] in ("queued", "claimed")
        code = "SNAPSHOT_MATCHES"
        if partial:
            code = "LEASE_EXPIRED" if lease and lease["expires_at"] <= time.time() else "TASK_INCOMPLETE"
        return {
            "audit_status": "PARTIAL" if partial else "PASS",
            "task_id": task_id, "task_status": task["status"], "code": code,
            "failure": failure, "receipt_sha256": receipt,
            "receipt_pinned": expected_sha256 is not None,
        }
    except AuditError as error:
        code = error.code
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        code = "EVIDENCE_UNREADABLE"
    return {"audit_status": "FAIL", "code": code, "receipt_pinned": False}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", type=Path, default=Path(".rts01-synthetic-run"))
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--expected-sha256", help="Previously pinned audit receipt digest")
    args = parser.parse_args()
    report = audit(args.workdir, args.task_id, args.expected_sha256)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["audit_status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
