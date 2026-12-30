import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from src import rts01_contract as contract
from src.rts01_diagnostics import diagnose


def result_for(task):
    return {
        "schema": "rts01.synthetic.result.v1",
        "task_id": task["task_id"],
        "correlation_id": task["correlation_id"],
        "run_id": task["run_id"],
        "trace_id": task["trace_id"],
        "executor_id": contract.EXECUTOR_ID,
        "operation": contract.OPERATION,
        "output": {"value": "RTS-01", "transformed": True},
        "status": "validated",
    }


class DiagnosticsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "synthetic"

    def enqueue(self):
        task = contract._new_task()
        contract._enqueue(self.root, task)
        return task

    def claim(self):
        task = self.enqueue()
        return contract._claim(self.root, task["task_id"])

    def publish(self, task, result):
        contract._execute(self.root, task)
        contract._record_event(self.root, task, "validation_passed")
        digest, revision = contract._publish(self.root, result, 0)
        contract._record_event(self.root, task, "publication_succeeded", digest, revision)
        return digest, revision

    def test_missing_queue_does_not_create_files(self):
        report = diagnose(self.root)
        self.assertEqual(report["code"], "QUEUE_MISSING")
        self.assertFalse(self.root.exists())

    def test_selects_latest_inserted_or_explicit_task_without_writing(self):
        first = contract.run_contract(self.root)
        second = contract.run_contract(self.root)
        queue = contract._queue_path(self.root)
        index = contract._publication_path(self.root)
        before = (queue.read_bytes(), index.read_bytes())
        latest = diagnose(self.root)
        selected = diagnose(self.root, first["task_id"])
        self.assertEqual(latest["task_id"], second["task_id"])
        self.assertEqual(selected["task_id"], first["task_id"])
        self.assertEqual(latest["status"], "VERIFIED")
        self.assertTrue(all(value in ("PASS", "NOT_REQUIRED") for value in latest["checks"].values()))
        self.assertEqual(before, (queue.read_bytes(), index.read_bytes()))
        self.assertEqual(diagnose(self.root, "missing")["code"], "TASK_MISSING")

    def test_reports_pending_claim_and_unknown_execution(self):
        task = self.enqueue()
        queued = diagnose(self.root, task["task_id"])
        self.assertEqual(queued["code"], "CLAIM_PENDING")
        self.assertEqual(queued["checks"]["validated_output"], "UNKNOWN")
        task = contract._claim(self.root, task["task_id"])
        claimed = diagnose(self.root, task["task_id"])
        self.assertEqual(claimed["code"], "EXECUTION_START_NOT_RECORDED")
        self.assertEqual(claimed["checks"]["validated_output"], "UNKNOWN")
        contract._record_event(self.root, task, "execution_started")
        started = diagnose(self.root, task["task_id"])
        self.assertEqual(started["code"], "EXECUTION_COMPLETION_NOT_RECORDED")
        self.assertEqual(started["checks"]["execution_started"], "PASS")

    def test_incompatible_route_and_identity_are_distinguished(self):
        task = contract._new_task()
        task["route"] = "other"
        contract._enqueue(self.root, task)
        self.assertEqual(diagnose(self.root, task["task_id"])["code"], "ROUTE_INCOMPATIBLE")
        malformed = contract._new_task()
        malformed["trace_id"] = "different"
        contract._enqueue(self.root, malformed)
        self.assertEqual(diagnose(self.root, malformed["task_id"])["code"], "TASK_IDENTITY_MISMATCH")

    def test_failed_task_does_not_invent_a_failure_stage(self):
        task = self.claim()
        contract._finish(self.root, task, "failed")
        report = diagnose(self.root, task["task_id"])
        self.assertEqual(report["status"], "FAILED")
        self.assertEqual(report["code"], "TASK_FAILED")
        self.assertEqual(report["checks"]["validated_output"], "UNKNOWN")

    def test_mismatched_claim_is_not_treated_as_execution(self):
        task = self.claim()
        with contract._database(contract._queue_path(self.root), contract._QUEUE_SCHEMA) as db:
            db.execute("UPDATE tasks SET executor_id = ? WHERE task_id = ?", ("other", task["task_id"]))
        report = diagnose(self.root, task["task_id"])
        self.assertEqual(report["code"], "CLAIM_MISMATCH")
        self.assertEqual(report["checks"]["validated_output"], "UNKNOWN")

    def test_index_mismatch_and_changed_blob_are_distinguished(self):
        task = self.claim()
        result = result_for(task)
        digest, _ = self.publish(task, result)
        blob = self.root / "remote-mirror" / "results" / f"{digest}.json"
        blob.write_text("{}", encoding="utf-8")
        self.assertEqual(diagnose(self.root, task["task_id"])["code"], "READBACK_MISMATCH")
        with contract._database(contract._publication_path(self.root), contract._PUBLICATION_SCHEMA) as db:
            db.execute("UPDATE publications SET run_id = ? WHERE task_id = ?", ("different", task["task_id"]))
        self.assertEqual(diagnose(self.root, task["task_id"])["code"], "INDEX_MISMATCH")

    def test_missing_blob_and_unreadable_index_are_reported(self):
        task = self.claim()
        digest, _ = self.publish(task, result_for(task))
        blob = self.root / "remote-mirror" / "results" / f"{digest}.json"
        blob.unlink()
        self.assertEqual(diagnose(self.root, task["task_id"])["code"], "BLOB_UNREADABLE")
        contract._publication_path(self.root).write_bytes(b"not a database")
        self.assertEqual(diagnose(self.root, task["task_id"])["code"], "INDEX_UNREADABLE")

    def test_invalid_output_and_incomplete_finalization_are_distinguished(self):
        task = self.claim()
        result = result_for(task)
        invalid = {**result, "output": {"value": "wrong", "transformed": True}}
        self.publish(task, invalid)
        self.assertEqual(diagnose(self.root, task["task_id"])["code"], "OUTPUT_MISMATCH")
        second = self.claim()
        valid = result_for(second)
        digest, revision = self.publish(second, valid)
        self.assertEqual(
            diagnose(self.root, second["task_id"])["code"], "READBACK_EVENT_NOT_RECORDED"
        )
        contract._readback(self.root, valid, digest, revision)
        contract._record_event(self.root, second, "readback_succeeded", digest, revision)
        report = diagnose(self.root, second["task_id"])
        self.assertEqual(report["code"], "FINALIZATION_PENDING")
        self.assertEqual(report["status"], "PARTIAL")
        contract._finish(self.root, second, "verified")
        self.assertEqual(diagnose(self.root, second["task_id"])["status"], "VERIFIED")

    def test_numeric_flag_is_not_accepted_as_validated_output(self):
        task = self.claim()
        result = result_for(task)
        result["output"]["transformed"] = 1
        self.publish(task, result)
        self.assertEqual(diagnose(self.root, task["task_id"])["code"], "OUTPUT_MISMATCH")

    def test_unreadable_queue_is_reported_without_path_details(self):
        queue = contract._queue_path(self.root)
        queue.parent.mkdir(parents=True)
        queue.write_bytes(b"not a database")
        report = diagnose(self.root)
        self.assertEqual(report["code"], "QUEUE_UNREADABLE")
        self.assertNotIn(str(self.root), json.dumps(report, ensure_ascii=False))

    def test_cli_exit_status_and_utf8_json(self):
        project = Path(__file__).resolve().parents[1]
        command = [sys.executable, "-m", "src.rts01_diagnostics", "--workdir", str(self.root)]
        missing = subprocess.run(command, cwd=project, capture_output=True, encoding="utf-8")
        self.assertEqual(missing.returncode, 1)
        self.assertEqual(json.loads(missing.stdout)["code"], "QUEUE_MISSING")
        contract.run_contract(self.root)
        valid = subprocess.run(command, cwd=project, capture_output=True, encoding="utf-8")
        self.assertEqual(valid.returncode, 0)
        self.assertEqual(json.loads(valid.stdout)["status"], "VERIFIED")
        self.assertEqual(valid.stderr, "")


if __name__ == "__main__":
    unittest.main()
