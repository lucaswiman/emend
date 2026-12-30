# Luna and the emend MCP

See the [comparison protocol](MCP_PROTOCOL.md) for the frozen revisions, reasoning levels, sampling, budgets, checks and commands. The [original gym study](RESULTS.md) covers the individual topology curricula and deterministic controls.

## Training experiments

These are paired tuning runs. None of these sessions contribute to the complete comparisons. The code experiments reused a fixed selection of 33 training tasks. The Lean experiments used the same 36 training tasks with thinking off. Every pair and every repetition started with fresh sessions.

| Change | Solved before → after | Total tokens before → after | Saved overall | Saved on common successes |
|---|---:|---:|---:|---:|
| Pruned tools on 17 dev tasks with thinking off | 17 → 17 | 73,086 → 75,501 | −3.3% | −3.3% |
| Show starter and retain editing tools | 33 → 32 | 71,833 → 70,620 | 1.7% | 7.4% |
| Show starter, start with an edit, restrict whole programs to `write` | 33 → 33 | 71,853 → 47,625 | 33.7% | 33.7% |
| Compact Lean proof feedback and preview conjunctions | 32 → 33 | 750,460 → 552,814 | 26.3% | 6.3% |
| Rank Lean names and label partial matches | 33 → 33 | 701,215 → 645,430 | 8.0% | −16.4% |

Simply including the starter left 23 initial reads in 33 tasks. Directing the policy to start with an edit and giving complete-program tasks a single checked submission tool eliminated all 33 initial reads. Calls fell from 66 to 35. In the Lean pilots, a small number of long proofs changed the totals substantially. The search experiment does not establish a token saving from ranking alone.

## File and project editing

For each bundled extension we asked Luna to make a small two-site edit in a new project, once through the default project tools and once through `--file`. The independent check requires a successful run, the exact expected file contents, no other files and a successful Tree-sitter parse. All 19 extensions have tests for structural search, rewrite, literal edits, undo and lint checks. These probes cover editing behavior. They do not measure semantic correctness in every dialect.

| Revision | Project | File | Combined tokens |
|---|---:|---:|---:|
| `b274031` | 17/19 | 19/19 | 107,411 |
| `06766bf` | 19/19 | 19/19 | 88,501 |

On the first run, two Jinja edits were missing or incomplete despite normal Pi exits. We made previews explicit and directed an authorized agent to save each requested change with `apply=true`. The second run repeated the entire set. One CommonJS task took two failed search calls before recovering. These examples are small, and several extensions share the same task. The two runs are a smoke check.

Recheck the archived [extension runs](results/mcp/) with `python -m benchmarks.mcp_examples PATH.jsonl`. The earlier run returns an unsuccessful exit status for its two missed edits. Supply `--run` and a fresh path to sample new sessions.

## Multi-file and proof probes

The original Pi default (`search`, `references`, `transform`, `check`) had 48 top-level input properties. The new `agent` profile has eight actions with 24 properties. Serializing the tools from `--schema` as compact UTF-8 JSON took 6,135 bytes and 2,848 bytes respectively. These sizes describe the project interface. The gym uses focused tools.

With thinking off, seven additional fresh sessions passed the following checks on `06766bf`.

* In each of Python, Rust and TypeScript, rename an imported function in two files and preserve a same-named function in a third.
* In each of those languages, find a lint violation, migrate both call sites, then recheck. A sibling with matching calls must remain unchanged.
* In Lean, prove that the image of a compact set under a continuous function into a Hausdorff space is closed. Luna used `goals`, `lookup`, `signatures` and `prove`. Its proof `by exact (hs.image hf).isClosed` passed a second Lean process with only `propext`, `Classical.choice` and `Quot.sound`.

The six program fixtures matched the expected bytes and ran successfully, including compilation for TypeScript and Rust. The [recorded probes](results/mcp/projects-06766bf.jsonl) include the synthetic starting files, prompts, flags, public actions and resulting files. Local project paths are omitted and the system file is represented by its contents. These probes are separate from the paired study.
