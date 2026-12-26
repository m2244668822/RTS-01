"""Run the bounded synthetic integration against one selected backend."""
import argparse
import asyncio
import json
import os
import re
import uuid
from pathlib import Path
from .store import Store, owner_for

def main():
    os.environ["LANGSMITH_TRACING"] = "false"
    os.environ["LANGCHAIN_TRACING_V2"] = "false"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", required=True, choices=("dbos", "temporal"))
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--temporal-address", default="127.0.0.1:7233")
    args = parser.parse_args()
    run_id = args.run_id or uuid.uuid4().hex
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", run_id):
        parser.error("invalid run ID")
    root = args.root.resolve()
    if args.backend == "dbos":
        from .dbos_backend import run
        receipt = run(root, run_id)
    else:
        from .temporal_backend import run
        receipt = asyncio.run(run(root, run_id, args.temporal_address))
    # Re-read durable state even if a backend returned a cached result.
    observed = Store(root).verify(run_id, owner_for(run_id))
    if any(receipt.get(k) != v for k, v in observed.items()):
        raise SystemExit("BLOCKED: receipt differs from durable readback")
    from .inspect_gate import evaluate
    if not evaluate(observed, root / "inspect-logs"):
        raise SystemExit("BLOCKED: independent evaluation failed")
    from importlib.metadata import version
    Store(root).complete(run_id, owner_for(run_id), {
        "scorer": "inspect-ai.fixture.v1", "version": version("inspect-ai"),
        "sha256": observed["sha256"], "passed": True})
    print(json.dumps({**observed, "backend": args.backend, "inspect_passed": True,
                      "local_spans": receipt.get("local_spans", 0)}, sort_keys=True))

if __name__ == "__main__":
    main()
