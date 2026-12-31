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

## Design fixed before sampling

Use GPT-6 Luna, GPT-6.1 Terra, GPT-6.1 Sol and GPT-6.2 Sol at low reasoning.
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

The inference process runs inside `pi-sandbox --no-guardian`. A Pi extension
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
must fail before sampling.

## Running the comparison

Follow the [runtime and Lean setup](REPRODUCE.md). Use the standalone Pi
binary on PATH and the same version in the sandbox. The launcher needs
`--no-guardian` and read-only mounts. Install OpenBSD netcat. The example
below uses Luna. Repeat it with each model in a new private directory.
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
