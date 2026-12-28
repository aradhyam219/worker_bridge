# Worker Bridge

**One Codex conversation. A team of coding workers. You stay in control.**

[![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20x64-0078D4)](docs/SETUP.md)
[![Python](https://img.shields.io/badge/Python-3.11-3776AB)](docs/SETUP.md)
[![Release](https://img.shields.io/github/v/tag/aradhyam219/worker_bridge?label=release)](https://github.com/aradhyam219/worker_bridge/tags)
[![License](https://img.shields.io/badge/license-MITNC--1.0-lightgrey)](LICENSE)

Worker Bridge lets you continue working in your usual Codex chat while your supervisor delegates coding tasks to external AI models through OpenCode with OpenRouter or optional OpenCode Zen.

The idea is simple. Give Codex responsibility for architecture, planning, task allocation, review and integration. Let capable, affordable workers handle appropriate implementation and investigation tasks, working independently or in parallel.

You talk to Codex naturally. It manages the workers, requests corrections, monitors spending and reviews their actual code.

This lets you reserve more of your Codex usage for the work that benefits from its intelligence, while drawing on a flexible team of external models for implementation.

[Getting started](#getting-started) · [How it works](#how-it-works) · [Features](#what-you-get) · [Setup guide](docs/SETUP.md) · [Operating protocol](worker_bridge/protocol.md)

## How it works

```mermaid
flowchart TD
    U["You · Codex chat"] --> S["Codex supervisor"]
    S <--> B["Worker Bridge · MCP"]
    B --> W1["OpenCode worker A"]
    B --> W2["OpenCode worker B"]
    B --> W3["OpenCode worker N"]
    W1 --> R["Local inference broker"]
    W2 --> R
    W3 --> R
    R --> O["OpenRouter · selected models"]
    R --> Z["OpenCode Zen · optional free models"]
    W1 --> A["Workspace A"]
    W2 --> C["Workspace B"]
    W3 --> D["Workspace N"]
    A --> V["Supervisor review and independent verification"]
    C --> V
    D --> V
    V -->|"Accepted"| I["Supervisor branch · integration checks"]
    I -->|"Your approval"| L["Your local branch"]
    L -->|"Your instruction"| G["Remote repository"]
```

Each worker has its own workspace, either a native Git worktree or an isolated Docker clone. The bridge manages the worker lifecycle, inference routing and usage, while Codex remains responsible for all review and integration decisions.

1. **Plan together.** Describe a task in your existing Codex conversation. Codex decides where delegation makes sense.
2. **Delegate.** Workers receive focused assignments, relevant project and skill instructions, edit boundaries and verification commands.
3. **Implement.** Workers investigate, edit and test independently. Codex can send follow-ups, extend allowances or stop a worker.
4. **Review.** Codex inspects the actual changes, requests corrections when necessary and independently verifies the exact candidate. Accepted changes are integrated and checked together in the supervisor worktree.
5. **Deliver.** Codex commits the reviewed result locally. You approve promotion to your branch and separately decide when to push remotely.

## What you get

| Feature | What it means in practice |
| --- | --- |
| Model flexibility | Choose OpenRouter routes or opt into anonymous OpenCode Zen workers. |
| Adaptive delegation | Codex chooses worker count and reasoning effort based on the task, quality and cost. |
| Independent workspaces | Workers can work concurrently in separate worktrees or Docker clones. |
| Persistent sessions | Resume related assignments and corrections with existing worker context. |
| Independent verification | Acceptance is bound to the exact candidate and passing checks. |
| Cost visibility | Track tokens and spend by provider generation, including retries and rejected candidates. Codex usage is reported separately. |
| Context efficiency | Workers reuse relevant context, favor targeted file reads and avoid redundant commands. |
| Skill guidance | Workers inherit selected portable skill instructions, frozen for the assignment and reused across follow-ups. |
| Cancellation and recovery | Stop worker processes, recover interrupted sessions or pending exports, and reconcile outstanding charges. |
| Privacy controls | Restrict routes and models, require strict ZDR or explicitly opt into non-ZDR free models. |
| Isolated execution | Opt into Linux Docker workers with independent clones, no host mounts, restricted networking and configurable resources. |
| Efficient supervision | Compact group updates, review windows and lifecycle timestamps help Codex manage workers with fewer interruptions. |

> **1.2.5 release candidate** adds Linux x64 support, interrupted-request recovery, tracked-secret preflight and optional anonymous Zen models. See the [changelog](CHANGELOG.md#125-unreleased) and [validation record](docs/EXPERIMENTATION_AND_TECH_DEBT.md#cross-platform-validation-debt).

### Models and providers

The current preferred worker is **Muse Ember 1.1 via Google Vertex** (`google-vertex/global`), selected after supervised coding trials. DeepSeek V4.1 Flash 1214 and 1017 through Pearl Research FP4 are also established options.

You can request fresh model choices at any point. The supervisor considers quality, time to acceptance, reasoning effort, token prices and cache performance. Workers retain their selected model, route and reasoning effort across follow-ups.

Privacy is set explicitly with `worker_privacy(policy)`. For OpenRouter, `standard` uses `data_collection: deny`. Separately approved Zen requests may be retained. `strict_zdr` requires an account with ZDR only — including safety retention off and logging off — with the credential fingerprint locally bound and strict route eligibility verified; it never silently substitutes a non-strict route. The current Vertex Ember route has safety retention and is not strict.

## Free inference through OpenCode Zen

Free inference is provided independently by OpenCode Zen and its providers. Model availability, pricing, rate limits and usage policies can change without notice. Continued free access is not guaranteed.

Windows live checks reached the Zen service but did not establish a completed zero-cost response. A free catalog listing alone cannot confirm the cost or model of an interrupted request.

Some free models may retain your data or use it to improve their services. Avoid sending sensitive or proprietary information unless you accept the provider’s privacy terms.

[Enable free-only mode](docs/SETUP.md#optional-zen-free-tier) to restrict project workers to approved anonymous Zen models. If Worker Bridge cannot confirm a free listing or the service refuses access, it stops. It never automatically switches to paid inference or another model. Codex usage and your computing costs are separate.

**Worker Bridge is free and open-source software. It receives no financial compensation, commissions, referral fees or other benefits from users accessing OpenCode Zen’s free tier.**

## Getting started

Use Python 3.11, Git, Node.js/npm and Codex on Windows or Linux x64. OpenRouter workers need an API key. The experimental [Zen free tier](#free-inference-through-opencode-zen) uses anonymous access.

**Linux** — Follow the [Linux setup guide](docs/SETUP.md#linux-x64) from this checkout.

### 1. Install the Windows plugin

For this candidate, run these commands in PowerShell from the root of a trusted checkout of the exact revision you want to test. Keep that checkout available. The published v1.1.0 plugin predates these features.

```powershell
codex plugin marketplace add (Get-Location).Path
codex plugin add worker-bridge@worker-bridge
```

Invoke `$worker-bridge:setup` in Codex to guide the rest of the installation. The engine keeps data across upgrades. Read the [rollback limits](docs/SETUP.md#rollback-compatibility) before enabling new policy fields.

Prefer to have Codex handle everything? Copy the [new-PC setup prompt](NEW_PC_SETUP_PROMPT.txt) into a chat. For existing installations, use the [update prompt](UPDATE_PROMPT.txt).

### 2. Activate in your project

Open your Git repository in Codex and say:

> Activate Worker Bridge.

The `worker-bridge:worker-bridge` skill helps register the project and verify the connection. Reopen the chat or client if tool discovery requires it. Connected conversations begin their replies with **Worker Bridge Active**.

### 3. Start working

Ask Codex to work on your project as usual. Before paid delegation, confirm that the relevant committed code may be sent to the selected external provider. Codex handles assignments, supervision and review.

## Supervision and execution

One supervising chat owns a project's unfinished work. Workers begin from an exact committed supervisor revision. Independent tasks can share that revision, while dependent tasks can start from a later supervisor commit. Your original checkout retains its local edits and untracked files. The operating protocol directs Codex to delegate to external workers and prohibits native Codex subagents while Worker Bridge is active.

- The supervisor can assign read-only investigations or bounded edits to repository-relative paths.
- Verification commands are explicit argument arrays. Protected paths and unexpected changes are checked at acceptance.
- Workers start with 20 cumulative inference requests and five minutes per prompt by default. Allowances are dynamic rather than fixed: the supervisor sets and extends request allowances per task and correction as the work justifies, with no fixed worker concurrency or dollar cap imposed by the bridge.
- Request size and output limits derive from the chosen endpoint and can be adjusted between prompts.
- The broker honors any OpenRouter key spending limit. The supervisor tracks costs and reports each $5 milestone.
- `worker_wait_group` defaults to compact actionable status, waits up to 120 seconds, and returns full detail only when `detailed=true` is requested. `worker_review_window(seconds)` grants an explicit bounded review window (maximum 600 seconds), during which the group is renewed.

The [complete operating protocol](worker_bridge/protocol.md) describes lifecycle notifications, review, integration, escalation and context efficiency. Installed clients can retrieve it through `worker_protocol`.

### Execution boundaries

Worker Bridge supports two execution modes. You can choose the boundary that fits your project.

| | Native (default) | Isolated (opt-in) |
| --- | --- | --- |
| Workspace | Independent Git worktree | Independent Docker clone |
| Execution | Host user authority | Nonroot Linux container with resource limits |
| Network | Host access for permitted code | No direct network; scoped inference relay |
| Verification | Independent candidate checks | Checks in fresh isolated snapshots |

Native mode is trusted execution. Use trusted repositories, commands and providers. Isolated mode requires a prepared, pinned Linux Docker image and uses no host mounts. It never silently falls back to native execution. See the [setup guide](docs/SETUP.md) for supported repository layouts, resource configuration and export recovery.

For OpenRouter, the supervisor reads its credential from Windows Credential Manager or from the Linux environment. The local broker makes authenticated requests to OpenRouter. Upstream cancellation and billing depend on the provider route.

## Tested through real delegation

See the [Windows and Ubuntu checks](docs/EXPERIMENTATION_AND_TECH_DEBT.md#cross-platform-validation-debt) for the current candidate. The following results are historical.

Version 1.1.0 passed 62 of 63 discovered unit tests (one conditional skip), seven additional privacy and skill tests, native and isolated worker lifecycle checks, crash recovery and portable installation.

Two small paid coding trials on identical fixtures used Muse Ember 1.1 through Google Vertex at High reasoning. Both candidates passed independent verification and were accepted.

| Execution | Time | Worker cost |
| --- | ---: | ---: |
| Native | 18.22 s | $0.001848 |
| Isolated | 15.77 s | $0.001351 |

These are small, warm-engine smoke tests. Broader workload comparisons remain in the [experimentation backlog](docs/EXPERIMENTATION_AND_TECH_DEBT.md).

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

The supervisor starts or recovers its integration worktree with supervisor_start, attaches worker worktrees to the chat, and discovers route options with worker_models. Supply repository-relative files or directories ending in a slash, such as src/package/. An empty edit scope is read-only. Verification commands are argument arrays, for example ["python", "-B", "-m", "unittest", "-v"]. Ensure dependencies are available and generated artifacts are kept outside the worker checkout or removed inside the check. Review modifications to verification code and configuration before execution.

Skill guidance can be passed inline with `skill_guidance`, or explicitly with `skill_files`: absolute, approved `SKILL.md` paths whose hashes are frozen for the assignment.

Results include effective settings, request bytes, output allowances, independent check evidence and usage by provider generation. The supervisor can adjust allowances with worker_extend.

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

For Linux, follow the [source development instructions](docs/SETUP.md#linux-x64). From this workspace, with Windows x64, Python 3.11, npm, and Git available:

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
