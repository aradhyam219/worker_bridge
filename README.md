# Worker Bridge

Codex supervises Windows OpenCode workers through project-scoped stdio MCP. Each worker runs in a separate worktree of an opted-in repository. Workers support read-only investigation, bounded edits, saved sessions, cancellation, and independent verification. The log-filter fixture and pinned public Click checkout remain available as test targets.

Worker Bridge is source-available under the [Worker Bridge Source-Available License](LICENSE). The license grants broad permissions subject to restrictions on Anthropic and Claude use.

## Install or move to another computer

Read the [complete setup and migration manual](docs/SETUP.md). The Worker Bridge plugin includes a `setup` skill that can guide an unfamiliar Codex through installation, diagnostics, credential configuration, activation, updates and recovery. The Python engine installs locally and uses a versioned environment and persistent data directory. The first portable release targets Windows x64 with Python 3.11.

## Use in another repository

Use the installed `worker-bridge:worker-bridge` skill (or say `Activate Worker Bridge`) in the new project's Codex chat. Registration persists in the project's configuration. Once the connection is loaded, the supervisor starts user-facing messages with `Worker Bridge Active`, including on later turns. The skill can set up the registration for you. The command below is the same local setup for manual use.

From an installed release, register the repository with the launcher as described in the setup manual. For source development, the supervisor can run this from the bridge workspace after the user opts in to sending relevant committed code to the selected OpenRouter provider.

```powershell
python -m worker_bridge.register 'C:/path/to/repository'
```

Registration adds `openrouter_workers` to that repository's `.codex/config.toml`. It preserves the other settings and requires a trusted project in Codex. Open the repository in Codex Desktop and restart if the MCP tools are already loaded. One bridge installation serves multiple projects. Project registrations store its absolute path.

In the project chat, describe the task and choose a worker model. The supervisor uses the route below for DeepSeek Flash 1017 unless the user selects another. Use `worker_models` to show current options on request and `supervisor_start` to create or recover a local integration worktree. The supervisor attaches that worktree and the workers' worktrees to the chat. Each worker starts from the supervisor's current committed revision by default. Independent workers can share a base, and dependent workers can start at a later supervisor commit. The worker stays on its original model, route, and reasoning effort through corrections.

An empty edit scope gives a read-only investigation. For implementation, the supervisor supplies repository-relative files or directories with trailing slashes, such as `src/package/`. The bridge checks the resulting paths and rejects protected configuration paths even inside an allowed directory. Supply independent verification commands as argument arrays, such as `["python", "-B", "-m", "unittest", "-v"]`. Run only trusted repository commands. Direct generated artifacts outside the worker checkout or remove them inside the check. Review planned edits to verifier code and configuration before executing them.

The bridge starts the local broker automatically with the saved OpenRouter key and honors any spending limit configured for it. The supervisor sets and adjusts worker allowances as needed without asking the user to tune them. The starting allowances are 20 cumulative requests and five minutes per prompt. The supervisor can set either at dispatch or use `worker_extend` for an active or saved worker and resume the same session after an extension. Per-call output and request bytes default from the chosen route's advertised limits and chosen reasoning effort. The supervisor can set them at dispatch and revise them between prompts based on observed needs, progress, and spend. Bytes bound the serialized transport, and the provider meters the context using its tokenizer. Results include effective settings, request bytes, requested output tokens, check evidence, and usage by provider generation.

Library and test dependencies must be available to the commands in the new worktree. One chat owns the project's supervisor worktree and its unfinished work. The original checkout's edits and untracked files stay outside the worker and supervisor checkouts.

Worktree isolation protects against conflicting edits. The worker's permitted commands still execute with the Windows user's authority. Use the bridge for trusted repositories, commands, and providers.

## Supervision

Read the [complete operating protocol](worker_bridge/protocol.md) before delegating. The installed engine also exposes it through `python $bridge protocol`, where `$bridge` points to its stable launcher.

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
python -m worker_bridge.live_gateway serve --model deepseek/deepseek-v4.1-flash-1017 --route pearl-research/fp4 --effort high --pilot-key-cap 5
python -m tests.mcp_pilot live
```

Run the live exercise from a separate shell while the broker is active. The optional `--pilot-key-cap` verifies that the provider-side lifetime limit is at or below the test budget. Choose the amount agreed for that pilot. The broker pins the configured route with fallbacks disabled and limits each launch to 20 requests and eight minutes. Start only one broker per workspace. Reaching the request limit sends the worker to `needs_attention` with its session and patch preserved. A follow-up uses its worker's original model, route and effort. A supervisor can review the candidate and explicitly accept its verified digest. Create `.runtime/live/stop` to shut down the broker early. The broker records usage by generation ID at `.runtime/live/usage.json`.

## Public repository trial

Clone Click 8.2.1 to `.runtime/trial/source` with `git clone --depth 1 --branch 8.2.1 https://github.com/pallets/click.git .runtime/trial/source`. In the same MCP connection, use `worker_start` with `target=click` and `backend=live`. The bridge pins commit `fd183b2ced1cb5857784fe7fb22f4982f671f098`, creates a detached worktree, and permits editing only `src/click/core.py`. The frozen verifier exercises the CLI for [Click #2971](https://github.com/pallets/click/issues/2971). The supervisor checks its bytes and verifies the worker candidate independently.

The workers use the desktop user's Windows execution context with OpenCode tool rules. Each OpenCode process tree has a Windows Job Object for cleanup. Windows releases the project lock and closes the job handles if the bridge exits. The supervising chat can use `worker_list` after reconnecting to discover interrupted runs. The fresh bridge records them as cancelled and retains their checkouts for review. The pilot has no separate Windows security boundary. The earlier Desktop build passed Stop with one worker. The parallel and crash checks use a fresh local bridge.
