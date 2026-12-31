# Emend as a coding environment

There are five entry points for agents and policies.

* `emend-pi` runs one agent in a trusted project, optionally limited to a proof or file.
* `benchmarks.agent.rl` gives a policy an isolated task, tool observations and a terminal reward. It runs offline without Pi, model weights or an API key.
* [`benchmarks.local_mcp`](LOCAL.md) compares a single answer with two sets of [emend tools](#which-tools-can-the-model-use). It runs against a private llama.cpp socket.
* [`benchmarks.direct_pi`](MCP_PROTOCOL.md#one-luna-response-without-tools) measures what a Pi model can solve in one response without tools. It defaults to Luna. Use [`--model`](MCP_PROTOCOL.md#repeating-the-comparisons-with-another-pi-model) to match the interactive runs.
* `benchmarks.agent.run` compares two tool sets on the same tasks using Pi. [Results](RESULTS.md) includes the hard Topology by Example cases and the solver-only controls. The [MCP study](MCP_RESULTS.md) compares frozen revisions and provider reasoning levels.

Run the Python examples from the repository root. The benchmarks and data are repository tools. Only `emend-pi` and its support modules ship as part of the Python package.

## First episode

Use Linux with Bubblewrap, unprivileged user namespaces, `prlimit` and `/usr/bin/python3` (3.11+). [Reproduction instructions](REPRODUCE.md) give the pinned setup, other compilers and data checks. For local development with the repository's usual Rust build, use the MCP virtual environment.

```bash
make test-mcp
source .venv-mcp/bin/activate
python -m benchmarks.agent.rl manifest
python -m benchmarks.agent.rl list --language python --suite migration --seed 13
```

Here is a complete rollout. Substitute your own policy's next tool call for each action.

```python
from benchmarks.agent.rl import EmendEnv, replay

with EmendEnv(language="python", suite="migration", seed=13) as env:
    obs, info = env.reset(options={"id": "python/migration/tag_8"})
    print(obs["prompt"], [tool["name"] for tool in obs["tools"]])
    obs, *_ = env.step({
        "name": "rewrite",
        "arguments": {"pattern": "tag($A)", "replacement": "tag_with($A, 3)"},
    })
    obs, reward, terminated, truncated, info = env.step({"name": "finish"})
    assert (reward, terminated, truncated) == (1.0, True, False)
    trace = env.trace()

assert replay(trace) == trace
```

For a policy outside Python, start `python -m benchmarks.agent.rl serve --language python --suite migration --seed 13`. Send one JSON request per line and read one reply per line. Use UTF-8. EOF closes the process.

```jsonl
{"op":"reset","options":{"id":"python/migration/tag_8"}}
{"op":"step","action":{"name":"rewrite","arguments":{"pattern":"tag($A)","replacement":"tag_with($A, 3)"}}}
{"op":"step","action":{"name":"finish"}}
{"op":"trace"}
```

Save the last reply alone as `trace.json` and check it with `python -m benchmarks.agent.rl replay trace.json`. An infrastructure error aborts the worker. Discard that incomplete episode.

## Policy contract

Use one `EmendEnv` per rollout worker. Keep the policy outside the controller and give it only `observation`. The initial observation contains `system`, `prompt`, `tools` (name, description and JSON Schema) and `remaining`. Subsequent observations contain the tool `name`, `result`, `error` and updated budgets. The controller's `info` carries the task id, split, episode position and level. Ids can reveal theorem names. Keep those fields, the repository and all reference, archive and test data out of model context.

* `reset()` opens a new workspace and MCP process, discarding any unfinished episode. It returns `(observation, info)`. `reset(seed=13)` restarts the sequence. `reset(options={"episode": 42})` seeks directly to an absolute zero-based position. `reset(options={"id": ...})` selects a single task in the current split and filters, leaving the cursor alone.
* `step(action)` returns `(observation, reward, terminated, truncated, info)`. The only actions are MCP calls and `finish`. Both short names and `mcp__emend__` names work. Invalid actions spend a call. A rejected proof normally returns compiler feedback, with no reward.
* Reward is zero until grading. A verified Lean proposal or explicit `finish` terminates the episode. Running out of calls or proof submissions truncates it. Both paths grade the last submission in a fresh workspace and pay **1 for a pass, 0 otherwise**. A submitted Lean proof must also compile independently with the original statement. An unfinished proof receives zero. Stop at either flag. Stepping again requires a reset.
* By default a policy has 40 calls including up to 16 Lean proposals. Pass `max_calls` or `attempts` to adjust them. A custom trainer controls token and time limits. The paired Pi runner has additional limits and requires normal completion for program tasks.
* `trace()` returns a JSON-serializable completed episode. Store it with the policy checkpoint, sampler settings and seed. Replay reruns actions in fresh workers and verifies the release, runtime, initial observation, every transition, submission digest and reward. It raises on a difference. Timing and model text are absent. Hosted generation can vary between requests.

### What the policy sees

Read the advertised schemas on each reset. `finish` submits the current work. There is no shell action.

| Task | First observation and actions |
|---|---|
| Function edit or migration | The prompt includes the starter file. Use `edit(old, new)` for unique text, `rewrite(pattern, replacement)` for structural matches, or `write(source)` for the entire file. Use `read` to refresh or `undo` to revert the latest change. |
| Standard input and output | The starter is in the prompt. Submit a complete program with `write(source)`. Send the full corrected program if the public tests fail. |
| Lean theorem | Use `prove(proof)` for one complete term beginning with `by`. `goals` shows the context and candidate premises, `lookup(query)` searches names and types, and `signatures(names)` checks up to eight exact names when available. |

Program changes run two public tests automatically. A failed check leaves the changed file in place. For a migration, map each old argument to a capture and check the new argument order. If a rewrite was wrong, call `undo` once per applied change and `read` to confirm the file before trying another template. A rejected edit with no change adds nothing to undo. The final reward comes from a separate grader.

A proof may use local facts inside the term. Extra declarations are rejected. For a conjunction, the initial goal display can preview the two branches of `constructor`. A preview leaves the theorem untouched. After a failed proposal, `goals` requests the full available proof state, including hypotheses omitted from the shorter error response.

<a id="what-counts-as-basic-tools"></a>

### Which tools can the model use?

Both `raw` and `emend` run the emend MCP server. Only the separate
`direct` condition has no tools. The model sees the task and starter,
replies once and gets no feedback. The controller then grades its answer.

| Task | Available in both interactive conditions | Additions in `emend` |
|---|---|---|
| Python, Rust or TypeScript file edit | `read(offset=0)`, literal `edit(old, new, all_matches=false)`, `write(source)`, `undo()` | Structural `rewrite(pattern, replacement)` and hints about repeated calls |
| Standard input and output | `write(source)` | None |
| Lean with project imports | `prove(proof)` with compiler feedback and `lookup(query)` over the supplied catalog | `goals()` with proof state and candidate premises |
| Lean with Mathlib only | `prove(proof)`, catalog `lookup(query)` and `signatures(names)` for 1–8 exact names | `goals()` and a wider `lookup` that also searches imports |

On programming tasks a change by `edit`, `write` or `rewrite` runs two
public checks automatically. Undo restores the previous file without
running them. On both kinds of Lean task, `emend` also condenses repeated
hypotheses and includes the first remaining goal when available after
a rejected proof. Neither condition has a shell.

Both RL arms include `finish` and use the same independent grader. In Pi,
ending the conversation serves as `finish`. A verified proof ends either
kind of episode immediately. See the [paired traces](examples/) for the
initial prompts, tool schemas and observations.

## Curriculum

The default split is `train`. Filter by `language`, `suite` and `level`. Each epoch visits each selected task once, in increasing level order and then by SHA-256 of `[version, seed, epoch, id]`. Levels are rough within-suite stages. For parallel workers assign absolute positions `worker + step * worker_count`. Start each rollout with fresh policy history and model caches. A repeated task in a later epoch is still the same task for evaluation.

| Training suite | Lean | Python | Rust | TypeScript | Exercise |
|---|---:|---:|---:|---:|---|
| `workbook` | 120 | | | | Lean Workbook algebra, three proof-length bands |
| `bridges` | 20 | | | | Mathlib topology, four exercises per level |
| `practice` | 24 | | | | Original proof targets from four Topology by Example modules |
| `migration` | | 24 | 24 | 24 | Update two to ten calls with nested arguments |
| `exercism` | | 12 | 12 | 12 | Eight exercise families with canonical and supplemental tests |
| `rlvr` | | 120 | 120 | 120 | OpenEuroLLM standard I/O tasks across five levels |
| `multiswe` | | | 6 | 6 | Small native issue reproductions based on Multi-SWE-RL |
| **Total** | **164** | **156** | **162** | **162** | **644 training episodes per full epoch** |

These are adaptations with local verifiers. Python, Rust and TypeScript ports of a problem share its examples. The 644 entries include translations and related variants. Keep related variants together when splitting further. [Sources and licenses](data/SOURCES.md) describe upstream revisions, sampling and modifications.

The 17 development and 194 test entries are separate. The three constructed Lean books (`topology`, `routes`, `transfers`) expose only the target, imports and, in the first book, an informal argument. The `checkpoints` and `standalone` tests draw real targets from 29 other modules with the compiled project excluded. `editing` covers repairs and larger migrations in all three programming languages. The repository includes the results on these tests. Use a fresh split for a new confirmatory study.

To work toward the harder project proofs, train on `bridges` and `practice`. Keep `checkpoints` and `standalone` for measurement. One example both agents missed is `lean/checkpoints/bijective_connectedComponentsMap_iff`.

```bash
python -m benchmarks.agent.rl list --language lean --suite practice --level 5
python -m benchmarks.agent.rl list --split test --language lean --suite checkpoints
python -m benchmarks.agent.rl serve --split test --language lean --suite checkpoints
```

Send `{"op":"reset","options":{"id":"lean/checkpoints/bijective_connectedComponentsMap_iff"}}` to the last command. For a paired comparison, start another process with `--arm raw` and use the same id with a fresh policy context.

### Harder challenges

Use `--split challenge` for [73 additional tasks](challenge/curriculum.lock.json).
This split is separate from the 855-task gym. The paired runner keeps `--split all`
on the original train, dev and test splits. Do not mix releases in one comparison.

* The 37 `standalone` proofs come from separate Topology by Example modules.
  The compiler sees the original Mathlib prerequisites and section context.
  The learner sees an anonymous theorem with its proof masked. The target
  module and its compiled dependencies from the project stay outside the sandbox.
* The 36 `editing` tasks test 12 three-argument SDK migrations in Python, Rust
  and TypeScript. The new API takes two arguments. Correct edits must preserve
  the roles of nested expressions, units, direction and boundary conventions
  at 12 sites. Group translations by family for analysis.

```bash
python -m benchmarks.agent.rl manifest --split challenge
python -m benchmarks.agent.rl list --split challenge --language lean
python -m benchmarks.agent.rl serve --split challenge --language rust
```

Use `EmendEnv(split="challenge", language="lean")` for a policy in Python.
Keep this split out of prompt development. For evaluations, group the three
translations of each SDK task together and report the 37 proofs separately.
Use the [control checks](REPRODUCE.md#checking-the-challenge) to verify
the original proofs, broken clients and reference migrations without Pi.

## One agent with Pi

Install `emend[mcp]` or use the virtual environment above. Provide the local `pi-sandbox` launcher with `--ro`, `--rw` and `--mcp` support, Pi's `openai-codex` login and model access. Focused workflows and the paired runner use `/usr/bin/nc.openbsd` to connect to one private MCP socket. These external executables are separate from emend.

```bash
example=$(mktemp -d)
printf '%s\n' 'export function readPage(n: number) { return n; }' > "$example/pages.ts"
printf '%s\n' 'const pages = [readPage(2), readPage(3)];' > "$example/client.ts"

emend-pi --project "$example" --tools search --system-prompt 'Use search and report the filename.' \
  --json 'Where is readPage defined?'

emend-pi --project "$example" --file client.ts --json \
  'Update each readPage(x) to getPage(x, 1), preserving the original arguments.'

emend-pi --project "$TBE" \
  --proof 'TopologyByExample/Theorems/MapFibres.lean::TopologyByExample.MapFibres.finite_of_injective[proof]' \
  --thinking off --json 'Prove the selected theorem.'
```

The first two examples use only the temporary TypeScript files. The first restricts the agent to search. The second returns a staged diff. The third uses the [pinned Topology by Example checkout](REPRODUCE.md#lean-dependencies) and masks the existing proof. All three leave the original source unchanged. Use `--system-file prompt.txt` to read custom instructions from a file or `-` for a task on stdin. Choose a project whose source you can share with the model provider.

Defaults are `--model gpt-6-luna --thinking low --max-calls 40 --attempts 16 --max-output 12000 --timeout 900`. Output tokens are checked at message boundaries. A final message can exceed the cap.

One MCP server handles requests in arrival order. Each edit and check completes before the next action starts, even when a model proposes several changes in one turn. For exact replay, send one action at a time with `EmendEnv.step` or `rl serve`. Parallelize across independent environments. A Pi client can start calls in a different order from the one in which the server receives them.

* General mode mounts the project read-only and starts the `agent` profile. It exposes `read`, `search`, `references`, `check`, `edit`, `rewrite`, `set_component` and `rename`. Analysis uses a temporary cache. Narrow the set with `--tools read,search,check`. Shared tool names use the compact schemas by default. Choose `--profile core` for the standard schemas. A selection such as `--tools search,transform` that requires the standard server still selects it automatically.
* **General `--apply` grants direct write access to the project** throughout the run. The `agent` editing tools require `apply=true` to save a change. Use a disposable worktree and inspect the diff. A normal Pi exit alone does not establish task success.
* `--file` stages one supported file and returns a diff. The default prompt includes the source up to 4,096 bytes. For larger inputs or custom prompts, use `read` and follow any continuation offset. The agent can `edit`, `rewrite`, `write` or `undo`. `--apply` publishes a changed file after normal completion and a successful Tree-sitter parse. This covers Python, TypeScript and JavaScript variants, Rust, Lean, HTML, CSS, SQL, Jinja2 and Datalog. Run the project's tests afterward. For Lean proof checking use `--proof`.
* `--proof` masks one exact Lean proof. Use a trusted project with built dependencies. The agent gets a statement, search of imported signatures, goals, premise suggestions, exact name checks and proposal feedback. It returns the first verified term after rechecking it on a fresh snapshot. `--apply` publishes only that proof. Both focused modes refuse publication if the original source changed.
* With Pi 1.12 the proof session ends at verifier acceptance or final rejection. A temporary extension stops the turn and records `proof_stop_requests`. This count must match the number of metered provider turns. The [comparison protocol](MCP_PROTOCOL.md) describes how the runner distinguishes the local cancellation from a new provider turn. File and project agents can continue checking their edits.
* `--json` includes public calls, their arguments and outputs, timing and usage. `total_tokens` includes input, cache reads, cache writes and output. Reasoning is already part of output. Check `provider_levels` and `reported_turns` before comparing budgets. Treat logs and saved traces like source code. Keep them private if they contain private code.

Pi can reach the provider and shares launcher settings and access credentials. The focused MCP workers and evaluators have separate, offline Bubblewrap namespaces with runtime mounts and a disposable task directory. Task isolation prevents accidental reuse across retries. Treat the setup as a research harness for controlled tasks. For hostile submissions, use separately provisioned workers with stronger resource and credential isolation.
