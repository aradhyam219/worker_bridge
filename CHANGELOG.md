# Changelog

## 1.3.0

**Ordo Mentium**

Intelligence Coordination and Delegation Engine

- Rename the Python package and MCP server to `ordo_mentium`, the CLI and plugin to `ordo-mentium`, and the default installation directory to `OrdoMentium`.
- Use subagent terminology across the protocol, tools, result fields, skills and documentation. Update custom automation before switching clients.
- Preserve saved work, project policies, verification settings and billing history during [upgrades](docs/SETUP.md#upgrading-from-12x). Refresh project registrations and migrate Windows credentials explicitly.
- Keep supervisor checkouts first during cleanup, including when a project contains checkouts from both releases.

## 1.2.7

- Flag more test paths in project subagent results, including JavaScript and TypeScript configuration and snapshots, Go and Ruby tests, and Java, Kotlin, C# and PHP test classes. See [how the advisory works](docs/SETUP.md#checking-the-original-tests).
- Run both Docker command construction unit tests without a local Docker installation. They still check the generated arguments. Docker integration tests continue to require a real engine.

## 1.2.6

- Flag changes to common test and configuration paths in project subagent results. Reviewers can inspect the warning before verification and [check the original tests](docs/SETUP.md#checking-the-original-tests).
- Explain native Linux credential exposure, the limits of in-process test evidence and when to use isolated verification.
- Stabilize the cancellation test by separating the interrupted task from background traffic. Check the exact request count, generation ID and settled charge.

## 1.2.5

### Platform and upgrade support

- Add Linux x64 installation, process-tree cleanup, local locking and environment-based OpenRouter credentials. See [Linux requirements](docs/SETUP.md#linux-x64).
- Resolve trusted Windows Git and Docker executables outside project and working directories. Keep Docker BuildKit state writable during builds.
- Refresh recognized MCP registrations without losing the enabled flag when startup slot forwarding changes.
- Preserve existing v1.1.0 project policy fields. Review [rollback compatibility](docs/SETUP.md#rollback-compatibility) before saving model blocks.
- Check standalone pilot charges as well as project ledgers before replacing or removing a Windows credential.
- Block individual OpenRouter models through project privacy policy. Subagents cannot remove project restrictions.

### Recovery automation

- Restore replay protection after a server crash with unresolved charges. Complete interrupted supervisor ownership changes without duplicating history.

- Block further OpenRouter requests from the same gateway after an ambiguous interruption. Preserve known generation IDs for billing reconciliation and require supervisor review before continuing the subagent.
- Allow one proven pre-prompt process exit or unexpected default model to share a single setup retry. Preserve interrupted work for review after prompt dispatch. Reconnect once on temporary DNS failure or refused TCP connection before sending an OpenRouter request.
- Retry transient Docker verifier setup failures before check execution. Reclaim abandoned verification volumes on subsequent checks in the same project when host locks, labels and Docker usage agree. Protect active markers across processes and rotate bounded scans past busy volumes. Stop a stranded Docker CLI child after a failed container cleanup. Keep persistent workspaces and profiles.
- Add opt-in startup scheduling and automatic verification for clean integrations on advanced revisions. Reviewed commits remain explicit.

### Operational reliability and supervision

- Check overlapping edit scopes with `subagent_check_scope`. Dispatch also warns about overlaps. The supervisor still resolves conflicting changes.
- Retry OpenCode setup once if it selects the unexpected built-in default before a project prompt and the charge ledger stays settled. Preserve the requested session and model. Never replay a prompt on that basis.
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
- Add preview-first cleanup for closed clean Ordo Mentium-owned worktrees. Apply requires an exact preview digest or exact preview ids.
- Extract progress reporting helpers into `ordo_mentium/reporting.py`. Token accounting remains in `ordo_mentium/telemetry.py`.
- Define a paired benchmark pilot. See the [paired benchmark pilot](docs/PAIRED_BENCHMARK.md). The pilot is deferred to optimization work.

## 1.1.0

- Add compact actionable group waits, bounded review leases, and lifecycle timestamps.
- Add frozen portable skill-file snapshots, prompt diagnostics, subagent token accounting and local Codex usage reporting.
- Enforce deny-data-collection routing and configurable strict ZDR policy.
- Add opt-in Linux Docker execution with independent Git clones, a scoped stream relay, isolated verification and controlled environment release.
- Prevent or remove recognized generated Python test artifacts while preserving candidate scope validation.
- Add normalized `isolated_resources` to `subagent_execution` and `subagent_start_project` (`cpu` 0.05–16, default 2; `memory_mb` 128–16384, default 2048; `tmpfs_mb` 16–4096, default 512). These bound each sandbox only; they do not impose a fixed subagent count, concurrency or spend cap.
- Bound candidate archive depth, path and count, and relay request bytes and concurrency; run heavy archive and mirror work asynchronously off the supervision event loop.
- Preserve the prompt outcome while `export_pending`, block candidate acceptance until export succeeds, and allow export to be retried.
- Require explicit `discard_unexported` plus `discard_reason` on `subagent_release_environment` for failed/cancelled subagents, and an explicit discard option on `supervisor_close`; unexported candidates are never silently discarded.
- Signal failed relay streams explicitly and bound response backpressure.
- Establish aggressive OpenRouter delegation with native Codex subagents disabled while Ordo Mentium is active.

Verification: 63 discovered unit tests (one conditional filesystem skip), seven privacy and skill tests, native MCP and crash recovery, isolated Docker and MCP lifecycle, portable installation, and two final paid Vertex smoke tests.

## 1.0.5

- Prefer Muse Ember 1.1 through Google Vertex after the supervised route comparisons.
- Guide subagents to reuse retained context, avoid redundant reads and unavailable commands, and optimize total token use through independent acceptance.
- Redesign the README with a workflow diagram, feature overview, onboarding instructions and collapsible developer documentation.

## 1.0.4

- Prefer Muse Ember 1.1 through Meta for new subagent assignments after the supervised comparison against DeepSeek Flash 1214.

## 1.0.3

- Make the installed operating protocol available through MCP, allowing supervision when local shell access is unavailable.
- Include concrete GitHub marketplace installation and skill invocation instructions.

## 1.0.2

- Adopt the published MIT + NO CLAUDE License (MITNC-1.0), replacing the interim custom terms.

## 1.0.1

- Publish the Ordo Mentium Source-Available License with Anthropic and Claude use restrictions.

## 1.0.0 (initial portable release)

- Package Ordo Mentium as a Windows Python engine and a Codex plugin with a setup skill and complete operating protocol.
- Install isolated, pinned release environments with persistent local project data, diagnostics, update selection and rollback.
- Generate project-scoped MCP registration and refresh recognized previous registrations while preserving unrelated configuration.
- Configure and migrate credentials through Windows Credential Manager, and associate newly recorded generations with their credential fingerprint for reconciliation.
- Include local scripted installation and supervision verification with no model charges.

The initial supported host is Windows x64 with Python 3.11. Verify new hosts, accounts and organization policies during onboarding.
