# Example episodes

These eight `emend-rl-v1` traces contain public tool actions from `gpt-6-luna` on the training split. They are replay fixtures and are excluded from the test statistics. They contain no Pi transcript, provider session ids, timing or expected private answers.

| File prefix | Training task |
|---|---|
| `lean` | `lean/workbook/lean_workbook_251` |
| `python` | `python/migration/load_8` |
| `rust` | `rust/multiswe/tokio-rs__bytes-469` |
| `typescript` | `typescript/multiswe/remix-run__react-router-10612` |

Each pair used one worker slot, seed 23, low thinking and the long limits. The two arms had independent Pi and MCP sessions. We captured the calls with `rl capture`, then executed those actions in fresh environments at revision `56eb474` after an archive-reporting change. Every observation, action, reward, terminal flag and final submission digest matched. Each saved trace includes the updated implementation fingerprint and passed strict replay on a second clean build.

Use the [pinned build](../REPRODUCE.md) and run from the repository root.

```bash
python -m benchmarks.agent.rl replay benchmarks/agent/examples/*.json
```

With a different build, run `python -m benchmarks.agent.smoke --out "$HOME/emend-smoke-1"` to make local positive and negative traces. Always choose a new directory. A replay mismatch identifies a changed runtime or transition. Keep the original record intact.
