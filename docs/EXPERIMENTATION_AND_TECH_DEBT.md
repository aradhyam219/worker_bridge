# Experimentation and technical debt

**Deferred to optimization work.** The [paired benchmark pilot](PAIRED_BENCHMARK.md)
has not run. The historical trials measured worker costs. They cannot establish
how much Codex usage delegation saves.

See [open work](#open-work), [platform checks](#cross-platform-validation-debt),
[experiments](#further-experiments) and [evidence](#implementation-evidence).
The [operating protocol](../worker_bridge/protocol.md) defines current behavior.
Record shipped changes in the [changelog](../CHANGELOG.md).

## Open work

### Paired benchmark and telemetry

- [ ] Run one matched pair with solo Codex and Worker Bridge. Use fresh sessions, identical starting revisions and independent acceptance checks. Include retries, corrections and integration review in elapsed time and cost.
- [ ] Price supervisor tokens at the same model's [API rates](PAIRED_BENCHMARK.md#api-equivalent-pricing). Report worker spend separately and include it in the delegated total. Compare defects, acceptance quality and savings together.
- [ ] Determine whether parent and child Codex telemetry overlaps before aggregating it. Flag missing counters and uncertain attribution.
- [ ] Compare native and isolated execution on larger repositories. Repeat with cold and warm Docker engines. Record startup time, memory, disk use, check duration and time through acceptance.

### Operational reliability follow-up

- [ ] Reproduce unexpected OpenCode model selection under concurrent startup and resume. The guarded retry limits the impact. The original cause remains unconfirmed.
- [ ] Benchmark opt-in startup admission on slow Docker storage. Compare default concurrency with automatic and explicit startup limits.
- [ ] Extend crash coverage to simultaneous active verifiers, unexported worker changes and profiles. Confirm preservation after a full host restart. Linux supervisor and disposable Docker crashes are covered below.
- [ ] Test supervision lease expiry during long reviews and real disconnects. Evaluate group renewal and supervisor lifecycle detection while preserving cancellation and bounded orphan recovery.

### Isolation and security

- [ ] Evaluate containment for workers and independent checks in disposable repositories with synthetic secrets. Check access to host credentials, unrelated files, authoritative Git refs, the broker and the network. Confirm processes stop on cancellation.
- [ ] Investigate whether providers fetch external URLs embedded in submitted text. This remains unconfirmed. The model receives submitted text, and native processes retain the host user's authority.
- [ ] Assess additional isolated environments, Git-sensitive verifiers and currently rejected repository layouts. Discuss the evidence and proposed design before expanding support.

### Low-priority technical debt

Keep OpenCode as the runtime. Revisit a modular executor interface when a
credible alternative demonstrates a meaningful improvement in speed, cost,
reliability or capability. Preserve existing delegation behavior and update
documentation alongside each extraction.

## Cross-platform validation debt

Track each target independently. Add an unchecked item when a change leaves a
platform or runtime unverified. Before checking it off, record the OS build,
runtime version, commit, command and result for that target.

### Phase 0 Windows CI investigation (2026-12-28)

The first four pushes to `codex/linux-support` each had one attempt. The
[initial run](https://github.com/aradhyam219/worker_bridge/actions/runs/52074047700)
at `4b03ae1` passed on both platforms with only 69 tests discovered.
Ubuntu stayed green through [run 4](https://github.com/aradhyam219/worker_bridge/actions/runs/52296699471).
Windows failed the unit step in [run 2](https://github.com/aradhyam219/worker_bridge/actions/runs/52202569106)
at `5c823a5` (517 tests), [run 3](https://github.com/aradhyam219/worker_bridge/actions/runs/52206847297)
at `ba32985` and run 4 at `4e1e519` (523 each). All three logs show the same
two failures and one error. Later Windows steps did not run.

On Windows 10.0.26300 with Python 3.11.9, the following command reproduced
all three at `4e1e519` with an 8.3 TEMP path. Only promotion failed under a
long-form TEMP path.

```powershell
python -m unittest -v tests.test_policy.PromoteApprovalTests.test_ordinary_local_promotion_unchanged tests.test_cache_paths.ToolCacheEnvTests.test_common_tool_paths_live_under_the_cache_root tests.test_cleanup.CleanupTest.test_partial_failure_reports_removed_and_preserves_rest
```

- `864d63e` cleared the promotion fixture's entire environment. Windows
  lost Git discovery. Linux could still find Git via the default search
  path. Clear just the approval key settings and retain real Git calls.
- `d0d5653` compared unexpanded cache paths with resolved roots. Resolve
  both sides and reject a cache path aliased into the candidate.
- `4c6d4e5` matched a checkout by spelling, so a resolved worker path
  bypassed fault injection. Compare resolved paths after supervisor removal
  and check the worker file survives. Both path errors also matter on Linux
  when temporary paths have aliases.
- Both CI images lacked pytest. Five checks silently skipped on each,
  including the empty and all-skipped pytest cases. Install and import
  pytest in CI without changing runtime dependencies. This accounts for
  five of Ubuntu's six skips at `4e1e519`. The sixth requires NTFS.

Local reproduction exposed a separate runtime failure after the unit step.
With OpenCode 2.4.5, five of five scripted ACP sessions at `4e1e519`
completed their prompts but Windows still held a Bun module in the new
per-worker cache (`d0d5653`). Retrying cleanup succeeded 31–47 ms after
shutdown began. Retry only Windows access or sharing locks for a bounded
interval and drain the cleanup before propagating cancellation. Persistent
errors must remain visible. Never replay inference to recover a failed
cleanup.

At `a55b2fb` all five scripted OpenCode sessions exited cleanly. The
privacy, project bridge, scripted Zen, MCP stop and parallel recovery
suites passed on the same Windows host. Full discovery found five further
fixture errors that the hosted runs did not show.

- Four Git initializations in the isolation and promotion tests failed
  after a Python environment patch restored an empty Git configuration
  value. Windows dropped it from the inherited environment while Python
  retained it. A minimal subprocess check reproduced exit 128 with an
  inherited environment and exit 0 with an explicit copy. Use the existing
  Git fixture helper for both suites (`d5f0f47`, `864d63e`).
- The preflight test from `bf9c2d2` required symlink privileges (WinError
  1314). Commit and assert mode 120000 through the Git index. Keep a real
  link on capable hosts and put a secret-bearing file at that worktree
  path on restricted hosts. The same commit selection and no-follow
  assertions run on both.

At `6f67562`, local Windows discovery passed 506 tests with 24 skips.
All five scripted suites passed. In [run 5](https://github.com/aradhyam219/worker_bridge/actions/runs/52305443105),
[Ubuntu](https://github.com/aradhyam219/worker_bridge/actions/runs/52305443105/job/161762504107)
passed 529 tests with one NTFS skip and completed all integration steps.
[Windows](https://github.com/aradhyam219/worker_bridge/actions/runs/52305443105/job/161762504563)
passed the original three failures and ran the five symlink tests that
local privileges prevented. It reported 510 passes, 19 skips and one
new error. The preflight fixture could create the link but following its
forward-slash relative target raised WinError 123 at `samefile`. Use the
native outside path for the filesystem link as in the earlier passing
Windows fixture. Keep the relative Git blob and verify both identities.

[Run 6](https://github.com/aradhyam219/worker_bridge/actions/runs/52306528830)
at `696a565` passed both platforms. Windows passed 511 tests with 19
platform skips, including a pass for the privileged symlink case. Ubuntu
passed 529 with the NTFS case skipped. Both ran installed and native
checks. Ubuntu also ran Docker and the offline dependency image.

### Windows follow-up (2026-12-29)

On Windows 10.0.26300 with Python 3.11.9 and OpenCode 2.4.5, installed
`696a565` into a clean home and upgraded a second test home from tag
`v1.1.0`. Both passed launcher doctor, registration replacement,
`python -m tests.portable_install` and launcher smoke. The upgrade kept
the previous version and data path. The saved registration and supervisor
record were byte-identical before refreshing registration. The upgraded
launcher detected the Windows credential. Its preflight returned 0 for a
clean commit, 1 for a committed test key, 0 for the earlier snapshot and
2 for an invalid revision. The finding contained only path, line and kind.

Docker Desktop started from stopped with Linux x86-64 engine 29.8.0.
The first build fell back to the legacy builder and rejected a secret
mount. With only ProgramFiles restored for Windows builds, Buildx was
discoverable and `build-isolation`, `tests.isolated_backend` and
`tests.isolated_project` passed. The example wheel passed hash verification
and its offline image ran two tests without networking as UID 65532.

Additional manual probes use disposable repositories and no paid requests.
Run them from a configured source environment with OpenCode 2.4.5.

- `python -m tests.replay_interruption` exercises real OpenCode with
  loopback responses. Count background requests separately from task
  prompts. Check interruption before the generation ID and during streaming,
  replay blocking across MCP restart and explicit continuation after
  scripted reconciliation.
- `python -m tests.docker_recovery` needs a local Docker engine and the
  prepared image. Stop the probe's verifier process during a running check,
  verify recovery of the abandoned marker and volume and check that the
  original candidate and unrelated resources survive. This leaves the
  Docker daemon running.

[Run 7](https://github.com/aradhyam219/worker_bridge/actions/runs/52352775983)
at `87762c3` passed on Windows (542 passed, 7 skipped) and Ubuntu
(540 passed, 9 skipped). The local Windows discovery run passed 537 of
549 tests. Six Linux-only cases, one case-sensitive filesystem case and
five privileged symlink cases skipped. Windows CI exercised the symlinks.
The two manual probes above passed locally.

The populated v1.1.0 upgrade exposed a registration failure. Codex had
added `enabled = true`, which the bridge rejected during replacement.
[Run 8](https://github.com/aradhyam219/worker_bridge/actions/runs/52354673392)
at `29e080d` passed on Windows (550 passed, 7 skipped) and Ubuntu
(548 passed, 9 skipped). Both ran the installed and native checks. Ubuntu
also ran the Docker and offline dependency checks. The installed Windows
launcher passed doctor and unpaid smoke, detected the saved credential
and refreshed the existing registration. A new MCP process listed 28 tools
and returned the intended project from the trusted installation directory.
All 484 sampled status, session and billing files retained their original
hashes. The registration tests cover enabled and disabled servers.

On the same host, the disposable installed launcher rejected an individually
blocked Zen model and continued to refuse it after consent revocation.
The local discovery suite at `87762c3` covered signed policy updates,
omitted fields, rejection of empty and all-skipped suites and use of
candidate imports in the presence of an editable installation. The
cleanup suite also refused damaged records and an interrupted journal.

#### Local Windows exercises at `29e080d`

These one-off checks used disposable repositories on the Windows host
above. The crash and ownership probes used real OpenCode with a loopback
provider. They are separate from CI.

- With either setup or active lock held, a competing policy CLI process
  failed without changing policy. A hard exit before primary replacement
  preserved the original. An exit during backup refresh left a valid new
  primary and the previous backup. Diagnose reported stale temporary
  files. After a successful save, corrupting and explicitly restoring
  status and usage recovered both synthetic generations byte for byte.
  A backup can lag the primary after a crash. Reconcile billing before
  restoring an older copy.
- Cleanup rejected an NTFS junction, stale digest and partial ID list.
  After killing the cleanup process following its first worktree removal,
  a fresh preview selected only the survivor. Applying it retained the
  ledger and the file outside the tree.
- Killing OpenCode during session setup sent no task and allowed one
  successful retry. Killing it after the upstream received a task caused
  no replay. Injecting a wrong ACP model at initial open and resume
  stopped the first process before the retry. Only one task per operation
  reached the upstream with the selected model. The saved session survived.
- A transfer through the recovery CLI preserved the candidate and ledger.
  Only the new owner could resume. An external supervisor commit blocked
  dispatch and the CLI reported both revisions. A separate old-base
  integration with automatic revalidation imported both edits from the
  combined checkout. The same check failed without the first edit.
- Group waits renewed a five-second test lease for 12 seconds. Cancelling
  one tree left its sibling active. Without renewal the sibling stopped.
  Both compact and detailed responses were checked.
- Killing the MCP server during active Docker verification left a marked
  scratch volume. After restart, verification reclaimed it and passed on
  the unchanged staged candidate. Unrelated resources survived. A separate
  guest exited on controller disconnect, another stopped after 30 seconds
  with stdin open and no heartbeat, and explicit cancellation stopped only
  its target. All probe-owned volumes were released.

The example dependency image was subsequently pinned by the local
`policy execution` CLI and loaded in a fresh process at `21ba0a4`.
The isolated verifier ran both tests from `/workspace` with no network.

- [x] Verify project-only discovery through the Codex Desktop backend.
  With a temporary home, the global list was empty. Starting an ephemeral
  session in the upgraded v1.1.0 fixture exposed 28 tools. Calling
  `project_status` returned that repository and version 1.2.5. No model
  turn ran. The backend exited cleanly and the temporary home was removed.
- [x] Exercise a live Docker service restart on a disposable Ubuntu host.
- [ ] Repeat Windows and Ubuntu CI on the exact commit selected for merge.
  Windows Docker Desktop cold startup passed. A service restart during
  verification on Windows still requires a disposable Windows host.

#### Recovery checks after the Windows upgrade

[Run 9](https://github.com/aradhyam219/worker_bridge/actions/runs/52408337670)
at `6ab231f` passed Windows (559 passed, 7 skipped) and Ubuntu (557
passed, 9 skipped). Both logs showed one upstream task in the interrupted
Zen regression. The local native and Docker matrix also passed at that
revision. A cancelled client can close its socket before receiving an
error response. A Windows connection reset during that reply produced
no additional task request.

Subsequent Windows checks used a development environment with an editable
installation pointing to an older checkout. The worker and combined
supervisor verification records each located the imported package and CLI
under their respective candidates. The following checks used disposable
fixtures and did not change the user's credential or restart Docker Desktop.

- `tests.test_cache_paths` and `tests.test_cleanup` refused a real junction
  into a candidate cache and a junction added after cleanup preview.
  The external file and the candidate survived.
- `tests.test_broker_payload` covered all six text roles and verified
  rejection before forwarding. `tests.test_scope_overlap` also checked
  case-folded duplicates, directory ancestry and sibling prefixes.
- `tests.test_verify` held a marker from a child Python process. No Docker
  calls ran before release. Only the marked volume was reclaimed afterward.
  The four `tests.test_marker_recovery` regressions failed before `c32948b`
  and passed afterward. The creator now locks before publishing fields.
  Bounded cleanup rotates past busy entries while the process lives.
  Restarting the host resets the scan position.
- The standalone live ledger was missing from the credential change guard.
  Three mocked cases failed before `85aa117`. All 11 passed on the fix.
  A request without a generation ID still requires separate billing review.
- When a simulated daemon outage prevented container removal, export
  timeout and cancellation each left the local CLI child running. Both
  disposable child probes exited cleanly after `5c30209`. All 28 Docker
  recovery and marker tests passed, including delayed release and guest
  startup failure. A daemon-side container still attached to a volume
  prevents automatic removal. Check its state after restoring service.
- A v1.1.0 policy reader round-tripped standard and strict policies.
  It rejected the two new model-list fields without modifying the files.
  See [rollback compatibility](SETUP.md#rollback-compatibility).

#### Windows release candidate at `cd3e568`

A fresh checkout and Python 3.11 environment passed pip check, doctor,
582 of 594 discovered tests, and all seven privacy and skill checks.
Six Linux-specific tests, one case-sensitive path test and five symlink
tests skipped on this host. All five Windows junction cases ran.
The separate clean installation and the upgrade from the v1.1.0 tag
both selected 1.2.5. Registration refresh, rollback, reactivation,
MCP identity and unpaid installed smoke passed. The existing installation
was left on its earlier build.

The native project, scripted Zen, MCP stop, parallel recovery and
interrupted billing probes passed. So did the Docker Desktop image build,
isolated backend, isolated project and abandoned verifier probes. Additional
disposable checks on this revision covered the following cases.

- Cancelling dispatch during a real Git checkout drained the started
  operation. It left no worker record or extra checkout. The other worker
  completed normally.
- Cancelling an MCP wait with over 11 seconds left on a scripted 12-second
  HTTP 429 cooldown left a cancelled worker with the refusal recorded.
  Only one task reached the upstream through expiry. The no-ID request
  remained visible in accounting.
- A new MCP process picked up a staged isolated integration with the same
  image ID and verified the same candidate fingerprint. Native dispatch
  failed before prompting. The test released its volumes.
- Rebuilding the Docker Desktop tag made the prior ID unavailable. Only
  disposable fixtures referenced it. A separate project refused the
  missing ID without changing its policy. An explicit local policy update
  resolved the new image. See [image retention](SETUP.md#docker-image-refresh-after-upgrade).

[Run 10](https://github.com/aradhyam219/worker_bridge/actions/runs/52413713232)
at `98a0bff` passed on both systems. Windows passed 587 tests with seven
skips. Ubuntu passed 583 with eleven skips including two new NTFS cases.
Both platforms checked installed launcher and MCP versions against the
package and plugin manifests. A local stale plugin fixture failed that
check as expected. The Codex Desktop app server read the upgraded project
configuration. A global tool listing outside a project did not load it.

The final Linux workflow step exercises a Docker service restart on a
disposable GitHub-hosted VM only. It checks for a local socket, an active
guest and no other running containers. It requires a new daemon PID,
a failed interrupted verification and successful independent verification
of the unchanged candidate. Never run this restart probe on shared Docker.

[Run 11](https://github.com/aradhyam219/worker_bridge/actions/runs/52414603073)
at `bb28735` passed on Windows (587 passed, 7 platform skips) and Ubuntu
(583 passed, 11 platform skips). Both passed seven privacy tests and the
installation and native checks. The Ubuntu Docker daemon PID changed from
1649 to 10714 with a guest active. The interrupted check failed safely.
Recovery reclaimed its resources, preserved an unrelated volume and file,
and verified the unchanged candidate.

#### Follow-up checks after run 11

- Killing the bridge during a provider POST could leave a saved running
  session with an unresolved charge and no replay guard. Restart marked
  it cancelled without restoring the guard. The scripted OpenCode probe
  now kills its own MCP child before an ID and after the first generation
  chunk. Both reopened sessions refused continuation without another
  upstream POST on Windows. The streamed charge settled through metadata.
  A separate settled session continued exactly once on explicit request.
- A crash after saving a replacement supervisor could leave the transferred
  workers one generation ahead. Journal replay now checks the transferred
  workers and completes ownership history before removing the journal.
  Fault injection reproduced the lost generation and verified idempotent
  recovery and refusal of conflicting records.
- Empty Windows suites returned success under `py -3.11 -m unittest`,
  `python -Bm unittest` and `python -Bmunittest` because all three ran as
  scripts. The trusted runner now reports zero tests and fails each form.
  Rebuild isolated images and review the new ID before repinning. Verifier
  label 3 is required for recognized Python test commands.

[Run 12](https://github.com/aradhyam219/worker_bridge/actions/runs/52516773734)
at `ca91bf8` passed on both platforms. Windows passed 615 of 622 tests and
Ubuntu passed 610. The seven and twelve skips were platform-specific.
Both jobs passed seven privacy tests and the hard-stop checks before an ID
and during streaming. The Ubuntu Docker restart and offline dependency
checks passed. Docker Desktop rejected the previous image, then verified
that the rebuilt guest failed both empty and entirely skipped suites and
passed one real test.

A clean Windows installation and a populated upgrade from `v1.1.0` at
that revision passed the installed doctor, registration, MCP and unpaid
smoke checks. Registration replacement preserved an explicit disabled
flag. Rollback and reactivation kept both fixture projects' policy,
supervisor, worker, request and billing records byte-identical. The same
OpenCode session resumed. Three loopback requests at a scripted 0.25 USD
each accounted for 0.75 USD. An earlier fixture restarted its generation
numbering and correctly left one of three requests unmatched. The
successful probe used unique IDs. No paid requests were involved in
either upgrade probe.

Recovery tests also reproduced an interruption after a completed prompt
while the isolated export was pending. Reopening the worker now restores
the recorded outcome and keeps the pending export. Recovered reviewable
workers retain the ownership and generation checks. The verifier
recognizes the dotted `py.test` entry point and counts pytest setup skips.

### Anonymous Zen validation

The offline CI test uses real OpenCode with a local upstream fixture. Live
validation requires a network that permits Zen and a disposable, non-sensitive
project with explicit consent for the selected model.

On Windows the first native Big Pickle trial ended in HTTP 403. The three
anonymous requests had no recorded IDs or usage. An empty request reproduced
Cloudflare [error 1010](https://developers.cloudflare.com/support/troubleshooting/http-status-codes/cloudflare-1xxx-errors/error-1010/).
A descriptive Worker Bridge User-Agent reached the endpoint's model validator.
A fresh native arithmetic assignment at `21ba0a4` was cancelled after more than
three minutes with no completed response. Both of its requests remain unpriced.
A fresh read-only Docker Desktop task at `6ab231f` stopped on a Zen retry
delay. Its two anonymous requests also had no IDs or usage. The exported
diff was empty. The environment was released. None of these three fixtures
allowed a paid route. Consent was revoked after each trial. All seven
anonymous requests remain unresolved. A zero reported total does not prove
the actual charge or the returned model.

Real OpenCode with a local Zen endpoint sent duplicate task prompts after an
interrupted stream or a wrong model, on both Windows native and Docker Desktop.
The gateway now refuses further sends on ambiguous outcomes. At `39a7091`
the six local interruption, mismatch and cancellation exercises each sent
exactly one task, counting background traffic separately. The regression in
`python -m tests.zen_project` also checks that an unresolved interruption
blocks continuation after MCP restart. The scripted zero cost is fixture
evidence only. Keep live checks open until the service returns a validated
completion.

A later Windows Docker receipt check at `1a1948b` used a new synthetic
repository and a route list containing only Zen. The catalog accepted
Big Pickle at zero listed price. The worker stopped on HTTP 429. Neither
of the two anonymous requests returned a generation ID. The export was
empty, the environment was released, the individual model block was
verified and consent was revoked. Across the four live trials, nine
requests remain unresolved. No live price or model identity was confirmed.

The loopback OpenCode check now exercises both token-only usage and an
explicit zero. Previously these receipts were indistinguishable because
the broker always wrote a zero and stored only the requested model.
The ledger now distinguishes response and catalog prices and stores the
validated returned model. The worker and both aggregate views count
unconfirmed prices, including legacy Zen entries.

For each target below, check service access, the returned model ID, tool
continuation, zero cost, cancellation and interrupted streams. Confirm rejection
of paid routes, unrecognized aliases and unsupported protocols.

- [ ] Linux native
- [ ] Linux Docker
- [ ] Windows native
- [ ] Windows Docker Desktop
- [x] Verify consent revocation and individual model blocks from an installed Windows launcher.

### Windows

#### Windows implementation

- [x] Resolve Git and Docker to trusted absolute paths. Exclude the project tree, current directory and relative PATH entries. Windows checks at 1c1bf16 used python -m unittest tests.test_host_tools, including real junctions and nested project paths.

#### Validation for phases 1–3

- [x] Complete a clean install and run the installed smoke test. See Windows follow-up above.
- [x] Refresh existing MCP registrations and confirm the server starts in the trusted installation directory.
- [x] With an editable install pointing elsewhere, confirm both worker and supervisor test the candidate checkout. Reject empty and all-skipped suites.
- [x] Confirm partial policy updates preserve omitted fields. In protected mode, reject unsigned relaxations and approvals for a different change.
- [x] With Docker Desktop, restart the supervisor and confirm the session retains its pinned image and rejects native fallback.
- [x] Confirm cancellation and disconnect both stop the worker process tree.
- [x] Transfer ownership and confirm only the new owner can resume work. Preserve pending changes and charges.
- [x] Move HEAD externally and confirm the supervisor reports drift before dispatch.
- [x] Exercise NTFS file locking and interrupted writes. Confirm competing writers cannot overwrite state and the last valid backup survives.
- [x] In a disposable project, corrupt a state record. Confirm recovery reports the damage and preserves billing history.

#### Validation for phases 4–7

- [x] **Windows / Python 3.11 launcher paths.** Run `preflight` from the installed launcher on a disposable repository. Confirm exit codes 0, 1, and 2. Confirm findings contain locations only. Confirm `--commit` scans the selected snapshot without opening worktree files.
- [x] **Windows / new paths.** Confirm cache roots stay outside candidate checkouts on NTFS. Confirm cleanup paths resolve without following links. Confirm a reparse point inside a checkout blocks cleanup. Confirm bridge-owned parent and leaf naming matches bridge records.
- [x] **Windows / roles.** Exercise broker messages for system, user, assistant, tool, developer, and function roles. Confirm only supported text parts pass. Confirm unsupported content types and unsupported nested fields fail without forwarding. Confirm function tool definitions and function tool calls pass shape validation.
- [x] **Windows / dependencies.** Stage the pinned example wheel on Windows. Build the derived image through Docker Desktop. Run the baked dependency test with no container network. Pin the derived image through the local policy CLI. Confirm the nonroot guest contract still holds.
- [x] **Windows / locks.** Run cleanup preview and apply in a disposable project. Confirm setup and active locks serialize the work. Confirm a stale digest refuses removal. Confirm exact preview ids are required for id-based apply. Confirm damaged records and an interrupted journal block the plan. Confirm accounting records remain after worktree removal.
- [x] **Windows / waits.** Confirm the default wait returns compact progress within a typical client timeout. Confirm per-chat deltas advance only after a successful wait. Confirm a cancelled wait leaves the baseline unchanged. Confirm unresolved charges remain visible in the next delta. Confirm `detailed=true` returns full detail on demand.
- [x] **Windows / cancellation.** Start dispatch beside a healthy worker. Interrupt the dispatch call. Confirm failed dispatch cleanup finishes without abandoning a started mutation. Confirm cancellation of a group wait interrupts owned work. Confirm guest watchdog cleanup after a real disconnect.

#### Operational reliability

- [x] **Windows / recovery automation.** Exercise process exit before and after prompt dispatch, startup queue cancellation, verifier marker file locks across processes, toolkit reconnects and clean-stage revalidation on an advanced revision.
- [x] **Windows / OpenCode.** Force a startup model mismatch on a new session and on resume. Confirm the original process tree exits, the approved model stays pinned and only one prompt reaches the broker. Check refusal with unsettled charges.
- [x] **Windows / Docker Desktop.** Check cold startup, isolated cancellation and preservation of unrelated resources. A real guest started with an invalid operation failed before readiness in under a second. A separate test container held the disposable workspace volume busy through the first removal attempt. The next attempt succeeded after release and left the profile volume intact.
- [x] **Windows / MCP.** Check case-insensitive file and directory overlap warnings, compact recovery guidance and interruption during a provider cooldown. Confirm an expired or cancelled request is never replayed. Repeat the [Linux interruption checks](#linux-interruption-checks) before and after a generation ID arrives. Verify the block survives restart and manual follow-up works after reconciliation.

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

## Implementation evidence

### Post-port follow-up priorities

The [post-port review](POST_PORT_REVIEW.md) assigned high priority to phases
4–6 and low priority to phase 7. The table separates implemented work from
the remaining checks above.

| Phase | Implemented on this branch | Remaining work |
| --- | --- | --- |
| 4. Practical isolation | [Hash-pinned dependency image](ISOLATION.md), nonroot guest, disabled runtime networking, tracked-file preflight and broker payload restrictions | Broader containment evaluation and Windows checks |
| 5. Parallel responsiveness | Blocking dispatch work moved off the event loop. Mutations stay serialized, cancellation drains started work, and policy and revision checks remain in sequence. | Real disconnect and watchdog checks on Windows |
| 6. Overhead and retention | Compact waits and cost deltas, external tool caches, isolated tmpfs caches and preview-first cleanup for closed, clean, bridge-owned checkouts. Unpromoted commits block cleanup and accounting survives. | Paired pilot and resource measurements |
| 7. Modularization and docs | Reporting, telemetry, broker validation, asynchronous dispatch, cleanup and preflight have dedicated modules. | Further extraction as justified |

The v1.0.5 review also raised concerns about generated artifacts, supervision
leases and provider retention. Known disposable artifacts now have explicit
handling. Review leases and compact waits are available. OpenRouter supports
route restrictions and strict ZDR. Anonymous Zen requires separate consent
and is excluded under strict ZDR.

### Linux recovery and Zen checks

At `1a9b62e`, 470 tests passed and one was skipped. A forced pre-prompt
OpenCode exit recovered with a single prompt. The Docker backend check passed,
and a clean integration on an advanced revision triggered verification.
Recovery covers pre-send connection failures and transient verifier setup.
The supervisor still reviews ambiguous work and charges.

At `dd9af7d`, 516 tests passed and one was skipped. The installed smoke test,
live OpenRouter check and offline Zen workflow passed. The cloud network
blocked live Zen inference.

### Linux interruption checks

Tested revision `5c823a5` with disposable repositories. These were manual
fault injections. The host Docker service stayed online.

- **Supervisor death.** Sent SIGKILL to the MCP server during a running
  Docker check. The verifier exited and left a volume and marker. Both
  survived supervisor startup. The next verification reclaimed them and
  passed with the same candidate SHA-256. The source stayed unchanged.
  A separate verifier process kill also preserved an unrelated file and volume.
- **Docker loss.** Killed the disposable Docker environment during one check
  and its daemon alone during another. Both interrupted verifications failed
  during snapshot export. After the daemon-only crash, containerd startup
  timed out and the disposable environment needed a restart. The old volume
  and marker survived that restart. The next verification reclaimed both.
  Fresh checks passed against the unchanged candidate in both cases.
- **Live inference.** Limited each Muse Ember 1.1 run through Google Vertex
  to one request. Closed the upstream connection after receiving content
  in one run and before forwarding the first generation ID in the other.
  Both stopped for attention with unchanged candidate files. With the ID,
  the persisted ledger reconciled to OpenRouter's $0.00028616. Without it,
  the bridge retained one unresolved request. The test harness independently
  looked up that generation and found a $0 charge.
- **Replay reproduced offline.** Run native OpenCode against a scripted
  provider with a five-request limit. On the first tool-enabled request,
  return HTTP 200 and close the event stream either before any data or
  after one content delta, omitting final usage and the completion marker.
  Answer subsequent requests normally. In both cases the third POST repeated
  the first JSON body exactly, with an unrelated request in between.
  The worker reached `ready_for_review` with one unresolved charge.
  The one-request cap prevented a duplicate live charge in these tests.

#### Replay fix verification

With the guard enabled, both scripted interruptions produced one
tool-enabled POST and a separate metadata request. Each worker stopped at
`needs_attention`. Restarting the MCP server preserved the unresolved charge
and blocked `worker_message`. After the scripted provider returned a cost
for the known ID, an explicit follow-up succeeded. The case without an ID
remained blocked. A separate test held a stream open after an error packet
and confirmed the gateway refused a retry before the stream closed.

A live Muse Ember 1.1 worker completed a five-request edit and test through
Google Vertex. Independent verification passed and all five costs were
recorded. Linux discovery ran 523 tests with one Windows-only skip.

### Historical isolation checks (v1.1.0)

The five release-candidate findings were addressed and verified.

1. Failed or cancelled workers can explicitly discard an unexported candidate with a recorded reason. Supervisor closure also has an explicit discard option.
2. A failed export preserves the prompt outcome. Acceptance waits for a successful export.
3. Container limits cover CPU (0.05–16, default 2), memory (128–16384 MiB, default 2048) and temporary storage (16–4096 MiB, default 512).
4. Archive depth, path length and directory counts are bounded. Archive and mirror operations run asynchronously.
5. The isolated relay enforces the request-byte allowance and bounds concurrent work.

The [v1.1.0 release checks](../README.md#tested-through-real-delegation)
recorded 62 passes and one conditional filesystem skip across 63 discovered
tests, plus seven privacy and skill tests. Native MCP, recovery, Docker,
isolated lifecycle and disposable installation checks passed.

Both paid comparisons used Muse Ember 1.1 at High reasoning through Google
Vertex, with matching fixtures and independent verification.

| Trial | Native time | Native cost | Isolated time | Isolated cost |
| --- | ---: | ---: | ---: | ---: |
| Initial log-filter fixture | 14.67 s | $0.001687 | 13.76 s | $0.001184 |
| Release candidate | 18.22 s | $0.001848 | 15.77 s | $0.001351 |

Both release-candidate workers were accepted and closed. These small trials
used an already running Docker engine. Model variability limits conclusions
about isolation overhead.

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
