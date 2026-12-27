# Changelog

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
