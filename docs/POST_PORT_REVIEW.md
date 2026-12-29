# Worker Bridge reliability and security review

**Scope.** Separate follow-up work on `codex/linux-support`. The Linux port and its CI end at `4b03ae1`. This note assesses the earlier repository review against that revision. The sections below record the original observations and proposed order. Keep follow-up commits separate from the port so they can be reviewed or reverted independently.

## Status

Phases 1 to 3 are implemented for Linux in follow-up work separate from the port. Linux coverage includes trusted Python test evidence with import origin checks and runner counts and verifier binding. Linux coverage also includes atomic privacy patches with monotonic MCP rules and local policy commands and optional Ed25519 pinning and signed approvals and the open-session isolation floor. Linux coverage also includes locked recovery status and journaled owner transfer and archive-restart for head drift and damaged-state reporting.

Windows runtime checks remain deferred. Windows executable resolution and validation remain deferred as a separate code-review item. Existing Windows registration refresh needs runtime testing under that deferred item.

The table below preserves the reproduced observations at the port revision.

## Follow-up phases 4 to 7 status

Phases 4 to 7 are implemented in this branch as separate post-port follow-up. The port revision history below is unchanged. Windows runtime validation remains deferred.

- **Phase 4, isolation practicality.** A dependency image example lives under `examples/isolation/`. It derives from the prepared isolation image, uses a hash-pinned wheel staged before an offline build, and keeps the nonroot guest contract. See [ISOLATION](ISOLATION.md). The launcher preflight scans tracked blobs at HEAD or a selected commit. Findings contain a repository-relative path, kind, and line number. Secret values are never printed. Exit 0 means clean, exit 1 means findings, and exit 2 means incomplete coverage or failure. Coverage is bounded by file count, file size, total size, and finding count. Symlinks and submodules are skipped without following. Worktree files are never opened. A clean result is heuristic only. Broker chat payloads now pass a field allowlist. Nested content must be supported text, and only function tools are forwarded. Shape validation does not make submitted text trusted. Submitted text necessarily reaches the model. Provider fetching of an external URL remains plausible. It was not demonstrated here.
- **Phase 5, responsiveness.** Blocking dispatch work runs in threads away from the supervision event loop. Project dispatch stays serialized through an async gate. Cancellation is remembered until started thread work finishes. Failed launch cleanup uses the same drained path. Revision checks and policy revalidation remain in the dispatch sequence.
- **Phase 6, overhead and retention.** Routine group waits default to compact rows with progress capped at 160 characters. Per-wait cost deltas sit beside cumulative accounting, per supervising chat. A cancelled wait does not advance the delta baseline. Explicit waits are bounded at 120 seconds, with a 20-second default. Detailed output stays available on demand. Tool caches live outside candidate checkouts, on per-container tmpfs for isolated guests. Cleanup is preview-first for closed, clean, bridge-owned worktrees. Apply needs an exact preview digest or exact preview ids under lock. Unpromoted commits block eligibility, and accounting records are retained. The paired benchmark was NOT run. See [PAIRED_BENCHMARK](PAIRED_BENCHMARK.md). Running it remains high-priority outstanding work.
- **Phase 7, progress reporting extraction.** Progress helpers now live in `worker_bridge/reporting.py`. Token accounting and prompt diagnostics live in `worker_bridge/telemetry.py`. Further modularization stays LOW priority. It has no rush while the runtime contract keeps moving.

## Reproduced on Linux with Python 3.11

These were local checks in disposable repositories. They did not require OpenRouter, Windows stubs or the user's project. The tests exercised individual bridge paths, including the native verifier and project policy tools. They did not simulate a power failure or a full client session.

| Observation | Evidence | Required regression test |
| --- | --- | --- |
| Wrong source verified | With an editable install pointing to the original project, a test expecting 1 passed after the supervisor checkout changed the value to 2. The module path was in the original checkout. Prioritizing the supervisor checkout's source directory made the same test fail. | For both worker and integration verification, break a dependency in the candidate while leaving the original green. Assert the failure and imported path. |
| Empty suite passed | `fixture.verify_command` returned `passed=True` for `python -m unittest` reporting zero tests. | Empty discovery cannot satisfy a test check. A successful standalone assertion script must still work. |
| Privacy silently reset | Calling `server.worker_privacy` with just an allowed route changed strict ZDR to standard and removed confirmation and fingerprint. `privacy.merge_policy` protects per-worker restrictions, but project saves normalize a replacement object. | Preserve omitted fields, distinguish explicit null, and reject unauthorized relaxations without changing the stored policy. |
| Lost chat blocked work | A second chat could not start a supervisor after the original tool call released its lock. The persisted owner still held the session. | Refuse takeover during active work. After authorized recovery preserve candidates, pending changes, charges and history, and prevent the old session from writing. |
| Direct commit left stale state | After a direct commit, supervisor start returned the old recorded HEAD. The worker dispatch path checks for this mismatch and refuses it. | Detect drift before dispatch, preserve both revisions and never silently mark outside commits verified. |
| Empty state blocked startup | A single empty worker status file raised `JSONDecodeError` during a supervisor claim. | Report the specific record and preserve it. Keep diagnostics available and block unsafe writes until ownership and accounting are known. |

## Proposed implementation order

1. **Make acceptance meaningful.** Keep candidate hashes and atomic branch updates. Add a Python verification option that resolves project import roots relative to each checkout and verifies the origin of the package under test in the test process. Cover flat, src, namespace and multi-package layouts, and make ambiguous cases explicit. Avoid inheriting the user's global Python path. Use runner-specific test counts, including separate skipped and unrun outcomes. Record the verifier configuration, source origin and execution image with the evidence and invalidate stale evidence on changes. Exercise the same rules for worker and supervisor checks, including Docker. An import check cannot establish the honesty of arbitrary test code.

2. **Protect host and policy boundaries.** In the installed path, `register.py` starts in the project directory and host Git and Docker calls use bare names. Resolve trusted absolute tool paths on each machine, exclude project and current-directory search entries, and start in a trusted installation directory. Test registration, replacement and tool selection on Windows and Linux. Existing registrations need a refresh. Windows executable selection is a code-review concern here, unconfirmed at runtime.

   Make project policy updates atomic patches. Allow tightening through MCP. Require a separately trusted user decision for weakening, changing trusted images, confirming an account, or promoting an exact commit. Bind approvals to the project and specific change. A model-supplied boolean or a CLI the model can invoke alone cannot prove human consent. Label worker reports and test logs as untrusted data. Preserve the existing exact-commit and destination checks.

   Carry the isolation requirement forward through the supervisor history. Currently `supervisor_verify_start` checks the pending change and current policy. After an isolated integration, even a later native worker could execute that earlier code before combined verification. Enforce isolation at dispatch, resume, verification and integration, including after restart. Test isolated then native with a native-default project. Resolve incompatible image requirements explicitly.

3. **Recover safely.** Provide a read-only status report and an explicit owner transfer under the project lock. Check active workers, verification, uncertain export and unresolved charges. Archive the prior owner and retain worktrees. For a moved HEAD, offer reviewed recovery with fresh verification or a new session preserving the original branch. Validate state on load, keep a last-known-good copy and use durable replacement where supported. Never silently skip a damaged ownership, policy or billing record.

4. **Make isolation practical.** Ship a reproducible dependency-image example using pinned packages and the same nonroot guest contract. Keep runtime networking disabled. Native execution remains trusted on both systems. A same-user process may have access to host credentials even with a filtered environment. Provide a local preflight for tracked secrets, report only locations and explain its coverage limits. Restrict broker payloads to supported fields and text by default. Check nested content before forwarding. A provider fetching an external URL is plausible, not demonstrated here. The model necessarily receives submitted text.

5. **Keep parallel work responsive.** Git calls in async paths such as `worker_start_project` can block the loop that sends five-second heartbeats. The guest watchdog expires after 30 seconds. Test a slow operation alongside a healthy worker before changing concurrency. Move blocking operations off the event loop while retaining project serialization, cancellation cleanup and revision checks. Test responsiveness and watchdog cleanup on real disconnects.

6. **Control overhead and retention.** Default routine responses to compact progress and cost deltas with detail on demand. Prefer vetted skill files when reusable and short inline guidance when smaller. Keep group waits interruptible and aligned with MCP timeouts. Put tool caches outside the candidate instead of silently ignoring entire directories. Add preview-first cleanup for closed, clean, bridge-owned checkouts and retain unpromoted commits and accounting. Extract server components incrementally after regression coverage.

## What would establish savings?

The existing SQLite experiment measures worker tokens, time and provider cost. The smaller paid trials show functionality. Neither establishes a reduction in Codex usage. Compare solo Codex and Worker Bridge on five matched tasks with fresh sessions, identical revisions and independent acceptance checks. Use existing telemetry where available. Count supervisor input, cached input, output, corrections, failures, elapsed time through acceptance and external spend separately. Keep missing counters explicit. Report quality and completion alongside cost. Exclude native subagents. Start with a single paired pilot before spending more.

## Compatibility and licensing

Windows and Linux CI already exist in this branch. Test desktop, CLI and IDE clients individually for thread identity and lifecycle behavior. Synthetic MCP calls supply their own thread ID. No macOS work is proposed. Standard MIT would permit redistribution without the current exclusions if the rights holder chooses to relicense. That decision is separate from portability, security and installation.
