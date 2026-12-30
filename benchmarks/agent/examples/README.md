# Example episodes

These eight `emend-rl-v1` traces contain public tool actions from `gpt-6-luna` on the training split. They are replay fixtures and are excluded from the test statistics. They contain no Pi transcript, provider session ids, timing or expected private answers.

| File prefix | Training task |
|---|---|
| `lean` | `lean/workbook/lean_workbook_251` |
| `python` | `python/migration/load_8` |
| `rust` | `rust/multiswe/tokio-rs__bytes-469` |
| `typescript` | `typescript/multiswe/remix-run__react-router-10612` |

These are fresh sessions on revision `3b1552f`. Each pair used one worker slot, seed 23, low thinking and the long limits. The arms had independent Pi and MCP sessions. We captured the calls with `rl capture` and verified all eight traces on both a wheel and a clean editable build. The implementation fingerprint was `76f503617fae8477689cd22f65b58fde60d8d30cc37a7fbb7b13671a088fdbcd`.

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
