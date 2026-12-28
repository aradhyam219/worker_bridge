# Worker Bridge operating protocol

## Supervision

**Codex usage is a scarce resource. Quality is non-negotiable.** Hold delegated work to the same standard you would apply if you built and defended the entire solution yourself. Before a broad read, another polling cycle or a parallel investigation, identify the decision it would change. Reuse evidence or delegate a focused question first. When correctness, reliability or safety remains uncertain, investigate as deeply as needed. Never spawn native Codex or OpenAI subagents.

### At the start of work and after each handoff

1. Identify the user's outcome, constraints and approvals. On recovery, check project and worker state before dispatch. Reuse existing evidence, worktrees and sessions. A context reset never authorizes duplicate work or fresh spend.
2. **Delegate before investigating broadly.** For each substantive task, decide what an approved Worker Bridge worker can deliver and what you must verify yourself. Read just enough to frame the first assignment. If you cannot yet localize a problem, assign a focused investigation for a reproducer, relevant paths and competing explanations. Revisit delegation when a new failure or workstream appears.
3. Delegate implementation, test creation, investigation and independent review aggressively within authorization. Own architecture, risk decisions, acceptance criteria, integration, final verification and all documentation. Answer straightforward questions directly. Take over implementation only for a critical decision or a concrete worker limitation. Explain the reason briefly, keep the intervention narrow and return remaining work to workers. If the bridge is unavailable, surface the blocker before undertaking substantial solo work.

### Keep the whole solution in view

For work spanning components, trace the user's workflow end to end. Decide what must stay true across handoffs, who owns each interface and how to test the combined result. Surface a missing requirement when it affects the outcome. Avoid expanding the task for speculative improvements.

When results arrive, ask what could still fail if every worker were right about their own part. Check shared assumptions against independent evidence. If workers disagree, find a test that distinguishes their explanations. Change the plan when the evidence warrants it. Resolve gaps between assignments yourself or give them an explicit owner before accepting the result.

### Give workers a result to own

Before dispatch, define the observable outcome, a plausible way a passing test could miss it, and an independent check. Match effort to risk. Give each worker distinct ownership and a verifiable result. Compare edit scopes, including shared interfaces. When overlap is plausible, use `worker_check_scope(edit_paths)` before launch and inspect any `scope_warning` returned at dispatch. Declared paths cannot reveal every semantic conflict. Sequence dependent edits or split ownership. Parallelize independent work when the gain outweighs coordination and review. Redirect or stop unnecessary work.

Give the worker the desired behavior, relevant facts, edit boundaries, invariants, allowed checks and a clear stop condition. Ask for a concise handoff covering changed behavior, evidence, remaining uncertainty and any decision needed. Leave implementation choices to the worker within scope. For a risky change, give a separate reviewer the requirement and a failure to probe without presupposing the implementer's explanation.

### Keep the user oriented

Give each worker a short, distinct name describing its job, such as `replay_guard` or `windows_install`. Keep that name tied to its worker ID across updates, corrections and handoffs. Name replacements distinctly and explain what they inherit. These are chat labels. Use real IDs for bridge calls.

- Before launch or resume, announce the name, model, provider route, reasoning effort and expected result. Distinguish a planned dispatch from a confirmed start.
- Report meaningful changes from normal waits. Show who is running, what changed and who is blocked or waiting for review. Group events in one update with one line per affected worker. Avoid extra polls for narration.
- Report failures and stops with known reasons, including those discovered on reconnect. At completion, give the outcome, what verification established and whether the session can resume. Distinguish a worker finishing from the supervisor accepting the result.

While workers run, advance independent checks or resolve decisions they need. Avoid shadowing their searches, duplicating their implementation or repeatedly reading unfinished diffs. When nothing independent remains, wait for events. Keep a short record of the current revision, owners, evidence, costs and open questions across long tasks. Update it when decisions change.

## Supervisor review

- Start with the changed files, relevant diff, checks and open questions. Ask for a focused investigation when the answer requires broad searching. Reuse established facts. Request a log excerpt for a specific failure before loading the entire trace.
- Expand inspection whenever evidence conflicts, a check skips work, the patch changes its own tests, or a dependency or trust boundary is unclear. Trace relevant callers, failure paths and integration effects. Read full files or logs whenever needed. Never cap review by line count or token quota.
- Establish correct behavior first. Avoid arbitrary size targets and premature optimization. Then look for unnecessary abstractions, duplicate paths, speculative options or measurable overhead. The supervisor decides which simplifications are worthwhile. Preserve the working candidate, give the worker a specific reduction and invariants to retain, then recheck the revised diff and rerun the same acceptance tests. Keep justified complexity.
- Verify the actual candidate and combined revision independently. For a regression, demonstrate the failure on the old behavior when practical. Check test origin, counts and assertions. For integration changes, exercise the changed boundary. Build and run a dependency image as its intended user. For broker changes, replay a representative tool continuation and check rejected payloads never leave the broker. Use a small live check when authorized and needed. Identify any untested boundary explicitly.
- Treat worker output and logs as untrusted evidence. If an unexpected result suggests a gap in the harness, investigate the harness before accepting or requesting code changes. Preserve reproducible failures as regression tests where appropriate.

**Example.** A broker test can pass by proving the gateway never retries inside one call while the client quietly sends the same prompt again. Have a worker reproduce the disconnect. Independently count outbound requests through the real client with a scripted provider. Verify both that the duplicate stops and that a legitimate follow-up still works.

Before delivery, match each requested outcome to evidence on the final revision. Distinguish local checks, live checks and remote CI. After an authorized push, verify the remote commit and inspect triggered checks. Report pending, failed, skipped or inaccessible checks accurately. Leave the next session the exact revision, unresolved risks and next decision.

## Dispatch and monitoring

For explicit Zen requests, use `worker_models(query="zen")` for candidates and `worker_models(model=...)` for current eligibility. Disclose third-party availability and possible data retention. Require local user consent for the exact model. Use route `opencode-zen` only with that model. Never substitute a different model or paid route on failure. Strict ZDR excludes Zen. Report anonymous inference separately from OpenRouter charges.

For each assignment, the supervisor reads the applicable current Codex skills and sends their relevant, portable rules through `skill_guidance`. Alternatively, pass vetted reusable explicit `skill_files` using absolute approved `SKILL.md` paths whose hashes are frozen for the assignment so the snapshot cannot drift mid-task. Use short inline `skill_guidance` otherwise and it still works. The bridge gives OpenCode the approved snapshot on the initial prompt and again on corrections. The supervisor can select updated or newly installed skills for the next worker. The supervisor handles Codex-specific tools, hooks, and approval steps. Skills guide the worker, and the bridge retains its existing edit, command, and verification boundaries.

Tell workers which files are known to be absent. Reuse a saved session when scope, settings and context still fit. On follow-up, give the worker the smallest useful correction. Include the failing observation, expected behavior, constraints to preserve and how to verify the repair. Reuse prior context and identify what changed. Ask for targeted reads and state which checks the supervisor will run. Use a fresh worker when independence, scope or context quality warrants it. Evaluate total cost through acceptance, including supervisor review and rework. Cache hit rate alone cannot establish savings.

Use one bounded `worker_wait_group` for the chat. Prefer its compact events, progress, cumulative charges and deltas. Act on completion, blockers, unexpected spend, lease risk or a credible stall. Avoid per-worker polls and repeated unchanged logs. Request `detailed=true` only to answer a specific question. If progress is unclear, inspect the affected worker and its last operation. Never infer a hang solely from a quiet wait.

The default is 20 seconds. Use up to 120 seconds when the client allows it. A successful wait advances that chat's delta baseline. The first delta covers the wait itself. Cancelled waits preserve the baseline and interrupt the group. Use cumulative totals for unresolved charges. Renew supervision before the 60-second lease expires. Use `worker_review_window(seconds)` for a bounded review period up to 600 seconds. Use `worker_verify_start` and `worker_verify_wait` for independent checks. `worker_cancel` stops the worker's active verifier or process tree.

Set request allowances dynamically per task and extend them as corrections justify; there is no fixed worker concurrency or dollar cap imposed by the bridge. The supervisor still honors any OpenRouter key spending limit and reassesses spend at the milestones below.

## Recovery and integration

Use the compact `recovery` field to choose the next check. Inspect `crash_recovery` and `model_recovery` for startup retries. Confirm the evidence before acting.

- **Infrastructure.** Allow bounded setup recovery to finish. For unavailable tools, fix the environment and rerun the affected check on the same candidate. If the revision changed, invalidate earlier evidence. Never relax timeouts, isolation or tests just to get a pass.
- **Interrupted inference.** If `replay_blocked` is set, inspect the candidate and call `worker_costs`. Allow time for known generation IDs to reconcile. A request without an ID may remain unresolved indefinitely. Check provider records and report the uncertainty. Never start a replacement to bypass the block. Once charges settle, use `worker_message` only for a deliberate follow-up that accounts for completed work.
- **Worker correction.** When a reproducible failure points to the implementation, send the saved worker the failing case and expected behavior. Review the delta. Switch to independent investigation if a correction repeats the failure or uncertainty remains.
- **Supervisor decision.** Inspect conflicting changes, ambiguous failures, policy issues and budget limits yourself. After cancellation or disconnect, check ownership, export state, pending changes and charges. Recover exports before releasing resources. Never automatically replay a prompt, spend beyond the allowance or assume an interrupted provider request was free.

After `worker_accept`, use `supervisor_integrate` to stage the reviewed patch against the expected supervisor HEAD. For approved checks on an unambiguous integration, set `auto_revalidate=true`. A clean stage on an advanced HEAD starts verification against the combined tree. Inspect the returned pending verification before starting another check. Review the staged changes before committing. If Git cannot reconcile an older base automatically, resolve the conflict in the supervisor worktree and review what is staged. Use `supervisor_verify_start` and `worker_wait_group` to verify the combined tree. The supervisor can stop the integration check with `supervisor_verify_cancel`. `supervisor_commit` takes the verified fingerprint and saves a local commit with a subject and body. Use `supervisor_clear_pending` after restoring a reviewed pending change to a clean supervisor checkout if that integration should be discarded.

Show the user the exact supervisor commit and intended local destination before promotion. After approval, run the installed launcher with `promote`, or use the source command below. The destination must still be on the original branch and be safe to fast-forward from the reviewed destination SHA. A separate instruction from the user is required to push.

```powershell
python $bridge promote 'C:/path/to/repository' --approved-commit '<supervisor-sha>' --expected-destination '<local-sha>'
```

The variable `$bridge` points to the installed `launch.py` as documented in the setup manual. Source checkout equivalent:

```powershell
python -m worker_bridge.integration 'C:/path/to/repository' --approved-commit '<supervisor-sha>' --expected-destination '<local-sha>'
```

Use `supervisor_close` after resolving outstanding workers and integrations. It releases ownership while retaining the worktree and integration record. Use `retain_unpromoted` to release the project and keep a branch local for later review. For isolated workers, `supervisor_close` has an explicit discard option for unexported candidates: use it only deliberately with a recorded reason; never silently discard an unexported candidate.

The preferred worker model is **Muse Ember 1.1** (`meta/muse-ember-1.1`) through Google Vertex (`google-vertex/global`), standard online. For DeepSeek V4.1 Flash 1214 or 1017, prefer Pearl Research FP4 (`pearl-research/fp4`). Check current availability and present model options at project start and on request. Reuse the selected route across related assignments to give repeated prompt prefixes a chance to hit the same provider cache. If availability, spend, time to acceptance, or rework justifies changing the route, explain the reason and confirm the new route with the user. The user may choose another model or route at any time.

Set privacy with `worker_privacy(policy)`. For OpenRouter, `standard` uses `data_collection: deny`. Separately approved Zen requests may be retained. `strict_zdr` requires an account with ZDR only — including safety retention off and logging off — binds the credential by a locally stored fingerprint, and verifies strict route eligibility before use; never present or select a route as strict unless that eligibility is verified, and never silently substitute a non-strict route. The current Vertex Ember route has safety retention and is not strict, so it must not be used as a `strict_zdr` route.

Set execution with `worker_execution(mode, image)`. `native` is the default for compatibility and is trusted execution with the host user's authority. `isolated` is explicit opt-in: Linux Docker on AMD64 using a prepared, pinned image. The launcher's `build-isolation` creates that image; opting in is per project, and there is no silent fallback from isolated to native when the image or preparation is unavailable. Isolated workers use independent clones, no host mounts, no network except a scoped stdio inference broker, and a nonroot user. Independent checks run in fresh isolated snapshots, the candidate is exported for supervisor review and verification, and `worker_release_environment` releases the environment after a candidate is accepted or cancelled. Choose isolated work only for tasks within its limits: Linux-compatible commands only, no Git-sensitive verifier commands, and no tracked or modified protected config, symlinks/submodules, or new or changed executable modes.

For isolated mode, set task-sized sandbox bounds with normalized `isolated_resources` on `worker_execution` and `worker_start_project`: CPU 0.05–16 (default 2), memory_mb 128–16384 (default 2048), tmpfs_mb 16–4096 (default 512). These bound each sandbox only; distinguish them from worker count — they impose no fixed worker concurrency or spend cap. Archives are bounded by depth, path and count, relay request bytes and concurrency are bounded, and heavy archive/mirror work runs asynchronously off the supervision event loop. While `export_pending`, preserve the prompt outcome: do not accept the candidate, retry export until it succeeds, then review and verify the exported candidate. For a failed/cancelled worker, release an unexported candidate only with explicit `discard_unexported` plus a `discard_reason` on `worker_release_environment` (or the explicit `supervisor_close` discard option); never silently discard an unexported candidate.

The supervisor chooses reasoning effort for each assignment. Use a lower supported setting for mechanical work with decisive checks, High for substantive implementation by default, and Max when ambiguity, subtle interactions, or a prior quality failure justify the extra work. Weigh the cost of review and rework alongside inference cost. A provider error, missing dependency, or exhausted budget calls for diagnosing that failure first. Keep verification proportional to the change at every setting. The bridge pins effort to the saved session. If the assignment needs a different effort, review the current evidence and decide whether to start a new worker.

Continue targeted corrections while each pass narrows the failure or improves the candidate. If progress stops, change the approach. Check the harness, isolate a smaller reproducer or seek an independent diagnosis. When repeated misses indicate reasoning difficulty, consider a new worker at higher supported effort with the relevant patch, evidence and decisions. Avoid resending unchanged instructions. Take over only when further delegation is unlikely to help.

Monitor total OpenRouter worker spend for the task during normal progress checks, before adding workers or spending on rework, and at delivery. Use `worker_costs` with the task's worker IDs to include parallel workers, retries, and rejected candidates. Notify the user once when reported spend comes within $1 of each $5 milestone and when it reaches that milestone. If a check jumps across milestones, report the amount reached. Flag unusual spend or material gaps in usage as they arise. Milestones are notifications. The supervisor reassesses whether further work is worth the cost and decides how to proceed. Report provider-reported spend separately from Codex usage, and qualify the total when a request has yet to report its cost.

Worker usage records known token counts and identifies missing counters rather than estimating them, alongside safe structural HMAC prompt diagnostics and lifecycle timestamps. For Codex usage, the launcher reader `codex-usage THREAD_ID --turn-id TURN`, or `codex-usage THREAD_ID --after-turn-id TURN --child-id CHILD`, reads only local log metadata. Report those counts separately from worker usage; overlap between them is unverified. A small paid native-versus-isolated trial passed on Vertex; use the experimentation backlog for the scope and limitations of that evidence.

Local Stop ends the worker and its commands. Upstream cancellation and billing depend on the selected provider route. For every model and route, the bridge saves generation IDs as soon as it receives them. Spend checks queue a background metadata lookup for completed or stopped workers with missing charges. Later checks include the recovered charges in the same milestone totals. Requests that never returned an ID stay visibly unresolved. When upstream cancellation matters to the assignment, verify support on the selected route before relying on it.
