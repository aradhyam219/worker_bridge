# How Ordo Mentium was built

[Ordo Mentium](../README.md) · [Operating protocol](../ordo_mentium/protocol.md) · [Roadmap](ROADMAP.md)

**What would make a delegated change trustworthy enough to put on your branch?** Ordo Mentium grew around three pieces of evidence. The supervisor needs to see what the subagent changed, which code the tests actually ran and what happened to each paid request.

## Start with a subagent that makes a predictable mistake

The [installation smoke test](../ordo_mentium/cli.py) runs a real OpenCode session against a [scripted provider](../ordo_mentium/provider.py). Its small task is to change a line filter. The [first edit](../ordo_mentium/fixture_script.py) adds case-insensitive matching. The independent verifier also expects inverted matching, so that first attempt must fail. The supervisor sends a correction in the same session and checks again.

That expected failure matters. A verifier that always reports success would pass a conventional happy-path demo. Here it breaks the smoke test. A local script also makes the sequence reproducible without a provider key or a new charge every time a developer runs it.

The [project exercise](../tests/project_ordo.py) takes the next step. It registers a disposable repository, requests edits, resumes the session and tests whether an old acceptance can be reused after the patch changes. This is where the distinction between a conversation and a candidate becomes important. A conversation can continue across edits. Approval belongs to a particular result.

## Follow one request

```mermaid
sequenceDiagram
    participant C as Codex
    participant B as Ordo Mentium
    participant W as OpenCode
    participant R as Local broker
    participant P as Provider via OpenRouter
    C->>B: Assign scope, model and checks
    B->>W: Start the subagent at a known commit
    loop While work remains within budget
        W->>R: Request inference
        R->>R: Check payload, route and policy
        R->>P: Send authenticated request
        P-->>R: Response and available usage
        R-->>W: Return model output
        W->>W: Run permitted tools
    end
    W-->>B: Return the candidate
    B-->>C: Report changes, checks and cost
```

| Boundary | What crosses it | Why it exists |
| --- | --- | --- |
| Codex → [MCP server](../ordo_mentium/server.py) | Assignment, scope, checks and approved settings | One supervisor coordinates unfinished work and reviews outcomes. |
| Ordo → [OpenCode session](../ordo_mentium/acp.py) | Instructions and tool access in a subagent workspace | A correction can reuse the session while preserving the selected model, route and effort. |
| Subagent → [local broker](../ordo_mentium/live_gateway.py) | Model requests, including relevant code and tool output | The broker checks [payloads](../ordo_mentium/broker_payload.py) and [policy](../ordo_mentium/privacy.py), then authenticates the upstream request. |
| Provider → supervisor | Responses, generation IDs and available usage records | Ordo Mentium can reconcile delayed charges and flag missing evidence. |

The diagram covers subagent inference. Codex has its own service connection and usage accounting. Keeping the broker local still means approved content leaves the machine. A local broker also cannot isolate arbitrary code running with the host user's permissions.

## Verify the checkout, then verify the combination

```mermaid
flowchart TD
    A["Subagent submits<br/>a patch"] --> B{"Review and<br/>checks pass?"}
    B -->|No| C["Send findings<br/>to the subagent"]
    C --> A
    B -->|Yes| D["Stage the<br/>accepted patch"]
    D --> E{"Combined<br/>checks pass?"}
    E -->|No| F["Resolve the<br/>integration issue"]
    F --> D
    E -->|Yes| G["Commit on the<br/>supervisor branch"]
    G --> H["Approve commit<br/>and destination"]
    H --> I["Update your<br/>local branch"]
```

Consider the [CSV example](../README.md#example--fixing-a-csv-reader). A parser fix and a regression test can start from the same commit. They touch different files, yet the new test depends on the fix. A scope check can catch overlapping paths. It cannot tell whether the two subagents agree about how to handle an empty last field.

A useful review would keep the original failing input, reproduce the failure on the base revision, then run the same check against the combined change. If a new regression test is expected to fail on the base, the supervisor can stage the implementation first and have the test subagent work against that revision. Weakening the test would destroy the evidence.

Two failures can make a green test result misleading even when the command exits successfully.

- **The wrong import.** An editable installation can point Python at another checkout. [Python verification](../ordo_mentium/python_checks.py) checks import origins for supported test commands.
- **No work ran.** Empty discovery and an entirely skipped suite provide no evidence. [Regression tests](../tests/test_verify.py) exercise both outcomes, including supported unittest and pytest runs.

The supervisor reviews the diff and checks the staged combination. If the base has advanced, the combined result needs current evidence. [Local promotion](../ordo_mentium/integration.py) checks the approved commit and expected destination. Publishing to a remote remains a separate decision.

## Decide when a retry is safe

A subagent can lose its connection between sending a request and receiving the first response. The provider may already have accepted billable work. The absence of a generation ID tells the supervisor very little about what happened upstream.

| Observation | Response | Cost of the decision |
| --- | --- | --- |
| A temporary DNS failure or refused connection proves the request could not be sent | Permit one bounded reconnect | A persistent failure still interrupts the task. |
| A request may have reached the provider, including a stream that stops midway | Block automatic replay and preserve available evidence | The supervisor may need to resolve an unfinished request manually. |
| A generation ID survives but the price is missing | Look up the charge when possible and retain unresolved entries | Reported spend can change after a subagent stops. |

The [interruption probe](../tests/replay_interruption.py) holds a request at the scripted provider, terminates Ordo Mentium and reconnects. It counts upstream requests after recovery. A reassuring status message alone would miss an accidental second charge.

## Choose the execution boundary

Native Git worktrees make parallel changes easy to inspect and work with existing host tools. They share the host user's authority. A malicious test can still read files outside its worktree.

[Docker isolation](ISOLATION.md) uses a pinned image, independent clones, nonroot execution and a scoped inference relay. It adds image preparation, resource management and candidate export. A failed export needs recovery before acceptance. Silently switching to native execution would change the permissions the user approved.

Windows and Linux also need different process and filesystem handling. A Windows junction can make an apparently separate path point into a project. A process can outlive its parent. The [host tool resolver](../ordo_mentium/host_tools.py), [Windows process controls](../ordo_mentium/windows.py) and [Linux guard](../ordo_mentium/_linux_guard.py) address different parts of that problem.

## Use Ordo Mentium to check itself

During the 1.2.5 candidate review, the tracked source tree looked clean, but a wheel built in a reused checkout still contained a removed Python module. A stale copy had survived under `build/lib`. A fresh checkout alone would have missed the defect.

The [build wrapper](../setup.py) now gives each build a temporary directory. The [CI workflow](../.github/workflows/ordo.yml) deliberately leaves a dummy module in the old build tree, installs the package and checks both sides of the boundary. The original file must still exist, and the installed package must exclude it.

That incident illustrates the development method. Delegate a bounded change, review its assumptions, then try to disprove the result through the interface a user actually relies on. The [Windows and Ubuntu run](https://github.com/aradhyam219/ordo_mentium/actions/runs/52651428025) records functional evidence for one revision. Whether delegation saves time or Codex usage across representative projects is a separate [measurement question](ROADMAP.md).
