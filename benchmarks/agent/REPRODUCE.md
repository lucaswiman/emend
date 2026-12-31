# Reproducing an experiment

The [curriculum lock](data/curriculum.lock.json) covers the records, task prompts, starters, cases, grader parameters and signature catalogs. The release SHA-256 is `6fc868f5d01b41a39d6109e52871c2b5309a0e8d1d116da715f0b3b3ad3ced0e`. The Python controller also fingerprints its source, the native extension, package versions and relevant toolchain in each new trace. Store the git revision with every run.

1. Recompute the published statistics from [archived outcomes](results/) and regrade the submitted code. This needs no provider access.
2. Replay **actions** in the locked environment. Playback checks every observation, limit, termination flag, reward and final submission digest. It fails on drift.
3. Run the same design with fresh agents. A seed controls assignment and order. Hosted decoding, model aliases, caches, elapsed time, scheduling and nondeterministic candidate programs can vary. Preserve every run, even on failure.

## Pinned local build

The tested system was Linux aarch64, Bubblewrap 0.9.0 with unprivileged user namespaces, util-linux `prlimit`, uv 0.13.8, CPython 3.14.10t for the controller, rustc 1.100.0 and GCC 13.3.0. Use a clean checkout with `rust/Cargo.lock`. Run from the root in Bash.

```bash
export CARGO_HOME="$HOME/.cargo"
export RUSTFLAGS="--remap-path-prefix=$PWD=/emend --remap-path-prefix=$CARGO_HOME=/cargo"
export SOURCE_DATE_EPOCH=1780000000
uv venv --python 3.14.10t .venv-rl
uv pip install --python .venv-rl -r benchmarks/agent/requirements.txt
uv pip install --python .venv-rl --no-build-isolation --no-deps .
source .venv-rl/bin/activate
python -m benchmarks.agent.rl manifest
python -m benchmarks.agent.results
```

The wheel and an independent editable build produced identical native extensions on the test machine. For the eight [training examples](examples/), check out `f30a80b` before building. That commit includes the refreshed examples and the same code as `8530aef`. We recorded the actions from Luna on `780b469`, then replayed them on the corrected verifier. Only the implementation fingerprint changed. For a study, build the specific revisions in the [study protocol](MCP_PROTOCOL.md#frozen-comparisons).

| Use | Revision | Native extension SHA-256 |
|---|---|---|
| Local model | `8530aef` | `1fcb7051e0008945ce8570e4a8448213727468aac2d2c57856fd0c0acc1c1f10` |
| Refreshed training examples | `f30a80b` | `1fcb7051e0008945ce8570e4a8448213727468aac2d2c57856fd0c0acc1c1f10` |
| Luna completion comparisons | `780b469` | `1fcb7051e0008945ce8570e4a8448213727468aac2d2c57856fd0c0acc1c1f10` |
| Reviewed runtime | `f410a29` | `1fcb7051e0008945ce8570e4a8448213727468aac2d2c57856fd0c0acc1c1f10` |
| Selected sampling build | `0905cb3` | `cdae8823f2d005e245306385449d3ccc76681190504dcd47ae6fb44106abbfd2` |
| Original baseline | `3211595` | `a5096011b07344d7c89bdf0016fb6407f231c453db58756fa544e9dc15480aef` |

A different target, compiler, linker or build flags may produce a different binary. Keep the build for strict playback. To establish a fresh baseline on a different system, run `smoke` there and keep its traces.

* Python candidates use system `/usr/bin/python3` (3.12.3 here). Rust candidates use `rustc`, edition 2021, linked by `gcc`.
* For TypeScript put Node 24.19.0 and the `tsc` executable from TypeScript 5.9.3 on `PATH`. The worker uses the compiler package enclosing the resolved script, strict mode, ES2022 and CommonJS. No npm install runs during a task.
* Lean uses the pinned project below. Python-only episodes and the summary command need no Lean, Node or Pi installation.

The current file editor presents a repeated call as a [copyable pattern](LOCAL.md#a-formatting-problem-on-the-challenge). The recorded builds included counts on the same line. For exact replay, keep the source tree and installed package at the same pinned version. You can [fetch the original commits](MCP_PROTOCOL.md#rebuild-and-replay-both-sides) from the PR. Use a fresh output directory for a new policy on the current interface.

For all-language playback, make sure the controller can find Node and TypeScript after activating the virtual environment. These executables are separate from the Python lock file. With the pinned Node available, one way to prepare `tsc` locally is

```bash
npm install --prefix "$VIRTUAL_ENV" --ignore-scripts --no-audit --no-fund typescript@5.9.3
export PATH="$VIRTUAL_ENV/node_modules/.bin:$PATH"
node --version
tsc --version
```

## Lean dependencies

Use a clean checkout of [Topology by Example](https://github.com/DRMacIver/topology-by-example/tree/de360b1492ced1ef4763ee28d87023365a06d488) and its Lake manifest. To prepare a separate checkout run the following from emend.

```bash
git clone https://github.com/DRMacIver/topology-by-example.git ../topology-by-example-rl
git -C ../topology-by-example-rl checkout --detach de360b1492ced1ef4763ee28d87023365a06d488
export TBE="$(cd ../topology-by-example-rl/lean && pwd)"
```

Set `TBE` to the absolute path to the project's `lean` directory. Lean 4.37.0-rc1 and Mathlib `d747d5237e0ed5c590edf2e8a9bf17702373c0a4` are pinned there. Use elan and Lake to install dependencies and cache Mathlib. The training suites and both original-theorem test sets need only Mathlib. The three constructed project suites and full archive audit additionally need the 52 direct imports from `modules` and their dependencies.

```bash
(cd "$TBE" && lake exe cache get)
python -m benchmarks.agent.public_data modules | (cd "$TBE" && xargs -r lake build)
export LEAN_PATH="$(cd "$TBE" && lake env printenv LEAN_PATH)"
export PATH="$(cd "$TBE" && lake env lean --print-prefix)/bin:$PATH"
lean --version
python -m benchmarks.agent.public_data indices
```

Set the Lean paths **after** activating a virtual environment. Switching environments can restore an earlier `PATH`. Use the actual Lean binary for the offline workers. An elan shim cannot fetch a toolchain there. Workers mount compiled library directories read-only. They exclude the Topology by Example build from all Mathlib-only tasks. The exercise books and target source modules stay on the controller.

## Smoke tests and replay

```bash
out=$(mktemp -d)
python -m benchmarks.agent.smoke --out "$out/traces"
python -m benchmarks.agent.rl replay "$out/traces/"*.json
```

This records and re-executes a positive and a negative training episode per language, including rejected proposals, undo, invalid tools, compiler errors and budget exhaustion. Use `--language python` for a quick run. [Captured Luna examples](examples/) demonstrate live training actions on the pinned build. Use `python -m benchmarks.agent.rl replay benchmarks/agent/examples/*.json` with the corresponding runtime.

## Paired runs with Pi

Install the launcher described in the [guide](README.md). Use `--split dev` for iteration. By default both arms run. `--tasks` takes the final component of each task id. Results go into a fresh directory, with an assignment manifest and a separate `result.json` for each arm. Use an external private directory.

The local launcher used Pi 1.12.0. The SHA-256 of `pi-sandbox` was `a418b0285827e394dab9c877d948a600510a5c69fe9aee20d54b443a00c51a23` and the Pi binary was `e2719405a4c9ac6629350982a1d7cb62baaf722926157852ac5bea0f04c9bdc0`. Pi settings, credentials and binaries are not distributed here. The offline environment does not invoke Pi.

```bash
out=$(mktemp -d)
python -m benchmarks.agent.run --split train --language python --suite migration \
  --tasks tag_8 --seed 13 --jobs 1 --out "$out/python"
python -m benchmarks.agent.score "$out/python"
python -m benchmarks.agent.rl capture "$out/python/tag_8-emend/result.json" --out "$out/action.json"
python -m benchmarks.agent.rl replay "$out/action.json"

python -m benchmarks.agent.run --split dev --suite transfers --tasks dev_preconnected \
  --jobs 2 --seed 13 --out "$out/lean"
python -m benchmarks.agent.score "$out/lean"
```

`capture` is for normally completed sessions from the current paired runner. It checks the manifest, task, catalog, prompt, tool responses, final source and grade by executing every call on a new worker. Pi's final text message becomes an RL `finish` if needed. Calls after RL termination, changed catalogs, changed feedback or interrupted runs cannot be converted faithfully and are rejected. Keep the original logs. The compact results archive is intended for grading and statistics and omits the full transcript.

The [results table](RESULTS.md) lists the frozen revisions and seeds. For a new block select a single suite and language, `--split test --long --jobs 3 --seed N` and a new `--out`. The early pilot used `--short`. The tool implementations evolved. To reconstruct a historical design, check out its revision separately and use that revision's protocol and CLI. The early workbooks predate the unified runner.

Do not retry losses, timeouts or budget exhaustion. For a provider or infrastructure failure, preserve the original directory, fix the infrastructure and rerun **both** arms of the affected task in new sessions with the same settings and `--tasks NAME`. Supply the main directory followed by replacement directories to `benchmarks.agent.score`. It checks assignments, protocol, paired inputs, unique sessions and complete replacements. Score a new replication separately.

## Offline audits

```bash
out=$(mktemp -d)
python -m benchmarks.agent.results --regrade --jobs 2
python -m benchmarks.agent.controls --training --jobs 2
python -m benchmarks.agent.controls --jobs 2
python -m benchmarks.agent.public_data verify --jobs 2
for book in Topology Routes Transfers Bridges; do
  lean "benchmarks/agent/$book.lean"
  python -m benchmarks.agent.lean_controls --book "$book" --out "$out/$book.jsonl"
done
for suite in practice checkpoints standalone; do
  python -m benchmarks.agent.lean_controls --suite "$suite" --out "$out/$suite.jsonl"
done
```

These checks compile the archived submissions, verify program oracles and broken starters, check the public Lean references, and compare the constructed books with single-attempt, model-free controls. Use fresh destinations each time. When summarizing `lean_controls`, filter out `split == "dev"`. The historical transfer rendering error is preserved in git at `8fc3125`.

## Checking the challenge

The [challenge lock](challenge/curriculum.lock.json) covers a separate 73-task
release, `a06c77075d9eb3eda17601b8c83525dfcd16f574aeca16224453643afee9425d`.
Use the same pinned tools as above. The controls need no model. The optional
`--tbe` argument additionally rebuilds the theorem records from the pinned
Git revision and compares every byte. Supply the repository root.

```bash
python -m benchmarks.agent.rl manifest --split challenge
python -m benchmarks.agent.challenge.verify --tbe "$TBE/.." --jobs 3
out=$(mktemp -d)
python -m benchmarks.agent.lean_controls --challenge --jobs 2 --out "$out/controls.jsonl"
cmp "$out/controls.jsonl" benchmarks/agent/challenge/controls.jsonl
```

Each Lean control must pass the component checker and plain Lean axiom audit.
The `lean_controls` command grades `by exact?` and `by grind` separately on each
statement, in fresh workers with the same restrictions as an agent submission.
On the [recorded run](challenge/controls.jsonl) every reference passed. Neither
tactic alone solved any of the 37 problems.
Every program must pass with its original SDK, fail unchanged with the new
SDK and pass after the reference migration. An off-by-one variant has valid
signatures and call counts and must fail on a numeric result. The controller
computes expected values independently of the emitted program text. Scoring
checks code outside the editable bodies, call counts and signed outputs on
13 inputs. It cannot enforce every style instruction inside a body, such as
avoiding local declarations, or prove equality on arbitrary inputs.

## Rebuilding the bundled data

Rollouts use the committed subset without downloading anything. To verify provenance, fetch the inputs below from the immutable revisions in [data/SOURCES.md](data/SOURCES.md) into a separate folder `$inputs`. Keep exact bytes, including line endings.

| Upstream | File relative to `$inputs` |
|---|---|
| Lean Workbook `lean_workbook.json` | `lean_workbook.json` |
| OpenEuroLLM `data/train-00000-of-00001.parquet` | `oellm-train.parquet` |
| Exercism `exercises/<exercise>/canonical-data.json` for the eight keys of `public_data.EXERCISM` | `exercism/<exercise>.json` |
| Multi-SWE-RL `data_20240601_20250331/<lang>/<org>__<repo>_dataset.jsonl` for the eight repositories in `data/multiswe.yaml` | `mswe/<lang>/<org>__<repo>_dataset.jsonl` with `lang` equal to `rust` or `ts` |

```bash
python -m benchmarks.agent.public_data workbook "$inputs"
python -m benchmarks.agent.public_data exercism "$inputs"
python -m benchmarks.agent.public_data multiswe "$inputs/mswe"
uv run --no-project --python 3.12 --with duckdb==1.4.3 \
  python -m benchmarks.agent.public_data oellm "$inputs"
python -m benchmarks.agent.public_data tbe "$TBE/.."
python -m benchmarks.agent.public_data indices
```

The converters compare bytes against the checked-in extracts. Multi-SWE-RL checks the original issue rows by hash. Its small local reproductions have separate positive and negative controls. The Lean workbook selection is frozen by row id, so a different local compiler cannot silently select a different population.
