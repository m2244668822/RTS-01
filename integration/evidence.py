"""Deterministic independent acceptance for the public fixture only."""
import hashlib
import json
from pathlib import Path

EXPECTED_STAGES = ("queue", "claim", "bounded_execution", "cas_writeback", "remote_readback")
EXPECTED_RESULT = {
    "schema": "rts01.synthetic.result.v1",
    "task_id": "synthetic-rts01-task-001",
    "correlation_id": "synthetic-rts01-trace-001",
    "executor_id": "synthetic-runner",
    "operation": "fixture.transform",
    "output": {"value": "RTS-01", "transformed": True},
    "status": "verified",
}

def observe(root: Path, evidence: dict) -> dict:
    digest = evidence.get("cas_writeback", {}).get("result_sha256", "")
    if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("invalid digest")
    local = (root / "results" / (digest + ".json")).read_bytes()
    mirror = (root / "remote-mirror" / "results" / (digest + ".json")).read_bytes()
    return {"evidence": evidence, "local": local.hex(), "mirror": mirror.hex()}

def accepted(observation: dict) -> bool:
    try:
        e = observation["evidence"]
        a, b = bytes.fromhex(observation["local"]), bytes.fromhex(observation["mirror"])
        digest = hashlib.sha256(a).hexdigest()
        return (
            a == b and json.loads(b) == EXPECTED_RESULT
            and digest == e["cas_writeback"]["result_sha256"]
            and tuple(e["stages"]) == EXPECTED_STAGES
            and set(e["status"]) == set(EXPECTED_STAGES)
            and all(e["status"][k] is True for k in EXPECTED_STAGES)
            and e["task_id"] == EXPECTED_RESULT["task_id"]
            and e["correlation_id"] == EXPECTED_RESULT["correlation_id"]
            and e["claim"]["executor_id"] == EXPECTED_RESULT["executor_id"]
            and e["bounded_execution"]["operation"] == EXPECTED_RESULT["operation"]
            and e["bounded_execution"]["bounded"] is True
            and e["cas_writeback"]["idempotent"] is True
            and e["remote_readback"]["matches_correlation"] is True
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return False
