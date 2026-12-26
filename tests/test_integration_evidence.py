import copy
import tempfile
import unittest
from pathlib import Path
from src.rts01_contract import run_contract
from integration.evidence import accepted, observe

class EvidenceTests(unittest.TestCase):
    def test_real_fixture_and_negative_cases(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            e = run_contract(root)
            observation = observe(root, e)
            self.assertTrue(accepted(observation))
            bad = copy.deepcopy(observation)
            bad["evidence"]["status"]["claim"] = False
            self.assertFalse(accepted(bad))
            bad = copy.deepcopy(observation)
            bad["evidence"]["correlation_id"] = "wrong"
            self.assertFalse(accepted(bad))
            bad = copy.deepcopy(observation)
            bad["mirror"] = "00"
            self.assertFalse(accepted(bad))
            digest = e["cas_writeback"]["result_sha256"]
            (root / "remote-mirror" / "results" / (digest + ".json")).unlink()
            with self.assertRaises(FileNotFoundError):
                observe(root, e)
