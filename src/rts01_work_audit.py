"""Read-only independent verification of RTS-01 work receipts."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import re
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from typing import Any

_JOB = re.compile(r"job-[0-9a-f]{32}")
_ATTEMPT = re.compile(r"attempt-[0-9a-f]{32}")
_SHA = re.compile(r"[0-9a-f]{64}")
_REV = re.compile(r"[0-9a-f]{40}")
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


class InvalidEvidence(Exception):
    pass


def require(condition: bool, code: str) -> None:
    if not condition:
        raise InvalidEvidence(code)


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _in_order(kinds: list[str], expected: list[str]) -> bool:
    iterator = iter(kinds)
    return all(any(kind == wanted for kind in iterator) for wanted in expected)


def _live_github(external: dict[str, Any]) -> None:
    repo, run_id = external.get("repo"), external.get("run_id")
    require(isinstance(repo, str) and bool(_REPO.fullmatch(repo))
            and type(run_id) is int and run_id > 0, "GITHUB_REFERENCE_INVALID")
    try:
        completed = subprocess.run(
            ["gh", "run", "view", str(run_id), "--repo", repo, "--json",
             "databaseId,displayTitle,headSha,status,conclusion,jobs,event"],
            capture_output=True, timeout=45, check=True,
        )
        details = json.loads(completed.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise InvalidEvidence("GITHUB_READBACK_UNAVAILABLE") from None
    require(
        details.get("databaseId") == run_id
        and details.get("displayTitle") == f"rts01-{external['nonce']}-{external['revision']}"
        and details.get("headSha") == external["workflow_sha"]
        and details.get("event") == "workflow_dispatch"
        and details.get("status") == "completed" and details.get("conclusion") == "success",
        "GITHUB_RUN_MISMATCH",
    )
    jobs = [job for job in details.get("jobs", []) if job.get("name") == "rts01-tests"]
    steps = {step.get("name"): step.get("conclusion")
             for job in jobs for step in job.get("steps", [])}
    require(
        len(jobs) == 1 and jobs[0].get("conclusion") == "success"
        and steps.get("Verify tested revision") == "success"
        and steps.get("Run bounded Python tests") == "success",
        "GITHUB_STEPS_MISMATCH",
    )


def audit(state: Path, job_id: str, expected: str | None = None, live: bool = False) -> dict:
    try:
        require(bool(_JOB.fullmatch(job_id)), "JOB_ID_INVALID")
        if expected is not None:
            require(bool(_SHA.fullmatch(expected)), "RECEIPT_PIN_INVALID")
        path = state / "work.sqlite3"
        require(path.is_file(), "QUEUE_MISSING")
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            row = db.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            require(row is not None, "JOB_MISSING")
            job = dict(row)
            if job["state"] != "verified":
                return {"audit_status": "PARTIAL", "code": "JOB_NOT_VERIFIED",
                        "job_id": job_id, "job_status": job["state"]}
            attempt_id = job["attempt_id"]
            require(isinstance(attempt_id, str) and bool(_ATTEMPT.fullmatch(attempt_id)),
                    "ATTEMPT_ID_INVALID")
            attempt_row = db.execute(
                """SELECT attempt_id,job_id,provider,owner,heartbeat_at,expires_at,state,external_json
                   FROM attempts WHERE attempt_id=?""", (attempt_id,),
            ).fetchone()
            require(attempt_row is not None, "ATTEMPT_MISSING")
            attempt = dict(attempt_row)
            require(attempt["job_id"] == job_id and attempt["state"] == "verified",
                    "ATTEMPT_MISMATCH")
            events = [
                {**dict(event), "data": json.loads(event["data_json"])}
                for event in db.execute(
                    """SELECT event_id,attempt_id,kind,data_json,recorded_at FROM events
                       WHERE job_id=? ORDER BY event_id""", (job_id,),
                )
            ]
            current = [event for event in events if event["attempt_id"] == attempt_id]
            kinds = [event["kind"] for event in current]
            require(
                bool(kinds) and kinds[-2:] == ["result_published", "verified"]
                and _in_order(kinds, ["claimed", "execution_started", "execution_completed",
                                      "result_published", "verified"]),
                "EVENT_ORDER_INVALID",
            )
            require(
                all(e["data"].get("provider") == attempt["provider"]
                    for e in current if e["kind"] == "execution_started"),
                "EXECUTION_PROVIDER_MISMATCH",
            )
            result_row = db.execute("SELECT * FROM results WHERE job_id=?", (job_id,)).fetchone()
            require(result_row is not None, "RESULT_MISSING")
            result = dict(result_row)
            digest = hashlib.sha256(result["payload_json"].encode("utf-8")).hexdigest()
            require(
                result["attempt_id"] == attempt_id and result["revision"] == 1
                and hmac.compare_digest(digest, result["sha256"])
                and current[-2]["data"] == {"revision": 1, "sha256": digest},
                "RESULT_DIGEST_MISMATCH",
            )
            payload = json.loads(result["payload_json"])
            require(
                payload.get("schema") == "rts01.work.result.v1"
                and payload.get("job_id") == job_id and payload.get("attempt_id") == attempt_id
                and payload.get("project") == job["project"]
                and payload.get("revision") == job["revision"]
                and payload.get("profile") == job["profile"]
                and payload.get("provider") == attempt["provider"]
                and bool(_REV.fullmatch(job["revision"])),
                "RESULT_IDENTITY_MISMATCH",
            )
            evidence = payload["evidence"]
            validation = evidence.get("validation", {})
            require(validation.get("passed") is True and validation.get("exit_code") == 0,
                    "VALIDATION_NOT_PASSED")
            provider = attempt["provider"]
            if provider == "github-actions":
                external = json.loads(attempt["external_json"])
                require(
                    evidence.get("github") == {**external, "conclusion": "success"}
                    and external.get("revision") == job["revision"]
                    and bool(_REV.fullmatch(external.get("workflow_sha", "")))
                    and bool(re.fullmatch(r"[0-9a-f]{32}", external.get("nonce", "")))
                    and bool(_REPO.fullmatch(external.get("repo", "")))
                    and type(external.get("run_id")) is int and external["run_id"] > 0
                    and _in_order(kinds, ["dispatch_intent", "github_run_found"]),
                    "GITHUB_EVIDENCE_INVALID",
                )
                if live:
                    _live_github(external)
            else:
                require(
                    _in_order(kinds, ["workspace_ready", "validation_started", "validation_finished"])
                    and type(validation.get("test_count")) is int and validation["test_count"] > 0
                    and bool(_SHA.fullmatch(validation.get("output_sha256", ""))),
                    "LOCAL_VALIDATION_INVALID",
                )
                recorded_validation = [e["data"] for e in current if e["kind"] == "validation_finished"]
                require(recorded_validation == [validation], "VALIDATION_EVENT_MISMATCH")
                if job["profile"] == "edit-test":
                    require(
                        _in_order(kinds, ["workspace_ready", "agent_started", "agent_completed",
                                          "validation_started", "validation_finished",
                                          "artifact_ready", "execution_completed"])
                        and provider != "local", "AGENT_EVIDENCE_INVALID",
                    )
                    patch = evidence.get("patch", {})
                    require(patch.get("file") == "changes.patch", "PATCH_REFERENCE_INVALID")
                    data = (state / "runs" / attempt_id / "changes.patch").read_bytes()
                    require(
                        bool(data) and len(data) == patch.get("bytes")
                        and hashlib.sha256(data).hexdigest() == patch.get("sha256")
                        and [e["data"] for e in current if e["kind"] == "artifact_ready"] == [patch],
                        "PATCH_DIGEST_MISMATCH",
                    )
                else:
                    require(job["profile"] == "test" and provider == "local", "CAPABILITY_MISMATCH")
            receipt = hashlib.sha256(canonical({
                "schema": "rts01.work.audit.v1", "job": job, "attempt": attempt,
                "events": events, "result": result,
            }).encode("utf-8")).hexdigest()
        if expected is not None:
            require(hmac.compare_digest(receipt, expected), "RECEIPT_MISMATCH")
        return {"audit_status": "PASS", "code": "RECEIPT_MATCHES", "job_id": job_id,
                "provider": provider, "receipt_sha256": receipt,
                "receipt_pinned": expected is not None, "github_live_checked": live and provider == "github-actions"}
    except InvalidEvidence as error:
        code = str(error)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
        code = "EVIDENCE_UNREADABLE"
    return {"audit_status": "FAIL", "code": code}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=Path(".rts01-work"))
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--expected-sha256")
    parser.add_argument("--live", action="store_true", help="Read back a GitHub Actions run")
    args = parser.parse_args()
    report = audit(args.state, args.job_id, args.expected_sha256, args.live)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["audit_status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
