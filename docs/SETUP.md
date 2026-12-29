# Worker Bridge setup and maintenance manual

This guide is for a person or a Codex instance starting with no previous Worker Bridge experience. Follow it from the exact release you intend to install. Worker Bridge lets Codex supervise external coding workers through OpenCode and OpenRouter. Workers run locally in isolated Git worktrees. Codex assigns, reviews, verifies, integrates and reports their work. The [operating protocol](../worker_bridge/protocol.md) governs that workflow.

## Linux x64

Use this checkout with Python 3.11 (including venv and pip), Git, Node.js/npm and a Linux kernel with pidfd support (5.3 or newer), procfs and child subreapers. Use a local filesystem with working file locks. Docker with BuildKit and a local Unix socket is optional for isolated workers.

### Install and check

To use the matching Codex plugin and its setup skill, run these commands
from the root of this trusted checkout. Keep the checkout available.

```bash
codex plugin marketplace add "$PWD"
codex plugin add worker-bridge@worker-bridge
```

Invoke `$worker-bridge:setup` in Codex for guided installation, or install
the engine directly.

From the repository root, run the following in Bash. Use a private writable directory for the installation and worker data. The smoke test uses real OpenCode 2.4.5 with a scripted local provider and needs no API key.

```bash
bridge_home="$HOME/WorkerBridge"
python3.11 scripts/setup.py --home "$bridge_home"
python3.11 "$bridge_home/launch.py" doctor
python3.11 "$bridge_home/launch.py" smoke
```

To connect a separate trusted Git repository, run `python3.11 "$bridge_home/launch.py" register /absolute/path/to/project`. Review the project-local MCP entry and reopen Codex in that repository. Check that `project_status` identifies the intended repository. Run setup again to update, then refresh registration with `--replace`. Use the same `--home` with setup's `--rollback` option to select the previous installed release.

### Credentials and execution

For OpenRouter use, configure `OPENROUTER_API_KEY` through your secret manager for the process launching the supervisor. In Codex Cloud, use a personal network secret with HTTPS destination `openrouter.ai`. Registration writes only the variable name. Never paste a key into chat, project config or shell arguments. Run `python3.11 "$bridge_home/launch.py" credentials check` to request key metadata without generating completions. The doctor checks local presence only. Manage rotation and removal outside the bridge, after settling outstanding charges. Restart the supervisor after changes. A proxy placeholder cannot establish a stable key fingerprint for strict ZDR.

Native mode is trusted execution with the host user's privileges. The bridge filters the key from worker and verifier environments. Same-user processes can still access host resources. A separate Linux guard monitors the supervisor pipe and reaps descendants on exit, cancellation or loss of the supervisor. Worktrees live under the bridge data directory in `worktrees/`.

For isolation, run `python3.11 "$bridge_home/launch.py" build-isolation` and explicitly select isolated mode via `worker_execution`. Behind a TLS proxy, set `SSL_CERT_FILE` to the trusted CA bundle for the build. BuildKit mounts it only for the download step. The runner rejects remote Docker endpoints and explicit `DOCKER_HOST` or `DOCKER_CONTEXT` overrides.

### Verification, policy and recovery

The commands in this section use `bridge_home` from the install steps above.

#### Python test verification

The trusted runner applies to these command forms.

- `python -m unittest ...`
- `python -m pytest ...`
- `pytest ...`
- `py.test ...`

Flags before `-m` are classified with separate `-W` and `-X` values skipped. Plain script commands keep the supplied argv and pass on exit code. This covers script paths and `python -c ...` commands and module forms outside unittest and pytest. Bare Python and pytest names resolve through PATH during planning. A readable pytest shebang supplies the interpreter when present.

The runner loads the test framework before candidate import roots enter `sys.path`. It removes nonstandard meta path finders and inherited path entries outside the Python installation. Candidate roots come first and the candidate directory follows. Native evidence returns through a nonce-bound result file outside the candidate. Isolated evidence returns through a guest trailer in the bounded log tail and must match the runner version and check kind.

- Unittest evidence needs a successful framework result with at least one executed test and at least one non-skipped test and no unexpected success.
- Pytest evidence needs exit status zero with at least one passed test and no failed test and no collected test outside the candidate.
- Zero collected tests, zero run tests and all-skipped suites fail for recognised checks.
- Candidate top-level packages loaded after the runner baseline must resolve inside detected import roots.
- Unittest suites and pytest items defined outside the candidate fail the check.
- Missing evidence and mismatched evidence fail the check.

Evidence records runner version and execution mode and image and Python major.minor version and command kinds and interpreter names and import roots. Changing any recorded value changes the verifier digest and candidate fingerprint. Integration commit requires the current verifier configuration.

Candidate code runs inside the runner process for recognised checks. Defective or malicious test code can interfere with its own process. Printed summaries carry no pass value for recognised checks.

Explicit import roots take priority in this order.

- Worker Bridge `python_import_roots` under `[tool.worker_bridge]` in `pyproject.toml`.
- Pytest `pythonpath` in `pyproject.toml` or `pytest.ini` or `setup.cfg` or `tox.ini`.
- Setuptools `package-dir` empty-string entry in `pyproject.toml`.

Declared roots must be existing directories inside the candidate. Empty root sets and missing roots and roots outside the candidate fail. Automatic detection covers a flat checkout and a `src` checkout and `container/child/src` layouts. Automatic detection fails when two roots offer the same top-level name.

```toml
[tool.worker_bridge]
python_import_roots = ["src"]
```

#### Docker image refresh after upgrade

Before rebuilding, finish active work and check the image IDs in any sessions you need to resume. A saved pin records the ID. Docker Desktop can drop the old image when a build replaces its only tag. Give any required image a separate local tag before rebuilding. For example, substitute its exact ID and an unused local tag in `docker image tag sha256:<old-id> worker-bridge-isolated:keep-<old-id>`. Verify the saved ID still resolves with `docker image inspect sha256:<old-id>`. Retain that tag until those sessions are closed.

Rebuild the isolated image after every upgrade with the upgraded launcher. The build copies the current trusted runner from the installed package into the image context and prints the resolved image ID. Recognised isolated test checks require the `worker-bridge-verifier` image label to match the installed runner version. A stale label fails before guest execution starts.

Rebuilding leaves the saved execution pin unchanged. An unavailable image blocks isolated work. Update the pin for new sessions through the local policy CLI before relying on the refreshed image. Existing sessions with an isolation requirement still need their original image.

```bash
python3.11 "$bridge_home/launch.py" build-isolation
python3.11 "$bridge_home/launch.py" policy execution /absolute/path/to/project --mode isolated --image worker-bridge-isolated:2.4.5-verifier1
```

The policy command also accepts the printed resolved image ID in place of the tag.

#### Trusted local mode and protected mode

Trusted local mode has no pinned approval public key. MCP privacy patches preserve omitted fields and explicit null clears `allowed_routes`. MCP privacy changes may tighten routes. Broadening routes and clearing routes and leaving strict mode and changing strict confirmation and rebinding the strict fingerprint need the local policy CLI in trusted local mode. MCP execution changes may select isolated mode with the configured image and may set isolated resources. Downgrading isolated mode to native and selecting a different image need the local policy CLI in trusted local mode.

The local policy CLI applies supplied options to the current policy and preserves omitted values. It takes the project locks and refuses unfinished work and unreadable records before writing. A same-user process with shell access can run this CLI. Trusted local mode separates MCP authority from local operator commands and gives no proof of human intent against a same-user process.

```bash
python3.11 "$bridge_home/launch.py" policy privacy /absolute/path/to/project --routes route-a,route-b
python3.11 "$bridge_home/launch.py" policy privacy /absolute/path/to/project --mode strict_zdr --confirm-strict
python3.11 "$bridge_home/launch.py" policy privacy /absolute/path/to/project --clear-routes
python3.11 "$bridge_home/launch.py" policy privacy /absolute/path/to/project --clear-confirmation
python3.11 "$bridge_home/launch.py" policy execution /absolute/path/to/project --mode native
```

Protected mode starts with an Ed25519 public key outside the project in the supervisor process environment. `WORKER_BRIDGE_APPROVAL_PUBLIC_KEY` holds 64 hex characters. `WORKER_BRIDGE_APPROVAL_PUBLIC_KEY_FILE` holds an absolute file path and the file holds 64 hex characters or raw 32 bytes. First use pins the public key hex to `approval-public-key.txt` in the project runs directory. Later startup uses the pin when the environment variable is absent. A conflicting configured key fails closed and a corrupt pin fails closed. The installed setup provides the `cryptography` package used for Ed25519 verification.

Protected relaxations and promotion need a valid external signature. Privacy and execution signatures bind the project identifier and operation and old policy and new policy and expiry. Promotion signatures bind the project identifier and operation and expected destination and approved commit and expiry. The approval file holds `expires_at` and `signature` fields and the signature holds 128 hex characters. Expiry values compare as Unix seconds. An external signer signs the canonical message defined by `approvals.canonical_message`. The bridge reads expiry and signature fields from approval input and stores public key material only. Control over the supervisor process environment or host account sits outside the protected boundary.

```bash
export WORKER_BRIDGE_APPROVAL_PUBLIC_KEY_FILE=/absolute/path/outside/project/approval-public-key.hex
python3.11 "$bridge_home/launch.py" policy privacy /absolute/path/to/project --mode standard --approval-file /absolute/path/outside/project/approval.json
python3.11 "$bridge_home/launch.py" policy execution /absolute/path/to/project --mode native --approval-file /absolute/path/outside/project/approval.json
python3.11 "$bridge_home/launch.py" promote /absolute/path/to/project --approved-commit COMMIT_SHA --expected-destination COMMIT_SHA --approval-file /absolute/path/outside/project/approval.json
```

An open supervisor session carries an isolation floor after the first isolated pending or integrated candidate. Dispatch and resume and worker verification and integration and commit require isolated execution with the recorded image during that session. Restart preserves the floor through session state. Closing the session ends the floor and project policy governs the next session. Missing or contradictory recorded images fail closed.

#### Recovery, ownership and drift

```bash
python3.11 "$bridge_home/launch.py" recover /absolute/path/to/project status
python3.11 "$bridge_home/launch.py" recover /absolute/path/to/project transfer --to NEW_SUPERVISOR_CHAT_ID --expect-owner CURRENT_SUPERVISOR_CHAT_ID
python3.11 "$bridge_home/launch.py" recover /absolute/path/to/project archive-restart --new-owner NEW_SUPERVISOR_CHAT_ID --expect-owner CURRENT_SUPERVISOR_CHAT_ID
```

The status command is read-only and runs under the project lock. It reports supervisor owner and branch and checkout and recorded head and ownership generation and pending state. It reports drift with recorded head and actual head. It reports retained branch and checkout and head for an open session. It reports worker status and verification and export state and missing costs and requests without generation identifiers. It lists damaged records with file paths and errors and lists blockers and journal state.

Owner transfer writes a journal under the project lock before applying changes. It archives the prior supervisor record and moves current-session workers to the new owner with the next generation. A persisted running worker from an ended bridge becomes cancelled with summary and usage evidence preserved. Transfer refuses damaged relevant records and running verification and unexported isolated candidates and uncertain or damaged billing and supervisor head drift and applying integrations. Workers from older ownership generations stay untouched and stay outside transfer blockers. An interrupted journal resumes only to the journaled new owner and blocks MCP ownership writes while present.

Archive-restart handles drifted supervisor head state. It keeps the old branch and checkout and dirty files and pending record untouched and archives the closed supervisor record. It moves current-session workers and starts a fresh supervisor session at the destination head. The result reports the exact retained branch and checkout and head. The bridge offers no adopt command for a drifted head.

Corrupt primary records raise path-specific errors on normal load and stay preserved. Durable saves write atomically and refresh a `.bak` last-known-good copy beside the primary record. Recovery status lists damaged records and transfer and archive-restart refuse relevant damaged records.

#### Post-port follow-up phases 4 to 7

See the [cross-platform validation record](EXPERIMENTATION_AND_TECH_DEBT.md#cross-platform-validation-debt) for Windows and Linux results and remaining tests.

- **Isolation example.** Follow [ISOLATION](ISOLATION.md) to build a hash-pinned dependency image offline. Pin the resolved ID through the local policy CLI. Guests stay nonroot with networking disabled.
- **Preflight.** Run `python3.11 "$bridge_home/launch.py" preflight /absolute/project` or add `--commit COMMIT`. It scans tracked blobs only. Findings report path, kind, and line, never secret values. Limits are 10,000 files, 1 MiB per file, 32 MiB total, and 1,000 findings. Clean is heuristic only. Exit 0 is clean. Exit 1 is findings. Exit 2 is incomplete or failed.
- **Broker.** Payloads must use supported fields, text content, and function tools. Validation checks shape only, so valid text remains untrusted and still reaches the provider. Native mode remains trusted same-user execution.
- **Responsiveness, caches, and waits.** Blocking dispatch work runs off the event loop behind a per-process gate, and cancellation waits for thread work to finish. Tool caches sit outside candidates, on tmpfs in isolated guests. Routine waits are compact by default, 20 seconds up to 120, with per-chat cost deltas and `detailed=true` on demand. A cancelled wait does not advance the baseline.
- **Cleanup.** Preview with `python3.11 "$bridge_home/launch.py" cleanup /absolute/project`. Apply with `--apply --preview-digest DIGEST` after a locked recheck. Only closed, clean, bridge-owned linked worktrees qualify. Unpromoted commits block eligibility, and accounting records stay in place.
- **Reporting and benchmark.** Progress helpers live in `worker_bridge/reporting.py`. Token accounting lives in `worker_bridge/telemetry.py`. The [paired benchmark](PAIRED_BENCHMARK.md) is deferred to optimization work.

### Develop from source

In the prepared cloud environment, activate `/workspace/.bridge/bin/activate` with `source` in the repository root. To reproduce the editable install elsewhere, run the first four commands below. The remaining checks exercise the supervisor without paid inference.

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
npm install --prefix .runtime --ignore-scripts --no-audit --no-fund --no-package-lock --no-save @opencode/cli-linux-x64@2.4.5
worker-bridge doctor
python -m unittest discover -s tests
python -m tests.privacy_skills
worker-bridge smoke
python -m tests.project_bridge
python -m tests.parallel_recovery
```

For Docker integration coverage, run `worker-bridge build-isolation`, then `python -m tests.isolated_backend` and `python -m tests.isolated_project`.

## 1. Check the Windows computer and permissions

This candidate supports Windows x64 with Python 3.11, Git, Node.js/npm and a local Codex desktop or CLI environment. Check these from a PowerShell terminal:

```powershell
python --version
git --version
node --version
npm.cmd --version
codex --version
```

If the Python launcher is installed, `py -3.11 --version` is also suitable. Install missing prerequisites with the user's authorized package manager or their official installers. Use Python 3.11 x64 for the installation commands below. On a managed work PC, check that the workspace allows local MCP servers and external inference on the relevant code. Ask an administrator to resolve restrictions. Windows uses Job Objects and Credential Manager. macOS and Windows ARM64 remain unsupported.

## 2. Install the plugin and engine

For the 1.2.5 candidate, start PowerShell at the root of a trusted checkout pinned to the revision under review. Keep that directory available. For a published release, use a checkout of the corresponding tag.

```powershell
codex plugin marketplace add (Get-Location).Path
codex plugin add worker-bridge@worker-bridge
```

The second command can also be performed from the desktop Plugins page by selecting the Worker Bridge marketplace and installing Worker Bridge. Reopen the client or start a new session when required for plugin discovery. Invoke `$worker-bridge:setup` or ask Codex to set up Worker Bridge. It should read this manual and execute the following from the root of the installed plugin or a local checkout of the same release. You can run the same command yourself if the skill is unavailable:

```powershell
python scripts/setup.py
```

The default installation is `$env:LOCALAPPDATA\WorkerBridge`. Setup creates a versioned virtual environment, installs the pinned Python dependencies and OpenCode runtime, verifies the installed engine, and records the active version. Existing installations retain their data directory. Setup can be rerun if an installation fails. It requires network access to Python and npm package registries. If the marketplace is unavailable, use the source setup command and install the two skills via Codex's skill installer or keep the checkout open and read this manual directly.

Check the installation using the stable launcher (an alternative installation directory can be selected with `--home` during setup):

```powershell
$bridge = Join-Path $env:LOCALAPPDATA 'WorkerBridge/launch.py'
python $bridge version
python $bridge doctor
```

The diagnostic reports the installed Python, OpenCode, Git, MCP availability, data directory, and whether a credential is present. It performs no paid inference. A fresh install may have no credential yet. The active version is selected by `installation.json` in the install directory. Keep that file and the launcher together.

## 3. Configure the credential securely

OpenRouter is the default worker provider. The supervising Codex account and the worker provider account are independent. Open https://openrouter.ai/settings/keys in your browser, sign in to the authorized account, create a dedicated key for this PC or work context, and choose any spending limit appropriate for that use. Copy the entire generated key. Never paste it into the Codex chat, a command argument, a repository or a configuration file.

Choose either secure entry path:

- In a real interactive PowerShell terminal, run `python $bridge credentials set` and paste the key into its hidden prompt. The helper validates the credential using OpenRouter key metadata and saves the key to Windows Credential Manager.
- Alternatively, open Control Panel → Credential Manager → Windows Credentials → Add a generic credential. Set the internet or network address to `worker-bridge-openrouter`, username to `openrouter`, and password to the API key. Save it. This is useful if the supervisor cannot open an interactive terminal.

Then run `python $bridge credentials check`. A successful result contains key spending metadata and no secret. Clear the clipboard if appropriate. The local inference broker reads the credential and authenticates outbound requests. OpenCode receives a separate temporary loopback access token.

To migrate the dedicated credential from the original Worker Bridge installation on the same Windows user account, run `python $bridge credentials migrate`. It reads `codex-muse-ember-pilot`, validates it, and writes the new name without printing or removing the old entry. It refuses to overwrite an existing new credential. On a different PC, create a fresh key instead. To rotate, complete or stop workers, reconcile their costs using `worker_costs`, then use `credentials set`. Revoke the previous key through OpenRouter when no longer needed. `credentials remove` removes the new local entry. The credential guard checks recorded generation costs in the project and standalone live ledgers. Separately review requests without generation IDs in `worker_costs`. A damaged ledger requires investigation before changing keys. If unresolved charges still exist, retain the old key until reconciliation or review the remaining uncertainty and explicitly use `--allow-unresolved` with the set/remove command. A $5 lifetime key cap is an option for a capped test, not a requirement for normal use. The supervisor reports spend at each $5 milestone.

## 4. Connect a project and verify activation

Open a trusted Git repository containing a commit on a local branch. Keep uncommitted user files in the original checkout. The plugin provides instructions; the engine exposes a project-scoped MCP server so workers cannot accidentally operate in a different repository. In the project's Codex chat, say `Activate Worker Bridge`. If the tools are absent or `project_status` returns pilot scope, the supervisor should register the target using the installed launcher:

```powershell
python $bridge register 'C:/path/to/real/repository'
```

The command generates the local `[mcp_servers.openrouter_workers]` entry in the project's `.codex/config.toml`. Keep machine-specific registration out of shared Git history. Existing other settings are preserved. If a recognized old registration differs, inspect it, ensure the project is idle, and run `python $bridge register 'C:/path/to/real/repository' --replace` to refresh it. For arbitrary custom entries, review and repair the configuration manually instead. Trust the project through Codex with user authorization; once loaded, open a new chat or restart the desktop client if necessary.

From the actual coding chat, call `project_status` and verify that the repository path, scope and version correspond to the intended installation. Discover `worker_start_project`, `worker_wait_group`, `worker_result`, `worker_cancel`, `worker_costs`, `worker_privacy`, `worker_execution`, `worker_review_window`, `worker_release_environment` and the supervisor tools. A pilot-scope response only verifies a connection to the development fixture. A local command that launches a server only verifies that process, so always verify discovery in the actual client before declaring activation complete. The connected supervisor starts each public message with the exact line `Worker Bridge Active`.

Before the first paid assignment, confirm the project is authorized for the chosen provider and select a current model with the user. Query `worker_models` for supported online routes. Prefer Muse Ember 1.1 through Google Vertex (`google-vertex/global`), standard online. If DeepSeek V4.1 Flash 1214 or 1017 is selected, prefer Pearl Research FP4. Choose reasoning and allowances to fit the assignment — allowances are dynamic, set and extended per task by the supervisor, with no fixed worker concurrency or dollar cap imposed by the bridge. Call `worker_protocol` through MCP to read the complete operating protocol. The launcher can also display it with `python $bridge protocol`.

Set privacy explicitly with `worker_privacy(policy)` before paid work. For OpenRouter, `standard` sends `data_collection: deny`. Separately approved Zen requests may be retained. `strict_zdr` is stricter: it requires an account with ZDR only, including safety retention off and logging off, binds the credential by a fingerprint stored locally, and verifies strict route eligibility before use. Do not treat a route as strict unless that eligibility is verified. In particular, the current Vertex Ember route has safety retention and is not strict, so it must not be selected as a `strict_zdr` route.

Choose execution explicitly with `worker_execution(mode, image)`. The default, `native`, is the compatibility path and is trusted execution on the Windows host. `isolated` is opt-in per project: Linux Docker on AMD64 from a prepared, pinned image created with the launcher's `build-isolation` command. There is no silent fallback from isolated to native if the image or preparation is unavailable. Isolated workers use independent clones, no host mounts, no network except a scoped stdio inference broker, and a nonroot user; independent checks run in fresh isolated snapshots, candidates are exported for review, and `worker_release_environment` releases the environment after a candidate is accepted or cancelled. Isolated limitations: Linux-compatible commands only; no Git-sensitive verifier commands; tracked or modified protected config, symlinks/submodules, and new or changed executable modes are unsupported. Confirm a task fits those limits before choosing isolated mode.

For isolated projects, `worker_execution` and `worker_start_project` accept normalized `isolated_resources`: `cpu` 0.05–16 (default 2), `memory_mb` 128–16384 (default 2048), and `tmpfs_mb` 16–4096 (default 512). These are per-sandbox resource bounds only — not a fixed worker count, concurrency limit or spend cap. Candidate archives are bounded by depth, path and count; relay request bytes and concurrency are bounded; heavy archive/mirror work runs asynchronously. While `export_pending`, the prompt outcome is preserved and candidate acceptance is blocked until export succeeds; export may be retried. For a failed/cancelled worker, releasing an unexported candidate requires explicit `discard_unexported` plus `discard_reason` on `worker_release_environment`, and an explicit discard option on `supervisor_close`; never silently discard an unexported candidate.

## 5. Verify a first installation

Run `python $bridge smoke` to exercise the installed OpenCode runtime with a deterministic local provider, an initial edit, a correction and independent verification. This performs no paid inference. The broader unpaid source tests are documented in the [development README](../README.md#local-reproduction). Use a disposable public or synthetic repository for the first separately authorized paid run. Verify this sequence in an actual Codex chat:

1. Start the supervisor worktree and assign a bounded task with frozen verification commands and a narrow edit scope.
2. Announce model, route, worker identity and effort. Wait for the handoff and track spend.
3. Inspect the candidate and run independent verification. Send a targeted correction on the same saved worker if needed.
4. Verify the exact final candidate, accept it, integrate it and verify the combined worktree. Record a local supervisor commit.
5. Confirm cancellation and process cleanup on a disposable task, and review cost records. Report the results, including any checks that remain unverified.

The routine development suite is unpaid. Paid inference needs authorized provider selection and sharing scope. A successful connection or doctor check alone does not establish the paid worker workflow. A small paid native-versus-isolated test passed, but broader project, resource and privacy comparisons are still pending.

While supervising, `worker_wait_group` returns compact actionable status by default (waits up to 120 seconds; use `detailed=true` on demand for full detail), and `worker_review_window(seconds)` grants a bounded explicit review window of up to 600 seconds, renewing the group during the wait. Skill guidance may be passed inline with `skill_guidance`, or as `skill_files` using absolute, approved `SKILL.md` paths with frozen hashes.

Worker usage records known token counts and identifies missing counters instead of inventing them, together with safe structural HMAC prompt diagnostics and lifecycle timestamps. To read Codex's own usage from local logs only, use the launcher:

```powershell
python $bridge codex-usage THREAD_ID --turn-id TURN
python $bridge codex-usage THREAD_ID --after-turn-id TURN --child-id CHILD
```

This reports local-log metadata only. Keep its counts separate from OpenRouter worker usage; overlap between the two is unverified.

## 6. Update and roll back

The GitHub release and its protocol are versioned together. Use the marketplace commands supported by your installed Codex, or download/check out the desired release and execute its `scripts/setup.py`. Choose a new release explicitly and finish or cancel active work before switching. Close old chats that have loaded the old MCP server. Setup holds an installation lock and checks for active project locks when selecting a version. It preserves the previous installed release and the persistent data directory. Run the doctor check again, refresh each affected project's registration with `--replace`, and open a new chat to load the new version. Verify `project_status`. The 1.2.5 candidate reads existing v1.1.0 privacy policies. Back up the installation configuration and data directory with all servers stopped before upgrading.

### Rollback compatibility

Rollback switches the active engine and keeps the current data directory. It does not undo writes made after the upgrade. Version 1.1.0 refuses policies containing `zen_models` or `blocked_models`. Keep a compatible engine for those projects. Deleting model restrictions to make an older engine start could broaden access. If you need to inspect an older backup, use a separate copy and retain the latest policies, sessions and charge records for reconciliation.

To roll back using an available compatible installed release, run `python scripts/setup.py --rollback` from the release package and then run the same diagnostic, registration refresh and client reload steps. The command selects the previous ready release. If only one version is installed, obtain and install a known working release. Keep release artifacts and backups until the new installation has been verified. Marketplace versions and engine versions should correspond; reinstall the plugin from the matching Git ref when rolling back behavior and instructions.

## 7. Migrate from the original PC or an earlier installation

For a fresh PC, install the plugin and engine, set up the new user's credential, and regenerate registrations for cloned projects. Project code and committed supervisor branches may be transferred by Git with the user's authorization. The old PC's raw worktrees and runtime databases include machine-specific absolute paths and chat ownership. Keep them on the old machine, or archive them securely for manual recovery. They are not portable live sessions. Finish or preserve unpromoted work through normal supervisor operations first. A new account can use the same released protocol and tools while owning new sessions.

To adopt the original source installation on the same PC, stop the old bridge chats and preserve their runtime directory. Install via `python scripts/setup.py --adopt-data 'C:/path/to/old/worker_bridge/.runtime'`. This reuses the old evidence and worktree paths in place, avoiding relocation. Keep the old directory available. Migrate the credential from section 3 and refresh project registrations individually. A chat owned by an old account can require explicit recovery or manual review of its retained branches; do not force ownership by editing state files. Preserve the old source copy and installed skill until the new plugin is verified, then remove duplicate skills from discovery through the normal Codex settings. Check that `project_status` reports the intended engine.

## 8. Troubleshooting

| Symptom | Action |
|---|---|
| Python cannot start | Use Python 3.11 x64, verify its path, then rerun setup. |
| npm or Git unavailable | Install the missing prerequisite and check its executable from the same host. |
| Installer terminated | Rerun the same setup. A failed environment is retained and a new attempt can be built. |
| Credential absent or HTTP 401 | Re-enter a current full key under the exact generic credential target. Check metadata again. |
| HTTP 402, limit exhausted | Inspect OpenRouter billing and the key's limit. Ask the user to resolve actual funding or authorization. |
| No supported route | Query the live model catalog and choose an authorized standard online tool-calling route. |
| MCP tools absent | Check local configuration, trust, workspace policy, and client reload. Compare registration with installed version. |
| `repository: null` | Register the actual Git repository and reopen the chat. |
| Another chat owns project | Return to the owning chat, close its work safely, or inspect retained commits and worktrees for manual recovery. |
| Worker interrupted | Use `worker_list`, inspect retained candidate, reconcile spend and resume only when ownership and evidence permit. |
| Verification fails or candidate changes | Review the diff and verification logs, correct the candidate, rerun independent verification. |
| User Stop or provider cancellation lag | Verify worker state and local process cleanup. Check OpenRouter charges again after they settle. |
| Stale version after update | Refresh the registration and reopen the chat. Verify engine version and plugin release. |
| Strict ZDR route rejected or unavailable | Confirm the account is ZDR only (safety retention and logging off) and that strict route eligibility is verified. The Vertex Ember route has safety retention and is not strict; choose an eligible route or use `standard`. |
| Isolated worker cannot start or falls back unexpectedly | Isolated mode is explicit with a prepared pinned image and never silently falls back to native. Build the image with the launcher's `build-isolation`, confirm Docker/Linux AMD64 availability, or deliberately choose `native` (trusted execution). |
| Isolated command unsupported | Use a Linux-compatible command. Isolated mode does not support Git-sensitive verifier commands, tracked or modified protected config, symlinks/submodules, or new executable modes. |
| `export_pending` blocks acceptance/release | The prompt outcome is preserved while export is pending. Retry export until it succeeds before accepting; discard an unexported failed/cancelled candidate only with explicit `discard_unexported` + `discard_reason` (or the explicit `supervisor_close` discard option) — never silently. |

For more diagnosis, use the actual command failure and local logs. Preserve private code and credentials when sharing support information. Runtime records and user data stay local. In the default `native` mode, workers execute permitted commands with the Windows user's authority; use trusted repositories and commands. Explicit `isolated` mode instead runs Linux Docker workers in independent clones with no host mounts and no network except the scoped stdio inference broker, subject to the isolated limitations above. The supervisor should retrieve current public documentation as necessary.

## Concurrent startup

Set `WORKER_BRIDGE_STARTUP_SLOTS` before registering the project and launching Codex. Use `auto` for a per-server limit of one startup per two available CPUs (minimum one) or a positive integer for a specific limit. Re-register existing projects to pass this variable through MCP. Leave it unset for unchanged concurrency. The limit covers initialization through session selection. Waiting counts against the worker deadline. Inference and verification can still run concurrently.

## Optional Zen free tier

**Free · Third-party availability · Data retention may apply.** Read the [disclaimer](../README.md#free-inference-through-opencode-zen) before enabling this experimental route. Use the matching 1.2.5 candidate plugin and engine. The v1.1.0 plugin predates this feature. Strict ZDR excludes Zen.

With the project idle, run the following locally after installation. This replaces the project route list with Zen only and authorizes one model. Substitute your launcher and project paths.

```sh
python3.11 "$bridge_home/launch.py" policy privacy /absolute/path/to/project --routes opencode-zen --zen-models opencode/big-pickle --accept-zen-retention
```

OpenCode Zen controls access. No account credential is sent. The broker checks the public models.dev TOML on `raw.githubusercontent.com` at selection and launch, then sends requests only to the Zen chat endpoint on `opencode.ai`. Both domains must be reachable. Never add them to the allowed destinations for an OpenRouter secret. An anonymous request can fail even when the listing shows zero cost. Request limits still apply. Zen controls reasoning effort. The bridge uses effort to size its output budget.

For anonymous requests, a zero total alone does not prove that the
provider confirmed a zero price. Check `unresolved_charges` first for
requests without an ID or a usable ledger amount. Check
`zen_unconfirmed_costs` in worker and group totals for recorded Zen
generations without an explicit price, including older records. These
generations keep the catalog zero in the numeric total. New ledger rows
store the first validated `returned_model` and a `cost_source` of
`zen_response` for an explicit zero or `zen_catalog` for the listed price.
These fields describe the provider response. Independent billing records may be unavailable.

- To allow more than one model, pass a comma-separated replacement list to `--zen-models`. To keep existing paid routes available, omit `--routes` when first opting in and ensure any existing route list includes `opencode-zen`.
- Ask the supervisor to use the exact model and route. `opencode/big-pickle` and `opencode/deepseek-v4.1-flash-free` are candidates. The contributor version of Muse Spark is unavailable while deprecated or limited to the Responses API.
- Use `--blocked-models opencode/big-pickle` to block Big Pickle even with consent. This replaces the block list. `--clear-blocked-models` removes the list.
- Use `--disable-zen` to revoke consent. A Zen-only route list will then prevent new inference until you explicitly restore your chosen routes. Stop active workers before changing policy. Protected projects still require signed approvals.

**Worker Bridge is free and open-source software. It receives no financial compensation, commissions, referral fees or other benefits from users accessing OpenCode Zen’s free tier.**
