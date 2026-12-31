# Comparing emend tools and Pi models

The question is whether a small coding policy can solve the same tasks with less context or lower reasoning. See [results](MCP_RESULTS.md) for the measured effects and limitations. The [environment guide](README.md) covers running your own policy.

## Experimental unit

A pair consists of two independent Pi sessions on the same task. The complete comparisons each schedule all 855 tasks, once per side. The curriculum lock, source bytes, tests and signatures are identical across sides. Pi receives the task, a system prompt and the exposed tools. The agent has no access to previous sessions, reference solutions, graders or the checkout running the experiment. The MCP worker runs in a private offline Bubblewrap namespace. A separate worker grades the submission. For Lean, it runs the proof against the original declaration and checks its axiom dependencies.

The budget per side is 900 seconds, 12,000 output tokens checked at message boundaries, 40 calls and up to 16 proof submissions. The first verified proof wins. Program tasks require normal completion and a passing submission. No best-of-N selection. The primary cost measure is cumulative provider tokens over all turns of all retained tasks, including failures. The paired quality measure is the number of independently verified submissions. We also report common successes, discordant pairs, and results by language and split.

Within each split, language and suite, half the pairs start with each side, to within one task. The seed fixes sampling, assignment and pair order. Slots execute concurrently. Every side uses a new workspace, model session, MCP process, history and grader. The controller supersedes a **whole pair** only for an infrastructure error, up to two further pairs. An exhausted proof budget, output limit, time limit, unsuccessful attempt or failed test does not qualify. A partial directory without a status marker stops resumption. Check the archive for excluded attempts and measured usage. A provider error can leave incomplete usage.

The model alias is `gpt-6-luna` through Pi 1.12.0 and `pi-sandbox`. The runner checks model identity on every completed episode and the provider's actual reasoning level and metering on every retained turn. Here `off` maps to `none`. `minimal` maps to `low` and does not establish a lower reasoning level. We count input + cache reads + cache writes + output, including repeated context. Reasoning is already part of output. Token counts measure context use. They do not give a dollar cost.

## Frozen comparisons

| Archive stem | Before | After | Thinking before → after | Seed | Jobs | Tasks |
|---|---|---|---|---:|---:|---|
| `low` | `3211595` | `204d1d8` | low → low | 8817 | 5 | All |
| `direct-low` | `3211595` | `06766bf` | low → low | 19037 | 5 | All |
| `direct-off` | `3211595` | `06766bf` | low → off | 55459 | 5 | All |
| `control-off` | `06766bf` raw | `06766bf` | off → off | 617993 | 5 | All |
| `final-off` | `3211595` | `3b1552f` | low → off | 622901 | 5 | All |
| `final-low` | `3211595` | `3b1552f` | low → low | 271979 | 5 | All |
| `release-effort` | `0905cb3` | `0905cb3` | low → off | 702109 | 5 | All |
| `release-control` | `0905cb3` raw | `0905cb3` | low → low | 837421 | 5 | All |
| `off-dev` | `3211595` | `204d1d8` | off → off | 4093 | 2 | Dev |
| `starter-train` | `204d1d8` | `6fc7dd4` | low → low | 7814 | 2 | Code sample |
| `direct-train` | `204d1d8` | `55b3e89` | low → low | 7814 | 2 | Code sample |
| `proof-train` | `204d1d8` | `6677b21` | off → off | 9171 | 2 | Lean sample |
| `lookup-train` | `6677b21` | `b274031` | off → off | 9171 | 3 | Lean sample |
| `brief-train` | `d83840f` | `1a309ba` | off → off | 30011 | 2 | All Lean training |
| `stop-train` | `817af2a` | `e11b48f` | off → off | 999107 | 2 | 4 per Lean training suite |
| `rewrite-pilot` | `f410a29` | `4b32b26` | low → low | 916773 | 5 | All editing and migration |
| `proof-pilot` | `f410a29` | `8a76464` | low → low | 916981 | 5 | 24 each from practice and workbook |
| `feedback-train` | `f410a29` | `f5b81a4` | low → low | 922021 | 5 | All practice and workbook |
| `predicate-train` | `f410a29` | `751ce73` | low → low | 923137 | 5 | All Lean training |
| `completion-low` | `f410a29` | `780b469` | low → low | 921437 | 5 | All original 855 |
| `challenge-low` | `challenge-base` | `780b469` | low → low | 931409 | 5 | All 73 challenge tasks |
| `challenge-control` | `780b469` raw | `780b469` | low → low | 932641 | 5 | All 73 challenge tasks |
| `reminder-low` | `780b469` | `780b469` plus reminder | low → low | 943127 | 5 | 56 Mathlib-only topology proofs |

The first comparison holds the prompts fixed while pruning the file tools and changing proof feedback. The two direct comparisons include the revised MCP, prompts, starter presentation, and automatic checks. Each control comparison keeps the revision and system prompt fixed. `--before-env raw` removes goal-directed retrieval, expanded imported search, structural rewriting and repeated-call hints. The raw policy retains literal edits, checks and compiler feedback. Input/output tasks present the same `write` action to both sides and serve as a negative control.

Code pilots use `--split train --languages python rust typescript --per-suite 3`. Lean pilots use `--split train --languages lean --per-suite 12`. Each pilot samples before balancing the pair order. The code samples contain 33 tasks each, the Lean samples 36. Tune on training examples. Keep pilot and complete-study scores separate. Dev and test have appeared in earlier evaluations. Repeated runs measure variability on a known curriculum.

Within a study the controller shares the after revision's passive Pi event reader across sides. Each side's prompt, worker, tool definitions, language plugins and native extension come from its own checkout. The shared reader lets the old revision report all usage fields. The reader hash is in each header. Starting with `lookup-train`, headers also record the Pi and launcher executable hashes, Pi version and retry limit. Archives contain hashed session ids, action arguments, feedback digests, submissions, rewards and usage. Keep raw event logs private.

### Follow-up on proof prompts

After the first complete `low` run, we planned one more prompt comparison. Many training sessions fetched a second copy of the hypotheses before trying a direct proof. `brief-train` pairs `d83840f` and a shorter prompt on all 164 Lean training tasks with the same tools, compiler, task prompts and limits. Both sides use `--thinking off --split train --languages lean --jobs 2 --seed 30011 --retries 2`. Retain the change for further evaluation if the verified count holds or rises, no training suite drops by more than one solve, and total and common-success savings each reach 5%. This is a tuning rule. A separate comparison is needed to assess performance outside training.

For uncertainty estimates, resample whole `(suite, family)` clusters, retaining translations, variants and both sides of each pair. Each of 10,000 draws samples as many clusters as in the original set with replacement. Report the 2.5th and 97.5th percentiles of total percentage savings and task-weighted pass-rate differences. Compute common-success savings only for draws with common successes. Intervals describe variability over these task families. They cannot capture future provider drift or establish equivalence of two policies.

### Improving completion at low reasoning

Use the reviewed assisted build `f410a29` as the control. Freeze each candidate before
sampling. Use fresh sessions and `--thinking low --jobs 5 --retries 2` throughout.
Completion takes priority here. Keep the same verification, limits and token accounting.

* The exploratory `rewrite-pilot` on `4b32b26` changes the file prompt.
  It covers `--split all --suites editing migration --seed 916773` and used
  known test tasks as well as training tasks. Its result was available before
  planning the following comparisons.
* For `proof-pilot` use `--split train --suites practice workbook --per-suite 24 --seed 916981`.
  This tests compiler explanations, imported lemma suggestions, lookup and a
  proof prompt together. Advance the combination if it at least matches total
  training solves and neither suite loses more than one solve. Otherwise inspect
  training failures before freezing another candidate. Keep all pilot results.
* The first variant lost at least two practice solves. In particular, several
  unsuccessful proofs used nonexistent names or a lemma whose assumptions
  were stronger than the available hypotheses. One algebra proof ended on
  an extra tactic. For `feedback-train`, add a repair hint for these naming
  and extra-tactic errors and vary suggestions across the goal and hypotheses,
  including inherited properties. Compare with `f410a29` again, on all 144
  tasks in these two training suites with `--split train --suites practice workbook --seed 922021`.
  Require at least as many verified submissions overall and on practice,
  with at most one lost workbook solve, before promoting this variant.
* At 82 complete pairs in `feedback-train`, both sides had 11/15 practice
  and 64/67 workbook solves. Some hints were about a carrier type alone,
  and a theorem connecting a hypothesis to the definition of the goal was
  missing from the suggestions. In `predicate-train`, include concepts
  from safe predicate definitions, omit matches on bare types and encourage
  checking for contradictions and coercions before starting a long proof.
  Use `--split train --languages lean --seed 923137` against `f410a29`.
  Include the 20 bridges for a total of 164. To replace the previous choice,
  require a strict gain overall and in practice, with no more than one
  lost solve in each other suite. If both variants qualify, compare their
  gains over their own controls on practice and workbook combined, then on
  practice alone. Prefer the earlier variant in a tie. If neither qualifies,
  keep the original proof policy with the new file guidance. These are tuning
  rules on reused training tasks. Only the challenge uses previously
  unseen tasks in this round of development.
* Run `completion-low` with `--split all --seed 921437` once on the selected
  configuration. Count verified tasks across all 855 pairs, then compare tokens
  and the outcomes on editing, practice, standalone, checkpoints and workbook.
  Report even a null or negative result. This tests reproducibility on a
  previously studied distribution. Independent sessions do not make these
  exercises unseen.
* For `challenge-low`, evaluate the selected policy on the new [challenge split](README.md#harder-challenges)
  with `--split challenge --seed 931409`. Freeze the selected version before
  the first model run on those 73 tasks. Report Lean and programming results
  separately and keep all failures. Do not use challenge results to choose
  a policy for these comparisons.
* For `challenge-control`, hold the selected revision and prompt fixed. Compare
  the raw tools against the specialized ones with `--split challenge --before-env raw --seed 932641`.
  Use the same limits and reporting as `challenge-low`. These are fresh sessions
  on the same tasks. The two runs answer different questions. Keep them separate.

The file prompt also reaches 36 Exercism and 12 Multi-SWE tasks outside the
pilot. The standard I/O tasks still have their original prompt. The proof
pilots changed only Mathlib-only instructions and assistance. Constructed
topology chains, routes and transfers kept their own instructions.

**Selection before full sampling.** The first two Lean candidates missed the
completion criteria. All 120 workbook pairs in the third were complete at
selection, with 114 → 111 solves. This exceeds the allowed loss of one.
Keep the original proof guidance with the new file prompt. Retain the
lookup fixes for implicit imports and overlapping search terms. Remove the
experimental automatic explanations and name hints. On all 928 tasks we
checked that the task content, signatures and both starter views match the
respective control. System messages differ on exactly 174 original and 36
challenge file edits in both Pi and RL mode. The selected implementation
digest is `b5f8e119d0866c77a151992dfc9bd966031840240992cea5f7272499f8e966b2`.

Use the [snapshot builder](#rebuild-and-replay-both-sides) and run the paired controller
from the corresponding after revision. For example, after building both snapshots,

```bash
python -m benchmarks.compare_mcp --before "$base/f410a29" --after "$base/4b32b26" \
  --split all --suites editing migration --thinking low --seed 916773 --jobs 5 --retries 2 \
  --out "$base/rewrite-pilot"
python -m benchmarks.compare_mcp --before "$base/f410a29" --after "$base/8a76464" \
  --split train --suites practice workbook --per-suite 24 --thinking low --seed 916981 \
  --jobs 5 --retries 2 --out "$base/proof-pilot"
python -m benchmarks.compare_mcp --before "$base/f410a29" --after "$base/f5b81a4" \
  --split train --suites practice workbook --thinking low --seed 922021 \
  --jobs 5 --retries 2 --out "$base/feedback-train"
python -m benchmarks.compare_mcp --before "$base/f410a29" --after "$base/751ce73" \
  --split train --languages lean --thinking low --seed 923137 \
  --jobs 5 --retries 2 --out "$base/predicate-train"
```

For the selected comparisons, build `f410a29` and `780b469` and prepare
the [challenge control](#building-the-challenge-control). Run from the
`780b469` checkout with its environment active.

```bash
selected="$base/780b469"
common=(--after "$selected" --thinking low --jobs 5 --retries 2)
python -m benchmarks.compare_mcp "${common[@]}" --before "$base/f410a29" \
  --split all --seed 921437 --out "$base/completion-low"
python -m benchmarks.compare_mcp "${common[@]}" --before "$base/challenge-base" \
  --split challenge --seed 931409 --out "$base/challenge-low"
python -m benchmarks.compare_mcp "${common[@]}" --before "$selected" --before-env raw \
  --split challenge --seed 932641 --out "$base/challenge-control"
python -m benchmarks.compare_mcp "${common[@]}" --before "$selected" --after-reminder \
  --split all --languages lean --suites practice standalone checkpoints \
  --seed 943127 --out "$base/reminder-low"
```

### Export and verify the selected comparisons

The published results for `completion-low` and `reminder-low` are
aggregates. Their local archives contain model transcripts. To
reproduce the analysis on a fresh sample, collect the runs above,
then use the current controller from the repository root to export
those two directories. Keep the archives outside the checkout. The
checksums identify the original recordings. They pin replay, while
fresh generation can vary.

| Recording | SHA-256 of the gzip archive |
|---|---|
| `completion-low` | `2f9c7207e60e4539a38c0c2e0901f6a2d7669ff8ce8e07c315f58574a25e66d8` |
| `reminder-low` | `da964adc8daa225377531cd326787f57fc43fb2e33083865c1277bffe1456f1b` |

```bash
umask 077
samples="$base/paired-samples"
mkdir "$samples"
for study in completion-low reminder-low; do
    file="$samples/$study.jsonl.gz"
    python -m benchmarks.compare_results "$file" --export "$base/$study" --regrade --jobs 3
    for arm in before after; do
        snap=780b469
        if [[ $study == completion-low && $arm == before ]]; then
            snap=f410a29
        fi
        python -m benchmarks.replay_mcp "$file" --arm "$arm" --checkout "$base/$snap" --jobs 3 --pi-client
    done
done
```

The [challenge comparisons](MCP_RESULTS.md#harder-challenges) have
published archives. To include your own fresh comparisons in the
one-answer analysis instead, also export those directories with
`compare_results` and set `d="$samples"` in the following commands.

### One reminder after a voluntary proof stop

Six of the twelve unverified assisted sessions in `feedback-train` ended
normally with at least three proof attempts, five calls, 1,200 output tokens
and 90 seconds left. Test a single reminder in a separate diagnostic on
all 56 original Mathlib-only Topology by Example exercises. These tasks are
familiar. The reminder has no role in the selection above or the challenge.

Use the selected revision for both arms. Run `reminder-low` with
`--split all --languages lean --suites practice standalone checkpoints --seed 943127 --after-reminder`
and the usual `--thinking low --jobs 5 --retries 2`. Only the second arm
has the extra Pi extension. The protocol pins its digest. If a proof has
been rejected and the model voluntarily stops without a terminal result,
the extension offers one further chance to continue. It suggests isolating
the first open goal. The model can still stop. The heuristic above motivated
the experiment and does not filter the sessions.

Use the same session, worker, history and cumulative limits throughout.
Keep every failure. Report paired completion and total tokens over all 56
tasks. Also report how many treatment sessions continued, how many of those
verified, and the incremental provider tokens from the first stop onward.
Count an observed continuation when a metered assistant turn follows a
voluntary stop. Only the treatment has an extension that requests another
turn. This measure records what the agent did after stopping. It cannot
independently attest to delivery of the reminder text. Check for an open,
rejected proof before that stop and verify each recovery after it.
This last comparison uses the actual prefix of each continued session.
It describes the effect on those attempts independently of variation between
the two fresh samples. The archive retains prefix turns, calls and usage.
Offline replay checks the tool interactions and proofs. A fresh language
model run is needed to observe a stop or decision to continue.

### One Luna response without tools

Use `benchmarks.direct_pi` for a separate no-tools control on the
[same tasks as the local model](LOCAL.md). Freeze the prompts, splits and
ordering before sampling. Use the 17 development tasks to check the
adapter. Report the 194 original tests, 73 challenge tasks and the fixed
56-task training sample separately. These are fresh Luna sessions on
previously studied tasks. Compare the tests and training sample with
the assisted arm of `completion-low`, and the challenge with both arms
of `challenge-control`. Do not pick between the two challenge studies
after seeing the no-tools results.

Use the [snapshot builder](#rebuild-and-replay-both-sides) with revision
`2f0c999`. The launcher and system messages must match the recorded run.
Run Pi at low reasoning in a new sandbox with no workspace, no tools or
session history. Give Luna the same system message and task as the
local direct policy. Request a single JSON object containing the proof
or complete source. Pi lacks the local server’s JSON constraint. Count
invalid replies, timeouts, provider errors and output limits as failures.
Do not retry. Keep the provider’s reported tokens. After the model
process exits, submit any valid answer to a fresh basic gym environment.
Run the same independent grader as in interactive sessions. The model
never receives tool feedback.

The seeds set membership and order, not the hosted model’s randomness.
Match by task ID, check the same Pi binaries, model and reasoning level,
and bootstrap whole families. The sessions were sampled at different
times. They also differ in response format, number of turns, feedback
and budget spent. This comparison estimates the value of the full loop.
Use `challenge-control` to isolate the specialized tools.

```bash
d=$(realpath benchmarks/agent/results/mcp)
samples="$base/paired-samples"
(
cd "$base/2f0c999"
source .venv-rl/bin/activate
for split in dev test challenge train; do
    python -m benchmarks.direct_pi run --split "$split" --jobs 3 --out "$base/direct-$split"
done
python -m benchmarks.direct_pi check "$base/direct-dev/episodes.jsonl.gz" --replay
for split in test train; do
    python -m benchmarks.direct_pi check "$base/direct-$split/episodes.jsonl.gz" \
        --replay --against "$samples/completion-low.jsonl.gz"
done
for arm in before after; do
    python -m benchmarks.direct_pi check "$base/direct-challenge/episodes.jsonl.gz" \
        --replay --against "$d/challenge-control.jsonl.gz" --arm "$arm"
done
)
```

A second invocation on the same unfinished output path reuses saved replies
and completed grades. It refuses to redraw a request whose reply was never
saved. A finished archive cannot be overwritten. Each archive stores a
digest of every Pi command, anonymized session IDs, usage and RL traces.
The offline check reconstructs the requests. Add `--replay` on the pinned
build to verify every tool observation and reward.

#### Repeating the comparisons with another Pi model

Use an exact Pi model ID for all three conditions. For the two
[interactive tool sets](README.md#which-tools-can-the-model-use), run
`release-control` and `challenge-control` at low reasoning. Each changes
the tools within one revision. For the separate single answer, use the
same gym as the Luna control. Copy the comparison drivers into that
snapshot so all three conditions support the same launcher options.
The two interactive workers still run from their original snapshots.
Use the [snapshot builder](#rebuild-and-replay-both-sides), the pinned
compiler environment and a new output directory per model.

```bash
# Run once from this checkout. Reuse snapshots already built.
build_mcp_snapshot 780b469
build_mcp_snapshot 84d36df
cp benchmarks/{compare_mcp,compare_results,direct_pi,proof_reminder}.py "$base/84d36df/benchmarks/"

model=gpt-6.2-sol
# The original studies used the sandbox defaults. For a separate study
# without Pi's Guardian extension, set review=(--no-guardian) here.
review=()
out="$base/$model"
mkdir "$out"
for study in release challenge; do
    if [[ "$study" == release ]]; then
        rev=0905cb3 split=all seed=837421
    else
        rev=780b469 split=challenge seed=932641
    fi
    (
        cd "$base/84d36df"
        source .venv-rl/bin/activate
        python -m benchmarks.compare_mcp --before "$base/$rev" --after "$base/$rev" \
            "${review[@]}" \
            --before-env raw --model "$model" --thinking low --jobs 5 \
            --retries 2 --split "$split" --seed "$seed" --out "$out/$study"
        python -m benchmarks.compare_results "$out/$study.jsonl.gz" --export "$out/$study"
    )
done
(
    cd "$base/84d36df"
    source .venv-rl/bin/activate
    for split in challenge dev test train; do
        study=release
        if [[ "$split" == challenge ]]; then study=challenge; fi
        python -m benchmarks.direct_pi run --model "$model" --split "$split" \
            "${review[@]}" --jobs 2 --out "$out/direct-$split"
        python -m benchmarks.direct_pi check "$out/direct-$split/episodes.jsonl.gz" \
            --replay --against "$out/$study.jsonl.gz" --arm after
        python -m benchmarks.direct_pi check "$out/direct-$split/episodes.jsonl.gz" \
            --against "$out/$study.jsonl.gz" --arm before
    done
)
```

Compare all three on the intersection of task IDs in each split. The
single-answer driver checks the model reported by Pi during generation.
The offline check reconstructs every request including the model flag and
rejects a paired archive for a different model or Guardian setting, or
one missing any of the selected tasks. Keep the two interactive
sessions even if one loses. Only a qualifying infrastructure failure
allows the paired runner to replace a pair. Single answers get no retry.
If Pi returns multiple assistant messages for one invocation, the driver
cannot recover the first answer from the final text alone. Count those
sessions in `multiple_replies`, charge all reported tokens and submit
nothing to the grader. A missing or inconsistent usage record still
stops the audit.

#### Repeating an interrupted pair

For a separate diagnostic run, use the current comparison controller
with the same two worker revisions, split, filters, model and seed.
`--task-id` takes the full ID and can be repeated. It filters *after*
balancing the schedule, preserving which condition ran first. Choose
a new directory. This leaves the original recordings and scores intact.

```bash
# $task_id is a full ID from the original challenge protocol.
python -m benchmarks.compare_mcp --before "$base/780b469" --after "$base/780b469" \
    --before-env raw --split challenge --seed 932641 --model "$model" \
    --thinking low --jobs 1 --retries 0 --task-id "$task_id" \
    --no-guardian --out "$out/diagnostic"
```

For a single answer with no tools, use the same task ID in the
`84d36df` snapshot prepared above. Both commands accept several
`--task-id` arguments and retain the original schedule order. Each
diagnostic gets a fresh output directory.

```bash
(
    cd "$base/84d36df"
    source .venv-rl/bin/activate
    python -m benchmarks.direct_pi run --model "$model" --split challenge \
        --task-id "$task_id" --no-guardian --out "$out/diagnostic-direct"
    python -m benchmarks.direct_pi check "$out/diagnostic-direct/episodes.jsonl.gz" --replay
)
```

Here `--no-guardian` selects the sandbox launcher's per-run option for
both Pi clients. The benchmark still uses a fresh sandbox and an isolated
worker per session. This option requires a compatible `pi-sandbox` and
has no effect on the user's global settings. Pi's `--no-approve` is a
different flag. The protocol records the choice and prevents changing
it on resume. Leave it out to reproduce the earlier experiments.

For a targeted run, use the current `benchmarks.compare_mcp` and
`benchmarks.compare_results` modules together when exporting. To check
older starter prompts, copy those two modules into a separate controller
snapshot of `84d36df` before export. A change to the sandbox options or
a fresh sample warrants reporting the new result separately, including
the tokens spent on both attempts.

#### Trying a single program first

After studying the challenge we defined a second analysis for the original
48 test programs and the 44 programs in the training sample. The individual
sessions already existed. Keep all programs in each sample. Accept the
one-answer program if its public `write` response is exactly
`File updated.\nPublic checks passed.` without an error. Otherwise use the
separate interactive session from the same starter. Count both token bills
when falling back. The choice uses no hidden test, test score, tool-call
count or output from the interactive session. This is an offline estimate
of a policy that can spend a second model budget on a failed public check.
It does not represent a single run under the original limit.

Run `check --against` with the current comparison script to see
`groups.programs.program_first` and the language breakdown. Its
`public_only` count tracks accepted programs that failed the hidden tests.
The interval under `vs_partner` compares this two-stage policy with always
running the selected tool arm. Sampling and replay still use the pinned
snapshot above.

### Building the challenge control

The old runner predates the new split. To build the **before** side of
`challenge-low`, add only the data and split support to a fresh copy of
`f410a29`. Its MCP, agent prompts, compiler and grader stay at that revision.
Run this from the repository root in Bash after `build_mcp_snapshot f410a29`.
The one-line diff context keeps the patch independent of nearby prompt changes.

```bash
mkdir "$base/challenge-base"
git archive f410a29 | tar -x -C "$base/challenge-base"
git diff -U1 3c3d165 ba4e39d -- benchmarks/agent/{curriculum.py,rl.py,run.py,challenge} \
  | (cd "$base/challenge-base" && git apply -)
cp "$base/f410a29"/src/emend/emend_core*.so "$base/challenge-base/src/emend/"
python - "$base/challenge-base" <<'PY'
from pathlib import Path
import sys
from benchmarks.compare_mcp import identity
assert identity(Path(sys.argv[1]), "challenge") == "c07d3b60e06e3b358937226c281e734d4c8bf41336f732047b817d40b62105eb"
PY
```

For replay use `--checkout "$base/challenge-base"` for that side. For
`challenge-control` use the selected snapshot for both sides. Both series
check the challenge lock independently of the original 855 tasks.

### Replaying the challenge

For a descriptive check of changed Lean feedback, replay each arm on the
opposite build. Use the current controller, `build_mcp_snapshot 780b469`
and the [challenge control](#building-the-challenge-control). The commands
below intentionally return a nonzero status when feedback differs. Check
the reported task IDs and distinguish changes at `lookup` from any other
mismatch.

```bash
mapfile -t lean_args < <(python - <<'PY'
from benchmarks.agent.curriculum import select
for t in select(split="challenge", language="lean"):
    print("--task", t.id, sep="\n")
PY
)
test "${#lean_args[@]}" = 74
archive="$d/challenge-low.jsonl.gz"
python -m benchmarks.replay_mcp "$archive" --arm before "${lean_args[@]}" --pi-client \
    --checkout "$base/780b469" \
    --compare-build b5f8e119d0866c77a151992dfc9bd966031840240992cea5f7272499f8e966b2 || echo 'Check differences above'
python -m benchmarks.replay_mcp "$archive" --arm after "${lean_args[@]}" --pi-client \
    --checkout "$base/challenge-base" \
    --compare-build c07d3b60e06e3b358937226c281e734d4c8bf41336f732047b817d40b62105eb || echo 'Check differences above'
```

To repeat the same diagnostic for the 321 Lean tasks in
`completion-low`, use the original baseline without the challenge
overlay and the [exported samples](#export-and-verify-the-selected-comparisons).
Keep the control and revised builds fixed. As above, any first
difference in the transcript stops that replay.

```bash
mapfile -t lean_args < <(python - <<'PY'
from benchmarks.agent.curriculum import BASE_SPLITS, select
for split in BASE_SPLITS:
    for t in select(split=split, language="lean"):
        print("--task", t.id, sep="\n")
PY
)
test "${#lean_args[@]}" = 642
python -m benchmarks.replay_mcp "$samples/completion-low.jsonl.gz" --arm before "${lean_args[@]}" --pi-client \
    --checkout "$base/780b469" \
    --compare-build b5f8e119d0866c77a151992dfc9bd966031840240992cea5f7272499f8e966b2 || echo 'Check differences above'
python -m benchmarks.replay_mcp "$samples/completion-low.jsonl.gz" --arm after "${lean_args[@]}" --pi-client \
    --checkout "$base/f410a29" \
    --compare-build 45b08d02ecfff7f866a1b3a9452d019a5c6b154d7261c65aea170a116dd3f778 || echo 'Check differences above'
```

After observing a call-limit failure we also replayed the revised programs
until the first passing public check or the last recorded action. This
is a post hoc analysis. Each prefix receives a fresh hidden grade. No new
model outputs are involved. Run in the pinned environment.

```bash
archive=$(realpath "$archive")
(
cd "$base/780b469"
export PYTHONPATH="$PWD/src"
.venv-rl/bin/python - "$archive" <<'PY'
from benchmarks.agent.curriculum import digest
from benchmarks.agent.rl import EmendEnv
from benchmarks.compare_results import load
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys

header, tasks, pairs, _ = load(Path(sys.argv[1]))
def first(pair):
    task, row = tasks[pair["id"]], pair["after"]
    events = row["actions"]
    with EmendEnv(split=task.split, language=task.language, suite=task.suite, arm="emend", seed=header["seed"]) as env:
        env.reset(options={"id": task.id})
        for i, event in enumerate(events, 1):
            action = dict(name=event["name"], arguments=event["arguments"])
            obs, score, done, cut, _ = env.step(action)
            assert obs["error"] == event["error"] and digest(obs["result"]) == event["feedback"]
            if obs["result"].endswith("\nPublic checks passed."):
                break
        if not done and not cut:
            _, score, *_ = env.step({"name": "finish"})
        assert env.trace()["runtime"] == dict(header["runtimes"][task.language],
                                              implementation=header["implementations"]["after"])
    return Counter(tasks=1, calls=i, saved=len(events)-i, shortened=int(i < len(events)), solved=int(score),
                   gained=int(score and not row["verified"]), lost=int(row["verified"] and not score))

with ThreadPoolExecutor(2) as pool:
    print(sum(pool.map(first, (p for p in pairs if tasks[p["id"]].language != "lean")), Counter()))
PY
)
```

### Final replication

The RL environment ends a Lean episode as soon as the compiler accepts a proof or the last attempt fails. Older Pi runs could spend another full context on an acknowledgment. For `stop-train` and the final runtime, the new Pi policy stops at this same boundary. It leaves the task statement, tools, proof attempts, checks and reward unchanged. Programming agents can keep editing even after their public tests pass.

The `stop-train` integration check pairs `817af2a` with the stop hook on `--split train --languages lean --per-suite 4 --thinking off --jobs 2 --seed 999107 --retries 2`. Use the same brief prompt on both sides. Require independent grading, replay and confirmed usage before retaining the hook. This check concerns termination and metering, independently of the prompt selection rule.

The hook uses Pi 1.12's `turn_end` event after a terminal verifier response. It counts requests independently using `before_provider_request`. Pi emits a local cancellation with no provider level and zero tokens. Treat it as a local event only if all tool calls have completed, the server returned `VERIFIED` or a final rejection, the session settles as cancelled, and the hook reports exactly as many requests as the observer recorded metered turns. The archive records `proof_stop_requests` for these episodes. A genuine interruption receives no such credit.

Run `final-off` once on all 855 tasks with `3211595` at low reasoning against the finished runtime with reasoning off. Use `--seed 622901 --split all --thinking low --after-thinking off --jobs 5 --retries 2`. Choose the prompt by the training rule above, freeze the implementation and record its Git revision before sampling. Keep this run separate from `direct-off`. The primary measures remain total tokens across all pairs and verified count, with common successes as a sensitivity check. This is a replication on a known task set. The first complete result and portions of the direct runs were available when planning it.

The complete `direct-low` results were available before planning `final-low`. Run a second independent comparison on the same two frozen revisions as `final-off` with both sides at low reasoning. Use `--seed 271979 --split all --thinking low --jobs 5 --retries 2`. This checks the effect at matched reasoning on the shipped version. Use the same endpoints, include all failures and publish both studies irrespective of the outcome. The baseline sessions are fresh for each comparison.

The report also separates programming tasks (`programs`) by public fixture type. `stdio` is whole-program submission and `file` is the remaining file editing tasks. Inspect both when comparing raw and assisted agents, since only the latter group of programming tasks exposes different tools in that comparison.

For both final comparisons we froze `3b1552f6a6dbaab9d431fd03cac2ecc87d889f08` with the original `direct` proof guidance and the new stop hook. The short prompt had already lost five practice solves with only two tasks pending in that suite. Even winning both remaining pairs could not meet the prompt rule. The final runs change neither the budget nor the task set. The RL reset instructions also tell a policy how to use `finish`. The Pi instructions use Pi's own completion convention.

### Isolate the reasoning setting

The first low-to-off comparison changed the harness at the same time. It saved tokens overall and lost some file edits. To isolate reasoning, run one more complete comparison with **both sides on the same selected release** after the project editing checks. Compare low with off using seed 702109 and five workers, changing only the reasoning option. Keep all task splits, the long budget and the same replacement rule. Report file edits, complete programs and Lean separately as well as the overall result. Treat these as follow-ups on the same curriculum.

We selected `0905cb3` when the mixed-match diagnostic missed its low selective threshold. The only runtime differences from `3b1552f` are in `src/emend/mcp/agent.py` for project search. Use the recorded builds for strict replay. Also compare the actions from the after arm of `final-low` and `final-off` with the selected build.

To confirm that later changes to the standalone Pi prompts and project tools leave gym inputs unchanged, run the following in each built revision with the pinned toolchains on `PATH`. Compare the two output files with `cmp`. This covers the actual starting observation, including every action schema and the available budget, and the Pi system prompt for every assisted task. Replay still checks the full implementation hash.

```bash
python - <<'PY' > initial.jsonl
from benchmarks.agent.curriculum import digest, select
from benchmarks.agent.rl import EmendEnv
from benchmarks.agent.run import LONG, system
import json
for split in ("train", "dev", "test"):
    with EmendEnv(split=split) as env:
        for task in select(split=split):
            observation, info = env.reset(options={"id": task.id})
            assert info["id"] == task.id
            print(json.dumps([task.id, digest(observation), digest(system(task, LONG))]), flush=True)
PY
```

### Isolate the specialized assistance at low reasoning

The earlier active control uses reasoning off and predates Pi's terminal proof hook. To measure the contribution at the default setting, compare `raw` against `emend` at low on the selected `0905cb3` build. The implementation, terminal hook, task, system prompt, grader, 40-call budget and reasoning are the same. The assisted side also shows repeated-call patterns in the source view when available. This contrast measures the specialized features together. Both sides already have working MCP tools.

This is a follow-up on a known curriculum, planned with the complete direct results and partial `control-off` and `final-off` results available. Use fresh sessions for all 855 pairs and keep all scored attempts. Use the same primary measures and family intervals. Report Lean, file edits and identical-action input/output tasks separately. Retain the results regardless of direction. No runtime or prompt changes will be selected on these runs.

Check the starting observations on either control build from its own root. This exercises both MCP servers on each task. It compares the full shared action schemas, prompts and remaining budgets. The proof tools can also change subsequent responses.

```bash
python - <<'PY' > observations.jsonl
from collections import Counter
import json
import sys

from benchmarks.agent.curriculum import digest, select
from benchmarks.agent.rl import EmendEnv
from benchmarks.agent.run import LONG, system

counts = Counter()
for split in ("train", "dev", "test"):
    with EmendEnv(split=split, arm="raw") as raw, EmendEnv(split=split) as assisted:
        for task in select(split=split):
            base, info = raw.reset(options={"id": task.id})
            obs, check = assisted.reset(options={"id": task.id})
            assert check == info and info["id"] == task.id
            kind = "lean" if task.language == "lean" else json.loads(task.files["public.json"]).get("kind")
            extra = {"lean": "goals", "stdio": None}.get(kind, "rewrite")
            changed = obs["prompt"] != base["prompt"]
            if changed:
                assert extra == "rewrite" and obs["prompt"].startswith(base["prompt"] + "\n--- End of source ---\nRepeated calls")
                counts["with_patterns"] += 1
            common = [t for t in obs["tools"] if t["name"] != extra]
            assert base == dict(obs, tools=common, prompt=base["prompt"])
            assert len(obs["tools"]) == len(common) + (extra is not None)
            counts[extra or "identical"] += 1
            print(json.dumps([task.id, digest(base), digest(obs), digest(system(task, LONG))]), flush=True)
assert counts["identical"] == 360 and counts["goals"] == 321 and counts["rewrite"] == 174
print(counts, file=sys.stderr)
PY
sha256sum observations.jsonl
```

For the challenge, iterate over `("challenge",)` and replace the final
count assertion with `assert counts == {"goals": 37, "rewrite": 36, "with_patterns": 36}`.
Here are the SHA-256 digests of the two-arm observation files. Across the
928 tasks only the 174 original and 36 challenge file-editing rows changed
between the earlier and selected builds. In each split all Lean rows
were identical, as were the 360 standard I/O rows in the original set.

| Split | Build | SHA-256 of `observations.jsonl` |
|---|---|---|
| Original | `f410a29` | `c782eb151d5a6ee446f3cac5b8c69a66c128daf23e12d03e7fca8c1d7c001858` |
| Original | `780b469` | `14fbb25f74268a91ecb18b0a2f0c23f16cdebe020f8a4cd28a33b5ab4a4a705d` |
| Challenge | `challenge-base` | `953fc285ceb592d6d58a6373bf5e9ef2b6a40f2a7ae344f128daf4cbc9a41926` |
| Challenge | `780b469` | `a3d57f136efe3af96a69438d47dc8c15c82ebdc525f8d5cc83262056380a1b8b` |

### Interpreting tool activity

The report includes `tools` (calls by name), `tool_errors` (responses marked as errors by Pi, including argument validation), `sessions_with_tool_errors` and `unanswered_calls` (no response recorded). A negative test or a rejected proof is ordinary feedback. The `rejected_proofs` count tracks the latter separately. A missing match or an edit that returns an explanation in normal text can also require a retry. The counts only cover observable calls and protocol errors. These diagnostics were added after `direct-low`.

For Lean, `groups.lean.before.verified_by_call` and its `after` counterpart show how many independently verified proofs arrived by calls 1, 4, 8, 16, 32 and 40. Count every call in order, including errors and searches. Use the first successful `prove` response and check its argument against the graded term. This is a descriptive analysis of the long runs, added after the direct comparisons. An agent told it had only four calls might have chosen different actions.

The separate `retry_sensitivity` section gives two descriptive checks added after the direct comparisons. For `first_solved`, score only attempt zero, assigning no credit for an infrastructure error and retaining the opposite session's outcome. For `all_recorded_tokens` and `all_recorded_savings_pct`, include every metered token from both arms of every attempt. An interrupted provider response may lack usage. These checks leave the original matched-pair results unchanged.

## Audit an archive

Read `all` first. Each arm's `tokens_per_solve` is its total retained tokens
including losses divided by the number of verified tasks, or null if none passed.
Read this alongside completion and `retry_sensitivity`. A policy can save
tokens by abandoning difficult problems. This ratio measures throughput
on the sampled task mix and does not measure the cost of retrying each task
until success.

In `groups`, `mathlib` is the set of Lean tasks that cannot import the project
build (196 of 855), and `lean-project` contains those that can (125).
They partition `lean`. The `file` (174) and `stdio` (360) groups likewise
partition `programs`. Counts refer to the original release. All 37 Lean
challenge tasks are in `mathlib`, and the other 36 are in `file`.

From the repository root, use the [pinned build and toolchain](REPRODUCE.md). Summary, metering and session checks run without model access. Regrading needs the pinned compilers. Never run untrusted checkout code on the host.

```bash
d=benchmarks/agent/results/mcp
python -m benchmarks.compare_results "$d/final-low.jsonl.gz" \
  --disjoint-with "$d/final-off.jsonl.gz" "$d/low.jsonl.gz" "$d/direct-low.jsonl.gz" "$d/direct-off.jsonl.gz" "$d/control-off.jsonl.gz"
python -m benchmarks.compare_results "$d/final-low.jsonl.gz" --regrade --jobs 3
python -m benchmarks.mcp_examples "$d/extensions-06766bf.jsonl"
python -m benchmarks.mcp_examples "$d/extensions-off-d83840f.jsonl" --thinking off
```

To verify session isolation across **all** paired archives, training runs, superseded attempts, extension checks and multi-file probes, pass the directory. The report identifies missed edits separately from invalid measurements. Each extension archive includes `by_language` with sessions, exact edits and total tokens. A failed model attempt still counts toward usage.

```bash
python -m benchmarks.compare_results benchmarks/agent/results/mcp
```

The archive loader reconstructs each paired schedule, checks its digest, validates every pair including exclusions, and rejects duplicate sessions or mismatched provider levels and counts. It recalculates exact edits on the extension checks. For multi-file probes it verifies the recorded digest, session status and usage. The directory check does not run candidate programs or a compiler. Regrading one paired archive runs the independent grader on the recorded submissions and checks that rejected proof candidates still fail. Use the full RL examples for strict comparisons of all recorded observations, including the initial state and budgets.

An interruption of Pi's tool review can leave the session itself marked successful with an unverified submission. The archive stores the response digest and the `client_interruption` marker and omits the arguments that never reached the MCP. The primary score and usage include that session. If any scored session is interrupted this way, `groups.uninterrupted` gives the estimates after removing each affected pair. This sensitivity check was added during offline replay.

### Inspect budget stops

The sampling protocol assigns zero to a programming session that exhausts its budget. `--regrade` counts those outcomes under `budget_failures`. To see whether the last file on disk would have passed independently, run the following additional check. It leaves the reported outcomes unchanged.

```bash
python - <<'PY'
from pathlib import Path
import json
from benchmarks.agent.curriculum import index_for
from benchmarks.agent.run import grade, LONG
from benchmarks.compare_results import load, ARMS

for path in sorted(Path("benchmarks/agent/results/mcp").glob("*.jsonl.gz")):
    header, tasks, scored, _ = load(path)
    for pair in scored:
        task = tasks[pair["id"]]
        if task.language == "lean":
            continue
        for arm in ARMS:
            row = pair[arm]
            if row["status"] == "ok":
                continue
            assert not row["verified"]
            environment = header.get("environments", {}).get(arm, "emend")
            files = {**task.files, json.loads(task.tests)["file"]: row["submission"]}
            result = grade(task, environment, files, None, index_for(task), LONG)
            print(path.name, arm, task.id, row["status"], result)
PY
```

### Where the savings come from

We noticed the large contribution of routes, transfers and migrations after `control-off`. This descriptive check separates these two groups from all other tasks, including unsuccessful sessions. It prints the task count, verified counts, net token saving, percentage saving and number of assisted sessions using `rewrite`, followed by family intervals. The original test and other Lean subsets overlap the remainder. The reasoning comparison also reports the sensitivity to excluding both sides of pairs where either agent hit a limit. The report groups `lean/standalone` and `lean/checkpoints` together in prose when discussing the 32 original test theorems.

```bash
python - <<'PY'
import json
from pathlib import Path
from benchmarks.compare_results import intervals, load, summarize

def group(task):
    if task.suite in {"routes", "transfers"}:
        return "routes and transfers"
    if task.language != "lean" and json.loads(task.tests).get("old_api"):
        return "SDK migration"
    return "remainder"

for study in ("control-off", "release-control", "final-low", "release-effort"):
    path = Path("benchmarks/agent/results/mcp") / (study + ".jsonl.gz")
    header, tasks, rows, excluded = load(path)
    families = {t.id: (t.suite, t.family) for t in tasks.values()}
    subsets = {name: [p for p in rows if group(tasks[p["id"]]) == name]
               for name in ("routes and transfers", "SDK migration", "remainder")}
    subsets["original test"] = [p for p in rows if tasks[p["id"]].suite in {"standalone", "checkpoints"}]
    subsets["other Lean"] = [p for p in subsets["remainder"] if tasks[p["id"]].language == "lean"]
    if study == "release-effort":
        under_limit = [p for p in rows if all(p[arm]["status"] == "ok" for arm in ("before", "after"))]
        subsets["without capped pairs"] = under_limit
        subsets["Python without capped pairs"] = [p for p in under_limit if tasks[p["id"]].language == "python"]
    for name, subset in subsets.items():
        result = summarize(subset)
        used = sum(any(c["name"] == "rewrite" for c in p["after"]["actions"]) for p in subset)
        a, b = result["before"], result["after"]
        print(study, name, len(subset), a["solved"], b["solved"], a["total_tokens"] - b["total_tokens"],
              result["savings_pct"], used, intervals(subset, families))
PY
```

## Rebuild and replay both sides

Use Bash, a new output directory, the locked Python dependencies, and the compiler versions in [REPRODUCE.md](REPRODUCE.md). The editable build puts the native extension in each snapshot. Leave the comparison controller in the current checkout. The snapshots require the individual commits in [PR #302](https://github.com/lucaswiman/emend/pull/302). If a fresh checkout lacks those commits, for example after a squash merge, fetch the PR history into a local ref first. This leaves the working tree and current branch untouched.

```bash
git fetch --no-tags https://github.com/lucaswiman/emend.git \
    refs/pull/302/head:refs/benchmarks/emend/mcp-302
git merge-base --is-ancestor f410a29 refs/benchmarks/emend/mcp-302
```

We checked this fetch in an empty repository and verified that all revisions in the table were reachable. Run the following from the checkout containing the replay controller.

```bash
set -euo pipefail
umask 077
d=benchmarks/agent/results/mcp
base=$(mktemp -d)
export CARGO_HOME="${CARGO_HOME:-$HOME/.cargo}"
export SOURCE_DATE_EPOCH=1780000000
build_mcp_snapshot() (
    revision=$1
    root="$base/$revision"
    mkdir "$root"
    git archive "$revision" | tar -x -C "$root"
    git rev-parse "$revision" > "$root/REVISION"
    cd "$root"
    export RUSTFLAGS="--remap-path-prefix=$PWD=/emend --remap-path-prefix=$CARGO_HOME=/cargo"
    uv venv --python 3.14.10t .venv-rl
    uv pip install --python .venv-rl -r benchmarks/agent/requirements.txt
    uv pip install --python .venv-rl --no-build-isolation --no-deps -e .
    .venv-rl/bin/python -c 'from benchmarks.agent.isolate import _implementation; print(_implementation())'
)
build_mcp_snapshot 3211595
build_mcp_snapshot 3b1552f
build_mcp_snapshot 0905cb3
python -m benchmarks.replay_mcp "$d/final-low.jsonl.gz" --arm before \
  --checkout "$base/3211595" --jobs 3 --pi-client
python -m benchmarks.replay_mcp "$d/final-low.jsonl.gz" --arm after \
  --checkout "$base/3b1552f" --jobs 3 --pi-client
```

The compact replay sends actions to a fresh `EmendEnv` and checks feedback, the final submission digest and reward against the frozen runtime. Pi's final message maps to the environment's `finish`. Restrict playback to one task with `--task language/suite/name`. For `release-control` and `release-effort` use `--checkout "$base/0905cb3"` on both sides. For other archives, run `build_mcp_snapshot` for the matching revisions in the table, in the same shell.

By default a different error string, an interrupted call or any action after termination fails replay. The optional `--pi-client` flag audits differences in client behavior and counts the affected sessions separately.

* Pi can reject a missing field, an extra field or an array exceeding the tool’s `maxItems` limit before dispatch. The environment must also reject the action, and the schema and arguments must reproduce the exact Pi error hash. Subsequent actions and final grading are still checked.
* If the review service was unavailable on the final attempted call, the replay checks the preceding actions, submission and zero reward. It never sends the undelivered call. The summary lists such interrupted sessions separately and excludes them from both exact replay counts and fully reproduced client sessions.
* Pi can continue talking to the MCP after the last permitted proof. In that case a second fresh MCP worker replays the entire sequence and checks every response. The proof server must refuse further submissions, the original file must remain unchanged, and the session must respect the call limit. The gym stops at its original terminal transition. Later calls still count toward provider usage and cannot earn a reward.
* A programming session that hits Pi's call, output or time limit earns zero even when the final file passes the hidden tests. The gym grades that file on truncation or submission. Strict replay rejects any reward mismatch. With `--pi-client`, replay still checks the feedback, file digest and grade, reports a passing file separately and retains the zero score. A call-limit record must exhaust the gym call budget. Output and time limits use Pi’s recorded status.

### Concurrent edits in the original server

Two sessions in the raw arm of `release-control` sent multiple edits to one file per turn. The old server let synchronous MCP handlers edit the same file concurrently. Pi recorded generic errors for five Rust edits and one Python edit. In controlled repetitions, different calls encountered a locked or changed source. The model repeated each failed edit and earned both rewards. The ordered gym cannot reproduce the exact thread schedules. A strict transcript comparison should fail for these episodes, including with `--pi-client`.

The following **outcome check** submits every action in order, including the retries, and tests the resulting bytes and independent grade. Run it on the reviewed build from the repository root. It locates the affected sessions in this archive and reports how dropping both complete pairs would change the comparison. No observed score or token count is replaced.

```bash
python - <<'PY'
from pathlib import Path
import json
from benchmarks.agent.curriculum import digest
from benchmarks.agent.rl import EmendEnv
from benchmarks.compare_results import load, summarize

_, tasks, pairs, _ = load(Path("benchmarks/agent/results/mcp/release-control.jsonl.gz"))
clean = []
for pair in pairs:
    episode = pair["before"]
    calls = episode["actions"]
    conflicts = [i for i, a in enumerate(calls) if a["name"] == "edit" and a["error"]
                 and a["feedback"] == digest("Error executing tool edit")]
    if not conflicts:
        clean.append(pair)
        continue
    task = tasks[pair["id"]]
    assert len(calls) > episode["turns"]
    for i in conflicts:
        assert any(a["name"] == "edit" and a["arguments"] == calls[i]["arguments"] and not a["error"]
                   for a in calls[i+1:])
    with EmendEnv(split=task.split, language=task.language, suite=task.suite, arm="raw") as env:
        env.reset(options={"id": task.id})
        changed = []
        for i, event in enumerate(calls, 1):
            result, _, done, cut, _ = env.step({"name": event["name"], "arguments": event["arguments"]})
            assert not result["error"] and not (done or cut)
            if digest(result["result"]) != event["feedback"]:
                changed.append(i)
        _, reward, done, cut, _ = env.step({"name": "finish"})
        files = {**task.files, json.loads(task.tests)["file"]: episode["submission"]}
        assert env.trace()["submission"] == digest([files, None])
        assert done and not cut and reward == 1 and episode["verified"]
        print(task.id, episode["total_tokens"], pair["after"]["total_tokens"], changed)
assert len(clean) == len(pairs) - 2
other = summarize(clean)
print(other["pairs"], other["before"]["solved"], other["after"]["solved"], other["savings_pct"])
PY
```

The server at `fb6c7fb` serializes requests within a workspace. To check simultaneous delivery without a model, run `make test-mcp`. The [concurrent edit test](../../tests/test_emend/test_mcp_server.py) sends 12 edits together, checks each intermediate response and undoes all 12. A second test sends multiple proofs for one goal.

### Compare recorded actions on a different build

Use `--compare-build` with the exact implementation digest printed when building a snapshot. This separates a regression check on a new version from strict replay on the original implementation. The command checks the selected digest and retains the checks on dependencies, action feedback, submissions and rewards. It reports the source and comparison builds separately. The starting observations are checked [separately](#isolate-the-reasoning-setting).

```bash
release_build=54a9d847392891b98aec58e2d3b194e57ba45003a3c67bbe89a27c9dd82adec2
for study in final-low final-off; do
    python -m benchmarks.replay_mcp "$d/$study.jsonl.gz" --arm after \
        --checkout "$base/0905cb3" --compare-build "$release_build" --jobs 3 --pi-client
done
```

### Replay multi-file projects

Use the same pinned compilers and Lean path as the gym. From the repository root, use the current replay script with the archived runtime.

```bash
controller="$PWD/benchmarks/replay_projects.py"
archive="$PWD/benchmarks/agent/results/mcp/projects-0905cb3.jsonl"
(
    cd "$base/0905cb3"
    PYTHONPATH="$PWD" .venv-rl/bin/python "$controller" "$archive"
)
```

The script checks the implementation and record digests and sends each recorded call to the real stdio server in a new offline workspace. It compares error flags, the file list and the exact bytes of each resulting file. It runs the Python programs, compiles and runs Rust and TypeScript, and verifies the accepted Lean proof again in a separate process. These project archives preserve actions and final files. Only the paired gym archives also check intermediate feedback hashes.

### Compare the project fixes with the sampled version

We froze sampling at `0905cb3`. A subsequent review changed project matching, rule evaluation, migrations, store cleanup and request ordering. The editor now rejects overlapping starts for a unique text replacement and preserves blank lines when a file mixes CR and LF. Renames and reference queries stop when a relevant source is unreadable. To repeat our offline check of the same seven projects on `f410a29`, use `build_mcp_snapshot` and the `controller` and `archive` paths above. The comparison requires the exact implementation fingerprint you name and prints both identities. Omitting `--compare-build` still requires the build that produced the archive.

```bash
build_mcp_snapshot f410a29
review_build=45b08d02ecfff7f866a1b3a9452d019a5c6b154d7261c65aea170a116dd3f778
(
    cd "$base/f410a29"
    PYTHONPATH="$PWD" .venv-rl/bin/python "$controller" "$archive" --compare-build "$review_build"
)
```

For the gym, compare the same recorded policies against the reviewed build. Keep the controller in the current checkout. The first four comparisons cover the assisted sides of both replications and both studies on the selected revision. The fifth covers the low-reasoning side of `release-effort`.

```bash
for study in final-low final-off release-control release-effort; do
    python -m benchmarks.replay_mcp "$d/$study.jsonl.gz" --arm after \
        --checkout "$base/f410a29" --compare-build "$review_build" --jobs 3 --pi-client
done
python -m benchmarks.replay_mcp "$d/release-effort.jsonl.gz" --arm before \
    --checkout "$base/f410a29" --compare-build "$review_build" --jobs 3 --pi-client
```

To check the raw arm, repeat the last command with `release-control.jsonl.gz`. Expect a nonzero exit for the two [concurrent edits](#concurrent-edits-in-the-original-server). Check the final submissions separately with the outcome check above. Comparing builds tests the recorded actions. A policy given different observations could choose different actions.

### Check whether the tools can express the migrations

This offline control supplies the right template to `rewrite`. It isolates capture, substitution and grading from the policy's choice of edit. It uses the answer key and must stay outside policy context. From a built checkout with the same compilers, run

```bash
python - <<'PY'
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from benchmarks.agent.curriculum import digest, select
from benchmarks.agent.programs import MIGRATIONS
from benchmarks.agent.rl import EmendEnv

rules = {m.name: (m.old + "($A, $B)", m.new + "(" + m.replacement.format(a="$A", b="$B") + ")")
         for m in MIGRATIONS}
training = {"tag": "tag_with($A, 3)", "load": "load_page(1, $A)", "rank": "rank_in($A, 7)",
            "retry_later": "queue_at(30, $A)", "bump": "increment($A, 2)", "assign": "bind_in(0, $A)"}

def check(t):
    if t.suite == "migration":
        pattern, replacement = t.family + "($A)", training[t.family]
    else:
        pattern, replacement = rules[t.name]
    with EmendEnv(split=t.split, language=t.language, suite=t.suite) as env:
        env.reset(options={"id": t.id})
        args = dict(pattern=pattern, replacement=replacement)
        obs, _, done, cut, _ = env.step(dict(name="rewrite", arguments=args))
        assert not obs["error"] and not done and not cut, (t.id, obs)
        _, reward, done, cut, _ = env.step(dict(name="finish"))
        assert reward == 1 and done and not cut, t.id
        key = json.loads(t.tests)
        expected = {**t.files, key["file"]: key["solution"]}
        assert env.trace()["submission"] == digest([expected, None]), t.id
    return t.suite, t.language

tasks = [t for split in ("train", "dev", "test") for t in select(split=split)
         if t.suite == "migration" or (t.suite == "editing" and t.name in rules)]
assert len(tasks) == 111
with ThreadPoolExecutor(max_workers=2) as pool:
    print(Counter(pool.map(check, tasks)))
PY
```

For the additional 36 clients on `780b469`, insert the following before
the closing `PY` above. Parentheses protect captures under arithmetic
operators. All templates come from the controller's answer key.

```python
from benchmarks.agent.challenge.clients import UPGRADES

rules = {u.name: (u.old + "($A, $B, $C)", u.new + "(" +
                  u.replacement.format(a="($A)", b="($B)", c="($C)") + ")")
         for u in UPGRADES}
clients = [t for t in select(split="challenge") if t.suite == "editing"]
assert len(clients) == 36
with ThreadPoolExecutor(max_workers=2) as pool:
    print(Counter(pool.map(check, clients)))
```

## Sample new sessions

Sampling needs a logged-in Pi and the external `pi-sandbox` launcher. Budget for both sides of every pair. The launcher and provider can keep their own settings and caches. New samples need not match earlier generations.

```bash
python -m benchmarks.compare_mcp --before "$base/3211595" --after "$base/3b1552f" \
  --out "$base/run" --seed 271979 --split all --thinking low --jobs 5 --retries 2
python -m benchmarks.compare_results "$base/run.jsonl.gz" --export "$base/run"
python -m benchmarks.compare_mcp --before "$base/0905cb3" --after "$base/0905cb3" \
  --out "$base/release-effort" --seed 702109 --split all --thinking low --after-thinking off \
  --jobs 5 --retries 2
python -m benchmarks.compare_mcp --before "$base/0905cb3" --after "$base/0905cb3" \
  --out "$base/release-control" --seed 837421 --split all --thinking low --before-env raw \
  --jobs 5 --retries 2
python -m benchmarks.mcp_examples "$base/extensions.jsonl" --run
python -m benchmarks.mcp_examples "$base/extensions-off.jsonl" --run --thinking off
```

For `final-off` use `--thinking low --after-thinking off --seed 622901`. For the two `direct` studies substitute `06766bf` on the after side and use the matching seed and thinking settings from the table. For the active control use `06766bf` on both sides and `--before-env raw --thinking off --seed 617993`. Give each run a fresh output path. For a short check, add `--limit 4` to the paired command. To complete that same schedule, replace `--limit 4` with `--resume` and keep the other inputs identical. Export requires the complete schedule.

### Extension checks

Run `python -m benchmarks.mcp_examples PATH.jsonl --run --thinking off` once with `--suite basic` and once with `--suite selective`, using different paths. Each suite uses a fresh project for each of the 19 extensions in each of the two editing modes. These small checks allow 12 calls and 180 seconds. The second suite includes comments, strings, nested expressions and similar names to leave untouched. Every case has a single structural rewrite that changes exactly two sites. Luna can choose its own tools. Check every file against exact expected bytes and a Tree-sitter parse, and require no extra files. Both suites are separate from the 855 gym tasks. Recheck an existing archive by omitting `--run`.

Four wrong but parseable edits at `3b1552f` with reasoning off motivated a development check of shared guidance on structural and literal edits. Compare both suites at low and off, with all 38 sessions fresh each time. Retain the change if it improves the off selective count, preserves the low selective count or improves it, and still gets every basic edit right. Report calls and tokens as well. These are repeated examples used for development. This change is confined to project tool descriptions and the Pi project and single-file launch prompts. The gym uses its own prompts and tools.

At `fd68ba1` the off selective count improved to 35. Two whole-file submissions lost the final newline and a SQL edit changed a string. For a follow-up, try explicit advice to start with a local edit and a bare-name rewrite example in `--file`. Include the project search corrections at `7e7646b`. Apply the same criteria and require more selective successes across both settings than the best qualifying earlier version. Count every missing newline as a failure. The benchmark and gym workers stay fixed.

At `919bf12` all selective edits passed but a basic Datalog edit renamed a declaration as well as the requested facts. A final prompt check clarifies that a bare name includes declarations and asks the policy to check the reported count. Apply the original criteria against `3b1552f`. Retain the original guidance if this last candidate fails. The search corrections are independent of prompt selection.

### Check feedback on broad literal edits

The final prompt candidate missed the low selective threshold. We restored the original guidance at `0905cb3`. With prompts frozen, measure a separate tool change. A literal replacement that affects both code and a comment or literal reports counts for each kind of match. This is advisory. Intentional edits still work, and gym workers with their own test feedback are unchanged.

Run the selective checks on `0905cb3` and on the build with feedback at both settings. Run the basic checks on the new build as well. Track how many calls actually return this message. Keep it if the new build passes every basic case, meets or exceeds the original `3b1552f` selective scores at each setting, and uses at most 10% more tokens across all four checks than `3b1552f`. Report both matched checks regardless of outcome. Do not infer that a difference came from a message on tasks where it never appeared. No further selection on these examples.

### Release checks

After selecting `0905cb3`, run the basic suite at low and off on that exact build to fill in its coverage. Keep all outcomes. Neither these checks nor discovery will be used to tune the prompts or select another build.

### File and project checks after the completion pilot

The new file prompt affects the standalone `--file` wrapper as well. Run the
selective extension cases on `ba4e39d`, then both basic and selective on
`2a48e82` with additional hints about identifiers. Keep these development
checks separate from the 855-task comparisons. The project wrapper has
its own prompt and still returns the source verbatim on a short read.
After inspecting these runs, clarify the scope of broad literal replacements
and preservation of final newlines. Repeat both suites at low and off on
the updated editing interface. Retain all outcomes without retries. These
checks do not select the proof policy or change any grading rules.

### Project discovery

For a separate search check, run `--suite discovery --thinking off` once on `3b1552f` and once on the selected release. Each of the 19 prompts omits the filename. The project has no local declaration of the target name. Each task asks for two changes while preserving a comment or string containing that name. Keep all outcomes and report successes, calls and tokens without further selection on this set.

The discovery controller came after the first snapshot. Use the current controller with the selected checkout's Python, tools and prompts. For example, from the repository root after building the snapshots above, run

```bash
controller="$PWD/benchmarks/mcp_examples.py"
(
    cd "$base/3b1552f"
    PYTHONPATH="$PWD" .venv-rl/bin/python "$controller" "$base/discovery-3b1552f.jsonl" \
        --run --suite discovery --thinking off
)
```
