"""Explicit entrypoint for a synthetic integration run."""
import argparse
import asyncio
import json
import tempfile
import uuid
from pathlib import Path
from .evidence import accepted, observe

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=("dbos", "temporal"), required=True)
    args = parser.parse_args()
    from .inspect_gate import evaluate
    run_id = uuid.uuid4().hex
    with tempfile.TemporaryDirectory(prefix="rts01-integration-") as temp:
        root = Path(temp)
        if args.backend == "dbos":
            from .dbos_backend import run
            result = run(root, run_id)
        else:
            from .temporal_backend import run
            result = asyncio.run(run(root, run_id))
        # Re-read actual files after the backend returns; no success based on trace alone.
        observation = observe(root, result["observation"]["evidence"])
        if not accepted(observation) or not evaluate(observation, str(root / "inspect-logs")):
            raise SystemExit("BLOCKED: evidence or independent evaluation failed")
        print(json.dumps({"scope": "synthetic-local-mirror", "backend": args.backend,
            "run_id": run_id, "result_sha256": observation["evidence"]["cas_writeback"]["result_sha256"],
            "inspect_passed": True, "span_count": result["span_count"],
            "status": "verified_for_fixture_only"}, sort_keys=True))
if __name__ == "__main__":
    main()
