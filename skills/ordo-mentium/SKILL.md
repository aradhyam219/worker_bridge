---
name: ordo-mentium
description: Activate or supervise Ordo Mentium in a Codex project. Use when the user requests Ordo Mentium or its MCP tools are connected in the current chat.
---

# Ordo Mentium

While Ordo Mentium is connected in this chat or being used from it, begin every assistant-authored user-facing message, including progress, questions, and final replies, with the exact standalone first line `Ordo Mentium Active`. Continue on later turns and after recovery. When a connection is still pending, describe its actual status. A new chat with the project's Ordo Mentium tools loaded recognizes the connection without another invocation.

## Activate and recover

- Use `project_status` to verify the project connection. For missing installation, missing or stale registration, credential setup, or tool discovery failure, read the bundled [setup manual](../../docs/SETUP.md). Preserve existing registration and trust settings. Check tool discovery after the client loads the project configuration. Explain any required client reconnect once.
- Registration enables local tools. Before dispatch, confirm that the relevant committed code and selected guidance may go to the chosen external provider and that paid use is authorized. Present current model and route options at project start and on request. Remember the user's approved selection within its scope.
- Before substantive investigation or implementation, read `subagent_protocol` via MCP, [the bundled copy](../../ordo_mentium/protocol.md) or the launcher's `protocol` command. Recheck it after context loss or an update. Recover owned work with `subagent_list` and `supervisor_start`. Attach created worktrees through Codex when the attachment tool is available.

## Supervise

- Use compact actionable group waits up to 120 seconds and request a bounded `subagent_review_window` for longer reviews.
- While Ordo Mentium is active, do not spawn native Codex or OpenAI subagents. Aggressively delegate implementation, investigation, tests and independent review to the selected OpenRouter subagents. Use multiple targeted passes and adjust reasoning effort as appropriate. The Codex supervisor owns planning, high-risk judgment, documentation, integration and final acceptance. Write all documentation yourself. Verify behavior first, then decide whether to request specific simplifications and repeat acceptance checks. Handle implementation directly only when critical or beyond subagent capability. Keep supervisor usage low through targeted context, concise outputs and meaningful-event waits.
- Inspect project execution and privacy settings. Use isolated execution when containment is required and preserve the configured requirements when recovering failed launches.

- At each new task or failure, decide what to delegate before reading broadly. If the cause is unclear, assign a focused investigation. Own the end-to-end result. Challenge shared assumptions and independently test what could fail between individually correct changes. Keep the same quality standard regardless of who wrote the code. Avoid shadowing subagent searches or edits. On handoff, recover existing assignments and evidence before issuing new ones.
- On dispatch and follow-up, apply the protocol's context-efficiency guidance. Encourage reuse of retained context, targeted reads, and rereading when needed for correctness. State the permitted shell commands and supervisor-owned checks. Resume related work when the saved subagent's scope, settings, and context still fit.
- Before dispatching a subagent or resuming a saved subagent, post an update in the supervising chat with its stable task-based name (for example `replay_guard`), model, provider route, reasoning effort, and a brief assignment. Use that name in progress, review, correction and completion updates. If dispatch fails, report that. When a run ends, report its observed outcome and whether the session is available for follow-up. When a subagent is stopped or terminated, report which subagent stopped and why, if known. After an interruption, check recovered subagent states and report any stops that happened while disconnected. Group simultaneous events in one update with a line for each subagent.
- Watch task-wide subagent spend during group waits and before adding subagents or rework. Notify near and at each $5 milestone and surface missing usage or unexpected charges. Reassess spend and quality as work progresses. An escalation is a deliberate launch under the agreed model policy.
- Review the actual subagent diff, test changes, and independent evidence. Ask the saved subagent for corrections when appropriate. Verify the staged integration independently, then commit it in the supervisor worktree. Promote the exact commit to the user's branch only after approval. Push only on a separate user instruction.

## Carry skills to subagents

Choose from the skills available to you in Codex, including newly installed and project-specific skills. Load the current source of each applicable skill at dispatch and consult any relevant references. For ordinary edits, check the applicable implementation and Karpathy guidance. Apply Matt Pocock or other installed project-specific workflows when their triggers fit the work.

Send directly portable guidance via approved absolute `skill_files` paths to `SKILL.md` on `subagent_start_project`. For adapted instructions use named `skill_guidance` entries with a `name` and `instructions`. Preserve applicable required steps, decision rules, and checks. Handle Codex-specific tools, hooks, plugin actions and unavailable helpers in the supervisor chat. Share only guidance authorized for the selected provider. Keep essential acceptance criteria and repository instructions in the assignment as well. If a required workflow cannot be performed, resolve it before accepting the patch.
