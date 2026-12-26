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

The following items came up in the external review of v1.0.5. They remain open
for architectural discussion and validation. This list does not authorize
implementation, installation or changes to provider settings.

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
