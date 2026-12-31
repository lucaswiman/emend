# What does emend add to Pi?

The unit of comparison is one problem given to the same model with the
same instructions, initial files, public commands and limits. Pi 1.12.0
supplies the editing tools. No condition requires a whole-file replacement.
There are no automatic test runs, suggested patterns or instructions to
prefer a particular tool.

| Condition | Tools added | Tasks |
| --- | --- | --- |
| Pi | Pi's own `read`, `bash`, `edit` and `write` | All |
| Pi + refactoring | `search`, `references`, `rewrite`, `set_component`, `rename`, `check` | All |
| Pi + refactoring + Lean | `lookup`, `signatures`, `goals`, `prove` | Lean |

Each row retains every earlier tool. The emend names shown are exactly
the names declared to the model. Pi's `edit` takes an array of disjoint
exact replacements. The agent can also write a script in `bash`. Both
options work in every condition. A successful `prove` updates the proof
in the staged file. It does not end the session or confer a passing grade.

## Trying a few problems

Use the [runtime setup](REPRODUCE.md). For prompt or tool development,
select one to three problems by ID. Start in a new private directory
after each change. For example, to try two migrations with a short guide
in both conditions, run

```bash
umask 077
out=../pi-results/try-01
python -m benchmarks.agent.pi_study run "$out" --guided --jobs 2 \
  --task python/editing/rolling --task rust/editing/checkpoint
python -m benchmarks.agent.pi_study verify "$out" --jobs 2
```

Use `--group migrations` to add Pi with just `rewrite` to this comparison.
A Lean example is `--task lean/standalone/linear_factor` in the default
group. A selection keeps every condition for each chosen task. Verification
reads the selection from the manifest and makes no model calls. If every
task was attempted but retries ran out, it regrades the complete blocks,
lists excluded tasks and exits unsuccessfully. It rejects missing records.

Inspect the first failure before expanding the sample. Keep these runs
separate from the estimates below. The current guided prompts and feedback
have changed since those experiments. Use the original revisions for replay.

## Primary design

Use GPT-6 Luna, GPT-6.1 Terra, GPT-6.1 Sol and GPT-6.2 Sol at low reasoning.
For the original primary and prompt experiments use
[5070da7](https://github.com/lucaswiman/emend/tree/5070da74f9e2257286732c0d799492c585b2e67d).
For each model run the two groups below. Keep them separate when reporting.

* `challenge` contains 36 migrations in Python, Rust and TypeScript (12 API
  changes with three translations apiece) and 37 theorems from Topology by
  Example. Grade the languages together for the primary migration analysis.
* `functions` contains all 63 file exercises from the original release
  without a legacy API, excluding programs that read standard input.
  These are 36 Exercism ports, 12 Multi-SWE-RL adaptations and 15 local
  repairs. These tasks serve as a comparison for changes that rarely
  require repeated edits.

The primary questions are how many additional tasks pass and how total
token use changes when adding the refactoring tools to Pi and when adding
proof tools to Pi with refactoring. Also report the end-to-end comparison
with Pi on Lean. Tabulate both directions of disagreement. Include all
retained sessions, successful or otherwise. Tokens are the sum of provider
input, cache reads, cache writes and output over all turns. Reasoning is
already included in output. Report output separately. A token total does
not specify cost or latency.

Group translations of the same migration when resampling. For uncertainty,
resample paired families 10,000 times with replacement (seed 8817) and take
the 2.5th and 97.5th percentiles. Keep each task weighted equally within
a sample. Use suite plus family as the key. These are descriptive intervals
for the task mix with fixed responses. Each condition gets one retained
run. Fresh model samples can differ. These tasks have been used for other
experiments and are not an independent held-out evaluation of the product.

The seed 121917 fixes a common order across models, balancing permutations
of conditions within each language. Run all conditions for a task serially
in independent sessions. A fresh workspace, tool processes and conversation
are required per session. Use up to 40 calls, 12,000 output tokens checked
at message boundaries and 900 seconds for each session. There is no smaller
cap for a particular tool. Score the final file even after a budget stop.
Retry the whole block in the same order at most twice for infrastructure
errors. Do not retry incorrect submissions. Keep all attempts on disk.

## Checks

Verify the tool menus at the provider interface. The inference
process runs inside `pi-sandbox --no-guardian`. A Pi extension
forwards the four stock tools to the same Pi binary inside a separate offline
Bubblewrap workspace. That worker has the language toolchain, scratch space
and task, with no emend package, credentials, previous sessions or reference
solutions. The emend server, when present, runs in a separate offline process
sharing just the task directory. Both use Pi's normal tool interface.
The observer checks the active tool names, model, effort and usage. The
study uses a common system prompt, with local instructions and skills off.
See [the exact instructions and selection](pi_study.py).

Programs can run `python3 /test.py` on the public examples. Private grading
uses a fresh workspace containing the final target and the original fixtures.
Lean sessions have `lean Task.lean` and searchable Mathlib sources at
`/mathlib`. They have no compiled copy or sources of the target project.
The grader takes only the proposed proof from the file, checks a proof-only
edit to the original theorem, and independently recompiles it and checks
its axioms. Reference programs and proofs must pass and untouched starters
must fail before sampling. The runner verifies the controls and checks the
public commands in a disposable Pi workspace before creating a manifest.

## Running the comparison

Follow the [runtime and Lean setup](REPRODUCE.md). Use the standalone Pi
binary on PATH and the same version in the sandbox. The launcher needs
`--no-guardian` and read-only mounts. The example below uses Luna. Repeat
it with each model in a new private directory. Use the revision that
created a given run to verify its results.
A run directory includes prompts' hashes, tool calls, private working code,
token counts and grades. Do not publish it.

```bash
umask 077
model=gpt-6-luna
for group in challenge functions; do
  root="../pi-results/$model/$group"
  python -m benchmarks.agent.pi_study run "$root" --model "$model" --group "$group" --jobs 3
  python -m benchmarks.agent.pi_study verify "$root" --jobs 3
done
```

Verification checks recorded attempts, session uniqueness and the locked
environment, then regrades the saved submissions without a model call.
The schedule is reproducible. Hosted responses, runtime and arbitrary shell
commands need not be deterministic.

## Separate Luna prompt experiment

A pilot suggested that models rarely reach for the additional tools on
their own. All reported comparisons start fresh at the same revision.
Exclude the entire pilot from analysis. Verify that the native tools and
emend can both see the same read-only Mathlib sources before sampling.

Run GPT-6 Luna at low reasoning twice on the full challenge set (36 migrations,
37 proofs) with this revision. Start both schedules together. Use the primary
instructions with seed 121918, and append a short guide with seed 121919. Each
schedule has 183 sessions. Within a schedule, only the tool list varies between
conditions. The guide is identical for every condition on a given task. It
describes both a Pi approach and how to use additional tools when present.
See [the literal instructions](https://github.com/lucaswiman/emend/blob/5070da74f9e2257286732c0d799492c585b2e67d/benchmarks/agent/pi_study.py) in `CODE_GUIDE` and `LEAN_GUIDE`.

Count how often the model requests `rewrite` on migrations and `goals` and
`prove` on proofs. Measure the same paired differences in passes and tokens
as above for each prompt. Compare the change in the number of passes from
adding tools between the two prompts, matching all four responses per task.
For Lean, measure both the incremental effect of proof tools and the change
from Pi alone. Use the same family resampling for these comparisons. With
one draw per cell these are exploratory estimates. Do not select results
by tool use, reuse original sessions or pool the runs.

```bash
umask 077
python -m benchmarks.agent.pi_study run ../luna-repeat --seed 121918 --jobs 3 &
repeat_pid=$!
python -m benchmarks.agent.pi_study run ../luna-guide --seed 121919 --guided --jobs 3 &
guide_pid=$!
wait "$repeat_pid"
wait "$guide_pid"
python -m benchmarks.agent.pi_study verify ../luna-repeat --jobs 3
python -m benchmarks.agent.pi_study verify ../luna-guide --jobs 3
```

## Lean source layout

The `proofs` group selects the 37 Lean problems in `challenge`. For a given
seed, the order and tool assignments are identical to filtering the full
schedule. The manifest records the source mount used by both workers.

A separate test asks whether the location of the same source files affects
how well Luna can use the tools. An earlier sample suggested that agents
often search below `/mathlib/Mathlib`. A checkout normally has a `Mathlib`
directory immediately below its root. Compare the two layouts below with
fresh sessions throughout. Mount only the same read-only source tree,
without the rest of the dependency checkout.

* [Directly under `/mathlib`](https://github.com/lucaswiman/emend/tree/55c0c20bbbdac2e8ea6a06f2b45d77b2b725dc51), e.g. `/mathlib/Topology/Basic.lean`.
* With the module prefix (the default in this revision), e.g. `/mathlib/Mathlib/Topology/Basic.lean`.

Run the two schedules concurrently with GPT-6 Luna at low reasoning, no
guide and seed 121920. Use the same instructions, tasks, tool order and
budgets. The prompt in both cases just gives the root `/mathlib`. This is
a separate experiment with 222 retained sessions. Use the same three
conditions per problem and the same complete-block retry rule as above.

For each layout report passes, total and output tokens, and paired gains
from adding tools. For each tool set compare passes and token use across
layouts on the same problems. Estimate the change in the paired gains as in
the prompt experiment. Use the same family resampling as above. Count
sessions with an unsuccessful path request mentioning `/mathlib/Mathlib`
in `bash`, `read` or `search` as a check that the intervention worked.
Include all retained sessions in the analysis regardless of path or tool use.
Keep the earlier runs separate.

Use each pinned checkout and a distinct results directory. Run once per
layout, then verify each directory with the checkout that produced it.

```bash
python -m benchmarks.agent.pi_study run "$out" --group proofs --model gpt-6-luna --seed 121920 --jobs 3
python -m benchmarks.agent.pi_study verify "$out" --jobs 3
```

## Offering only the migration tool

Use [2c1d1ed](https://github.com/lucaswiman/emend/tree/2c1d1ed0c8aa219bf2a20cfca03a262711e265b8)
for the original three-way migration experiment.
The question is whether offering just the relevant refactoring operation
changes how often Luna uses it, how many migrations pass or how many tokens
the model uses. Run a fresh comparison on all 36 migrations, keeping the
existing programming guide identical in all three conditions. Give every
session Pi's four tools. Offer no extra tools, only `rewrite`, or all six
refactoring tools. A task never requires a particular editing method.

Use GPT-6 Luna at low reasoning with seed 121921. Within each language
each of the six tool orders occurs twice. The 108 sessions follow the
same isolation, whole-block retry and independent verification rules as
the primary comparison. Report all three pairwise comparisons, resampling
the twelve migration families. Count sessions requesting `rewrite`,
sessions in which it applied a change and the number of those that passed.
Keep the results separate from the earlier schedules that suggested this
comparison.

```bash
python -m benchmarks.agent.pi_study run "$out" --group migrations --model gpt-6-luna --guided --seed 121921 --jobs 3
python -m benchmarks.agent.pi_study verify "$out" --jobs 3
```
