# Local process Runner and independent audit

The process Runner executes one fixed fixture operation in the process that
invokes `src.rts01_runner run`. It uses the existing queue, event chain and
local result mirror. Each task has one renewable lease with a private fencing
token and a random owner identifier. The token is never included in CLI
output, events or audit receipts.

This is a local process integration. It does not connect to a deployed
unattended service, authenticate an external identity or run arbitrary commands.
Use a local filesystem. The indexed publication and its queue event require
SQLite DELETE journals and durable synchronization on both databases.

## Run and audit

The following PowerShell commands create a task, run it and audit the stored
evidence from a separate process.

```powershell
$work = ".rts01-synthetic-run"
$task = python -m src.rts01_runner enqueue --workdir $work | ConvertFrom-Json
python -m src.rts01_runner run --workdir $work --task-id $task.task_id
$audit = python -m src.rts01_audit --workdir $work --task-id $task.task_id | ConvertFrom-Json
$audit
```

Check the exit code after each command in automation. The auditor returns
`PASS` for a consistent terminal snapshot, including a properly recorded
failed task. Inspect `task_status` and `failure` to determine the outcome.
Queued or active tasks return `PARTIAL`. Inconsistent evidence returns `FAIL`.

The worker can also select compatible queued tasks without a task ID.

```powershell
python -m src.rts01_runner worker --workdir $work --max-tasks 10 --idle-timeout 5
```

The worker stops after the task limit or the idle timeout. An `idle` response
means no task was processed. Expired tasks require explicit recovery.

The auditor reads the databases and result files independently of the Runner
and diagnostic code. It verifies event order and identity, lease state,
publication references, result contents and recovery links. The receipt digest
can be pinned in a separately controlled record and checked later.

```powershell
python -m src.rts01_audit --workdir $work --task-id $task.task_id --expected-sha256 $audit.receipt_sha256
```

Only pin a receipt after reviewing a terminal audit. The digest detects changes
relative to that pinned snapshot. The local database and both programs share
the same trust domain. A digest kept beside the database does not provide
independent protection against a writer who can change both.

## Exercise interruption recovery

Create a new task and start a deliberately delayed fixture run.

```powershell
$task = python -m src.rts01_runner enqueue --workdir $work | ConvertFrom-Json
python -m src.rts01_runner run --workdir $work --task-id $task.task_id --lease-seconds 3 --step-delay 30
```

Interrupt the running process with Ctrl+C. After the lease expires, recover
the task and run its linked successor.

```powershell
$recovery = python -m src.rts01_runner recover --workdir $work --task-id $task.task_id | ConvertFrom-Json
python -m src.rts01_audit --workdir $work --task-id $task.task_id
python -m src.rts01_runner run --workdir $work --task-id $recovery.successor_task_id
python -m src.rts01_audit --workdir $work --task-id $recovery.successor_task_id
```

Recovery rejects a live lease. Repeating recovery returns the same successor.
The original task remains failed with a `LEASE_EXPIRED` event. The successor
has its own task, run and trace identifiers. Recovery never silently requeues
the original attempt.

## Lease and evidence boundaries

The Runner renews its lease while working. State changes check the owner,
fencing token and expiry under a queue transaction. Publication checks the
lease and commits the indexed revision with its event across the two local
SQLite databases. Immutable content blobs may remain unreferenced after an
interruption. An indexed publication without its event is reported by the
auditor and is never used as a successor's result.

Lease expiry uses the local wall clock. Clock changes can affect expiry.
The fencing token coordinates cooperating local processes and provides no
external authentication. Event records are runner-reported and locally
mutable. Production deployment needs an independently controlled identity,
storage and audit retention policy.

The regression suite starts real subprocesses, interrupts one after its
heartbeat renews, waits for expiry and verifies the linked recovery. It also
checks competing claims, stale-owner rejection, publication rollback and
receipt pinning.
