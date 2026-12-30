# Emend as a coding environment

There are three entry points. All use real emend MCP tools.

* `emend-pi` runs one agent in a trusted project, optionally limited to a proof or file.
* `benchmarks.agent.rl` gives a policy an isolated task, tool observations and a terminal reward. It runs offline without Pi, model weights or an API key.
* `benchmarks.agent.run` compares two tool sets on the same tasks using Pi. [Results](RESULTS.md) includes the hard Topology by Example cases and the solver-only controls.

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
    obs, *_ = env.step({"name": "read"})
    print(obs["result"])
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
{"op":"step","action":{"name":"read","arguments":{}}}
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

For a Lean policy such as CarveLean, translate a search into `lookup(query=...)`, simple name checks into `signatures(names=[...])` where available, and a whole proof into `prove(proof="by ...")`. Expose `goals` as its own action. Check the advertised schemas on reset. The checker accepts a single proof term, excluding auxiliary declarations. No shell action is available.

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

## One agent with Pi

Install `emend[mcp]` or use the virtual environment above. Provide the local `pi-sandbox` launcher with `--ro`, `--rw` and `--mcp` support, Pi's `openai-codex` login and model access. Focused workflows and the paired runner use `/usr/bin/nc.openbsd` to connect to one private MCP socket. These external executables are separate from emend.

```bash
emend-pi --project . --system-prompt 'Use search and report the definition.' \
  'Where is detect_language defined?'

emend-pi --project "$TBE" --proof 'Demo/Example.lean::Demo.add_flip[proof]' \
  --system-file prompt.txt 'Fill the missing proof.'

emend-pi --project . --file client.ts --json \
  'Update each readPage(x) to getPage(x, 1), preserving the original arguments.'
```

Replace the example filenames and selector with entries in your project. Use `-` for a task on stdin. Defaults are `--model gpt-6-luna --thinking low --max-calls 40 --attempts 16 --max-output 12000 --timeout 900`. Output tokens are checked at message boundaries. A final message can exceed the cap.

* General mode mounts the project read-only and exposes `search,references,transform,check` by default. Use `--tools` to choose a subset. **General `--apply` grants direct write access to the project** for the whole run. Use a disposable worktree.
* `--file` stages one Python, Rust or TypeScript file. It returns a diff. `--apply` publishes on normal completion and a successful syntax check. Run the project's own tests afterward. Structural suggestions, `matches` and `rewrite` complement literal edits, whole-file writes and undo.
* `--proof` masks one exact Lean proof. Use a trusted project with built dependencies. The agent gets a statement, search of imported signatures, goals, premise suggestions, exact name checks and proposal feedback. It returns the first verified term after rechecking it on a fresh snapshot. `--apply` publishes only that proof. Both focused modes refuse publication if the original source changed.
* `--json` includes public calls, their arguments and outputs, timing and usage. Treat logs and saved traces like source code. Keep them private if they contain private code.

Pi can reach the provider and shares launcher settings and access credentials. The focused MCP workers and evaluators have separate, offline Bubblewrap namespaces with runtime mounts and a disposable task directory. Task isolation prevents accidental reuse across retries. Treat the setup as a research harness for controlled tasks. For hostile submissions, use separately provisioned workers with stronger resource and credential isolation.
