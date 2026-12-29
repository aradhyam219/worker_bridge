# Changelog

## 1.2.5 (unreleased)

### Platform and upgrade support

- Add Linux x64 installation, process-tree cleanup, local locking and environment-based OpenRouter credentials. See [Linux requirements](docs/SETUP.md#linux-x64).
- Resolve trusted Windows Git and Docker executables outside project and working directories. Keep Docker BuildKit state writable during builds.
- Refresh recognized MCP registrations without losing the enabled flag when startup slot forwarding changes.
- Preserve existing v1.1.0 project policy fields. Review [rollback compatibility](docs/SETUP.md#rollback-compatibility) before saving model consent or blocks.
- Check standalone pilot charges as well as project ledgers before replacing or removing a Windows credential.

### Optional OpenCode Zen free tier

- Enable individual free models through [local project policy](docs/SETUP.md#optional-zen-free-tier). The default denies Zen. Strict ZDR and explicit model blocks take precedence over consent.
- Check anonymous chat eligibility and listed prices before inference. Preserve the broker’s request limits and independent verification. See [availability and data retention](README.md#free-inference-through-opencode-zen). Windows trials did not confirm a live completion.
- Distinguish explicit zero prices from catalog defaults in Zen receipts and worker totals. Record the returned model on validated completions.

### Recovery automation

- Restore replay protection after a bridge crash with unresolved charges. Complete interrupted supervisor ownership changes without duplicating history.

- Block further OpenRouter or Zen requests from the same gateway after an ambiguous interruption. Preserve known generation IDs for billing reconciliation and require supervisor review before continuing the worker.
- Allow one proven pre-prompt process exit or unexpected default model to share a single setup retry. Preserve interrupted work for review after prompt dispatch. Reconnect once on temporary DNS failure or refused TCP connection before sending an OpenRouter request.
- Retry transient Docker verifier setup failures before check execution. Reclaim abandoned verification volumes on subsequent checks in the same project when host locks, labels and Docker usage agree. Protect active markers across processes and rotate bounded scans past busy volumes. Stop a stranded Docker CLI child after a failed container cleanup. Keep persistent workspaces and profiles.
- Add opt-in startup scheduling and automatic verification for clean integrations on advanced revisions. Reviewed commits remain explicit.

### Operational reliability and supervision

- Check overlapping edit scopes with `worker_check_scope`. Dispatch also warns about overlaps. The supervisor still resolves conflicting changes.
- Retry OpenCode setup once if it selects the unexpected `opencode/big-pickle` default before a project prompt and the charge ledger stays settled. Preserve the requested session and model. Never replay a prompt on that basis.
- Wait for Docker guest readiness and retry transient volume release failures within bounded deadlines. Respect provider cooldowns and retry eligible catalog reads.
- Return compact recovery guidance. Supervisors own documentation and review simplification after verifying behavior. CI exercises the dependency image and tests cover broker tool continuations.

### Verification, isolation and maintenance

- Check Python test counts and import origins for clustered module flags and Windows launcher commands. Rebuild isolated images for verifier label 3 and review the new image ID before updating a pin.

- Add a reproducible dependency image example. See the [isolation dependency image example](docs/ISOLATION.md).
- Add an opt-in tracked-secret preflight. Findings report locations only.
- Restrict broker chat payloads to supported fields. Message content must be text.
- Move blocking dispatch work off the supervision event loop. Cancellation is remembered until started thread work finishes. Dispatch mutations stay serialized per process.
- Report compact wait progress with per-wait cost deltas. Detailed wait output remains available on demand.
- Place tool caches outside candidate checkouts. Isolated caches use per-container tmpfs.
- Add preview-first cleanup for closed clean bridge-owned worktrees. Apply requires an exact preview digest or exact preview ids.
- Extract progress reporting helpers into `worker_bridge/reporting.py`. Token accounting remains in `worker_bridge/telemetry.py`.
- Define a paired benchmark pilot. See the [paired benchmark pilot](docs/PAIRED_BENCHMARK.md). The pilot is deferred to optimization work.

## 1.1.0

- Add a living [experimentation and technical debt backlog](docs/EXPERIMENTATION_AND_TECH_DEBT.md), including the v1.0.5 optimization baseline and open engineering questions.
- Add compact actionable group waits, bounded review leases, and lifecycle timestamps.
- Add frozen portable skill-file snapshots, prompt diagnostics, worker token accounting and local Codex usage reporting.
- Enforce deny-data-collection routing and configurable strict ZDR policy.
- Add opt-in Linux Docker execution with independent Git clones, a scoped stream relay, isolated verification and controlled environment release.
- Prevent or remove recognized generated Python test artifacts while preserving candidate scope validation.
- Add normalized `isolated_resources` to `worker_execution` and `worker_start_project` (`cpu` 0.05–16, default 2; `memory_mb` 128–16384, default 2048; `tmpfs_mb` 16–4096, default 512). These bound each sandbox only; they do not impose a fixed worker count, concurrency or spend cap.
- Bound candidate archive depth, path and count, and relay request bytes and concurrency; run heavy archive and mirror work asynchronously off the supervision event loop.
- Preserve the prompt outcome while `export_pending`, block candidate acceptance until export succeeds, and allow export to be retried.
- Require explicit `discard_unexported` plus `discard_reason` on `worker_release_environment` for failed/cancelled workers, and an explicit discard option on `supervisor_close`; unexported candidates are never silently discarded.
- Signal failed relay streams explicitly and bound response backpressure.
- Establish aggressive OpenRouter delegation with native Codex subagents disabled while Worker Bridge is active.

Verification: 63 discovered unit tests (one conditional filesystem skip), seven privacy and skill tests, native MCP and crash recovery, isolated Docker and MCP lifecycle, portable installation, and two final paid Vertex smoke tests. Larger workload comparisons remain in the experimentation backlog.

## 1.0.5

- Prefer Muse Ember 1.1 through Google Vertex after the supervised route comparisons.
- Guide workers to reuse retained context, avoid redundant reads and unavailable commands, and optimize total token use through independent acceptance.
- Redesign the README with a workflow diagram, feature overview, onboarding instructions and collapsible developer documentation.

## 1.0.4

- Prefer Muse Ember 1.1 through Meta for new worker assignments after the supervised comparison against DeepSeek Flash 1214.

## 1.0.3

- Make the installed operating protocol available through MCP, allowing supervision when local shell access is unavailable.
- Include concrete GitHub marketplace installation and skill invocation instructions.

## 1.0.2

- Adopt the published MIT + NO CLAUDE License (MITNC-1.0), replacing the interim custom terms.

## 1.0.1

- Publish the Worker Bridge Source-Available License with Anthropic and Claude use restrictions.

## 1.0.0 (initial portable release)

- Package Worker Bridge as a Windows Python engine and a Codex plugin with a setup skill and complete operating protocol.
- Install isolated, pinned release environments with persistent local project data, diagnostics, update selection and rollback.
- Generate project-scoped MCP registration and refresh recognized previous registrations while preserving unrelated configuration.
- Configure and migrate credentials through Windows Credential Manager, and associate newly recorded generations with their credential fingerprint for reconciliation.
- Include local scripted installation and supervision verification with no model charges.

The initial supported host is Windows x64 with Python 3.11. Verify new hosts, accounts and organization policies during onboarding.
