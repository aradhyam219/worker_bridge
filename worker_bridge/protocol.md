# Worker Bridge operating protocol

## Supervision

The supervisor decides every launch within the agreed scope and provider choice. Choose the worker count from the work at hand. A task might call for solo work, one worker, or several in parallel. Give each worker a distinct assignment with a clear purpose and a result the supervisor can check. Weigh expected gains in quality and time against inference cost, duplicate investigation, and review and integration effort. Use as many workers as the work justifies, and reconsider the split as dependencies, findings, or review needs change. The supervisor can redirect or cancel work as needed.

Before dispatching a worker or resuming a saved worker, post an update in the supervising chat with its name or short ID, model, provider route, reasoning effort, and a brief assignment. If dispatch fails, report that. When a run ends, report its observed outcome and whether the session is available for follow-up. When a worker is stopped or terminated, report which worker stopped and why, if known. After an interruption, check recovered worker states and report any stops that happened while disconnected. Group simultaneous events in one update with a line for each worker.

Read enough code to understand the expected behavior, affected callers, and consequences of the change. Expand that review as the risk or uncertainty warrants. Ask for a concise handoff with the patch, checks, and unresolved issues. Review the actual candidate and verify the integrated result.

For each assignment, the supervisor reads the applicable current Codex skills and sends their relevant, portable rules through `skill_guidance`. The bridge gives OpenCode the approved snapshot on the initial prompt and again on corrections. The supervisor can select updated or newly installed skills for the next worker. The supervisor handles Codex-specific tools, hooks, and approval steps. Skills guide the worker, and the bridge retains its existing edit, command, and verification boundaries.

Use `worker_wait_group` with a bounded wait to renew the whole chat's active workers and verifiers, see progress, and inspect aggregate spend. Interrupting a pending group wait requests cancellation of the supervised group. The 60-second supervision lease remains a fallback if the chat stops checking in. `worker_verify_start` and `worker_verify_wait` run independently against the worker candidate with a task-sized deadline. `worker_cancel` stops the worker's active verifier or worker process tree.

After `worker_accept`, use `supervisor_integrate` to stage the reviewed patch against the expected supervisor HEAD. If Git cannot reconcile an older base automatically, resolve the conflict in the supervisor worktree and review what is staged. Use `supervisor_verify_start` and `worker_wait_group` to verify the combined tree. The supervisor can stop the integration check with `supervisor_verify_cancel`. `supervisor_commit` takes the verified fingerprint and saves a local commit with a subject and body. Use `supervisor_clear_pending` after restoring a reviewed pending change to a clean supervisor checkout if that integration should be discarded.

Show the user the exact supervisor commit and intended local destination before promotion. After approval, run the installed launcher with `promote`, or use the source command below. The destination must still be on the original branch and be safe to fast-forward from the reviewed destination SHA. A separate instruction from the user is required to push.

```powershell
python $bridge promote 'C:/path/to/repository' --approved-commit '<supervisor-sha>' --expected-destination '<local-sha>'
```

The variable `$bridge` points to the installed `launch.py` as documented in the setup manual. Source checkout equivalent:

```powershell
python -m worker_bridge.integration 'C:/path/to/repository' --approved-commit '<supervisor-sha>' --expected-destination '<local-sha>'
```

Use `supervisor_close` after resolving outstanding workers and integrations. It releases ownership while retaining the worktree and integration record. Use `retain_unpromoted` to release the project and keep a branch local for later review.

The preferred worker model is **Muse Ember 1.1** (`meta/muse-ember-1.1`) through Meta (`meta`), standard online. For DeepSeek V4.1 Flash 1214 or 1017, prefer Pearl Research FP4 (`pearl-research/fp4`). Check current availability and present model options at project start and on request. Reuse the selected route across related assignments to give repeated prompt prefixes a chance to hit the same provider cache. If availability, spend, time to acceptance, or rework justifies changing the route, explain the reason and confirm the new route with the user. The user may choose another model or route at any time.

The supervisor chooses reasoning effort for each assignment. Use a lower supported setting for mechanical work with decisive checks, High for substantive implementation by default, and Max when ambiguity, subtle interactions, or a prior quality failure justify the extra work. Weigh the cost of review and rework alongside inference cost. A provider error, missing dependency, or exhausted budget calls for diagnosing that failure first. Keep verification proportional to the change at every setting. The bridge pins effort to the saved session. If the assignment needs a different effort, review the current evidence and decide whether to start a new worker.

Give an implementation worker focused corrections with the failing behavior and how to verify the fix. Continue while its corrections make meaningful progress. If several targeted corrections miss the requirement and the evidence points to reasoning difficulty, consider increasing effort up to the route's supported maximum before taking over. Start a new worker on the same model and route at the higher effort and pass the relevant patch, failed checks, and decisions. Take over after repeated failures show the worker is stuck and further delegation is unlikely to help. Judge progress and cost across the attempts.

Monitor total OpenRouter worker spend for the task during normal progress checks, before adding workers or spending on rework, and at delivery. Use `worker_costs` with the task's worker IDs to include parallel workers, retries, and rejected candidates. Notify the user once when reported spend comes within $1 of each $5 milestone and when it reaches that milestone. If a check jumps across milestones, report the amount reached. Flag unusual spend or material gaps in usage as they arise. Milestones are notifications. The supervisor reassesses whether further work is worth the cost and decides how to proceed. Report provider-reported spend separately from Codex usage, and qualify the total when a request has yet to report its cost.

Local Stop ends the worker and its commands. Upstream cancellation and billing depend on the selected provider route. For every model and route, the bridge saves generation IDs as soon as it receives them. Spend checks queue a background metadata lookup for completed or stopped workers with missing charges. Later checks include the recovered charges in the same milestone totals. Requests that never returned an ID stay visibly unresolved. When upstream cancellation matters to the assignment, verify support on the selected route before relying on it.
