# Worker Bridge roadmap

[Worker Bridge](../README.md) · [How it was built](HOW_IT_WAS_BUILT.md) · [Changelog](../CHANGELOG.md)

The immediate goal is a dependable release for Windows and Linux x64. The next question is when delegation earns back the time, money and supervision it takes. The stages below describe proposed priorities and decision criteria. Only the candidate has implementation evidence.

## 1 · Validate and release the 1.2.5 candidate

**Status · Candidate tested, release pending**

The [candidate CI run](https://github.com/aradhyam219/worker_bridge/actions/runs/52584508194) covers installation, registration, independent verification and interrupted requests on Windows and Ubuntu. Ubuntu also exercises isolated execution and Docker daemon restart recovery.

Before release, review the final diff and [upgrade and rollback guidance](SETUP.md#rollback-compatibility), confirm the intended revision has passing checks, and obtain explicit approval to merge and publish. If the candidate changes, revalidate the revision intended for release.

One platform distinction remains important. Windows Docker Desktop lifecycle checks and an Ubuntu daemon restart exercise different failure modes. Reproduce a daemon restart during verification on a disposable Windows host before claiming equivalent coverage. Check that the candidate survives, abandoned resources are reclaimed and unrelated resources remain intact.

## 2 · Measure the value of delegation

**Status · Proposed evaluation**

Start with the [paired pilot](PAIRED_BENCHMARK.md). Give Codex alone and Codex with workers the same starting revision, task and independent acceptance test. Use fresh sessions. Keep failed attempts and corrections in the results.

| Question | Evidence to collect |
| --- | --- |
| Did the result work? | Independent acceptance, missed defects and regressions |
| How much attention did it need? | Supervisor usage, intervention count and correction rounds |
| What did it cost? | OpenRouter charges through acceptance, including rejected work and unresolved entries |
| How long did it take? | Elapsed time through review and integration, including retries |

Keep subscription usage and provider charges separate. If either arm has incomplete evidence, flag the comparison. Expand to several representative tasks only after the pilot produces reproducible measurements. Publish workloads where direct work wins alongside those where delegation helps.

## 3 · Find useful limits for parallel work

**Status · Proposed after the baseline**

Compare a single worker with gradually larger groups on independent changes, then on tasks that share interfaces. Record provider throttling, queue time, local CPU and memory pressure, Docker startup, conflicting edits and time spent reviewing results.

Recommend a higher concurrency level only where independently accepted work finishes sooner without increasing missed defects or unresolved charges. If review becomes the bottleneck, test smaller groups and better task boundaries first.

## 4 · Explore delegated review for 2.0

**Status · Research direction**

Compare direct Codex review with group reviewers who consolidate evidence and escalate disagreements. Evaluate an additional cross-group reviewer only if the simpler design leaves a measurable gap. Codex would retain final verification, integration and promotion decisions.

Use identical patches with known defects and clean controls. Measure missed defects, false alarms, correction cycles, latency and total cost per accepted task. Include a reviewer outage and a misleading summary to test whether the supervisor can still reach the original evidence.

A new layer earns its place only if it improves results over direct review under comparable conditions. Until then, group sizes, reviewer models and throughput targets remain open questions.
