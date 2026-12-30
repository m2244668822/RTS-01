# RTS-01 Public Integration Contract

## Objective

Verify a bounded, auditable path from task planning to remote result readback without exposing private execution data.

## Required stages

1. Queue contract is durable.
2. Runner claims only a compatible task.
3. Runtime capabilities are reported under the actual executor identity.
4. Authentication class is reported without secret material.
5. Bounded execution uses a fixed test profile.
6. Tool calls stay inside the declared read-only or bounded-write boundary.
7. Result writeback uses content-addressed storage and a revision check.
8. Remote readback confirms the same correlation identifier.

## Anti-cheating rules

```text
task visible != runnable
runnable != claimed
claimed != executed
executed != verified
historical PASS != current PASS
```

## Credential handling

The executor may use an approved authentication mechanism, but evidence must contain only:

- authentication class;
- exit status;
- readiness result;
- non-secret error code;
- correlation and run identifiers.

It must never contain a secret value, a copyable token, or an unredacted authorization header.

## Acceptance

The contract is verified only when all required stages have evidence from the same bounded run. A partial stage remains partial; it is not promoted by inference.

## Public synthetic implementation

`src/rts01_contract.py` is a dependency-free reference runner. It uses a local SQLite queue and a local remote mirror to demonstrate the contract without contacting GitHub or an external model. The operation allowlist contains only `fixture.transform`. Arbitrary shell commands are not accepted.

Each invocation creates a new task, run and trace. A shared synthetic correlation identifier groups these runs. The queue records the claim and only marks the task verified after successful readback. Failed validation or readback records a failed task when the queue remains writable.

Result bytes are stored by SHA-256. A separate SQLite index publishes the current revision with compare-and-swap semantics. An identical retry of the immediately preceding revision is idempotent. A stale or conflicting update is rejected. A rejected update may leave an unreferenced content blob, which does not become the published revision.

Readback checks the index revision, run and correlation identifiers, content digest and exact result bytes. The result's `validated` status describes local output validation. The queue's `verified` status is recorded after readback succeeds.

The tests cover repeated runs, competing claims and publications, incompatible tasks, stale revisions, missing or changed readback content, validation failure and CLI output. The in-process fixture does not use leases, authentication, MCP calls or a real remote service. The separate [local process Runner](local-runner-and-audit.md) adds renewable leases, recovery and an independent evidence reader.

### Execution events

New tasks record ordered events in the queue database. The successful sequence is shown below.

```text
task_queued → task_claimed → execution_started → execution_completed
→ validation_passed → publication_succeeded → readback_succeeded → task_verified
```

Each event contains the task, run and trace identifiers, an increasing event ID, a UTC timestamp, a phase and a fixed reason code. Publication and readback events also identify the result digest and revision. Queue state changes and their corresponding events are committed together. The runner records a `task_failed` event with the phase and a bounded code when it can persist the failure. Raw exception messages are excluded.

The diagnostic tool checks event order, identity, terminal state and publication references against the current stored artifacts. A missing start event means no start was recorded. An interrupted process or failed event write can leave incomplete evidence. Older tasks are not backfilled with invented events. Event IDs define ordering because the system clock can change.

The local event log is mutable database evidence. It is not a tamper-proof audit log or an independent attestation of process execution. If the queue becomes unavailable, a failure event may also be unavailable.

