# Example episodes

These eight `emend-rl-v1` traces contain public tool actions from `gpt-6-luna` on the training split. They are replay fixtures and are excluded from the test statistics. They contain no Pi transcript, provider session ids, timing or expected private answers.

| File prefix | Training task |
|---|---|
| `lean` | `lean/workbook/lean_workbook_251` |
| `python` | `python/migration/load_8` |
| `rust` | `rust/multiswe/tokio-rs__bytes-469` |
| `typescript` | `typescript/multiswe/remix-run__react-router-10612` |

We sampled fresh calls on `780b469` using one worker slot per pair, seed 23, low reasoning and the long limits. The two arms had independent Pi and MCP sessions. We captured the calls with `rl capture`. The previous examples for the `f410a29` runtime remain at `170db5b`. The original traces for `0905cb3` are at `f74d04a`.

The [selected runtime](../REPRODUCE.md#pinned-local-build) has implementation digest `b5f8e119d0866c77a151992dfc9bd966031840240992cea5f7272499f8e966b2`. All eight examples passed. The observations, budgets, rewards and submission digests replayed exactly on a clean wheel and an editable install. For each example we also sent an invalid action to `rl serve`, then ran two complete rollouts with a fresh reset before each in the same process. Both produced the full recorded trace.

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
