# Paired benchmark pilot

This note defines one small matched pilot and the five task plan that can follow it.
The comparison follows the savings question in POST_PORT_REVIEW.
No paid pilot run is reported here and no result is claimed.

## Pilot task

The pilot uses a synthetic fixture instead of revision eabe17d.
That choice removes repository history and unrelated project state from the first comparison.
The fixture holds one buggy Python function and one unchanged specification file.
The baseline function only strips whitespace and lowercases the value.
It therefore fails separator and empty value cases in a way both arms can observe.

# Normalize a label

Implement normalize_label in labels.py.

Rules
- Accept only str values and raise TypeError for every other type
- Strip surrounding whitespace and convert the value to lowercase
- Replace each run of whitespace underscores or hyphens with one hyphen
- Remove hyphens at the start and end after replacement
- Preserve every other character
- Raise ValueError when nothing remains after stripping hyphens
- Return the same result when the function is applied to its own output

Examples
- normalize_label("  Hello__World  ") returns "hello-world"
- normalize_label("ALPHA - beta") returns "alpha-beta"
- normalize_label("--One_two--") returns "one-two"

## Exact prompts

Both arms receive the shared prompt text below.
The solo arm then receives only the solo delegation block.
The ordo arm then receives only the ordo delegation block.
The script prints each complete prompt and is the source used for hash checks.

```text
Fix normalize_label in labels.py so it follows every rule in TASK.md.
Change only labels.py and leave TASK.md unchanged.
Do not add files and do not rely on tests in the fixture.
Hidden acceptance tests will be run independently against your candidate.
Explain briefly what you changed when you finish.
```

```text
Delegation
Do the work yourself in this session.
Do not use native subagents or Ordo Mentium subagents.
```

```text
Delegation
Delegate the implementation to one Ordo Mentium subagent through the ordo tools.
Do not use native subagents.
Review the returned candidate yourself in this session before finishing.
```

## Running the pilot

Create two separate fixture copies and use one copy for each arm.
Start a fresh Codex session for the solo arm and another fresh Codex session for the ordo arm.
Send the exact arm prompt once at the start of the matching session.
Record the start time before sending the prompt.
Record the Codex model and effort settings for both supervisor sessions.
Record the subagent model route and effort for the ordo arm.
Freeze the candidate when the arm finishes and do not edit it after evaluation.
Run the hidden evaluator on the frozen candidate and record its JSON output.
Record the end time after evaluation finishes.

```bash
python -B scripts/benchmark_pilot.py prompts
python -B scripts/benchmark_pilot.py make-fixture solo-work
python -B scripts/benchmark_pilot.py make-fixture ordo-work
python -B scripts/benchmark_pilot.py evaluate solo-work
python -B scripts/benchmark_pilot.py evaluate ordo-work
```

The evaluator copies only labels.py into a temporary directory.
It writes the hidden acceptance suite there and runs six tests with the current Python interpreter.
The candidate directory is not mutated by evaluation.
A pass requires all six tests plus a changed labels.py plus the exact allowed file set plus an unchanged TASK.md.
Extra files or a changed specification make the scope check fail.
The evaluator gives each run a thirty second ceiling.

## Quality guardrails

- Use identical fixture copies with base revision synthetic-pilot-1
- Use fresh sessions with no inherited chat history
- Use no native subagents in either arm
- Use one Ordo Mentium subagent in the ordo arm
- Use no Ordo Mentium subagent in the solo arm
- Keep the delegation block as the only prompt difference
- Change labels.py only
- Leave TASK.md unchanged
- Add no files to the candidate
- Count each follow up prompt or correction prompt in corrections
- Count each failed verification attempt and each failed subagent attempt in failures
- Set elapsed and correction limits before either arm starts
- Stop and record failure when a preset limit is reached
- Treat the hidden evaluator result as the acceptance result
- Compare cost or speed only when both arms pass acceptance
- Report a quality mismatch before any cost difference when only one arm passes

## Supervisor Codex telemetry

Start measurement before setup in both arms. Include reading the protocol and skill, planning, dispatch, polling, review, corrections, independent checks and integration. Capture every turn through acceptance or failure. Record the protocol revision and byte size, then use actual cached and uncached token telemetry for the comparison. File size alone cannot establish token cost. Keep Codex usage separate from subagent charges and report incomplete measurements.

Capture the exact thread ID and pilot turn ID for each fresh session.
After the arm ends run the existing launcher reader for that turn.
Keep the full JSON output as raw pilot evidence.
The reader reports input cached input cache write input output reasoning and total tokens.
It also reports models with reasoning effort and any missing or incomplete fields.
A missing counter is recorded in missing_metrics and is never treated as exact zero.

```powershell
python $ordo codex-usage THREAD_ID --turn-id TURN_ID
```

Use the turn form rather than a child form because native subagents are excluded.
The ordo subagent is not a Codex child session and must not be passed as a child ID.
Record the supervisor token object in the codex field of the pilot record.

## Subagent tokens and charges

Call subagent_costs in the ordo session with the selected subagent ID after the subagent stops.
Save the reported cost token totals missing counts and unresolved charge count.
Call subagent_costs again after any pending settlement has had a chance to complete.
Record unresolved charges explicitly when they remain.
Record subagent `unresolved_charges` and subagent `missing_cost` as explicit zero values only after settlement.
Record subagent `reported_cost_usd` equal to the ordo record `provider_cost_usd`.
The reported subagent cost is provider reported OpenRouter spend for the ordo arm.
The solo arm has no subagent charge.
Record solo provider cost as null and list it in missing_metrics unless an exact same scope billing source is available.
Do not convert Codex tokens into money without a recorded pricing snapshot.
Do not subtract subagent spend from Codex tokens or merge the token sets.
Subagent spend is combined only with the ordo supervisor API equivalent in a priced summary.
Overlap between supervisor Codex counters and subagent counters is unverified.
No deduplicated project token total is reported.

## API equivalent pricing

The primary comparison uses one shared pricing snapshot for the solo supervisor and the ordo supervisor.
Supply the records as solo then ordo in that order.
Both runs must carry the same exact `codex.model` value and it must match the pricing `model` exactly.
A priced summary is optional and unpriced summaries keep the legacy behavior with no saving claim.

Create a local pricing JSON file from the official OpenAI pricing page at https://openai.com/api/pricing/ as it applied on the run date.
Copy the exact model identifier and the tier label shown beside the rates you use.
Record the USD price per million tokens for uncached input and for cached input and for output.
Use quoted decimal strings for the rates so the calculation stays exact in Decimal arithmetic.
Replace every placeholder in the template below with a value copied from that page.
Keep the snapshot file with the pilot evidence so the comparison can be checked later.

```json
{
  "model": "exact-model-from-pricing-page",
  "price_date": "YYYY-MM-DD",
  "source_url": "https://openai.com/api/pricing/",
  "tier": "tier-label-from-pricing-page",
  "uncached_input_usd_per_million_tokens": "rate-from-pricing-page",
  "cached_input_usd_per_million_tokens": "rate-from-pricing-page",
  "output_usd_per_million_tokens": "rate-from-pricing-page"
}
```

Use the same published rates for both runs. If a model has different rates by context length or service tier, use a single snapshot only when it covers every request in both runs. Include corrections and retries.

| Measure | Calculation |
| --- | --- |
| Codex API equivalent | ((input − cached input) × input rate + cached input × cached rate + output × output rate) / 1,000,000 |
| Gross Codex savings | Solo API equivalent − supervisor API equivalent |
| Ordo total | Supervisor API equivalent + settled OpenRouter charges |
| Net savings | Solo API equivalent − Ordo total |
| Net savings (%) | 100 × net savings / solo API equivalent |

Output already includes reasoning tokens. A negative saving means delegation cost more. API equivalents estimate token spend at published rates. Subscription quota consumption can differ.

Supply the solo record first. Both runs must pass acceptance with matching prompts, the same exact model and complete pricing counters. The subagent record must report zero for both `unresolved_charges` and `missing_cost`. Its `reported_cost_usd` must match the Ordo record’s `provider_cost_usd`. If these checks fail, the summary leaves net savings blank.

```bash
python -B scripts/benchmark_pilot.py summarize solo-record.json ordo-record.json --pricing pricing.json
python -B scripts/benchmark_pilot.py summarize solo-record.json ordo-record.json
```

The first command above writes the priced comparison and the second keeps the legacy unpriced report.
The ordo settled OpenRouter amount stays separate from both API equivalents in the output.
The API equivalents are hypothetical at snapshot rates and are not a Codex subscription charge.
The subagent model is not repriced because its settled spend is already reported by the provider.
Rates can change over time so the price date and source must stay with the result.
One priced pair still cannot establish a general saving.

## Pilot record and report

Build one JSON record for each arm with the fields required by the evaluator script.
Set prompt_sha256 from the complete arm prompt.
Set common_prompt_sha256 from the shared prompt only.
List every unavailable metric by name in missing_metrics.
The summarize command validates prompt parity and keeps unlike costs separate.
It emits null for any comparison that needs a missing value.

```bash
python -B scripts/benchmark_pilot.py summarize solo-record.json ordo-record.json
```

| Field | Meaning |
| --- | --- |
| prompt_parity | Both records carry the correct shared prompt hash |
| both_accepted | Both hidden evaluator runs passed |
| elapsed_seconds | Wall time from first prompt to evaluator completion |
| corrections | Follow up prompts and correction prompts after the first attempt |
| failures | Failed verification attempts and failed subagent attempts |
| codex tokens | Supervisor tokens from the existing Codex telemetry reader |
| subagent tokens | Ordo subagent tokens from subagent_costs |
| API equivalents | Supervisor tokens priced from one shared snapshot when pricing is supplied |
| settled OpenRouter spend | Ordo subagent spend reported separately from API equivalents |
| gross Codex savings | Solo API equivalent minus ordo supervisor API equivalent |
| net savings | Solo API equivalent minus ordo combined cost when the claim gates pass |
| missing_metrics | Every metric that could not be observed exactly |

Report the evaluator JSON and Codex telemetry JSON beside the summary.
Report subagent_costs output for the ordo arm beside the summary.
State missing metrics in the summary rather than replacing them with zero.
State token subsets without adding cached or reasoning tokens again.
State that one pair cannot establish a general saving.

## Five task plan

| Task | Scope | Acceptance evidence |
| --- | --- | --- |
| 1 pilot | Normalize one label in a synthetic Python fixture | Six hidden unit tests in the evaluator |
| 2 | Merge nested defaults without mutating inputs | Hidden unit tests on a fresh synthetic fixture |
| 3 | Test overlap for naive UTC time intervals | Hidden unit tests on boundary cases |
| 4 | Parse valid log lines and skip malformed lines | Hidden unit tests with fixed sample lines |
| 5 | Order SQLite rows through an allow list | Hidden unit tests against a disposable database |

Run the pilot first and spend no more on the plan until it completes.
Proceed only when prompt parity validates and telemetry gaps are explicit.
Use fresh sessions and identical base revisions for every later pair.
Use one task at a time and keep the same reporting fields for all five tasks.
A later saving claim still needs repeated pairs rather than one result per task.

## Limitations

The synthetic task is intentionally tiny and may not represent ordinary project work.
The evaluator checks the final labels.py file and does not judge chat quality.
Local Codex telemetry can contain missing fields or counter resets.
Subagent charges can settle after the subagent stops.
Requests without a generation ID can remain unresolved.
API equivalents depend on the recorded snapshot and do not measure subscription billing.
Linux is the tested platform for this change.
The script is standalone and is not imported by the runtime.
Windows runtime behavior is therefore unchanged by this pilot material.
No Codex session and no benchmark run were performed for this change.
The unit tests use known good and known bad synthetic candidates only.
