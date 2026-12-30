"""Inspect a local RTS-01 synthetic run without changing its evidence."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .rts01_contract import (
    CORRELATION_ID,
    EXECUTOR_ID,
    OPERATION,
    PROCESS_EXECUTOR_ID,
    PROCESS_ROUTE,
    _publication_path,
    _queue_path,
    _read_database,
    _valid_output,
    _valid_event,
    _valid_event_reference,
    _valid_transition,
)

GATES = (
    "queue",
    "route",
    "claim",
    "lease",
    "event_history",
    "execution_started",
    "execution_completed",
    "validated_output",
    "publication_index",
    "remote_readback",
    "terminal_status",
)
_TASK_ID = re.compile(r"synthetic-rts01-task-[0-9a-f]{32}")
_DIGEST = re.compile(r"[0-9a-f]{64}")


def _event_summary(task: dict[str, Any], rows: list[dict[str, Any]] | None) -> dict[str, Any]:
    empty = {
        "availability": "UNAVAILABLE", "recorded": [], "failure": None,
        "publication": None, "readback": None, "last_recorded_at": None,
    }
    if not rows:
        return empty
    invalid = {**empty, "availability": "INVALID"}
    previous = None
    recorded = []
    failure = None
    publication = None
    readback = None
    last_recorded_at = None
    for row in rows:
        event_type, phase, code = row["event_type"], row["phase"], row["code"]
        digest, revision = row["result_digest"], row["revision"]
        try:
            timestamp = datetime.fromisoformat(row["recorded_at"])
            if timestamp.utcoffset() != timezone.utc.utcoffset(timestamp):
                return invalid
            last_recorded_at = timestamp.astimezone(timezone.utc).isoformat()
        except (TypeError, ValueError):
            return invalid
        if (
            (row["task_id"], row["run_id"], row["trace_id"])
            != (task["task_id"], task["run_id"], task["trace_id"])
            or not _valid_event(event_type, phase, code)
            or not _valid_event_reference(event_type, digest, revision)
            or not _valid_transition(previous, event_type, phase)
        ):
            return invalid
        recorded.append(event_type)
        previous = event_type
        if event_type == "task_failed":
            failure = {"phase": phase, "code": code}
        elif event_type == "publication_succeeded":
            publication = {"sha256": digest, "revision": revision}
        elif event_type == "readback_succeeded":
            readback = {"sha256": digest, "revision": revision}
            if readback != publication:
                return invalid
    status_matches = {
        "queued": previous == "task_queued",
        "claimed": previous in (
            "task_claimed", "execution_started", "execution_completed",
            "validation_passed", "publication_succeeded", "readback_succeeded",
        ),
        "verified": previous == "task_verified",
        "failed": previous == "task_failed",
    }
    if not status_matches.get(task["status"], False):
        return invalid
    return {
        "availability": "RECORDED", "recorded": recorded, "failure": failure,
        "publication": publication, "readback": readback, "last_recorded_at": last_recorded_at,
    }


def diagnose(root: Path, task_id: str | None = None) -> dict[str, Any]:
    """Report the first unproven gate using only local synthetic artifacts."""
    checks = {gate: "UNKNOWN" for gate in GATES}
    selected_id = None
    events = {
        "availability": "UNAVAILABLE", "recorded": [], "failure": None,
        "publication": None, "readback": None, "last_recorded_at": None,
    }
    lease_info = {"state": "NOT_REQUIRED"}

    def stop(
        gate: str,
        code: str,
        observed: str,
        next_action: str,
        *,
        status: str = "BLOCKED",
        check: str = "FAIL",
    ) -> dict[str, Any]:
        checks[gate] = check
        return {
            "scope": "local-synthetic-snapshot",
            "task_id": selected_id,
            "status": status,
            "gate": gate,
            "code": code,
            "observed": observed,
            "next_action": next_action,
            "checks": checks.copy(),
            "events": events,
            "lease": lease_info,
        }

    queue = _queue_path(root)
    if not queue.is_file():
        return stop(
            "queue", "QUEUE_MISSING", "找不到本機合成佇列。",
            "使用新的工作目錄執行 synthetic contract。",
        )
    try:
        with _read_database(queue) as db:
            db.execute("BEGIN")
            columns = (
                "task_id, correlation_id, run_id, trace_id, "
                "route, operation, status, executor_id"
            )
            if task_id is None:
                row = db.execute(
                    f"SELECT {columns} FROM tasks ORDER BY rowid DESC LIMIT 1"
                ).fetchone()
            else:
                row = db.execute(
                    f"SELECT {columns} FROM tasks WHERE task_id = ?", (task_id,)
                ).fetchone()
            event_rows = None
            event_error = False
            lease_row = None
            lease_error = False
            if row is not None:
                try:
                    table = db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                        "AND name = 'execution_events'"
                    ).fetchone()
                    if table:
                        event_rows = [
                            dict(event) for event in db.execute(
                                """SELECT task_id, run_id, trace_id, event_type, phase, code,
                                          result_digest, revision, recorded_at
                                   FROM execution_events WHERE task_id = ?
                                   ORDER BY event_id LIMIT 10""",
                                (row["task_id"],),
                            )
                        ]
                except sqlite3.Error:
                    event_error = True
                if row["route"] == PROCESS_ROUTE:
                    try:
                        lease_row = db.execute(
                            """SELECT run_id, runner_id, owner_id, acquired_at, heartbeat_at,
                                      expires_at, closed_at, state
                               FROM task_leases WHERE task_id = ?""",
                            (row["task_id"],),
                        ).fetchone()
                    except sqlite3.Error:
                        lease_error = True
    except (OSError, sqlite3.Error):
        return stop(
            "queue", "QUEUE_UNREADABLE", "無法讀取合成佇列。",
            "保留現有資料，改用新的工作目錄重跑並比較結果。",
        )
    if row is None:
        return stop(
            "queue", "TASK_MISSING", "佇列中沒有指定任務。",
            "確認任務識別碼，或在新的工作目錄建立合成任務。",
        )
    task = dict(row)
    if not isinstance(task["task_id"], str) or not _TASK_ID.fullmatch(task["task_id"]):
        return stop(
            "queue", "TASK_OUT_OF_SCOPE", "任務不符合此工具的合成識別碼格式。",
            "使用 synthetic contract 產生的任務。",
        )
    selected_id = task["task_id"]
    events = _event_summary(task, event_rows)
    if event_error:
        events["availability"] = "UNREADABLE"
    suffix = selected_id.removeprefix("synthetic-rts01-task-")
    if (
        task["correlation_id"] != CORRELATION_ID
        or task["run_id"] != f"synthetic-rts01-run-{suffix}"
        or task["trace_id"] != f"synthetic-rts01-trace-{suffix}"
    ):
        return stop(
            "queue", "TASK_IDENTITY_MISMATCH", "任務、run、trace 或 correlation 識別不一致。",
            "保留原紀錄，使用合成契約建立新的任務。",
        )
    checks["queue"] = "PASS"
    if events["availability"] in ("INVALID", "UNREADABLE"):
        return stop(
            "event_history", "EVENT_HISTORY_INVALID", "事件紀錄無法讀取或與任務狀態不一致。",
            "保留現有紀錄，在新的工作目錄重跑合成契約。",
        )
    if events["availability"] == "RECORDED":
        checks["event_history"] = "PASS"
    if task["route"] not in ("synthetic", PROCESS_ROUTE) or task["operation"] != OPERATION:
        return stop(
            "route", "ROUTE_INCOMPATIBLE", "任務路由或操作不符合合成執行器。",
            "建立使用 synthetic 路由與 fixture.transform 的新任務。",
        )
    checks["route"] = "PASS"
    if task["status"] == "queued":
        return stop(
            "claim", "CLAIM_PENDING", "任務仍在佇列，尚無接單證據。",
            "以新的合成嘗試重現接單流程。",
            status="PARTIAL", check="PENDING",
        )
    expected_executor = PROCESS_EXECUTOR_ID if task["route"] == PROCESS_ROUTE else EXECUTOR_ID
    if (
        task["status"] not in ("claimed", "verified", "failed")
        or task["executor_id"] != expected_executor
    ):
        return stop(
            "claim", "CLAIM_MISMATCH", "接單狀態或執行器識別與合成契約不符。",
            "保留原紀錄，使用新的合成任務重現接單流程。",
        )
    checks["claim"] = "PASS"
    if task["route"] == PROCESS_ROUTE:
        if lease_error or lease_row is None:
            lease_info = {"state": "UNAVAILABLE"}
            return stop(
                "lease", "LEASE_UNAVAILABLE", "無法取得此任務的租約紀錄。",
                "保留佇列，檢查本機 Runner 的租約紀錄。",
                status="PARTIAL", check="UNKNOWN",
            )
        state = lease_row["state"]
        lease_info = {"state": state if state in ("active", "released", "failed", "expired") else "INVALID"}
        expected_state = {"claimed": "active", "verified": "released", "failed": ("failed", "expired")}
        expected = expected_state[task["status"]]
        times = [lease_row[key] for key in ("acquired_at", "heartbeat_at", "expires_at")]
        valid_times = all(type(value) in (int, float) and math.isfinite(value) for value in times)
        if (
            lease_row["run_id"] != task["run_id"]
            or lease_row["runner_id"] != expected_executor
            or not isinstance(lease_row["owner_id"], str)
            or not re.fullmatch(r"local-owner-[0-9a-f]{32}", lease_row["owner_id"])
            or not (state == expected or isinstance(expected, tuple) and state in expected)
            or not valid_times
            or not times[0] <= times[1] < times[2]
        ):
            return stop(
                "lease", "LEASE_MISMATCH", "租約與任務狀態或識別不一致。",
                "保留租約與事件，檢查 Runner 的終態寫入。",
            )
        if state == "active" and lease_row["expires_at"] <= time.time():
            return stop(
                "lease", "LEASE_EXPIRED", "租約已逾期，尚待復原處理。",
                "使用 Runner 的 recover 指令建立有來源紀錄的後續任務。",
                status="PARTIAL", check="UNKNOWN",
            )
        checks["lease"] = "PASS"
    else:
        checks["lease"] = "NOT_REQUIRED"
    recorded = events["recorded"]
    for gate in ("execution_started", "execution_completed"):
        if gate in recorded:
            checks[gate] = "PASS"
    failure = events["failure"]
    if failure:
        phase, code = failure["phase"], failure["code"]
        gate = {
            "execution": "execution_completed" if "execution_started" in recorded else "execution_started",
            "validation": "validated_output",
            "publication": "publication_index",
            "readback": "remote_readback",
            "finalization": "terminal_status",
            "recovery": "lease",
            "unknown": "terminal_status",
        }[phase]
        return stop(
            gate, code, f"任務紀錄回報 {phase} 階段失敗。",
            "保留事件紀錄，檢查該階段的合成測試並建立新的嘗試。",
            status="FAILED",
        )
    if task["status"] == "failed":
        return stop(
            "terminal_status", "TASK_FAILED", "佇列記錄任務失敗，現有狀態未記錄確切失敗階段。",
            "執行合成測試並檢查最早失敗的階段。",
            status="FAILED",
        )
    if events["availability"] != "RECORDED":
        return stop(
            "event_history", "EVENT_EVIDENCE_UNAVAILABLE", "此任務沒有可用的執行事件紀錄。",
            "舊任務保留原狀，使用新的合成嘗試取得事件證據。",
            status="PARTIAL", check="UNKNOWN",
        )
    if "execution_started" not in recorded:
        return stop(
            "execution_started", "EXECUTION_START_NOT_RECORDED", "尚無執行啟動紀錄。",
            "確認執行器是否仍在執行，或以新的合成嘗試重現。",
            status="PARTIAL", check="UNKNOWN",
        )
    if "execution_completed" not in recorded:
        return stop(
            "execution_completed", "EXECUTION_COMPLETION_NOT_RECORDED",
            "已有啟動紀錄，尚無執行完成紀錄。",
            "確認執行器狀態並保留事件，使用新的合成嘗試重現。",
            status="PARTIAL", check="UNKNOWN",
        )
    if "validation_passed" not in recorded:
        return stop(
            "validated_output", "VALIDATION_NOT_RECORDED", "尚無驗證通過紀錄。",
            "檢查合成驗證結果並以新的任務重跑。",
            status="PARTIAL", check="UNKNOWN",
        )
    if "publication_succeeded" not in recorded:
        return stop(
            "publication_index", "PUBLICATION_NOT_RECORDED", "尚無發布成功紀錄。",
            "檢查合成寫回與版本比對，保留此次紀錄。",
            status="PARTIAL", check="UNKNOWN",
        )

    index = _publication_path(root)
    if not index.is_file():
        return stop(
            "validated_output", "RESULT_NOT_OBSERVED", "尚未看到發布索引，無法確認執行或寫回結果。",
            "保留此嘗試，在新的工作目錄重跑並檢查驗證與寫回。",
            status="PARTIAL", check="UNKNOWN",
        )
    try:
        with _read_database(index) as db:
            row = db.execute(
                "SELECT correlation_id, run_id, revision, digest "
                "FROM publications WHERE task_id = ?",
                (selected_id,),
            ).fetchone()
    except (OSError, sqlite3.Error):
        return stop(
            "publication_index", "INDEX_UNREADABLE", "無法讀取本機發布索引。",
            "保留索引，改用新的工作目錄重跑合成契約。",
        )
    if row is None:
        return stop(
            "validated_output", "RESULT_NOT_OBSERVED", "索引沒有此任務，無法確認執行或寫回結果。",
            "檢查合成驗證與寫回，再以新的工作目錄重跑。",
            status="PARTIAL", check="UNKNOWN",
        )
    digest = row["digest"]
    if (
        row["correlation_id"] != task["correlation_id"]
        or row["run_id"] != task["run_id"]
        or not isinstance(row["revision"], int)
        or row["revision"] < 1
        or not isinstance(digest, str)
        or not _DIGEST.fullmatch(digest)
    ):
        return stop(
            "publication_index", "INDEX_MISMATCH", "發布索引的識別、版本或摘要不符。",
            "保留索引與任務紀錄，檢查版本比對並建立新的合成嘗試。",
        )
    checks["publication_index"] = "PASS"
    if events["publication"] != {"sha256": digest, "revision": row["revision"]}:
        return stop(
            "publication_index", "PUBLICATION_EVENT_MISMATCH",
            "目前索引版本與當次發布事件不一致。",
            "保留索引與事件，確認是否有後續發布，再建立新的合成嘗試。",
        )
    blob = root / "remote-mirror" / "results" / f"{digest}.json"
    try:
        payload = blob.read_bytes()
        result = json.loads(payload)
    except (OSError, ValueError, UnicodeError):
        return stop(
            "remote_readback", "BLOB_UNREADABLE", "回讀內容遺失或無法解析。",
            "檢查本機 mirror 的結果檔，保留原紀錄後重跑合成契約。",
        )
    if (
        hashlib.sha256(payload).hexdigest() != digest
        or not isinstance(result, dict)
        or any(
            result.get(key) != task[key]
            for key in ("task_id", "correlation_id", "run_id", "trace_id")
        )
        or result.get("executor_id") != task["executor_id"]
    ):
        return stop(
            "remote_readback", "READBACK_MISMATCH", "回讀摘要或任務識別與佇列不符。",
            "比較此任務的索引與結果內容，保留不一致的證據。",
        )
    checks["remote_readback"] = "PASS"
    if (
        result.get("schema") != "rts01.synthetic.result.v1"
        or result.get("operation") != OPERATION
        or result.get("status") != "validated"
        or not _valid_output(result.get("output"))
    ):
        return stop(
            "validated_output", "OUTPUT_MISMATCH", "保存的輸出不符合固定合成驗收條件。",
            "檢查 fixture 轉換與驗證測試，使用新的合成任務重現。",
        )
    checks["validated_output"] = "PASS"
    if "readback_succeeded" not in recorded:
        return stop(
            "remote_readback", "READBACK_EVENT_NOT_RECORDED",
            "目前結果可回讀，尚無當次回讀成功事件。",
            "檢查回讀事件寫入並以新的合成任務重跑。",
            status="PARTIAL", check="UNKNOWN",
        )
    if task["status"] != "verified":
        return stop(
            "terminal_status", "FINALIZATION_PENDING", "結果可回讀，佇列尚未記錄 verified。",
            "保留此次紀錄，檢查終態寫入並以新的合成任務重跑。",
            status="PARTIAL", check="PENDING",
        )
    checks["terminal_status"] = "PASS"
    return {
        "scope": "local-synthetic-snapshot",
        "task_id": selected_id,
        "status": "VERIFIED",
        "gate": "complete",
        "code": "EVIDENCE_MATCHES",
        "observed": "本次重新核對的佇列、版本與結果內容一致。",
        "next_action": "可保留此合成驗證結果。正式執行環境仍需獨立驗證。",
        "checks": checks,
        "events": events,
        "lease": lease_info,
    }


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", type=Path, default=Path(".rts01-synthetic-run"))
    parser.add_argument("--task-id", help="指定合成任務。預設選取最後加入佇列的任務。")
    args = parser.parse_args()
    report = diagnose(args.workdir, args.task_id)
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if report["status"] == "VERIFIED" else 1


if __name__ == "__main__":
    sys.exit(main())
