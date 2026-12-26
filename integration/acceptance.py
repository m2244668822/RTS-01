"""Run real local backend, crash/restart, and duplicate-submission acceptance tests."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from .store import Store, expected, owner_for

def command(backend, root, run_id, address=None):
    args = [sys.executable, "-m", "integration.run", "--backend", backend,
            "--root", str(root), "--run-id", run_id]
    if address:
        args += ["--temporal-address", address]
    return args

def run_one(backend, root, run_id, address=None):
    proc = subprocess.run(command(backend, root, run_id, address), capture_output=True,
                          text=True, timeout=130)
    if proc.returncode:
        raise AssertionError(f"{backend} subprocess failed with exit {proc.returncode}")
    try:
        receipt = json.loads(proc.stdout.splitlines()[-1])
    except (ValueError, IndexError):
        raise AssertionError(f"{backend} did not emit a receipt") from None
    if receipt.get("status") != "verified" or not receipt.get("inspect_passed"):
        raise AssertionError(f"{backend} receipt was not verified")
    return receipt

def crash_and_resume(backend, root, address=None):
    run_id = uuid.uuid4().hex
    marker = root / (run_id + ".paused")
    env = dict(os.environ, RTS01_TEST_PAUSE="1")
    proc = subprocess.Popen(command(backend, root, run_id, address), env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 75
        while not marker.exists() and time.monotonic() < deadline and proc.poll() is None:
            time.sleep(0.1)
        if not marker.exists():
            raise AssertionError(f"{backend} did not reach the crash barrier")
        proc.kill()
        proc.wait(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=15)
    receipt = run_one(backend, root, run_id, address)
    repeat = run_one(backend, root, run_id, address)
    if receipt["sha256"] != repeat["sha256"]:
        raise AssertionError("duplicate submission changed result")
    from .store import connect
    with connect(root / "ledger.sqlite") as db:
        counts = dict(db.execute("SELECT stage, COUNT(*) FROM events WHERE run_id=? GROUP BY stage",
                                 (run_id,)).fetchall())
    if any(counts.get(stage) != 1 for stage in ("plan", "prepare", "execute")):
        raise AssertionError(f"checkpoint was not reused: {counts}")
    return receipt


def corrupt_cached_receipt_is_blocked(test, backend, root, address=None):
    from .store import connect
    run_id = uuid.uuid4().hex
    run_one(backend, root, run_id, address)
    with connect(root / "mirror.sqlite") as db:
        changed = db.execute("UPDATE publications SET payload=? WHERE run_id=?",
                             (b"corrupted", run_id)).rowcount
    test.assertEqual(changed, 1)
    retry = subprocess.run(command(backend, root, run_id, address), capture_output=True,
                           text=True, timeout=130)
    test.assertNotEqual(retry.returncode, 0, "corrupted cached receipt was accepted")
    test.assertIn("readback mismatch", retry.stdout + retry.stderr)

class Acceptance(unittest.TestCase):
    def test_inspect_rejects_forged_and_corrupt_evidence(self):
        import contextlib
        import io
        from .inspect_gate import evaluate
        from .store import connect
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root)
            run_id = uuid.uuid4().hex
            owner = owner_for(run_id)
            store.enqueue(run_id)
            store.claim(run_id, owner)
            store.publish(run_id, owner, expected(run_id, owner))
            receipt = store.verify(run_id, owner)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertTrue(evaluate(receipt, root / "inspect-logs"))
                for field in ("sha256", "correlation_id", "owner"):
                    with self.subTest(field=field):
                        self.assertFalse(evaluate({**receipt, field: "forged"}, root / "inspect-logs"))
                with connect(store.mirror) as db:
                    db.execute("UPDATE publications SET payload=? WHERE run_id=?", (b"corrupt", run_id))
                self.assertFalse(evaluate(receipt, root / "inspect-logs"))
                with connect(store.mirror) as db:
                    db.execute("DELETE FROM publications WHERE run_id=?", (run_id,))
                self.assertFalse(evaluate(receipt, root / "inspect-logs"))
            with connect(store.local) as db:
                self.assertEqual(db.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()[0], "running")
                self.assertEqual(db.execute("SELECT COUNT(*) FROM evaluations WHERE run_id=?", (run_id,)).fetchone()[0], 0)

    def test_dbos(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            fresh = run_one("dbos", root, uuid.uuid4().hex)
            self.assertGreaterEqual(fresh["local_spans"], 5)
            crash_and_resume("dbos", root)
            from .dbos_backend import run_concurrent
            run_id = uuid.uuid4().hex
            receipts = run_concurrent(root, run_id)
            self.assertEqual(len({r["sha256"] for r in receipts}), 1)
            self.assertEqual(run_one("dbos", root, run_id)["sha256"], receipts[0]["sha256"])
            corrupt_cached_receipt_is_blocked(self, "dbos", root)

    def test_temporal(self):
        from temporalio.testing import WorkflowEnvironment
        async def exercise():
            with tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                async with await WorkflowEnvironment.start_local(
                    dev_server_download_version="v1.11.0",
                    dev_server_database_filename=str(root / "temporal.sqlite"),
                    dev_server_startup_timeout=__import__("datetime").timedelta(seconds=45),
                ) as env:
                    address = env.client.service_client.config.target_host
                    fresh = run_one("temporal", root, uuid.uuid4().hex, address)
                    self.assertGreaterEqual(fresh["local_spans"], 5)
                    crash_and_resume("temporal", root, address)
                    run_id = uuid.uuid4().hex
                    with ThreadPoolExecutor(max_workers=3) as pool:
                        receipts = list(pool.map(lambda _: run_one("temporal", root, run_id, address), range(3)))
                    if len({r["sha256"] for r in receipts}) != 1:
                        raise AssertionError("concurrent submissions diverged")
                    corrupt_cached_receipt_is_blocked(self, "temporal", root, address)
        asyncio.run(exercise())

if __name__ == "__main__":
    unittest.main()
