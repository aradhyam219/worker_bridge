<h1 align="center"><img src="docs/diagrams/ordo-mentium-logo.png" alt="Ordo Mentium" width="100%"></h1>

**Intelligence Coordination and Delegation Engine**

![Ordo Mentium demo showing Codex delegating a request to parallel subagents and verifying their work.](docs/diagrams/ordo-mentium-v1.3.0.gif)

[![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20x64-0078D4)](docs/SETUP.md)
[![Python](https://img.shields.io/badge/Python-3.11-3776AB)](docs/SETUP.md)
[![Latest tag](https://img.shields.io/github/v/tag/aradhyam219/ordo_mentium?label=latest%20tag)](https://github.com/aradhyam219/ordo_mentium/tags)
[![License](https://img.shields.io/badge/license-MITNC--1.0-lightgrey)](LICENSE)

**Ordo Mentium lets you run a team of external coding subagents from the Codex conversation you already use.** Describe the change you want, agree on a plan and let Codex coordinate the work.

Codex stays responsible for architecture, task allocation, review and integration. It can give one OpenCode subagent a bug to reproduce, another a bounded implementation task and a third an independent review. Each subagent gets its own workspace and uses a model you approve through OpenRouter.

The idea is to reserve more of your Codex usage for decisions that benefit from the full project context. Subagents can spend their own inference budget tracing code, trying fixes and responding to review. You can ask what each subagent did, inspect the changes and see what the attempts cost, including work Codex rejected.

For a small change, direct work may be quicker. Delegation is most useful when several parts of a task can move forward independently and you can describe what a correct result should do.

[Getting started](#getting-started) · [How it works](#how-it-works) · [Features](#what-you-get) · [Test results](#tested-through-real-delegation) · [Setup guide](docs/SETUP.md) · [Operating protocol](ordo_mentium/protocol.md)

## How it works

One conversation can drive several assignments in parallel. Each subagent starts from a known commit. Their results come back to the same supervisor for review.

```mermaid
flowchart TD
    U["Your Codex chat"] --> S["Codex<br/>supervisor"]
    S <-->|MCP| B["Ordo Mentium"]
    B --> W1["OpenCode<br/>subagent A"]
    B --> W2["OpenCode<br/>subagent B"]
    B --> W3["OpenCode<br/>subagent N"]
    B <-->|Inference| R["Local broker"]
    R <--> O["OpenRouter"]
    O <--> P["Selected model<br/>and provider"]
    W1 --> A["Workspace A"]
    W2 --> C["Workspace B"]
    W3 --> D["Workspace N"]
    A --> V["Codex review<br/>and verification"]
    C --> V
    D --> V
    V -->|Accepted| I["Run integration<br/>checks"]
    I -->|You approve| L["Your local<br/>branch"]
    L -->|You request it| G["Remote<br/>repository"]
```

Codex connects to Ordo Mentium through the Model Context Protocol (MCP). Ordo Mentium manages OpenCode sessions through the Agent Client Protocol (ACP). All subagents use the local broker for model requests. The broker sends the relevant prompts, code and tool results through OpenRouter to the provider selected for each subagent.

1. **Plan together.** Describe a task in your existing Codex conversation. Codex decides where delegation makes sense.
2. **Delegate.** Subagents receive focused assignments, relevant project and skill instructions, edit boundaries and verification commands.
3. **Implement.** Subagents investigate, edit and test independently. Codex can send follow-ups, extend allowances or stop a subagent.
4. **Review.** Codex inspects the actual changes, requests corrections when necessary and independently verifies the exact candidate. Accepted changes are integrated and checked together in the supervisor worktree.
5. **Deliver.** Codex commits the reviewed result locally. You approve promotion to your branch and separately decide when to push remotely.

### Example · fixing a CSV reader

Imagine a CSV reader that silently drops the last row when the file ends without a newline. You could ask Codex to handle it in one message.

> Find out why the last row disappears. Keep the existing CSV API. Give me a regression test, the smallest fix that passes it and a review of edge cases. Show me the evidence before updating my branch.

| Assignment | Scope | What Codex should get back |
| --- | --- | --- |
| Reproduce the bug | Read the parser and existing tests | The smallest failing input and the code path that drops the row |
| Design a regression test | Edit the parser tests | A test that fails on the original revision and also covers an empty final field |
| Review compatibility | Read callers and documented behavior | Whether a trailing blank line or a quoted newline should count as another record |

The investigation and test design can run together. Once the expected behavior is clear, Codex can send the implementation back to the subagent that traced the parser. That subagent already has the relevant context. Codex can then run the same test against the original and corrected revisions, inspect the diff and check the full suite before asking you to promote the change.

## What you get

| Feature | What it means in practice |
| --- | --- |
| Model flexibility | Select an OpenRouter model, provider route and reasoning effort for each subagent. |
| Adaptive delegation | Codex chooses subagent count and reasoning effort based on the task, quality and cost. |
| Independent workspaces | Subagents can work concurrently in separate worktrees or Docker clones. |
| Persistent sessions | Resume related assignments and corrections with existing subagent context. |
| Independent verification | Acceptance is bound to the exact candidate and passing checks. |
| Cost visibility | Track tokens and spend by provider generation, including retries and rejected candidates. Codex usage is reported separately. |
| Context efficiency | Resume the subagent that investigated a problem so a correction can build on its earlier findings. |
| Skill guidance | Subagents inherit selected portable skill instructions, frozen for the assignment and reused across follow-ups. |
| Cancellation and recovery | Stop subagent processes, recover interrupted sessions or pending exports, and reconcile outstanding charges. |
| Privacy controls | Restrict routes, block individual models and require strict ZDR. |
| Isolated execution | Opt into Linux Docker subagents with independent clones, no host mounts, restricted networking and configurable resources. |
| Efficient supervision | Compact group updates, review windows and lifecycle timestamps help Codex manage subagents with fewer interruptions. |

> **[1.3.0](https://github.com/aradhyam219/ordo_mentium/releases/tag/v1.3.0)** introduces the Ordo Mentium command, plugin and subagent tools. [Upgrading an existing installation](docs/SETUP.md#upgrading-from-12x) · [Changelog](CHANGELOG.md#130)

### Models and providers

The [operating protocol](ordo_mentium/protocol.md) lists these starting points for model selection.

| Subagent model | Preferred OpenRouter route |
| --- | --- |
| Muse Ember 1.1 | Google Vertex Global (`google-vertex/global`) |
| DeepSeek V4.1 Flash 1214 or 1017 | Pearl Research FP4 (`pearl-research/fp4`) |

Ask Codex to check current availability and compare input, cached input and output prices before dispatch. A subagent reviewing a large diff may spend most of its tokens reading. A subagent implementing a feature may need several rounds of edits and test output. The price of an accepted result depends on both the rate and the number of attempts.

You can choose different models for different assignments. A saved session keeps its model, provider route and reasoning effort across follow-ups. Switching any of those calls for a new subagent.

Set privacy with `subagent_privacy(policy)` before paid work.

- **Standard** sends `data_collection: deny` to OpenRouter. Providers can still retain data for safety purposes.
- **Strict zero data retention** (`strict_zdr`) requires a ZDR-only account with safety retention and logging disabled. Ordo Mentium binds the policy to the credential fingerprint and verifies route eligibility. If verification fails, the request stops. The Vertex route used in the trials allowed safety retention and was ineligible for strict mode.

## Getting started

Use Python 3.11, Git, Node.js/npm and Codex on Windows or Linux x64. Use a dedicated OpenRouter key with a low spending limit.

> **Before you run code** Native subagents and checks run with your account's access. On Linux, even a test can read a parent process's key through `/proc` when host permissions allow it. Filtering the child environment cannot prevent that. Use [isolated execution](docs/SETUP.md#credentials-and-execution) for both work and verification if you don't trust the code.

**Linux x64** — Follow the [Linux setup guide](docs/SETUP.md#linux-x64) from this checkout.

### 1. Install the plugin on Windows

Run these commands in PowerShell from the root of a trusted checkout of the release tag (`v1.3.0`). Keep that checkout available for future sessions.

```powershell
codex plugin marketplace add (Get-Location).Path
codex plugin add ordo-mentium@ordo-mentium
```

Invoke `$ordo-mentium:setup` in Codex to guide the rest of the installation. The engine keeps data across upgrades. Read the [rollback limits](docs/SETUP.md#rollback-compatibility) before enabling new policy fields.

**Try it without an API key.** With the default Windows installation, run the following in PowerShell. The smoke test uses real OpenCode with a scripted local provider. It exercises an edit, a correction and independent verification without paid inference.

```powershell
$ordo = Join-Path $env:LOCALAPPDATA 'OrdoMentium/launch.py'
python $ordo doctor
python $ordo smoke
```

For guided setup of a stable release, use the [new-PC prompt](NEW_PC_SETUP_PROMPT.txt) or the [update prompt](UPDATE_PROMPT.txt).

### 2. Activate in your project

Open your Git repository in Codex and send this message.

> Activate Ordo Mentium.

The `ordo-mentium:ordo-mentium` skill helps register the project and verify the connection. Reopen the chat or client if tool discovery requires it. Connected conversations begin their replies with **Ordo Mentium Active**.

### 3. Start working

Before paid work, configure your OpenRouter key on [Windows](docs/SETUP.md#3-configure-the-credential-securely) or [Linux](docs/SETUP.md#credentials-and-execution). Keep keys out of chat. Confirm which code may be shared and approve the model and provider route. OpenRouter charges are separate from Codex usage.

For a first assignment, try a read-only investigation in a trusted repository.

> Trace how this project handles a failed request. Have one subagent follow the implementation and another check the tests. Bring me the file locations, one missing test case and the total subagent spend. Leave the files unchanged.

## Supervision and execution

One supervising chat owns a project’s unfinished work. Independent subagents can start from the same commit. A dependent task can start later, once its prerequisite is committed in the supervisor worktree. Local edits and untracked files in your original checkout stay there. While Ordo Mentium is active, the protocol directs Codex to use external subagents and prohibits native Codex subagents.

- The supervisor can assign read-only investigations or bounded edits to repository-relative paths.
- Verification commands are explicit argument arrays. Protected paths and unexpected changes are checked at acceptance.
- Subagents start with 20 cumulative inference requests and five minutes per prompt by default. The supervisor can adjust allowances as work progresses. Ordo Mentium imposes no fixed subagent count or dollar cap.
- Request size and output limits derive from the chosen endpoint and can be adjusted between prompts.
- The broker honors any OpenRouter key spending limit. The supervisor tracks costs and reports each $5 milestone.
- `subagent_wait_group` defaults to compact actionable status, waits up to 120 seconds, and returns full detail only when `detailed=true` is requested. `subagent_review_window(seconds)` grants an explicit bounded review window (maximum 600 seconds), during which the group is renewed.

The [complete operating protocol](ordo_mentium/protocol.md) describes lifecycle notifications, review, integration, escalation and context efficiency. Installed clients can retrieve it through `subagent_protocol`.

### When a subagent needs help

| What happened | What you can ask Codex to do |
| --- | --- |
| The change almost works | Send the failing input and expected behavior back to the same subagent, then review the revised patch. |
| Two subagents need the same file | Check their scopes, give one subagent ownership and start the dependent task from the reviewed commit. |
| A test command succeeds without running tests | Inspect discovery and import paths. Supported Python checks reject empty or entirely skipped suites. |
| A subagent stops during a paid request | Recover the session and inspect the charge ledger. If the request may have reached the provider, automatic replay stays blocked. |
| Your branch moved during the assignment | Review the new commits before promotion. The original approval was tied to a particular destination revision. |

Stopping a local subagent can leave an upstream request in flight. Ordo Mentium uses available generation IDs to look up missing charges. A request with no ID can remain unresolved, so a reported total can be incomplete.

### Execution boundaries

Ordo Mentium supports two execution modes. You can choose the boundary that fits your project.

| Boundary | Native (default) | Isolated (opt-in) |
| --- | --- | --- |
| Workspace | Independent Git worktree | Independent Docker clone |
| Execution | Host user authority | Nonroot Linux container with resource limits |
| Network | Host access for permitted code | Only the scoped inference relay |
| Verification | Independent candidate checks | Checks in fresh isolated snapshots |

Native mode is trusted execution. Use trusted repositories, commands and providers. Isolated mode requires a prepared, pinned Linux Docker image and uses no host mounts. It never silently falls back to native execution. See the [setup guide](docs/SETUP.md) for supported repository layouts, resource configuration and export recovery.

For OpenRouter, the supervisor reads its credential from Windows Credential Manager or from the Linux environment. The local broker makes authenticated requests to OpenRouter. Upstream cancellation and billing depend on the provider route.

### What independent verification means

The supervisor reruns checks against the exact candidate. A passing run tells you what those checks observed. A subagent can also change the assertions, fixtures or test discovery rules. Review the diff and [rerun the original tests](docs/SETUP.md#checking-the-original-tests) before accepting changes to the suite.

## Tested through real delegation

The [verification update run](https://github.com/aradhyam219/ordo_mentium/actions/runs/52662674709) tested the same [revision](https://github.com/aradhyam219/ordo_mentium/commit/3774eee7df265947a65d816e98fad6d628e14575) on both platforms. Each job also checked installation, project registration and recovery after an interrupted request.

| CI platform | Unit tests passed | Platform skips | Privacy and skill checks |
| --- | ---: | ---: | ---: |
| Windows | 607 | 7 | 7 / 7 |
| Ubuntu | 602 | 12 | 7 / 7 |

Ubuntu also exercised isolated subagents, offline dependency installation and Docker daemon restart recovery. The [workflow](.github/workflows/ordo.yml) uses scripted providers for repeatable checks.

For comparison, the earlier 1.1.0 release passed 62 of 63 discovered unit tests with one conditional skip, seven privacy and skill tests, native and isolated subagent lifecycle checks, crash recovery and portable installation.

### Paid subagent trials

Two small paid coding trials on identical fixtures used Muse Ember 1.1 through Google Vertex at High reasoning. Both candidates passed independent verification and were accepted.

| Execution | Time | Subagent cost |
| --- | ---: | ---: |
| Native | 18.22 s | $0.001848 |
| Isolated | 15.77 s | $0.001351 |

These small, warm-engine smoke tests establish that the workflow completed. They cannot tell you which mode is faster on your project or how much Codex usage delegation saves.

**What the supervisor caught during development.** A Windows checkout passed its source tests, yet a wheel built there still shipped a deleted Python module. The file had survived in an old build directory. The [packaging fix](https://github.com/aradhyam219/ordo_mentium/commit/47d1ae906c2a79d8fcf5471c510a5657df7bc6e6) gave every build a fresh directory. Both CI jobs now plant a stale module and verify that it stays out of the installation.

## Documentation

| Document | Contents |
| --- | --- |
| [Setup and maintenance](docs/SETUP.md) | Installation, credentials, diagnostics, updates and migration |
| [Operating protocol](ordo_mentium/protocol.md) | How Codex manages subagents and project changes |
| [New-PC setup prompt](NEW_PC_SETUP_PROMPT.txt) | Copy-ready onboarding instructions |
| [Update prompt](UPDATE_PROMPT.txt) | Copy-ready update instructions |
| [Changelog](CHANGELOG.md) | Release history |

## For developers

<details>
<summary><strong>Source registration and local integration details</strong></summary>

From Ordo Mentium source workspace:

```powershell
python -m ordo_mentium.register 'C:/path/to/repository'
```

Registration persists in the project's .codex/config.toml as ordo_mentium and preserves unrelated settings. One installation serves multiple projects. Project registrations store an absolute path and require a trusted project. The installed launcher provides the equivalent registration command.

The supervisor starts or recovers its integration worktree with supervisor_start, attaches subagent worktrees to the chat, and discovers route options with subagent_models. Supply repository-relative files or directories ending in a slash, such as src/package/. An empty edit scope is read-only. Verification commands are argument arrays, for example ["python", "-B", "-m", "unittest", "-v"]. Ensure dependencies are available and generated artifacts are kept outside the subagent checkout or removed inside the check. Review modifications to verification code and configuration before execution.

Skill guidance can be passed inline with `skill_guidance`, or explicitly with `skill_files`: absolute, approved `SKILL.md` paths whose hashes are frozen for the assignment.

Results include effective settings, request bytes, output allowances, independent check evidence and usage by provider generation. The supervisor can adjust allowances with subagent_extend.

Usage reporting includes known token counts and flags missing counters rather than estimating them, safe structural HMAC prompt diagnostics, and lifecycle timestamps. For Codex's own usage, the launcher reads only local log metadata:

```powershell
python $ordo codex-usage THREAD_ID --turn-id TURN
python $ordo codex-usage THREAD_ID --after-turn-id TURN --child-id CHILD
```

Those counts are reported separately from subagent usage, and any overlap between them is unverified. A small paid native-versus-isolated trial passed on Vertex; broader comparative evidence remains pending.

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
python -m tests.project_ordo
```

The first five tests construct their own local test server. For the Codex App Server probe, a trusted source checkout additionally needs a local `.codex/config.toml` with a `ordo_mentium` MCP entry launching `python -m ordo_mentium.server` with the checkout as its working directory. That local configuration is excluded from releases. `python -m tests.codex_probe` starts the scripted case-insensitive edit through a fresh ephemeral session. After reviewing its patch, `--follow-up SUBAGENT` resumes the saved OpenCode subagent to add inverted matching. `--accept SUBAGENT DIGEST` records acceptance of the independently verified final patch. The scripted exercise uses local deterministic responses.

## Paid pilot

The local credential broker reads the `ordo-mentium-openrouter` generic credential in Windows Credential Manager. Source development can also read the original `codex-muse-ember-pilot` credential when the new entry is absent. With paid inference authorized, start it with the selected online model, provider route and effort. For example:

```powershell
python -m ordo_mentium.live_gateway serve --model meta/muse-ember-1.1 --route google-vertex/global --effort high --pilot-key-cap 5
python -m tests.mcp_pilot live
```

Run the live exercise from a separate shell while the broker is active. The optional `--pilot-key-cap` verifies that the provider-side lifetime limit is at or below the test budget. Choose the amount agreed for that pilot. The broker pins the configured route with fallbacks disabled and limits each launch to 20 requests and eight minutes. Start only one broker per workspace. Reaching the request limit sends the subagent to `needs_attention` with its session and patch preserved. A follow-up uses its subagent's original model, route and effort. A supervisor can review the candidate and explicitly accept its verified digest. Create `.runtime/live/stop` to shut down the broker early. The broker records usage by generation ID at `.runtime/live/usage.json`.

## Public repository trial

Clone Click 8.2.1 to `.runtime/trial/source` with `git clone --depth 1 --branch 8.2.1 https://github.com/pallets/click.git .runtime/trial/source`. In the same MCP connection, use `subagent_start` with `target=click` and `backend=live`. Ordo Mentium pins commit `fd183b2ced1cb5857784fe7fb22f4982f671f098`, creates a detached worktree, and permits editing only `src/click/core.py`. The frozen verifier exercises the CLI for [Click #2971](https://github.com/pallets/click/issues/2971). The supervisor checks its bytes and verifies the subagent candidate independently.

The subagents use the desktop user's Windows execution context with OpenCode tool rules. Each OpenCode process tree has a Windows Job Object for cleanup. Windows releases the project lock and closes the job handles if Ordo Mentium exits. The supervising chat can use `subagent_list` after reconnecting to discover interrupted runs. The restarted server records them as cancelled and retains their checkouts for review. The pilot has no separate Windows security boundary. The earlier Desktop build passed Stop with one subagent. The parallel and crash checks use a fresh local server.

</details>

## For curious readers

How do you know a subagent tested the right code? When is it safe to retry a request that may already have been billed?

- [How Ordo Mentium was built](docs/HOW_IT_WAS_BUILT.md) traces the engineering decisions and trade-offs behind verification, isolation and recovery.
- [Development roadmap](docs/ROADMAP.md) explains what still needs evidence and how future designs will be evaluated.

## License

Ordo Mentium is source-available under the [MIT + NO CLAUDE License (MITNC-1.0)](LICENSE).
