# Experimentation and technical debt

Living engineering backlog for Worker Bridge. Update this document when an experiment
produces evidence or a technical limitation is resolved. Record shipped changes in
the [changelog](../CHANGELOG.md). The [operating protocol](../worker_bridge/protocol.md)
remains the authority for current behavior.

## Optimization baseline (v1.0.5)

The supervised SQLite inventory benchmark used Muse Ember 1.1 at High reasoning
on Meta and Google Vertex. Each worker implemented reservations, idempotency and
lifecycle transitions, then expiration in the same saved session. A second round
added explicit context reuse, targeted reads and permitted-command guidance.
All four final candidates passed 17 regression tests and 20 additional concurrent
lifecycle checks per candidate.

| Metric | Meta baseline | Meta revised | Vertex baseline | Vertex revised |
| --- | ---: | ---: | ---: | ---: |
| Input tokens | 486,332 | 328,353 | 573,240 | 353,750 |
| Uncached input tokens | 29,172 | 20,521 | 36,720 | 25,450 |
| Cache hit rate | 94.00% | 93.75% | 93.59% | 92.81% |
| Output tokens | 11,472 | 9,940 | 11,112 | 9,328 |
| Worker execution time | 79.31s | 63.19s | 55.14s | 45.84s |
| OpenRouter cost | $0.006972 | $0.005531 | $0.007533 | $0.005703 |

The guidance reduced observed cost by 20.7% on Meta and 24.3% on Vertex.
All 102 inference charges were reconciled, totaling $0.025738. This is a small
sample, with stochastic model behavior and potentially warm provider caches during
the second round. The results support the protocol change shipped in v1.0.5.
Absolute token use and cost through acceptance are the optimization targets.

## Further experiments

| Experiment | Question to answer | Evidence required |
| --- | --- | --- |
| Stable prompt prefixes | Can consistent ordering of system instructions, skills and tool definitions improve cache reuse? | Compare prefix stability, uncached tokens, costs and acceptance against the existing prompt assembly. |
| Cache diagnostics | Can we explain misses from prompt growth, changed prefixes, new sessions or provider behavior? | Per-request input, cached and uncached tokens, output, cost, route and safe prefix fingerprints or lengths without recording additional raw prompts. Identify missing telemetry. |
| Saved worker reuse | When does continuing a session beat starting a fresh worker with a concise handoff? | Compare related assignments, corrections, elapsed time, costs, retained context and acceptance quality. Preserve scope and settings boundaries. |
| Context compaction | At what point does summarizing old context pay for its own cost and cache invalidation? | Compare long sessions with equivalent tasks and checks. Measure summary overhead, context loss, rework, cost and time through acceptance. |
| Representative coding workload | Do the observed gains transfer to larger projects? | Multi-file implementation, unfamiliar bug investigation, API compatibility and multi-stage tasks with corrections. Use frozen acceptance criteria and independently review candidates. |
| Provider evaluation | Do route advantages persist across workload sizes and time? | Repeat controlled comparisons with the same model, effort and base revision. Separate provider throughput from complete worker execution and account for cold and warm caches. |

Retain stable provider routing for related work where appropriate. Avoid extra
inference solely to keep caches warm. Use the results to guide dynamic worker
counts, reasoning levels and session reuse. No new fixed concurrency or spending
caps are proposed.

## Technical debt and issues for discussion

### Implementation evidence

The new execution path passed synthetic real-OpenCode checks for isolation, relay,
candidate export, independent verification and cancellation, plus the normal MCP
start, correction, acceptance, integration, commit and release path. A small paid
Muse Ember 1.1 High / Vertex trial used identical log-filter fixtures. Native
execution took 14.67 seconds through worker and independent verification, costing
$0.001687; isolated execution took 13.76 seconds and $0.001184. Both passed. This is
one pair of runs in an already running Docker engine; model variability dominates
the observed difference. Repeated cold/warm startup, resource usage and larger
repository benchmarks remain pending.

Compact waits, review leases, scoped skill files, privacy routing, known artifact
handling and token diagnostics have been implemented. Codex parent/child telemetry
overlap remains unverified. Broader real-project comparisons, compaction
experiments, additional isolated environment types, Git-sensitive isolated
verifiers and support for currently rejected repository layouts remain open.

### Low-priority technical debt

- **Runtime modularization.** Keep OpenCode as the established runtime. Revisit a
  modular executor interface when a credible alternative demonstrates meaningful
  gains in speed, cost, reliability or worker capabilities. Mold the interface
  around verified requirements and preserve existing delegation behavior.

### Checkpoint before release

The independent Ember review identified five issues to address before promoting
the new isolated backend beyond experimentation. All five are now marked
**implemented and verified in the release candidate**:

1. A rejected guest export can prevent releasing its environment or closing
   supervisor ownership. Provide explicit discard/recovery with evidence.
   _Implemented:_ explicit
   `discard_unexported` + `discard_reason` on `worker_release_environment` for
   failed/cancelled workers and an explicit `supervisor_close` discard option;
   unexported candidates are never silently discarded.
2. A transient export failure can lose the completed prompt's reviewable status.
   Preserve the completion outcome and require a successful export before acceptance.
   _Implemented:_ the prompt outcome is
   preserved while `export_pending`, acceptance is blocked until export
   succeeds, and export can be retried.
3. Introduce task-sized container CPU, memory and temporary filesystem bounds.
   _Implemented:_ normalized
   `isolated_resources` (`cpu` 0.05–16, default 2; `memory_mb` 128–16384,
   default 2048; `tmpfs_mb` 16–4096, default 512) on `worker_execution` and
   `worker_start_project`. These are sandbox bounds, not a worker-count,
   concurrency or spend cap.
4. Bound directory count, depth and path length; move heavy archive and mirror
   operations off the supervision event loop.
   _Implemented:_ archive depth/path/count
   are bounded and archive/mirror work runs asynchronously.
5. Pass the effective broker request-byte allowance to the isolated relay and
   bound concurrent relay work.
   _Implemented:_ relay request bytes and
   concurrency are bounded.

The final release candidate passed 63 discovered unit tests (one conditional
filesystem skip), seven privacy and skill tests, native MCP project and recovery
checks, Docker backend and isolated MCP lifecycle checks, and a disposable
installation/registration. A second paid Ember 1.1 High / Vertex fixture pair
passed independent verification: native 18.22 seconds (These were review findings, not all reproduced failures. The existing synthetic
native and isolated suites and small live route comparison recorded above are
prior evidence only. Keep the installed v1.0.5 release active until the final
combined verification of the hardening changes passes; broader benchmark and
containment limitations below remain outstanding..001848), isolated
15.77 seconds (These were review findings, not all reproduced failures. The existing synthetic
native and isolated suites and small live route comparison recorded above are
prior evidence only. Keep the installed v1.0.5 release active until the final
combined verification of the hardening changes passes; broader benchmark and
containment limitations below remain outstanding..001351). Both workers were accepted and closed. These are small,
warm-engine smoke tests; broader cost, resource and containment comparisons below
remain outstanding.

The following items came up in the external review of v1.0.5. The following table preserves the v1.0.5 review baseline. The implementation
evidence above records progress; remaining limitations stay in the backlog.

| Area | Current limitation | Candidate direction |
| --- | --- | --- |
| Execution containment | Workers and independent checks execute under the Windows user's authority. Git worktrees and command allowlists cannot contain arbitrary code executed by a permitted test. Worktrees also share Git refs. | Evaluate isolated clones and OS-level containment (restricted identity, containers or VM), with the broker, credentials and authoritative Git repository outside the worker boundary. |
| Supervision lease | Active workers or verifiers may time out after 60 seconds without a lease renewal, including during extended review of other workers. | Assess group-wide activity renewal and reliable supervisor lifecycle detection while preserving cancellation and bounded orphan recovery. |
| Generated artifacts | Ignored files such as Python bytecode can block candidate acceptance. | Evaluate explicit handling for known disposable artifacts while preserving scope checks, candidate integrity and review of unexpected changes. |
| Provider retention | The broker pins provider routes but does not set explicit data collection or ZDR restrictions. Account policies may apply independently. | Investigate per-project privacy policies, endpoint capability checks and fail-closed routing. Verify current eligibility and implications for cost, caching and availability. |

Containment should be evaluated against actual attempts to access host credentials
and unrelated files, mutate authoritative refs, bypass the broker, access the
network, and survive cancellation, using synthetic secrets and disposable repositories.
Include independent verification in the containment design. Compare startup time,
memory, disk usage, test execution and time to acceptance with native execution.
The findings and design choices require a separate discussion before implementation.

## Post-port follow-up priorities

Source material sits in `docs/POST_PORT_REVIEW.md` under proposed order items 4 to 6 and the savings method and the closing modularization note from item 6. Phases 4, 5 and 6 carry **HIGH priority**. Phase 7 carries **LOW priority**. Earlier backlog entries on this page remain unchanged.

| Phase | Priority | Work |
| --- | --- | --- |
| 4. Make isolation practical | HIGH | Ship a reproducible dependency-image example with pinned packages and the same nonroot guest contract and disabled runtime networking. Native execution remains trusted on both systems and a same-user process may reach host credentials despite a filtered environment. Add a local tracked-secret preflight with location-only reporting and stated coverage limits. Restrict broker payloads to supported fields and text by default and inspect nested content before forwarding. Provider fetching of an external URL remains plausible and undemonstrated. Submitted text necessarily reaches the model. |
| 5. Keep parallel work responsive | HIGH | Test a slow operation beside a healthy worker before changing concurrency. Git calls in async paths such as `worker_start_project` can block heartbeat delivery and the guest watchdog expires after 30 seconds. Move blocking work off the event loop with project serialization and cancellation cleanup and revision checks retained. Test responsiveness and watchdog cleanup on real disconnects. |
| 6. Control overhead, retention, chores and benchmarking | HIGH | Default routine responses to compact progress and cost deltas with detail on demand. Prefer vetted skill files for reusable guidance and short inline guidance for smaller needs. Keep group waits interruptible and aligned with MCP timeouts. Place tool caches outside the candidate and handle whole directories explicitly. Add preview-first cleanup for closed and clean and bridge-owned checkouts with unpromoted commits and accounting retained. Run benchmarking later with solo Codex and Worker Bridge on five matched tasks with fresh sessions and identical revisions and independent acceptance. Count supervisor input and cached input and output and corrections and failures and elapsed time through acceptance and external spend separately. Keep missing counters explicit and report quality and completion beside cost. Start with a single paired pilot. |
| 7. Modularization and docs | LOW | Extract `server.py` components incrementally after regression coverage and update docs and release notes with each extraction. Modularization has no rush while the runtime contract keeps moving. |

## Cross-platform validation debt

Whenever a change leaves a platform or runtime unverified, add an item under that target. Track each target independently. Check off an item only after recording the evidence for that target.

Use this format for new entries.

- [ ] **Platform / runtime** — Describe the gap and expected outcome. Record the OS build, runtime version, commit, command and result when tested.

### Windows

#### Outstanding implementation

- [ ] Resolve Git and Docker to trusted absolute paths. Exclude the project tree, current directory and relative PATH entries.

#### Pending validation for phases 1–3

- [ ] Complete a clean install and run the installed smoke test.
- [ ] Refresh existing MCP registrations and confirm the server starts in the trusted installation directory.
- [ ] With an editable install pointing elsewhere, confirm both worker and supervisor test the candidate checkout. Reject empty and all-skipped suites.
- [ ] Confirm partial policy updates preserve omitted fields. In protected mode, reject unsigned relaxations and approvals for a different change.
- [ ] With Docker Desktop, restart the supervisor and confirm the session retains its pinned image and rejects native fallback.
- [ ] Confirm cancellation and disconnect both stop the worker process tree.
- [ ] Transfer ownership and confirm only the new owner can resume work. Preserve pending changes and charges.
- [ ] Move HEAD externally and confirm the supervisor reports drift before dispatch.
- [ ] Exercise NTFS file locking and interrupted writes. Confirm competing writers cannot overwrite state and the last valid backup survives.
- [ ] In a disposable project, corrupt a state record. Confirm recovery reports the damage and preserves billing history.

## Experiment reporting

- Record model, provider, effective reasoning effort, base revision, assignments,
  verification criteria and whether sessions or provider caches were reused.
- Report wall time through acceptance, worker generation throughput, supervisor
  effort, corrections, failed tool calls, and per-request token and cost accounting.
- Review actual changes, run independent checks, and reconcile generation charges.
  Distinguish measured outcomes from estimates, and flag missing telemetry.
- Keep temporary worktrees, credentials, raw session history and private project
  details out of shared experiment reports.
- Promote an optimization to the protocol or engine only after evidence supports
  its benefit and any correctness tradeoffs are understood. Document the change
  in the changelog for the applicable release.
