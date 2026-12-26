# RTS-01 integration candidate

This is an isolated, synthetic integration experiment, not production E2E. Keep the original reference contract as a baseline. The five upstream projects plus the required Temporal Python SDK are pinned as Git submodules; no upstream service is started automatically. Review the exact upstream licenses, notices, dependencies and security advisories before installing. Repository license metadata is not a full license audit.

Flow: bounded fixture request → select DBOS OR Temporal → LangGraph fixture execution and observation → OpenTelemetry local in-memory spans → independent Inspect AI deterministic scorer → final receipt. No arbitrary commands, private queue, model credentials, external model calls or production operations. The original fixture's remote mirror is local, not an external server. The durable backend currently wraps one execution step, not each original stage; recovery under interruption remains a required test. LangGraph graph state is not independently checkpointed.

## Reproduce after dependency review
Use a disposable Python 3.11+ environment. Do not install unreviewed dependencies on a production machine.
1. git submodule update --init
2. git submodule status
3. python -m unittest discover -s tests -v
4. Install reviewed compatible releases of dbos, temporalio, langgraph, opentelemetry-api, opentelemetry-sdk, inspect-ai. See requirements-candidate.txt. This list is intentionally not a resolved dependency lock; record exact resolved versions before comparing. The installed distributions are not proven to match the pinned source trees.
5. python -m integration.run --backend dbos
6. For Temporal, independently start a reviewed local dev service at 127.0.0.1:7233, then python -m integration.run --backend temporal. No remote service or credentials are accepted by the entrypoint.

The CLI uses an isolated temporary directory; logs are local and only synthetic. A successful receipt requires actual fixture readback, strict identity/content checks, a completed Inspect eval and a correct score. Trace counts alone cannot verify a task.

## Acceptance before promotion
- Baseline regression and negative evidence tests pass.
- Both backends run the same fixture and yield equivalent validated payloads.
- Missing, corrupted, mismatched or falsely reported output must fail closed.
- Kill/restart tests, duplicate workflow IDs and concurrent attempts must be measured with distinct attempts and durable storage; this candidate does not demonstrate those yet.
- Pin the runtime package lock, audit licenses/dependencies, inspect generated trace and eval logs for data minimization.
- Record environment, exact versions, expected/observed and evidence; only then consider merging. No deployment or production claim.
