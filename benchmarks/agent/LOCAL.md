# A small local policy on the emend gym

This comparison uses [Qwen3-1.7B Q8_0](https://huggingface.co/Qwen/Qwen3-1.7B-GGUF/tree/90862c4b9d2787eaed51d12237eafdfe7c5f6077)
through [llama.cpp](https://github.com/ggml-org/llama.cpp/tree/d2b107c85f86c8d1c287da126690b0e99f4fad22).
The Linux gym host runs all tools, tests and Lean checks. Only ordinary
chat requests with a JSON response schema go to the inference process.
Neither Pi nor a hosted model is involved.

## Three controls

| Arm | Information and actions |
|---|---|
| `direct` | Task and starter, one JSON answer containing just the file or proof. No tool list or feedback. |
| `raw` | File editor and public checks, or proof checker and name lookup. |
| `emend` | File edits add `rewrite` and repeated-call summaries. Proofs add `goals` and expand lookup where available. |

Both `raw` and `emend` run the [emend MCP server](README.md#which-tools-can-the-model-use).
The names match the archive fields. Both have just `write` on standard I/O problems.
Every arm uses a fresh environment and the same independent grader. For
`direct` the controller submits the answer through the `raw` environment
**after** generation, using `write` or `prove` and then `finish` if needed.
The model gets no further turn. For the interactive arms the grammar
comes from the live MCP listing. Only observations go to the model.
The two interactive arms share instructions. We compare the full loop
with one answer. Then we measure what adding `rewrite` or `goals` to
the loop does.

Use the original 40 calls, 16 proofs, 12,000 total output tokens and
900 seconds per episode. Each request uses the remaining output budget.
A context limit, incomplete generation or exhausted budget ends the run
and grades the current state. Count every token, including repeated
input and failed sessions. The 32,768-token context has no automatic
shifting. Require zero cached tokens on every request. Rotate the three
positions within each language and suite. Never redraw a model loss.
Resume only between complete triples. The controller refuses a partially
completed task.

Check the deadline before requesting an answer and again before submitting
it. An in-flight request can finish later for token accounting. Charge its
tokens and grade the state as it was before that answer. Invalid JSON and
responses outside the offered schema also consume tokens and end the
episode. A transport failure with no usage interrupts the study. Inspect
the partial directory before any further runs.

When resuming with `--resume`, keep all other flags, the model, server
settings and the gym build unchanged. All existing task directories must
pass validation before the next generation. A published archive is never
overwritten. The offline check reconstructs the exact request and the
allowed actions on each turn. Add `--replay` to verify the observations,
submissions and rewards against the pinned toolchain.

The greedy development run uses all 17 dev tasks and seed 412721.
This small set is for interface tuning. Keep it separate
from final scores. Use all 194 original test tasks for the primary
comparison. Report the 73 challenge tasks separately. Freeze the policy
before either test. Report every arm, with wins and losses on matched
tasks and a paired 95% bootstrap interval over whole families. These
intervals measure task mix, with one sample per task and arm.

### Development protocol

The exploratory run at `a0a76bd` used greedy decoding. On its first
topology exercise both interactive arms used their output allowance
without completing a JSON action. A client timeout later interrupted
the run. The 240-second socket timeout could expire while three long
responses queued behind one GPU slot. The interrupted run yielded 12
complete triples and one `raw` episode on a thirteenth task.
All 37 saved episodes replayed exactly. They included one success in
`raw` and 1,474,888 tokens across all arms. The interrupted request
returned no token counts. These observations are excluded from selection and scoring.

At `abfcff0`, a sampled proof with over 100 errors triggered Lean's
command-line diagnostic cap. Lean exited before the helper could return
the rejection. This interrupted the run after 28 saved episodes, including
one success each in `raw` and `emend`, using 2,256,125 tokens. All 28 replayed
exactly. The partial episode is missing from that count. This second
interrupted study is also excluded. The verifier now lets Lean report
all diagnostics and always requires the normal verification receipt.

Use the same build at `8530aef` for both complete pilots and subsequent
evaluation. The gym implementation hash is
`19d708ad78049e91fb1d9a4d9ba9e169bdea4f54e48bf0e7d6b685eef1c9cf90`
and the SHA-256 of `benchmarks/local_mcp.py` is
`4cb5433f0e0a7eae0f7a51cb196ac82a28356f3d060a1412713323a99e4a1950`.
The controller allows 900 seconds for transport and
applies the 900-second episode deadline separately, including time
spent in the queue. Start both pilots afresh, preserving the full task
list and greedy seed. Compare greedy against `--sampling qwen` with seed
413321 on all 17 tasks. For the sampled policy use the
[publisher's non-thinking settings](https://huggingface.co/Qwen/Qwen3-1.7B-GGUF#best-practices)
with temperature 0.7, top-p 0.8, top-k 20, min-p 0 and presence penalty
1.5. Pair each turn's seed across the three arms. This pilot also keeps
the tool name first in the action history to match the response grammar.
Choose between these settings by the total verified count across **all
three** arms, breaking ties by fewer incomplete responses and then lower
total usage. The pilot results can guide a further prompt experiment.
Use fresh output paths and retain every completed comparison.

### Guided actions

In the greedy pilot, one Rust session with the literal editor repeated 36 unsuccessful
literal edits. The session with `rewrite` tried to undo 33 times with no edit
left. Neither that migration nor its TypeScript translation elicited a
structural rewrite. Test one further policy with `--guided` on the 17
development tasks. Use the selected sampler, its original seed and fresh
sessions for all three arms.

Guidance adds generic instructions about local instances and editing
multiple sites. It restricts each JSON schema using only the public
observation and tool history. The policy must generate each action and
its arguments. Each costs a turn and a gym step.

* When available, start a proof with `goals`. Follow each retrieval with
  a proof proposal. The `raw` arm can open with lookup, signatures or a
  proof. Both can stop after trying a proof.
* When the initial file includes a repeated-call summary, first try
  `rewrite`. Start other files with a change. Withhold read, undo and
  finish until a change, and offer undo only with history. A failed
  literal or structural edit removes that choice on the next turn.
  After two failures to change a file, request a complete file. After a
  successful public check, offer only finish. The independent tests
  still determine success.
* Direct answers are unchanged. Keep the same overall calls, submissions,
  timeout, context and generated-token limits. No actor sees hidden tests,
  theorem proofs or rewards during its turn.

Prefer the guide for the test run if it increases **combined** verified
count over the two interactive arms. In a tie choose the lower total
provider-token count across these arms, retaining the unrestricted policy
if both numbers tie. This criterion does not select for the size or sign of
the difference between arms. Report the guide as part of the policy.
When enabled, the interface chooses when to require a specialized tool.
The model still has to choose a working rewrite or construct a proof.

### Locked evaluation

After development, freeze one policy for all three sets. Use three
workers feeding a single GPU slot. Each row starts in a new directory.
For each set report verified tasks and all tokens for every arm, and
paired changes for `emend` vs. `direct` and `emend` vs. `raw`.
Report language and suite results separately. In particular, separate
the Lean tasks that can access project lemmas from those with only Mathlib.

| Set | Split | Seed | Selection |
|---|---|---:|---|
| Primary | test | 437197 | All 194 tasks |
| Harder transfer | challenge | 437453 | All 73 tasks |
| Supplement | train | 420283 | Four per language and suite, 56 tasks |

The supplement checks programming exercises beyond the SDK migrations.
It includes 12 Exercism, 8 Multi-SWE, 12 standard I/O and 12 migration tasks
plus four each from the Lean workbook, practice and bridges. The standard
I/O tool sets and prompts are identical across the two interactive arms.
Check them as a negative control. Choose the first seed from 420271
upward that excludes the four repository replay fixtures by task name,
including translations. The SHA-256 of the sorted list of IDs serialized
with the curriculum's `digest` is
`8b5cf27af640f57b46c36e98df634ec1763b8dbf95dd133f24b1c9962e72f853`.
This is training data. Keep it separate from the primary comparison.

### Shorter sessions

Run the locked experiments at full budget. As a secondary analysis, use
`check --limits` to replay the same model decisions under two silent
cutoffs. One stops after four replies. The other stops after any block
of one or more consecutive actions repeats three times in a row. The
tool name and every argument must agree. Different object key order
does not count as a change. We chose this rule after seeing repetitive
edits, undo calls and proof attempts in development.

Shorter sessions keep the full original prompt and feedback up to the
cutoff, including the stated 40-call allowance. The controller submits
the current state without another generation. Each shorter program is
rebuilt from its original actions and graded, even if the full episode
failed. A verified proof always ends an episode, so every strictly
shorter Lean prefix scores zero. Report both recovered and lost solves.
These estimates cannot predict how a model would adapt to being told
about a smaller budget. They apply to the recorded decisions only.

For live experiments the repeat rule is available as `run --stop-repeats`.
It is opt-in. A repeated edit can change a file again, and a model can
recover from a loop. No such stop applies to the primary results.

## Development results

The 17 development tasks have 11 Lean proofs with project imports and
six programs. Each row used 51 fresh episodes. Counts and tokens below
include every failure. The model ran in a single GPU slot on an 8 GB RTX
4060 Ti. Weights, the build and the server log were on a RAM filesystem.
The server offloaded all layers. We observed 5,556 MiB total device memory
in use during generation. We needed no expert swapping.

| Policy | Solves, `direct` / `raw` / `emend` | Tokens, `direct` / `raw` / `emend` | Incomplete replies |
|---|---:|---:|---:|
| Greedy | 0 / 2 / 0 | 94,086 / 1,224,738 / 645,185 | 19 |
| Sampled | 0 / 1 / 1 | 91,446 / 2,483,488 / 1,799,456 | 11 |
| Sampled with guidance | 0 / 2 / 6 | 91,446 / 1,526,270 / 624,081 | 8 |

The [commands below](#gym-host) generate local archives. These tables
publish aggregates only. The SHA-256 digests identify the exact saved
episodes used here. Fresh sampling can produce different results.

| Archive | SHA-256 |
|---|---|
| Greedy | `ec940140c5a20ab28849a2b8afea49490b2ad09a1e2d10e441da54d7cfcf2056` |
| Sampled | `4d0d89d659b25fa879edc5c897562feee637834f3e9c93c353527c7b1584ad50` |
| Guided | `2f80547d6d04ee7e89c6ea76bc86009ac400b6c7d7494feb8de52f43495814c6` |

The two unrestricted pilots tied on combined solves. The sampled policy
had fewer incomplete responses. Adding guidance raised the combined
interactive score from 2 to 8. We therefore fixed **sampled decoding with
guidance** for the three evaluation sets. All 17 saved direct traces
matched across the sampled pilots, including the request hashes, usage
and grades. We discard the content of incomplete replies and retain
their token counts.

On programs the guided results were 0 / 2 / 5. On all three translations
of the argument swap, the guide required a structural rewrite in the
`emend` arm. Qwen generated a correct pattern and replacement in one
call for Python, Rust and TypeScript. These are three observations on one
family. On proofs the scores were 0 / 0 / 1. On `lean/topology/kc-t1`,
the first call returned two project lemmas for passing from a KC space
to uniqueness of sequential limits and then to T₁. Qwen used both in a
`simp only` proof on its next call.

The guided policy had four gains and no losses against `raw`.
Across these development tasks it used 59.11% fewer tokens. Development
scores are for selection. The guide can require a specific tool when one
is available, so its effect is part of the measured policy.

Stopping the guided pilot after four replies or on a third identical
cycle preserved all eight interactive solves. Those cutoffs used
93,696 / 80,069 and 362,425 / 128,032 tokens respectively for `raw` /
`emend`. These are retrospective results on a small development set.
We kept the full budget for the locked comparison.

All 153 completed pilot episodes reproduced on replay. We also compared
the earlier interrupted attempts with their fresh counterparts on the
corrected verifier, ignoring the changed build ID. All 28 sampled
episodes and 36 of 37 greedy episodes matched. In the other case a
`raw` proof session exceeded its wall clock allowance in the fresh run.
The first eight request hashes and usage counts matched. Only the first
seven replies reached the tools before the deadline. Both sessions failed.

## Evaluation results

On the 194 primary tasks, one answer solved **none**. The editor or proof
checker solved **two**, and adding `rewrite` or `goals` gave **one**.
The development advantage did not carry over. The `emend` arm used 17.56% fewer tokens
than `raw` overall. It saved 4.08 million on Lean and spent an extra
1.70 million on programs. Both paired intervals against `raw`
include zero change.

Qwen used one literal edit and a finish on each success, one in Python
and one in TypeScript. With the extra tools it solved one topology problem
by calling `goals` and then `prove`. No task passed under two policies. There were too few successes here to rank the interfaces.

* The agent with `rewrite` tried a structural rewrite on 47 of 48 programs.
  At least one rewrite changed the file on 22 tasks. None of the 316
  changes from 443 rewrite calls passed the public checks. This counts
  changes that the editor applied, including repeated work after an undo.
* All 146 Lean sessions with `goals` inspected the goal. Only 96 submitted
  a proof. Without `goals`, Qwen submitted a proof on 105 tasks. In the
  single-answer arm, 86 of 146 proof tasks ended without a complete
  schema-valid answer. All 48 program answers fit the schema.

### A formatting problem on the challenge

All three policies scored **0 / 73**. Qwen used 2.87 times as many
tokens in `emend` as in `raw`. Most of the extra cost came from programming.
On 35 of 36 migrations the `emend` arm exhausted its 12,000 generated
tokens partway through a reply. All 36 had attempted a rewrite.

The interface on the [recorded build](REPRODUCE.md#pinned-local-build)
put the match count on the same line as each suggested pattern. On all
36 first attempts Qwen copied a complete suggestion into the pattern
argument, including the count and multiplication sign. Of 78 total
rewrite attempts, 77 contained that separator and the editor rejected
all 77. One call changed a file and failed the public checks. The same
formatting problem affected 27 of 443 rewrites on the primary test.

We changed the source view after freezing the study. Each suggestion is
now a bare pattern on its own line, still ordered by frequency. This
affects the first observation and later reads. In a mechanical check on
the original and challenge curricula we copied each of the 259 suggested
patterns into the editor and replaced just the callee, keeping its
arguments. All rewrites matched at least two sites. Undo restored the
starter every time. This checks the interface only. We have no model
scores for the new format.

We checked whether dropping the count would have fixed the first
proposed change. We took the sessions with `rewrite` whose first action used
a complete suggestion line as its pattern, including the count. We
removed just the prefix, kept the proposed replacement and graded the
result immediately on a fresh starter. On the primary test, 6 of 14
attempts changed a file. On the challenge, 21 of 36 did. None passed
the public checks or the independent grader. Both builds gave the
same result in this diagnostic. The scored sessions retain all original
actions.

### Training sample and identical-tool control

We kept this sample separate from both evaluations. On 56 training
tasks Qwen solved **7 / 9 / 6**. All successes came from programs.
Every success in `emend` was on a migration. On the 12 migrations,
adding `rewrite` gained three solves and lost five. On
Exercism one answer solved three, the literal editor solved one and the
editor with `rewrite` solved none. The sample has just 32 families.

On the 12 standard I/O tasks, both interactive arms had identical
tools, prompts and paired seeds. All 37 requests matched by digest
and token count. All recorded actions, observations, submissions and
grades matched, using 39,009 tokens per arm. Neither arm solved any
of the 12.

### Matched comparisons

A win means only the `emend` arm passed in that pair. A loss means
only the named alternative passed. The 95% intervals resample whole
families. Positive savings mean fewer total tokens in `emend`.
With very few successes the empirical intervals can collapse to zero.
They describe sensitivity to the sampled families at fixed generations.

| Sample | Comparison | Families | Wins / losses | Pass change, pp (95% interval) | Token saving (95% interval) |
|---|---|---:|---:|---:|---:|
| Test | vs `direct` | 99 | 1 / 0 | +0.52 [0, +1.62] | -844.51% [-1173.96, -592.23] |
| Test | vs `raw` | 99 | 1 / 2 | -0.52 [-2.42, +1.08] | +17.56% [-5.29, +34.68] |
| Challenge | vs `direct` | 49 | 0 / 0 | 0 [0, 0] | -2284.11% [-3741.87, -1253.93] |
| Challenge | vs `raw` | 49 | 0 / 0 | 0 [0, 0] | -186.71% [-333.37, -84.08] |
| Training sample | vs `direct` | 32 | 3 / 4 | -1.79 [-9.52, +6] | -1448.16% [-4738.2, -464.46] |
| Training sample | vs `raw` | 32 | 3 / 6 | -5.36 [-17.31, +5.71] | -99.4% [-413.15, +25.4] |

### Languages and suites

The counts include failures, incomplete replies and late turns. Rows
overlap. The program rows on test and challenge are all file edits.
The challenge proofs all come from the standalone suite and have only
Mathlib. The training sample includes other programming suites.

| Test | Tasks | Solves, `direct` / `raw` / `emend` | Tokens, `direct` / `raw` / `emend` | Wins / losses vs `direct` | Wins / losses vs `raw` |
|---|---:|---:|---:|---:|---:|
| All | 194 | 0 / 2 / 1 | 1,184,590 / 13,571,026 / 11,188,613 | 1 / 0 | 1 / 2 |
| Programs | 48 | 0 / 2 / 0 | 40,777 / 3,525,666 / 5,224,542 | 0 / 0 | 0 / 2 |
| Python | 16 | 0 / 1 / 0 | 13,034 / 1,433,396 / 2,023,728 | 0 / 0 | 0 / 1 |
| Rust | 16 | 0 / 0 / 0 | 14,085 / 1,351,386 / 1,975,592 | 0 / 0 | 0 / 0 |
| TypeScript | 16 | 0 / 1 / 0 | 13,658 / 740,884 / 1,225,222 | 0 / 0 | 0 / 1 |
| Lean | 146 | 0 / 0 / 1 | 1,143,813 / 10,045,360 / 5,964,071 | 1 / 0 | 1 / 0 |
| Lean with project | 114 | 0 / 0 / 1 | 907,817 / 8,410,726 / 5,233,104 | 1 / 0 | 1 / 0 |
| Routes | 40 | 0 / 0 / 0 | 222,526 / 3,159,833 / 1,736,281 | 0 / 0 | 0 / 0 |
| Transfers | 44 | 0 / 0 / 0 | 429,795 / 2,972,872 / 1,983,573 | 0 / 0 | 0 / 0 |
| Topology | 30 | 0 / 0 / 1 | 255,496 / 2,278,021 / 1,513,250 | 1 / 0 | 1 / 0 |
| Lean with Mathlib only | 32 | 0 / 0 / 0 | 235,996 / 1,634,634 / 730,967 | 0 / 0 | 0 / 0 |
| Standalone | 20 | 0 / 0 / 0 | 170,975 / 857,233 / 458,239 | 0 / 0 | 0 / 0 |
| Checkpoints | 12 | 0 / 0 / 0 | 65,021 / 777,401 / 272,728 | 0 / 0 | 0 / 0 |

| Challenge | Tasks | Solves, `direct` / `raw` / `emend` | Tokens, `direct` / `raw` / `emend` | Wins / losses vs `direct` | Wins / losses vs `raw` |
|---|---:|---:|---:|---:|---:|
| All | 73 | 0 / 0 / 0 | 335,781 / 2,792,204 / 8,005,393 | 0 / 0 | 0 / 0 |
| Programs | 36 | 0 / 0 / 0 | 56,306 / 1,265,939 / 6,886,288 | 0 / 0 | 0 / 0 |
| Python | 12 | 0 / 0 / 0 | 14,421 / 378,259 / 2,453,162 | 0 / 0 | 0 / 0 |
| Rust | 12 | 0 / 0 / 0 | 15,372 / 184,264 / 2,157,875 | 0 / 0 | 0 / 0 |
| TypeScript | 12 | 0 / 0 / 0 | 26,513 / 703,416 / 2,275,251 | 0 / 0 | 0 / 0 |
| Lean | 37 | 0 / 0 / 0 | 279,475 / 1,526,265 / 1,119,105 | 0 / 0 | 0 / 0 |

| Training sample | Tasks | Solves, `direct` / `raw` / `emend` | Tokens, `direct` / `raw` / `emend` | Wins / losses vs `direct` | Wins / losses vs `raw` |
|---|---:|---:|---:|---:|---:|
| All | 56 | 7 / 9 / 6 | 102,409 / 795,106 / 1,585,451 | 3 / 4 | 3 / 6 |
| Programs | 44 | 7 / 9 / 6 | 15,100 / 500,986 / 1,292,646 | 3 / 4 | 3 / 6 |
| Python | 12 | 0 / 2 / 1 | 3,879 / 273,353 / 666,143 | 1 / 0 | 1 / 2 |
| Rust | 16 | 3 / 3 / 3 | 5,723 / 77,091 / 268,373 | 2 / 2 | 2 / 2 |
| TypeScript | 16 | 4 / 4 / 2 | 5,498 / 150,542 / 358,130 | 0 / 2 | 0 / 2 |
| Migrations | 12 | 4 / 8 / 6 | 4,726 / 192,131 / 866,424 | 3 / 1 | 3 / 5 |
| Exercism | 12 | 3 / 1 / 0 | 2,292 / 141,917 / 269,055 | 0 / 3 | 0 / 1 |
| Multi-SWE | 8 | 0 / 0 / 0 | 1,748 / 127,929 / 118,158 | 0 / 0 | 0 / 0 |
| Standard I/O | 12 | 0 / 0 / 0 | 6,334 / 39,009 / 39,009 | 0 / 0 | 0 / 0 |
| Lean | 12 | 0 / 0 / 0 | 87,309 / 294,120 / 292,805 | 0 / 0 | 0 / 0 |
| Workbook | 4 | 0 / 0 / 0 | 24,717 / 110,403 / 82,889 | 0 / 0 | 0 / 0 |
| Bridges | 4 | 0 / 0 / 0 | 37,052 / 69,386 / 74,154 | 0 / 0 | 0 / 0 |
| Practice | 4 | 0 / 0 / 0 | 25,540 / 114,331 / 135,762 | 0 / 0 | 0 / 0 |

### How the sessions ended

A normal exit can still fail the grader. An incomplete reply failed to
produce an action in the required schema. A late reply arrived after
the 900-second deadline. Its tokens count even though the controller
did not submit the action. Budget means there was no time or generation
allowance for another reply.

| Sample | Policy | Normal | Tool or proof limit | Incomplete | Late | Budget | Context |
|---|---|---:|---:|---:|---:|---:|---:|
| Test | `direct` | 108 | 0 | 86 | 0 | 0 | 0 |
| Test | `raw` | 43 | 101 | 49 | 1 | 0 | 0 |
| Test | `emend` | 38 | 90 | 62 | 3 | 1 | 0 |
| Challenge | `direct` | 50 | 0 | 23 | 0 | 0 | 0 |
| Challenge | `raw` | 38 | 9 | 26 | 0 | 0 | 0 |
| Challenge | `emend` | 5 | 16 | 52 | 0 | 0 | 0 |
| Training sample | `direct` | 49 | 0 | 7 | 0 | 0 | 0 |
| Training sample | `raw` | 42 | 6 | 8 | 0 | 0 | 0 |
| Training sample | `emend` | 35 | 14 | 7 | 0 | 0 | 0 |

### Replaying shorter sessions

Regrading at the [two silent cutoffs](#shorter-sessions) kept all three
primary successes. A four-reply cutoff saved 89.7% of tokens in `raw`
and 86.7% in `emend` on that set. It lost one success in `emend`
on the training sample. The repeat cutoff preserved every grade on all
three sets and saved between 56.6% and 85.4% of tokens. These cutoffs
use the recorded choices. A model told to expect a short session might
behave differently. Each comparison uses its own full run as the base.

| Sample | Policy | Stop | Shortened | Gained / lost | Solved | Tokens | Saved |
|---|---|---|---:|---:|---:|---:|---:|
| Test | `raw` | Four | 135 | 0 / 0 | 2 | 1,398,073 | 89.7% |
| Test | `raw` | Repeats | 119 | 0 / 0 | 2 | 2,873,767 | 78.8% |
| Test | `emend` | Four | 132 | 0 / 0 | 1 | 1,485,617 | 86.7% |
| Test | `emend` | Repeats | 109 | 0 / 0 | 1 | 2,585,979 | 76.9% |
| Challenge | `raw` | Four | 47 | 0 / 0 | 0 | 650,328 | 76.7% |
| Challenge | `raw` | Repeats | 19 | 0 / 0 | 0 | 1,210,583 | 56.6% |
| Challenge | `emend` | Four | 56 | 0 / 0 | 0 | 533,912 | 93.3% |
| Challenge | `emend` | Repeats | 53 | 0 / 0 | 0 | 1,167,862 | 85.4% |
| Training sample | `raw` | Four | 14 | 0 / 0 | 9 | 252,621 | 68.2% |
| Training sample | `raw` | Repeats | 7 | 0 / 0 | 9 | 325,627 | 59.0% |
| Training sample | `emend` | Four | 28 | 0 / 1 | 5 | 221,190 | 86.0% |
| Training sample | `emend` | Repeats | 14 | 0 / 0 | 6 | 450,813 | 71.6% |

### Verification

All 969 evaluation episodes in the tables above replayed in fresh
sandboxes without model calls. All observations, grader decisions and
full-run totals matched. The digests identify the private archives.

| Sample | Archive SHA-256 |
|---|---|
| Test | `d9a91d39a286f377eee5fa51a1af8d5e4c99ba07e9aad20415af055e1556dbca` |
| Challenge | `0c7012aa0e7054c4e9cfcaef829c4bced33fe039514f92f66bdae1d99e1e09d5` |
| Training sample | `361bef187499efcf5289ea24bae80804886e882e71abb23c7d2ac4057e4e81cb` |

## Inference host

The test machine has an 8 GiB RTX 4060 Ti and CUDA 12.6. Everything
below, including the build and compiler cache, fits on a private tmpfs
with executable files allowed. Use another private directory if needed.
The process listens on a Unix socket. No inbound TCP port is required.
Use a fixed revision and check the hashes before building and loading.

```bash
set -euo pipefail
umask 077
work=$(mktemp -d /dev/shm/emend-local.XXXXXXXX)
echo "$work"
cd "$work"
mkdir tmp llama.cpp
export UV_CACHE_DIR="$PWD/uv-cache" TMPDIR="$PWD/tmp" CUDA_CACHE_PATH="$PWD/nv-cache"
export PATH="/usr/local/cuda/bin:$PATH"
uv venv --python /usr/bin/python3 buildenv
uv pip install --python buildenv cmake==3.31.6 ninja==1.11.1.4
export PATH="$PWD/buildenv/bin:$PATH"
curl -fLsS https://codeload.github.com/ggml-org/llama.cpp/tar.gz/d2b107c85f86c8d1c287da126690b0e99f4fad22 -o llama.tgz
echo 'a930582413ccefbfb3763a5525f0d47af98da8321ddbad1bf9e3e29dd2d16bc7  llama.tgz' | sha256sum --check
tar xzf llama.tgz --no-same-owner --strip-components=1 -C llama.cpp
cmake -S llama.cpp -B build -G Ninja -DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES=89 \
  -DCMAKE_BUILD_TYPE=Release -DGGML_CCACHE=OFF -DLLAMA_BUILD_TOOLS=ON \
  -DLLAMA_BUILD_SERVER=ON -DLLAMA_BUILD_EXAMPLES=OFF -DLLAMA_BUILD_TESTS=OFF \
  -DLLAMA_OPENSSL=OFF -DLLAMA_CURL=OFF -DLLAMA_BUILD_WEBUI=OFF
nice -n 12 cmake --build build --target llama-server -j 5
curl -fLsS https://huggingface.co/Qwen/Qwen3-1.7B-GGUF/resolve/90862c4b9d2787eaed51d12237eafdfe7c5f6077/Qwen3-1.7B-Q8_0.gguf \
  -o Qwen3-1.7B-Q8_0.gguf
echo '061b54daade076b5d3362dac252678d17da8c68f07560be70818cace6590cb1a  Qwen3-1.7B-Q8_0.gguf' | sha256sum --check
build/bin/llama-server -m Qwen3-1.7B-Q8_0.gguf --alias qwen3-1.7b-q8_0-061b54daade0 \
  --host "$work/qwen.sock" --parallel 1 --ctx-size 32768 -ngl all --fit off --flash-attn on \
  --no-context-shift --no-cache-prompt --cache-ram 0 --no-slots --no-webui --offline \
  --reasoning off --threads 4 --threads-batch 4
```

## Gym host

Use the [pinned environment](REPRODUCE.md) with Node, TypeScript, Rust
and Lean available. If needed, forward the socket over SSH. Set
`remote` to the SSH host and `work` to the remote path printed above.
Run the following in Bash and leave the tunnel open during sampling.

```bash
private=$(mktemp -d)
echo "$private"
ssh -N -o ExitOnForwardFailure=yes -L "$private/qwen.sock:$work/qwen.sock" "$remote"
```

From the repository root in a second shell, set `private` to the printed
local directory. For a server on the gym host set `private=$work`.
Use a new output directory for every run.

For one quick comparison use a complete task ID. The same command runs
all three arms and saves a replayable archive.

```bash
python -m benchmarks.local_mcp run --socket "$private/qwen.sock" --seed 23 \
  --split train --task python/migration/load_8 --sampling qwen --guided --out "$private/one"
python -m benchmarks.local_mcp check "$private/one/episodes.jsonl.gz" --replay
```

Replace `--replay` with `--limits` to include the two early-stop reports
with full replay. Both use the pinned gym and require no model.

For the two unrestricted development pilots, run these sequentially.

```bash
python -m benchmarks.local_mcp run --socket "$private/qwen.sock" \
  --split dev --seed 413321 --sampling qwen --jobs 3 --out "$private/sampled"
python -m benchmarks.local_mcp run --socket "$private/qwen.sock" \
  --split dev --seed 412721 --jobs 3 --out "$private/greedy"
for pilot in sampled greedy; do
  python -m benchmarks.local_mcp check "$private/$pilot/episodes.jsonl.gz" --replay --jobs 2
done
```

Run the guide with the selected sampler. The remaining three rows
use that setting unchanged. These commands use the [pinned build](REPRODUCE.md#pinned-local-build)
at `8530aef`. Use the short names below in a new directory.

```bash
args=(--socket "$private/qwen.sock" --sampling qwen --guided --jobs 3)
python -m benchmarks.local_mcp run "${args[@]}" --split dev --seed 413321 --out "$private/guided"
python -m benchmarks.local_mcp run "${args[@]}" --split test --seed 437197 --out "$private/test"
python -m benchmarks.local_mcp run "${args[@]}" --split challenge --seed 437453 --out "$private/challenge"
python -m benchmarks.local_mcp run "${args[@]}" --split train --seed 420283 --per-suite 4 --out "$private/public"
for name in guided test challenge public; do
  python -m benchmarks.local_mcp check "$private/$name/episodes.jsonl.gz" --limits --jobs 3
done
```

The archive contains the protocol, public actions, exact gym traces,
request digests and token counts. Use `check` without `--replay` for a
summary without model or compiler access. Replay runs the tools and
graders again with no model. New generations may vary across hardware,
builds and runtime conditions. The archive is the repeatable record.
