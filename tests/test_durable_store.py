"""Dependency-free checks for claim conflicts and idempotent publication."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from integration.store import Store, expected, owner_for, connect

class DurableStoreTests(unittest.TestCase):
    def test_competing_claims_and_idempotent_publish(self):
        with tempfile.TemporaryDirectory() as temp:
            store = Store(Path(temp))
            store.enqueue("race")
            with self.assertRaises(ValueError):
                store.claim("race", "incompatible", capabilities=())
            with self.assertRaises(ValueError):
                store.claim("race", "incompatible", auth_class="unavailable")
            def claim(n):
                try:
                    store.claim("race", f"owner-{n}")
                    return f"owner-{n}"
                except ValueError:
                    return None
            with ThreadPoolExecutor(max_workers=8) as pool:
                winners = [x for x in pool.map(claim, range(24)) if x]
            self.assertEqual(len(winners), 1)
            owner = winners[0]
            result = expected("race", owner)
            with ThreadPoolExecutor(max_workers=8) as pool:
                hashes = list(pool.map(lambda _: store.publish("race", owner, result), range(24)))
            self.assertEqual(len(set(hashes)), 1)
            self.assertEqual(store.verify("race", owner)["sha256"], hashes[0])
            with connect(store.local) as db:
                self.assertEqual(db.execute("SELECT status FROM runs WHERE id='race'").fetchone()[0], "running")
            evaluation = {"scorer": "inspect-ai.fixture.v1", "version": "test",
                          "sha256": hashes[0], "passed": True}
            with self.assertRaises(ValueError):
                store.complete("race", owner, {**evaluation, "passed": False})
            self.assertEqual(store.complete("race", owner, evaluation)["sha256"], hashes[0])
            self.assertEqual(store.verify("race", owner)["sha256"], hashes[0])
            with self.assertRaises(ValueError):
                store.publish("race", owner, {"changed": True})
            with connect(store.mirror) as db:
                db.execute("UPDATE publications SET payload=? WHERE run_id=?", (b"corrupt", "race"))
            with self.assertRaises(ValueError):
                store.verify("race", owner)

    def test_missing_mirror_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            store = Store(Path(temp))
            owner = owner_for("missing")
            store.enqueue("missing")
            store.claim("missing", owner)
            with self.assertRaises(ValueError):
                store.verify("missing", owner)
            store.publish("missing", owner, expected("missing", owner))
            with connect(store.mirror) as db:
                db.execute("DELETE FROM publications WHERE run_id='missing'")
            with self.assertRaises(ValueError):
                store.verify("missing", owner)
