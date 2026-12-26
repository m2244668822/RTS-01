# RTS-01 durable integration candidate

The bounded synthetic path records task admission, capability and authentication-class
checks, claim ownership, execution, publication and readback. It uses one selected backend per run. DBOS uses a
local SQLite system database. Temporal uses a loopback development server.
LangGraph checkpoints each node in a separate SQLite database. OpenTelemetry
collects local spans. Inspect AI independently rereads the ledger and local
mirror before scoring the receipt. Completion records the scorer version and
result hash in the ledger after a passing evaluation.

## Run locally

Use Python 3.13 in an isolated virtual environment. Install the hashed lock
with `python -m pip install --require-hashes -r integration/requirements.lock`.
Run `python -m pip check` and `python -m unittest discover -s tests -v`.

Run `python -m integration.run --backend dbos --root .rts01-check/state --run-id example-1`.
For Temporal, start a local development server on 127.0.0.1:7233, then run
`python -m integration.run --backend temporal --root .rts01-check/temporal --run-id example-2`.
Use separate state roots and workflow IDs for independent runs. A repeated ID
reuses the recorded result. Keep the root across restarts.

Run `python -m unittest integration.acceptance -v` for real backend tests.
The Temporal test downloads the pinned Temporal CLI through the SDK and
starts a loopback server with a temporary persistent database. It kills only
its own fixture subprocess at a test barrier, restarts it, and checks that
completed graph nodes were not repeated. It also submits duplicate runs concurrently, using one DBOS executor and
multiple Temporal workers. The dependency-free ledger tests cover competing claims,
repeated publication, and missing or corrupted mirror data. The runtime
acceptance suite also checks that both backends reject a corrupted cached receipt
and that Inspect AI rejects forged fields and missing or corrupted evidence.

## Boundaries

The mirror is a second local SQLite file, not a remote service. Ownership is
a logical workflow identity, not a distributed lease. Side effects may be
retried; publication is content-addressed and checked for conflicts. DBOS
SQLite is intended for a single local executor. Temporal retries may repeat
an activity, so the ledger remains idempotent. Checkpoint databases and
workflow history must be retained together for recovery. Local traces can
cover only nodes executed in the current attempt.

See [third-party-notice-review.md](third-party-notice-review.md) for notice
findings, unresolved redistribution issues and inventory reproduction commands.
Linux CI checks the installed wheels against the committed notice inventory.
See license-review.md for the scope of the upstream license inventory and
continuation-prompt.md for a reusable handoff prompt.

The pinned upstream Git submodules provide source provenance. Runtime wheels
are resolved separately in the hashed lock and are not claimed to be built
from those exact source commits. Review licenses and notices before any
redistribution. This fixture does not cover a real remote publication,
production credentials, distributed leases, deployment, or arbitrary tasks.
Keep the pull request in draft until the full runtime checks pass.
