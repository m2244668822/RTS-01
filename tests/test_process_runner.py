import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from src import rts01_contract as contract
from src import rts01_runner as runner
from src.rts01_audit import audit
from src.rts01_diagnostics import diagnose


class ProcessRunnerTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project = Path(__file__).resolve().parents[1]

    def command(self, module, *args):
        return [sys.executable, "-m", module, *args, "--workdir", str(self.root)]

    def cli(self, module, *args):
        completed = subprocess.run(
            self.command(module, *args), cwd=self.project,
            capture_output=True, encoding="utf-8", timeout=20,
        )
        self.assertEqual(completed.stderr, "")
        return completed.returncode, json.loads(completed.stdout)

    def spawn(self, task_id, *args):
        process = subprocess.Popen(
            self.command("src.rts01_runner", "run", "--task-id", task_id, *args),
            cwd=self.project, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
        )

        def cleanup():
            if process.poll() is None:
                process.terminate()
            process.communicate(timeout=10)

        self.addCleanup(cleanup)
        return process

    def lease_row(self, task_id):
        with contract._read_database(contract._queue_path(self.root)) as db:
            row = db.execute(
                """SELECT acquired_at, heartbeat_at, expires_at, state
                   FROM task_leases WHERE task_id = ?""", (task_id,),
            ).fetchone()
        return dict(row) if row else None

    def wait_for(self, predicate, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.05)
        self.fail("timed out waiting for local runner")

    def test_process_success_and_independent_pinned_audit(self):
        code, queued = self.cli("src.rts01_runner", "enqueue")
        self.assertEqual(code, 0)
        task_id = queued["task_id"]
        code, result = self.cli("src.rts01_runner", "run", "--task-id", task_id)
        self.assertEqual((code, result["status"]), (0, "verified"))
        code, report = self.cli("src.rts01_audit", "--task-id", task_id)
        self.assertEqual((code, report["audit_status"]), (0, "PASS"))
        code, pinned = self.cli(
            "src.rts01_audit", "--task-id", task_id, "--expected-sha256", report["receipt_sha256"]
        )
        self.assertEqual(code, 0)
        self.assertTrue(pinned["receipt_pinned"])
        self.assertEqual(diagnose(self.root, task_id)["status"], "VERIFIED")
        self.assertEqual(self.lease_row(task_id)["state"], "released")

        with contract._database(contract._queue_path(self.root), contract._QUEUE_SCHEMA) as db:
            db.execute(
                """UPDATE execution_events SET recorded_at = ?
                   WHERE task_id = ? AND event_type = 'execution_started'""",
                ("2020-01-01T00:00:00+00:00", task_id),
            )
        self.assertEqual(audit(self.root, task_id)["audit_status"], "PASS")
        self.assertEqual(audit(self.root, task_id, report["receipt_sha256"])["code"], "RECEIPT_MISMATCH")

    def test_interrupted_process_expires_and_recovers_once(self):
        task_id = runner.enqueue(self.root)["task_id"]
        process = self.spawn(task_id, "--lease-seconds", "2", "--step-delay", "30")
        self.wait_for(lambda: diagnose(self.root, task_id)["code"] == "EXECUTION_COMPLETION_NOT_RECORDED")

        def renewed():
            lease = self.lease_row(task_id)
            return lease and lease["heartbeat_at"] > lease["acquired_at"] + 0.1

        self.wait_for(renewed)
        with self.assertRaises(runner.RecoveryConflict):
            runner.recover(self.root, task_id)
        process.terminate()
        process.communicate(timeout=10)
        self.wait_for(lambda: time.time() >= self.lease_row(task_id)["expires_at"], timeout=8)
        self.assertEqual(diagnose(self.root, task_id)["code"], "LEASE_EXPIRED")
        self.assertEqual(audit(self.root, task_id)["code"], "LEASE_EXPIRED")

        code, recovered = self.cli("src.rts01_runner", "recover", "--task-id", task_id)
        self.assertEqual(code, 0)
        successor = recovered["successor_task_id"]
        self.assertNotEqual(successor, task_id)
        self.assertFalse(recovered["reused"])
        self.assertEqual(runner.recover(self.root, task_id)["successor_task_id"], successor)
        self.assertTrue(runner.recover(self.root, task_id)["reused"])
        parent = audit(self.root, task_id)
        self.assertEqual(parent["audit_status"], "PASS")
        self.assertEqual(parent["failure"], {"phase": "recovery", "code": "LEASE_EXPIRED"})
        code, result = self.cli("src.rts01_runner", "run", "--task-id", successor)
        self.assertEqual((code, result["status"]), (0, "verified"))
        self.assertEqual(audit(self.root, successor)["audit_status"], "PASS")
        self.assertEqual(audit(self.root, task_id, parent["receipt_sha256"])["audit_status"], "PASS")

    def test_competing_processes_have_one_claim(self):
        task_id = runner.enqueue(self.root)["task_id"]
        processes = [self.spawn(task_id, "--step-delay", "1") for _ in range(2)]
        results = []
        for process in processes:
            stdout, stderr = process.communicate(timeout=20)
            self.assertEqual(stderr, "")
            results.append((process.returncode, json.loads(stdout)))
        self.assertCountEqual([code for code, _ in results], [0, 1])
        self.assertEqual(next(result["code"] for code, result in results if code), "CLAIM_CONFLICT")
        self.assertEqual(audit(self.root, task_id)["audit_status"], "PASS")

    def test_worker_selects_only_compatible_tasks_and_reports_idle(self):
        code, idle = self.cli("src.rts01_runner", "worker", "--idle-timeout", "0")
        self.assertEqual((code, idle["status"]), (0, "idle"))
        synthetic = contract._new_task()
        contract._enqueue(self.root, synthetic)
        tasks = [runner.enqueue(self.root) for _ in range(2)]
        code, result = self.cli(
            "src.rts01_runner", "worker", "--max-tasks", "2", "--idle-timeout", "0"
        )
        self.assertEqual((code, result["status"]), (0, "verified"))
        self.assertEqual([item["task_id"] for item in result["outcomes"]],
                         [task["task_id"] for task in tasks])
        self.assertEqual(contract._get_task(self.root, synthetic["task_id"])["status"], "queued")
        for task in tasks:
            self.assertEqual(audit(self.root, task["task_id"])["audit_status"], "PASS")

    def test_expired_owner_cannot_renew_write_or_finalize(self):
        task_id = runner.enqueue(self.root)["task_id"]
        lease = runner._claim(self.root, task_id, 2)
        expired = self.lease_row(task_id)["expires_at"] + 1
        with patch.object(runner.time, "time", return_value=expired):
            for action in (
                lambda: runner._renew(self.root, lease),
                lambda: runner._event(self.root, lease, "execution_started"),
                lambda: runner._publish(self.root, lease, {}),
                lambda: runner._close(self.root, lease, "verified"),
            ):
                with self.assertRaises(runner.LeaseLost):
                    action()
            runner.recover(self.root, task_id)
        with self.assertRaises(runner.LeaseLost):
            runner._event(self.root, lease, "execution_started")
        self.assertEqual(contract._get_task(self.root, task_id)["status"], "failed")

    def test_unrecorded_publication_is_flagged_after_interruption(self):
        task_id = runner.enqueue(self.root)["task_id"]
        lease = runner._claim(self.root, task_id, 2)
        for event in ("execution_started", "execution_completed", "validation_passed"):
            runner._event(self.root, lease, event)
        result = {
            "schema": "rts01.synthetic.result.v1", "task_id": task_id,
            "correlation_id": lease.task["correlation_id"], "run_id": lease.task["run_id"],
            "trace_id": lease.task["trace_id"], "executor_id": contract.PROCESS_EXECUTOR_ID,
            "operation": contract.OPERATION, "output": contract._transform_fixture(),
            "status": "validated",
        }
        contract._publish(self.root, result, 0)
        expired = self.lease_row(task_id)["expires_at"] + 1
        with patch.object(runner.time, "time", return_value=expired):
            recovered = runner.recover(self.root, task_id)
        self.assertEqual(audit(self.root, task_id)["code"], "UNRECORDED_OR_MISSING_PUBLICATION")
        runner.run_task(self.root, recovered["successor_task_id"])
        self.assertEqual(audit(self.root, recovered["successor_task_id"])["audit_status"], "PASS")

    def test_expiry_during_publication_rolls_back_index_and_event(self):
        task_id = runner.enqueue(self.root)["task_id"]
        lease = runner._claim(self.root, task_id, 15)
        for event in ("execution_started", "execution_completed", "validation_passed"):
            runner._event(self.root, lease, event)
        result = {
            "schema": "rts01.synthetic.result.v1", "task_id": task_id,
            "correlation_id": lease.task["correlation_id"], "run_id": lease.task["run_id"],
            "trace_id": lease.task["trace_id"], "executor_id": contract.PROCESS_EXECUTOR_ID,
            "operation": contract.OPERATION, "output": contract._transform_fixture(),
            "status": "validated",
        }
        require = runner._require_lease
        calls = 0

        def expire_before_commit(db, current):
            nonlocal calls
            calls += 1
            if calls == 4:
                raise runner.LeaseLost("expired")
            return require(db, current)

        with patch.object(runner, "_require_lease", side_effect=expire_before_commit):
            with self.assertRaises(runner.LeaseLost):
                runner._publish(self.root, lease, result)
        with contract._read_database(contract._publication_path(self.root)) as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM publications WHERE task_id = ?", (task_id,)
            ).fetchone())
        with contract._read_database(contract._queue_path(self.root)) as db:
            last = db.execute(
                """SELECT event_type FROM execution_events WHERE task_id = ?
                   ORDER BY event_id DESC LIMIT 1""", (task_id,),
            ).fetchone()
        self.assertEqual(last[0], "validation_passed")

    def test_successor_audit_checks_parent_recovery_identity(self):
        task_id = runner.enqueue(self.root)["task_id"]
        runner._claim(self.root, task_id, 2)
        expired = self.lease_row(task_id)["expires_at"] + 1
        with patch.object(runner.time, "time", return_value=expired):
            successor = runner.recover(self.root, task_id)["successor_task_id"]
        self.assertEqual(audit(self.root, successor)["audit_status"], "PARTIAL")
        with contract._database(contract._queue_path(self.root), contract._QUEUE_SCHEMA) as db:
            db.execute(
                """UPDATE execution_events SET run_id = ? WHERE task_id = ?
                   AND event_type = 'task_failed'""",
                ("different", task_id),
            )
        self.assertEqual(audit(self.root, successor)["code"], "RECOVERY_LINK_INVALID")

    def test_failed_process_has_auditable_failure(self):
        task_id = runner.enqueue(self.root)["task_id"]
        with patch.object(contract, "_transform_fixture", side_effect=RuntimeError("private detail")):
            with self.assertRaises(runner.RunnerFailure):
                runner.run_task(self.root, task_id)
        report = audit(self.root, task_id)
        self.assertEqual(report["audit_status"], "PASS")
        self.assertEqual(report["task_status"], "failed")
        self.assertEqual(report["failure"], {"phase": "execution", "code": "EXECUTION_ERROR"})
        self.assertNotIn("private detail", json.dumps(report))
        self.assertEqual(diagnose(self.root, task_id)["code"], "EXECUTION_ERROR")

    def test_unleased_apis_do_not_finalize_process_tasks(self):
        task_id = runner.enqueue(self.root)["task_id"]
        lease = runner._claim(self.root, task_id, 15)
        with self.assertRaises(contract.ClaimConflict):
            contract._record_event(self.root, lease.task, "execution_started")
        with self.assertRaises(contract.ClaimConflict):
            contract._finish(self.root, lease.task, "failed")


if __name__ == "__main__":
    unittest.main()
