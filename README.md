# Worker Bridge

**One Codex conversation. A team of coding workers. You stay in control.**

[![Platform](https://img.shields.io/badge/platform-Windows%20x64-0078D4)](docs/SETUP.md)
[![Python](https://img.shields.io/badge/Python-3.11-3776AB)](docs/SETUP.md)
[![Release](https://img.shields.io/github/v/tag/aradhyam219/worker_bridge?label=release)](https://github.com/aradhyam219/worker_bridge/tags)
[![License](https://img.shields.io/badge/license-MITNC--1.0-lightgrey)](LICENSE)

Keep working in your ordinary Codex chat. Worker Bridge lets the Codex supervisor delegate implementation and investigation to external AI workers through OpenCode and OpenRouter, conserving your Codex subscription usage for planning, judgment, review and integration. Workers can run independently or in parallel. Promotion to your branch requires your approval, and a remote push requires a separate instruction from you.

[How it works](#how-it-works) · [Getting started](#getting-started) · [What's new in v1.1.0](#whats-new-in-v110) · [Features](#what-you-get) · [Setup guide](docs/SETUP.md) · [Operating protocol](worker_bridge/protocol.md)

## How it works

```mermaid
flowchart TD
    S["You + Codex supervisor<br/>ordinary chat · planning · review"]
    B["Worker Bridge MCP<br/>assignments · status · cost"]
    P["Worker pool<br/>OpenCode workers · flexible · parallel"]
    N["Native · trusted<br/>worktree · host authority"]
    D["Isolated · opt-in<br/>Docker clone · no mounts · no direct network"]
    K["Local broker<br/>key held host-side · pinned route"]
    O["OpenRouter<br/>pinned provider route"]
    C["Exact candidate<br/>independent verification · supervisor review"]
    subgraph delivery["Approval-controlled delivery"]
        direction LR
        I["Supervisor branch<br/>integration verification"] -->|"your approval"| L["Your local branch"]
        L -->|"separate instruction"| RP["Remote push"]
    end
    S <-->|"assignments · status · cost"| B
    B --> P
    P --> N
    P --> D
    P -.->|"inference"| K
    K --> O
    N --> C
    D --> C
    C -.->|"corrections"| B
    C -->|"accepted"| delivery
    classDef control fill:#dbeafe,stroke:#3b82f6,color:#172554
    classDef bridge fill:#ffedd5,stroke:#ea580c,color:#431407
    classDef work fill:#dcfce7,stroke:#22c55e,color:#052e16
    class S,I,L,RP control
    class B,K,O bridge
    class P,N,D,C work
```

Codex remains the supervisor model for your chat. External OpenRouter workers handle delegated assignments, and the supervisor retains tasks that need its own judgment. The operating protocol prohibits native Codex subagents while Worker Bridge is active. Execution mode is selected for each assignment within the project's execution policy.

1. **Plan together.** Describe a task in your existing Codex conversation. Codex decides where delegation makes sense, chooses the worker count and reasoning effort, and sets the edit scope and verification commands.
2. **Delegate.** Workers receive focused assignments, relevant project and skill instructions, and explicit boundaries. The local broker holds the OpenRouter key and sends authenticated requests to OpenRouter, which routes them to the pinned provider.
3. **Implement.** Workers investigate, edit and test independently, in parallel when tasks are independent. Codex can follow up on the saved session, extend allowances, or cancel a worker.
4. **Review.** Codex inspects the actual changes and independently verifies the exact candidate. Passing checks serve as evidence; acceptance is a separate supervisor decision. Accepted candidates are integrated on a supervisor branch and the combined tree is verified again.
5. **Deliver on your approval.** Codex commits the reviewed result locally. Promotion to your branch requires your approval, and a remote push requires a separate instruction from you.

## Getting started

> **Requirements:** Windows x64, Python 3.11, Git, Node.js/npm, Codex and an OpenRouter API key. See the [setup manual](docs/SETUP.md) for installation, credentials, migration and troubleshooting.

### 1. Install

```powershell
codex plugin marketplace add aradhyam219/worker_bridge --ref v1.1.0
codex plugin add worker-bridge@worker-bridge
```

Invoke `$worker-bridge:setup` in Codex to guide the rest of the installation. The engine uses a versioned local environment with persistent data and rollback support.

Prefer to have Codex handle everything? Copy the [new-PC setup prompt](NEW_PC_SETUP_PROMPT.txt) into a chat. For existing installations, use the [update prompt](UPDATE_PROMPT.txt).

### 2. Activate in your project

Open your Git repository in Codex and say:

> Activate Worker Bridge.

The `worker-bridge:worker-bridge` skill helps register the project and verify the connection. Reopen the chat or client if tool discovery requires it. Connected conversations begin their replies with **Worker Bridge Active**.

### 3. Start working

Ask Codex to work on your project as usual. Before paid delegation, confirm that the relevant committed code may be sent through OpenRouter to the selected provider. Codex handles assignments, supervision and review.

## What's new in v1.1.0

- **Opt-in isolated execution:** Linux Docker workers in independent clones with bounded per-sandbox resources, fresh isolated snapshots for checks, and explicit export/discard recovery.
- **Compact supervision and accounting:** group waits return compact actionable status by default, review windows are explicitly bounded, and token/cost usage is recorded by provider generation with missing counters flagged.
- **Frozen portable skills:** relevant skill guidance travels inline or as approved `skill_files` with hashes frozen for the assignment.
- **Explicit privacy policies:** `standard` denies data collection, and `strict_zdr` requires a verified ZDR-only route with no silent substitution.

See the [changelog](CHANGELOG.md) for the full v1.1.0 release notes.

## What you get

| Feature | What it means in practice |
| --- | --- |
| Flexible parallel workers | Several workers on independent tasks, or one focused worker. The bridge imposes no fixed worker count, and saved sessions support follow-ups. |
| Supervisor-led review | Codex plans, assigns, reviews actual diffs, verifies the exact candidate, integrates accepted work, and verifies the combined tree. Your original checkout keeps your local edits and untracked files. |
| Two execution modes | Selected for each assignment within project policy: a native trusted worktree on the host, or an opt-in isolated Docker clone with no host mounts and no direct network. |
| Compact supervision | `worker_wait_group` waits up to 120 seconds and returns compact actionable status by default (`detailed=true` on demand). `worker_review_window(seconds)` grants a bounded window of up to 600 seconds, with the group renewed during review. |
| Right-sized requests | Workers start with 20 cumulative inference requests and five minutes per prompt. Request-size and output allowances derive from the chosen endpoint, can be adjusted between prompts, and can be extended per task. |
| Skill guidance | Relevant installed-skill rules travel with the assignment, inline or as approved hash-frozen `skill_files`. |
| Cost visibility | Spend recorded by provider generation, including retries and rejected candidates, with a supervisor report at each $5 milestone. Missing token counters are flagged. Codex's own local-log usage is reported separately. |
| Privacy choice | `worker_privacy(policy)` is set explicitly before paid work: `standard` (data collection denied) or verified `strict_zdr`. |
| Cancellation & recovery | Stop local worker processes, recover interrupted work, reconcile outstanding charges, and retry pending candidate exports. Unexported isolated candidates require an explicit discard decision. |

### Models and providers

The current preferred worker is **Muse Ember 1.1 via Google Vertex** (`google-vertex/global`), selected after supervised coding trials. DeepSeek V4.1 Flash 1214 and 1017 through Pearl Research FP4 are also established options.

You can request fresh model choices at any point. The supervisor weighs quality, time to acceptance, reasoning effort, token prices and cache performance. Workers keep their selected model, route and reasoning effort across follow-ups.

Privacy is set explicitly with `worker_privacy(policy)`. `standard` uses `data_collection: deny`. `strict_zdr` requires an account with ZDR only — including safety retention off and logging off — with the credential fingerprint locally bound and strict route eligibility verified; it never silently substitutes a non-strict route. The current Vertex Ember route has safety retention and is not strict.

The OpenRouter key is stored in Windows Credential Manager and held by the local broker on the host. The broker authenticates requests to OpenRouter, which routes them to the pinned provider. Native workers run with the same Windows user authority as permitted host code, so native mode is trusted execution.

## Execution modes and safety

One supervising chat owns a project's unfinished work. Workers begin from an exact committed supervisor revision; independent tasks can share that revision, while dependent tasks can start from a later supervisor commit. The supervisor can assign read-only investigations or bounded edits to repository-relative paths, with explicit verification commands as argument arrays. Protected paths and unexpected changes are checked at acceptance.

Workers start with 20 cumulative inference requests and five minutes per prompt by default. Request-size and output allowances derive from the chosen endpoint and can be adjusted between prompts. The supervisor sets and extends allowances per task as the work justifies, with no fixed worker concurrency or dollar cap imposed by the bridge. The broker honors any OpenRouter key spending limit, and the supervisor reports each $5 milestone. Execution mode is selected for each assignment within the project's execution policy, set with `worker_execution(mode, image)`.

| | Native (default) | Isolated (opt-in) |
| --- | --- | --- |
| Runs as | Permitted commands under your Windows user's authority (**trusted execution**) | Linux Docker (AMD64) from a prepared, pinned image, as a nonroot user |
| Checkout | Git worktree, edits isolated from your original checkout | Independent clone, no host mounts |
| Network | Host network available to permitted code; inference goes through the local broker | No direct network; only a scoped stdio inference broker |
| Checks | Independent verification of the candidate | Fresh isolated snapshots; candidate exported for supervisor review |
| Cleanup | Windows Job Objects manage local process cleanup | Environment released after acceptance or cancellation |

Native mode is the compatibility path. Git worktrees isolate edits and OpenCode tool rules govern permitted operations. Permitted code — including a test run by a permitted command — executes with your Windows user authority and host network access, so native mode is trusted execution on the host. Inference requests go through the local broker. Use trusted repositories, commands and providers. Upstream cancellation and billing depend on the provider route.

Isolated mode is explicit and opt-in, with no silent fallback to native. The [operating protocol](worker_bridge/protocol.md) describes lifecycle notifications, review, integration, escalation and context efficiency; installed clients can retrieve it through `worker_protocol`.

<details>
<summary><strong>Isolated-mode limits, resources and recovery details</strong></summary>

- The launcher's `build-isolation` creates the pinned image; opting in is per project via `worker_execution(mode, image)`.
- `isolated_resources` (on `worker_execution` and `worker_start_project`) bounds each sandbox: `cpu` 0.05–16 (default 2), `memory_mb` 128–16384 (default 2048), `tmpfs_mb` 16–4096 (default 512). These are sandbox limits, not a worker-count cap.
- Isolated mode supports Linux-compatible commands only. It does not support Git-sensitive verifier commands, tracked or modified protected config, symlinks or submodules, or new or changed executable modes.
- Candidate archives are bounded by depth, path and count; relay request bytes and concurrency are bounded; heavy archive/mirror work runs asynchronously off the supervision event loop.
- While export is pending (`export_pending`), the prompt outcome is preserved, acceptance is blocked until export succeeds, and export can be retried.
- Releasing a failed/cancelled worker with an unexported candidate requires explicit `discard_unexported` plus `discard_reason` (and an explicit discard option on `supervisor_close`); an unexported candidate is never silently discarded.

</details>

## Validation snapshot (v1.1.0)

An honest picture of what was verified for this release — details and caveats live in [Experimentation and technical debt](docs/EXPERIMENTATION_AND_TECH_DEBT.md):

- **63 discovered unit tests:** 62 passed, with one conditional filesystem skip. Separate checks covered seven privacy and skill tests, native MCP and crash recovery, the Docker/MCP isolated lifecycle, and portable installation/registration.
- **Two small paid smoke tests** (Muse Ember 1.1 High via Google Vertex, identical fixtures): native passed in 18.22s for $0.001848; isolated passed in 15.77s for $0.001351. Both candidates were independently verified and accepted.

The paid pair consisted of small, warm-engine smoke tests sized for lifecycle verification. Broader comparisons remain in the [experimentation backlog](docs/EXPERIMENTATION_AND_TECH_DEBT.md).

## Documentation

| Document | Contents |
| --- | --- |
| [Setup and maintenance](docs/SETUP.md) | Installation, credentials, diagnostics, updates and migration |
| [Operating protocol](worker_bridge/protocol.md) | How Codex manages workers and project changes |
| [New-PC setup prompt](NEW_PC_SETUP_PROMPT.txt) | Copy-ready onboarding instructions |
| [Update prompt](UPDATE_PROMPT.txt) | Copy-ready update instructions |
| [Changelog](CHANGELOG.md) | Release history |
| [Experimentation and technical debt](docs/EXPERIMENTATION_AND_TECH_DEBT.md) | Optimization evidence, future experiments and open engineering questions |

## For developers

<details>
<summary><strong>Source registration and local integration details</strong></summary>

From the bridge source workspace:

```powershell
python -m worker_bridge.register 'C:/path/to/repository'
```

Registration persists in the project's .codex/config.toml as openrouter_workers and preserves unrelated settings. One installation serves multiple projects. Project registrations store an absolute path and require a trusted project. The installed launcher provides the equivalent registration command.

The supervisor starts or recovers its integration worktree with supervisor_start, attaches worker worktrees to the chat, and discovers route options with worker_models. Supply repository-relative files or directories ending in a slash, such as `src/package/`. An empty edit scope is read-only. Verification commands are argument arrays, for example `["python", "-B", "-m", "unittest", "-v"]`. Ensure dependencies are available and generated artifacts are kept outside the worker checkout or removed inside the check. Review modifications to verification code and configuration before execution.

Skill guidance can be passed inline with `skill_guidance`, or explicitly with `skill_files`: absolute, approved `SKILL.md` paths whose hashes are frozen for the assignment.

Results include effective settings, request bytes, output allowances, independent check evidence and usage by provider generation. The supervisor can adjust allowances with `worker_extend`.

`worker_wait_group` defaults to compact actionable status, waits up to 120 seconds, and returns full detail only when `detailed=true` is requested. `worker_review_window(seconds)` grants an explicit bounded review window (maximum 600 seconds), during which the group is renewed.

Usage reporting includes known token counts and flags missing counters rather than estimating them, safe structural HMAC prompt diagnostics, and lifecycle timestamps. For Codex's own usage, the launcher reads only local log metadata:

```powershell
python $bridge codex-usage THREAD_ID --turn-id TURN
python $bridge codex-usage THREAD_ID --after-turn-id TURN --child-id CHILD
```

Those counts are reported separately from worker usage, and any overlap between them is unverified. A small paid native-versus-isolated trial passed on Vertex; broader comparative evidence remains pending.

</details>

<details>
<summary><strong>Local reproduction, paid pilot and public repository trial</strong></summary>

## Local reproduction

From this workspace, with Windows x64, Python 3.11, npm, and Git available:

```powershell
npm install --prefix .runtime --no-audit --no-fund --ignore-scripts --no-package-lock @opencode/cli-windows-x64@2.4.5
python -m pip install --target .runtime/python 'mcp==1.27.2'
python -m tests.probe
python -m tests.mcp_pilot fake
python -m tests.mcp_stop_probe
python -m tests.parallel_recovery
python -m tests.project_bridge
```

The first five tests construct their own local test server. For the Codex App Server probe, a trusted source checkout additionally needs a local `.codex/config.toml` with a `muse_ember_pilot` MCP entry launching `python -m worker_bridge.server` with the checkout as its working directory. That local configuration is excluded from releases. `python -m tests.codex_probe` starts the scripted case-insensitive edit through a fresh ephemeral session. After reviewing its patch, `--follow-up WORKER` resumes the saved OpenCode worker to add inverted matching. `--accept WORKER DIGEST` records acceptance of the independently verified final patch. The scripted exercise uses local deterministic responses.

## Paid pilot

The local credential broker reads the `worker-bridge-openrouter` generic credential in Windows Credential Manager. Source development can also read the original `codex-muse-ember-pilot` credential when the new entry is absent. With paid inference authorized, start it with the selected online model, provider route and effort. For example:

```powershell
python -m worker_bridge.live_gateway serve --model meta/muse-ember-1.1 --route google-vertex/global --effort high --pilot-key-cap 5
python -m tests.mcp_pilot live
```

Run the live exercise from a separate shell while the broker is active. The optional `--pilot-key-cap` verifies that the provider-side lifetime limit is at or below the test budget. Choose the amount agreed for that pilot. The broker pins the configured route with fallbacks disabled and limits each launch to 20 requests and eight minutes. Start only one broker per workspace. Reaching the request limit sends the worker to `needs_attention` with its session and patch preserved. A follow-up uses its worker's original model, route and effort. A supervisor can review the candidate and explicitly accept its verified digest. Create `.runtime/live/stop` to shut down the broker early. The broker records usage by generation ID at `.runtime/live/usage.json`.

## Public repository trial

Clone Click 8.2.1 to `.runtime/trial/source` with `git clone --depth 1 --branch 8.2.1 https://github.com/pallets/click.git .runtime/trial/source`. In the same MCP connection, use `worker_start` with `target=click` and `backend=live`. The bridge pins commit `fd183b2ced1cb5857784fe7fb22f4982f671f098`, creates a detached worktree, and permits editing only `src/click/core.py`. The frozen verifier exercises the CLI for [Click #2971](https://github.com/pallets/click/issues/2971). The supervisor checks its bytes and verifies the worker candidate independently.

The workers use the desktop user's Windows execution context with OpenCode tool rules. Each OpenCode process tree has a Windows Job Object for cleanup. Windows releases the project lock and closes the job handles if the bridge exits. The supervising chat can use `worker_list` after reconnecting to discover interrupted runs. The fresh bridge records them as cancelled and retains their checkouts for review. The pilot has no separate Windows security boundary. The earlier Desktop build passed Stop with one worker. The parallel and crash checks use a fresh local bridge.

</details>

## License

Worker Bridge is source-available under the [MIT + NO CLAUDE License (MITNC-1.0)](LICENSE).
