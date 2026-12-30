import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from src import rts01_contract as contract
from src.rts01_diagnostics import diagnose


class ExecutionEventsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def events(self, task_id):
        with contract._read_database(contract._queue_path(self.root)) as db:
            return [
                dict(row) for row in db.execute(
                    "SELECT * FROM execution_events WHERE task_id = ? ORDER BY event_id",
                    (task_id,),
                )
            ]

    def run_failure(self, method, error, execute=None):
        task = contract._new_task()
        with (
            patch.object(contract, "_new_task", return_value=task),
            patch.object(contract, method, side_effect=execute or error),
        ):
            with self.assertRaises(type(error)):
                contract.run_contract(self.root)
        return task, diagnose(self.root, task["task_id"])

    def test_success_records_order_identity_and_publication_reference(self):
        evidence = contract.run_contract(self.root)
        events = self.events(evidence["task_id"])
        self.assertEqual(
            [event["event_type"] for event in events],
            [
                "task_queued", "task_claimed", "execution_started", "execution_completed",
                "validation_passed", "publication_succeeded", "readback_succeeded",
                "task_verified",
            ],
        )
        for event in events:
            self.assertEqual(event["run_id"], evidence["run_id"])
            self.assertEqual(event["trace_id"], evidence["trace_id"])
            self.assertTrue(event["recorded_at"].endswith("+00:00"))
        for event in events[5:7]:
            self.assertEqual(event["result_digest"], evidence["cas_writeback"]["result_sha256"])
            self.assertEqual(event["revision"], evidence["cas_writeback"]["revision"])
        report = diagnose(self.root, evidence["task_id"])
        self.assertEqual(report["status"], "VERIFIED")
        self.assertEqual(report["events"]["publication"], report["events"]["readback"])

    def test_failure_before_and_after_execution_start_are_distinct(self):
        _, before = self.run_failure("_execute", RuntimeError("private error detail"))
        self.assertEqual(before["gate"], "execution_started")
        self.assertEqual(before["code"], "EXECUTION_ERROR")
        self.assertNotIn("private error detail", json.dumps(before))

        def fail_after_start(root, task):
            contract._record_event(root, task, "execution_started")
            raise RuntimeError("private error detail")

        task, after = self.run_failure(
            "_execute", RuntimeError("private error detail"), fail_after_start
        )
        self.assertEqual(after["gate"], "execution_completed")
        self.assertEqual(after["checks"]["execution_started"], "PASS")
        self.assertNotIn("private error detail", json.dumps(self.events(task["task_id"])))

    def test_publication_and_readback_failures_keep_their_phase(self):
        _, publication = self.run_failure("_publish", contract.PublicationConflict("conflict"))
        self.assertEqual(publication["code"], "PUBLICATION_CONFLICT")
        self.assertEqual(publication["events"]["failure"]["phase"], "publication")
        _, readback = self.run_failure("_readback", contract.VerificationError("mismatch"))
        self.assertEqual(readback["code"], "READBACK_MISMATCH")
        self.assertEqual(readback["events"]["failure"]["phase"], "readback")

    def test_invalid_output_records_validation_failure(self):
        execute = contract._execute

        def invalid(root, task):
            execute(root, task)
            return {"value": "wrong", "transformed": True}

        _, report = self.run_failure(
            "_execute", contract.VerificationError("invalid"), invalid
        )
        self.assertEqual(report["code"], "OUTPUT_INVALID")
        self.assertEqual(report["events"]["failure"]["phase"], "validation")

    def test_event_write_failure_is_reported_without_raw_exception(self):
        record = contract._record_event
        task = contract._new_task()

        def fail_validation_event(root, claimed, event_type, *args):
            if event_type == "validation_passed":
                raise contract.EvidenceWriteError("private detail")
            return record(root, claimed, event_type, *args)

        with (
            patch.object(contract, "_new_task", return_value=task),
            patch.object(contract, "_record_event", side_effect=fail_validation_event),
        ):
            with self.assertRaises(contract.EvidenceWriteError):
                contract.run_contract(self.root)
        report = diagnose(self.root, task["task_id"])
        self.assertEqual(report["code"], "EVENT_WRITE_FAILED")
        self.assertEqual(report["events"]["failure"]["phase"], "validation")
        self.assertNotIn("private detail", json.dumps(report))

    def test_cli_does_not_print_unexpected_exception_details(self):
        stderr = io.StringIO()
        with (
            patch("sys.argv", ["rts01_contract"]),
            patch.object(contract, "run_contract", side_effect=RuntimeError("private detail")),
            redirect_stderr(stderr),
        ):
            self.assertEqual(contract.main(), 1)
        self.assertEqual(json.loads(stderr.getvalue())["category"], "UnexpectedError")
        self.assertNotIn("private detail", stderr.getvalue())

    def test_event_transitions_and_terminal_update_are_atomic(self):
        task = contract._new_task()
        contract._enqueue(self.root, task)
        claimed = contract._claim(self.root, task["task_id"])
        with self.assertRaises(contract.ContractError):
            contract._record_event(self.root, claimed, "execution_completed")
        with self.assertRaises(contract.ContractError):
            contract._finish(self.root, claimed, "verified")
        self.assertEqual(contract._get_task(self.root, task["task_id"])["status"], "claimed")
        self.assertEqual(len(self.events(task["task_id"])), 2)

    def test_missing_queue_is_not_recreated_by_event_writer(self):
        with self.assertRaises(contract.EvidenceWriteError):
            contract._record_event(self.root / "missing", contract._new_task(), "execution_started")
        self.assertFalse((self.root / "missing").exists())

    def test_readback_event_cannot_reference_a_different_revision(self):
        task = contract._new_task()
        contract._enqueue(self.root, task)
        claimed = contract._claim(self.root, task["task_id"])
        contract._execute(self.root, claimed)
        contract._record_event(self.root, claimed, "validation_passed")
        digest = "a" * 64
        contract._record_event(self.root, claimed, "publication_succeeded", digest, 1)
        with self.assertRaises(contract.ContractError):
            contract._record_event(self.root, claimed, "readback_succeeded", digest, 2)
        self.assertEqual(self.events(task["task_id"])[-1]["event_type"], "publication_succeeded")

    def test_changed_publication_and_invalid_event_history_are_detected(self):
        evidence = contract.run_contract(self.root)
        task_id = evidence["task_id"]
        digest = evidence["cas_writeback"]["result_sha256"]
        result = json.loads((self.root / "results" / f"{digest}.json").read_bytes())
        contract._publish(self.root, {**result, "status": "changed"}, 1)
        self.assertEqual(diagnose(self.root, task_id)["code"], "PUBLICATION_EVENT_MISMATCH")
        with contract._database(contract._queue_path(self.root), contract._QUEUE_SCHEMA) as db:
            db.execute(
                "UPDATE execution_events SET phase = 'invalid' WHERE task_id = ?",
                (task_id,),
            )
        self.assertEqual(diagnose(self.root, task_id)["code"], "EVENT_HISTORY_INVALID")

    def test_legacy_queue_is_not_modified_or_promoted_to_verified(self):
        task = contract._new_task()
        task.update(status="verified", executor_id=contract.EXECUTOR_ID)
        queue = contract._queue_path(self.root)
        queue.parent.mkdir(parents=True)
        connection = sqlite3.connect(queue)
        try:
            connection.execute(
                """CREATE TABLE tasks (task_id TEXT PRIMARY KEY, correlation_id TEXT,
                   run_id TEXT, trace_id TEXT, route TEXT, operation TEXT, status TEXT,
                   executor_id TEXT)"""
            )
            connection.execute(
                """INSERT INTO tasks VALUES (:task_id, :correlation_id, :run_id, :trace_id,
                   :route, :operation, :status, :executor_id)""",
                task,
            )
            connection.commit()
        finally:
            connection.close()
        before = queue.read_bytes()
        report = diagnose(self.root, task["task_id"])
        self.assertEqual(report["code"], "EVENT_EVIDENCE_UNAVAILABLE")
        self.assertEqual(report["status"], "PARTIAL")
        self.assertEqual(before, queue.read_bytes())


if __name__ == "__main__":
    unittest.main()
