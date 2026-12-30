# emend Benchmarks

Benchmarks for Django code transformations and [Lean proof edits](#lean-proof-edits).

## Setup

The benchmark script automatically clones Django (pinned to tag `5.2`,
commit `9e7cc2b628fe8fd3895986af9b7fc9525034c1b0`) into
`benchmarks/.django-checkout/`. This is cached between runs.

Requirements:
- `emend` must be installed (`pip install -e .` from the repo root)
- `git` must be available (for cloning Django)

## Running

```bash
# Full run (3 iterations per benchmark)
make benchmark

# Or directly:
python benchmarks/bench_django.py

# Quick run (1 iteration)
python benchmarks/bench_django.py --quick

# JSON output (machine-readable)
python benchmarks/bench_django.py --json

# Custom iteration count
python benchmarks/bench_django.py --iterations 5

# Run only specific benchmarks (substring match)
python benchmarks/bench_django.py --only refs
python benchmarks/bench_django.py --only lint

# Scaled benchmarks (50 copies of Django, ~44K py files)
python benchmarks/bench_django.py --scaled --quick
python benchmarks/bench_django.py --scaled-only --quick
```

## Benchmarks

### Standard (single Django checkout, ~883 py files)

| Name | Description |
|------|-------------|
| `search_symbol_lookup` | `search django/db/models/base.py::Model` (symbol lookup) |
| `search_summary_subtree` | `search --output summary django/db/models/` (symbol listing for a subtree) |
| `find_pattern` | `search "$X.objects.filter($...ARGS)" django/` (pattern matching) |
| `find_pattern_constrained` | Same pattern with `--where "class $C(TestCase):"` constraint |
| `refs_queryset` | `refs django/db/models/query.py::QuerySet --project django/db/` (reference finding) |
| `rename_dry_run` | `rename QuerySet.filter --to filter_queryset --project django/db/` (dry-run) |
| `lint_db_models` | `lint django/db/models/` with 5 pattern rules |
| `lint_full_django` | `lint django/` with 5 pattern rules (full project) |
| `graph_file` | `graph django/db/models/query.py` (call graph generation) |

### Scaled (50x Django, ~44K py files)

| Name | Description |
|------|-------------|
| `scaled_find_optional` | `search "Optional[$X]"` on 50x Django |
| `scaled_find_filter` | `search "$X.objects.filter($...ARGS)"` on 50x Django |
| `scaled_find_isinstance` | `search "isinstance($X, str)"` on 50x Django |
| `scaled_find_print` | `search "print($...ARGS)"` on 50x Django |
| `scaled_find_assign` | `search "$X = None"` on 50x Django |
| `scaled_summary` | `search --output summary django1/django/db/models/` |

## Output

Human-readable output (default) prints a summary table with min/mean/median/max
times, iteration count, output line count, and pass/fail status for each
benchmark.

JSON output (`--json`) produces a structured object suitable for CI tracking
and trend analysis.

## Lean proof edits

`bench_lean.py` uses an existing, built Mathlib checkout and its Lean
toolchain. It selects 120 named proofs by default. It takes turns across
12 modules, ordering the selectable declarations in each by the SHA-256
hash of their qualified name. Use the same checkout, emend version and
`--limit` for export and scoring.

Only run the verifier with trusted code. Lean can execute tactics and
module initializers. Run untrusted model attempts in an isolated environment.
Temporary copies protect the original files from edits and provide no
isolation from code execution.

```bash
mathlib=/path/to/mathlib
python benchmarks/bench_lean.py "$mathlib" --jobs 4 > controls.json
python benchmarks/bench_lean.py "$mathlib" --proof 'by simp' --jobs 4 > simp.json
python benchmarks/bench_lean.py "$mathlib" --export problems.jsonl
python benchmarks/bench_lean.py "$mathlib" --predictions attempts.jsonl > scores.json
```

Each exported line contains an `id` (an emend proof selector) and its
`declaration` with the proof replaced by `by sorry`. The default export runs
offline. To score model output, write one JSON object per attempt, using
the exported ID and the entire proposed proof term. For example, an
attempt for a task named `Nat.succ_injective` could look like this.

```json
{"id":"Mathlib/Data/Nat/Basic.lean::Nat.succ_injective[proof]","proof":"by intro a b h; exact Nat.succ.inj h","tokens":18,"tool_calls":1}
```

The scorer tries attempts for each ID in file order and stops at the first
success. Missing IDs count as unsolved. The optional nonnegative integer
fields `tokens` and `tool_calls` describe that attempt alone. Totals are
`null` if any scored attempt lacks the corresponding field. Results include
first-try and eventual solves, retries, the revision and toolchain, elapsed
times, and diagnostics. When Lean can recover goals for a rejection, the
attempt also includes a `proof_state` with local hypotheses and targets.

Each attempt starts from a fresh masked source in a temporary module tree.
The verifier reuses compiled imports from `.lake/build/lib/lean`, dependencies
and `LEAN_PATH`. It checks the full candidate module in memory. Rebuild the
checkout before benchmarking if its compiled imports are stale. The default
is one worker and 60 seconds per check. Increase `--jobs` only if enough
memory is available to run multiple Lean processes.

Without a supplied proof or predictions, each task gets two controls. The
first restores the original proof. The second alternates between an unknown
identifier and `by sorry`. The harness exits unsuccessfully on infrastructure
errors, a rejected original, an accepted negative control or a missed
`sorryAx` dependency. Scores for supplied proofs may legitimately be zero.

### Measuring the effect of proof states

Create two prompt sets for the same sample.

```bash
python benchmarks/bench_lean.py "$mathlib" --export plain.jsonl
python benchmarks/bench_lean.py "$mathlib" --export goals.jsonl --with-goals --jobs 4
```

The second export calls Lean with the proof masked. Each record has the
same ID and declaration as the first export, plus the initial `proof_state`
from [`emend analyze goals`](../docs/languages.rst#lean-proof-states). If
Lean cannot supply a goal for every task, the export fails without writing
a partial prompt set.

Generate separate prediction files using the same model, sampling settings,
retry policy and budget. Keep reference proofs and edit diffs out of the
prompts. To isolate the effect of the initial state, give both runs the same
kind of feedback on retries. Then score the attempts in pairs.

```bash
python benchmarks/bench_lean.py "$mathlib" --jobs 4 \
    --compare plain-attempts.jsonl goals-attempts.jsonl > comparison.json
```

Both files must cover the same nonempty set of IDs. A shared subset is
allowed. `summary.tasks` is the number of pairs. The `without_goals` and
`with_goals` summaries report solve counts and costs through the first
success. `first_try` and `eventual` count tasks solved with goals alone
(`gained`), without goals alone (`lost`), by both or by neither. The change
in percentage points is `100 * (gained - lost) / tasks`. An infrastructure
failure such as a timeout suppresses these paired scores and exits with 1.

### Reference run

On Mathlib revision `d747d5237e0ed5c590edf2e8a9bf17702373c0a4` with Lean
`4.37.0-rc1` and four workers, the default sample produced these results.

| Attempt | Accepted | Rejected |
| --- | ---: | ---: |
| Original proof | 120 | 0 |
| Unknown identifier | 0 | 60 |
| `by sorry` | 0 | 60 |
| `by simp` | 20 | 100 |

Two runs of the 240 control attempts took 137 and 242 seconds on the test
host. Median attempt times including compiler startup were 1.92 and 3.73
seconds. All 60 admitted proofs triggered the `sorryAx` diagnostic in both
runs. Lean supplied initial goals for all 120 prompts. Including the initial
state added a median of 195 UTF-8 bytes per JSONL record. Token counts
depend on the model's tokenizer.

All 100 rejected `by simp` attempts returned proof states. Of these, 86
showed the context before a failed tactic and 14 showed remaining goals.
These numbers measure feedback coverage on selectable declarations.
Estimating the effect on a model requires paired predictions.
