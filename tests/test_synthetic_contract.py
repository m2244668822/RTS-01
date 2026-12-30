import json
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from src import rts01_contract as contract


def synthetic_result(task):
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


class SyntheticContractTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_run_verifies_each_stage_and_preserves_previous_runs(self):
        first = contract.run_contract(self.root)
        second = contract.run_contract(self.root)

        self.assertEqual(
            first["stages"],
            ["queue", "claim", "bounded_execution", "cas_writeback", "remote_readback"],
        )
        self.assertTrue(all(first["status"].values()))
        self.assertEqual(first["claim"]["executor_id"], contract.EXECUTOR_ID)
        self.assertEqual(first["bounded_execution"]["operation"], contract.OPERATION)
        self.assertTrue(first["cas_writeback"]["idempotent"])
        self.assertEqual(first["cas_writeback"]["revision"], 1)
        self.assertTrue(all(first["remote_readback"].values()))
        self.assertNotEqual(first["task_id"], second["task_id"])
        self.assertNotEqual(first["run_id"], second["run_id"])
        self.assertNotEqual(first["trace_id"], second["trace_id"])
        self.assertEqual(first["correlation_id"], second["correlation_id"])
        for evidence in (first, second):
            stored = contract._get_task(self.root, evidence["task_id"])
            self.assertEqual(stored["status"], "verified")
            self.assertEqual(stored["run_id"], evidence["run_id"])

    def test_claim_has_one_winner(self):
        task = contract._new_task()
        contract._enqueue(self.root, task)
        barrier = threading.Barrier(2)

        def claim():
            barrier.wait(timeout=10)
            try:
                return contract._claim(self.root, task["task_id"])["status"]
            except contract.ClaimConflict:
                return "conflict"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: claim(), range(2)))
        self.assertCountEqual(results, ["claimed", "conflict"])
        self.assertEqual(contract._get_task(self.root, task["task_id"])["status"], "claimed")

    def test_incompatible_task_is_not_claimed(self):
        for field, value in (("route", "other"), ("operation", "other")):
            with self.subTest(field=field):
                task = contract._new_task()
                task[field] = value
                contract._enqueue(self.root, task)
                with self.assertRaises(contract.ClaimConflict):
                    contract._claim(self.root, task["task_id"])
                self.assertEqual(contract._get_task(self.root, task["task_id"])["status"], "queued")

    def test_publication_retries_and_stale_revisions(self):
        result = synthetic_result(contract._new_task())
        digest, revision = contract._publish(self.root, result, expected_revision=0)
        self.assertEqual(revision, 1)
        self.assertEqual(contract._publish(self.root, result, 0), (digest, revision))
        self.assertTrue(all(contract._readback(self.root, result, digest, revision).values()))

        updated = {**result, "output": {"value": "updated", "transformed": True}}
        new_digest, new_revision = contract._publish(self.root, updated, 1)
        self.assertEqual(new_revision, 2)
        with self.assertRaises(contract.PublicationConflict):
            contract._publish(self.root, result, 0)
        with self.assertRaises(contract.VerificationError):
            contract._readback(self.root, result, digest, revision)
        self.assertTrue(all(contract._readback(self.root, updated, new_digest, new_revision).values()))

    def test_competing_publications_cannot_overwrite_each_other(self):
        initial = synthetic_result(contract._new_task())
        contract._publish(self.root, initial, 0)
        candidates = [
            {**initial, "output": {"value": value, "transformed": True}}
            for value in ("first", "second")
        ]
        barrier = threading.Barrier(2)

        def publish(result):
            barrier.wait(timeout=10)
            try:
                digest, revision = contract._publish(self.root, result, 1)
                return result, digest, revision
            except contract.PublicationConflict:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(publish, candidates))
        winners = [outcome for outcome in outcomes if outcome is not None]
        self.assertEqual(len(winners), 1)
        result, digest, revision = winners[0]
        self.assertEqual(revision, 2)
        self.assertTrue(all(contract._readback(self.root, result, digest, revision).values()))

    def test_readback_rejects_mismatched_or_missing_content(self):
        result = synthetic_result(contract._new_task())
        digest, revision = contract._publish(self.root, result, 0)
        with self.assertRaises(contract.VerificationError):
            contract._readback(self.root, {**result, "run_id": "different"}, digest, revision)
        with self.assertRaises(contract.VerificationError):
            contract._readback(self.root, result, digest, revision + 1)
        blob = self.root / "remote-mirror" / "results" / f"{digest}.json"
        blob.write_bytes(b"changed")
        with self.assertRaises(contract.VerificationError):
            contract._readback(self.root, result, digest, revision)
        blob.unlink()
        with self.assertRaises(contract.VerificationError):
            contract._readback(self.root, result, digest, revision)

    def test_failed_validation_never_marks_task_verified(self):
        task = contract._new_task()
        execute = contract._execute

        def invalid_output(root, claimed):
            execute(root, claimed)
            return {"value": "wrong"}

        with (
            patch.object(contract, "_new_task", return_value=task),
            patch.object(contract, "_execute", side_effect=invalid_output),
        ):
            with self.assertRaises(contract.VerificationError):
                contract.run_contract(self.root)
        self.assertEqual(contract._get_task(self.root, task["task_id"])["status"], "failed")
        self.assertFalse(contract._publication_path(self.root).exists())

    def test_numeric_flag_is_not_a_boolean(self):
        task = contract._new_task()
        execute = contract._execute

        def invalid_output(root, claimed):
            execute(root, claimed)
            return {"value": "RTS-01", "transformed": 1}

        with (
            patch.object(contract, "_new_task", return_value=task),
            patch.object(contract, "_execute", side_effect=invalid_output),
        ):
            with self.assertRaises(contract.VerificationError):
                contract.run_contract(self.root)
        self.assertEqual(contract._get_task(self.root, task["task_id"])["status"], "failed")

    def test_failed_readback_marks_task_failed(self):
        task = contract._new_task()
        with (
            patch.object(contract, "_new_task", return_value=task),
            patch.object(contract, "_readback", side_effect=contract.VerificationError("mismatch")),
        ):
            with self.assertRaises(contract.VerificationError):
                contract.run_contract(self.root)
        self.assertEqual(contract._get_task(self.root, task["task_id"])["status"], "failed")

    def test_cli_returns_json_without_local_paths(self):
        project = Path(__file__).resolve().parents[1]
        completed = subprocess.run(
            [sys.executable, "-m", "src.rts01_contract", "--workdir", str(self.root)],
            cwd=project,
            capture_output=True,
            text=True,
            check=True,
        )
        evidence = json.loads(completed.stdout)
        self.assertTrue(all(evidence["status"].values()))
        self.assertNotIn(str(self.root), completed.stdout)
        self.assertEqual(completed.stderr, "")

    def test_cli_reports_storage_failure_without_local_paths(self):
        project = Path(__file__).resolve().parents[1]
        file = self.root / "not-a-directory"
        file.write_text("fixture", encoding="utf-8")
        completed = subprocess.run(
            [sys.executable, "-m", "src.rts01_contract", "--workdir", str(file)],
            cwd=project,
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(completed.stdout, "")
        self.assertEqual(json.loads(completed.stderr)["error"], "contract_failed")
        self.assertNotIn(str(self.root), completed.stderr)


if __name__ == "__main__":
    unittest.main()
