# Example episodes

These eight `emend-rl-v1` traces contain public tool actions from `gpt-6-luna` on the training split. They are replay fixtures and are excluded from the test statistics. They contain no Pi transcript, provider session ids, timing or expected private answers.

| File prefix | Training task |
|---|---|
| `lean` | `lean/workbook/lean_workbook_251` |
| `python` | `python/migration/load_8` |
| `rust` | `rust/multiswe/tokio-rs__bytes-469` |
| `typescript` | `typescript/multiswe/remix-run__react-router-10612` |

We sampled these calls on `0905cb3` using one worker slot per pair, seed 23, low reasoning and the long limits. The two arms had independent Pi and MCP sessions. We captured the calls with `rl capture`. Git revision `f74d04a` contains the original traces for the `0905cb3` runtime.

These copies use the [reviewed runtime](../REPRODUCE.md#pinned-local-build). We reran every recorded action in fresh workers. Only `runtime.implementation` changed, from `54a9d847392891b98aec58e2d3b194e57ba45003a3c67bbe89a27c9dd82adec2` to `45b08d02ecfff7f866a1b3a9452d019a5c6b154d7261c65aea170a116dd3f778`. The observations, budgets, rewards and submission digests matched. All eight traces replayed on both a wheel and a clean editable install. For each example we also sent an invalid action to `rl serve`, then ran two complete rollouts with a fresh reset before each in the same process. Both produced the full recorded trace.

For example, to collect a new pair and save its assisted trace, choose a new directory under `$HOME` and run the following commands.

```bash
out="$HOME/emend-python-example"
python -m benchmarks.agent.run --language python --suite migration --split train \
  --tasks load_8 --seed 23 --thinking low --jobs 1 --out "$out"
python -m benchmarks.agent.rl capture "$out/load_8-emend/result.json" --out "$out/episode.json"
python -m benchmarks.agent.rl replay "$out/episode.json"
```

Use the [pinned build](../REPRODUCE.md) and run from the repository root.

```bash
python -m benchmarks.agent.rl replay benchmarks/agent/examples/*.json
```

With a different build, run `python -m benchmarks.agent.smoke --out "$HOME/emend-smoke-1"` to make local positive and negative traces. Always choose a new directory. A replay mismatch identifies a changed runtime or transition. Keep the original record intact.
