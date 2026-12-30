# Luna and the emend MCP

See the [comparison protocol](MCP_PROTOCOL.md) for the frozen revisions, reasoning levels, sampling, budgets, checks and commands. The [original gym study](RESULTS.md) covers the individual topology curricula and deterministic controls.

## First complete comparison

With prompts and low reasoning held fixed, changing the tools and proof feedback alone saved **12.27%** of provider tokens across 855 tasks. Luna solved nine tasks it previously missed and missed twelve it previously solved. The 95% family bootstrap interval for savings was −3.78% to 26.19%. The pass-rate difference was −0.35 percentage points with an interval of −1.38 to +0.62 points. Both intervals include zero.

| Scope | Tasks | Verified before → after | Total tokens before → after | Saved overall | Saved on common successes |
|---|---:|---:|---:|---:|---:|
| All | 855 | 820 → 817 | 8,324,812 → 7,303,492 | 12.27% | 6.79% |
| Lean | 321 | 292 → 288 | 6,514,429 → 5,868,757 | 9.91% | 5.91% |
| Python | 174 | 172 → 173 | 717,632 → 439,235 | 38.79% | 9.39% |
| Rust | 180 | 180 → 178 | 534,853 → 490,705 | 8.25% | 8.10% |
| TypeScript | 180 | 176 → 178 | 557,898 → 504,795 | 9.52% | 6.93% |
| Test split | 194 | 171 → 167 | 4,907,570 → 4,048,151 | 17.51% | 13.31% |

Both arms solved 808 tasks. On 623 of them the newer interface used fewer tokens. The median paired saving across all tasks was 196 tokens. Cached input fell by 832,194 tokens. Output rose from 306,851 to 344,540 tokens. The intervention reduced repeated context even as calls rose from 2,652 to 2,764. Two infrastructure failures superseded both sides of the affected pairs, excluding 455,013 recorded tokens. A common grader confirmed all 1,710 outcomes and 1,400 rejected proof submissions.

Across the 534 programming tasks, verified submissions rose from 528 to 529. Tokens fell from 1,810,383 to 1,434,735, a 20.75% saving (95% family interval 7.92% to 39.02%). On common successes the saving was 8.11%. The 174 file edits accounted for most of the difference. They saved 36.57% overall and 9.92% on common successes, with 169 verified on either side. The 360 complete programs saved 7.20%, with 359 and 360 verified respectively. These are subgroup measurements on the same pairs.

Offline replay matched the gym directly on 854 original sessions and 850 revised sessions. For the six remaining sessions the Pi client rejected seven actions before the worker saw them. Reconstructing the client errors reproduced every feedback digest, final submission and reward.

## Training experiments

These are paired tuning runs. None of these sessions contribute to the complete comparisons. The code experiments reused a fixed selection of 33 training tasks. The first two Lean experiments reused 36 training tasks with thinking off. Every pair and every repetition started with fresh sessions.

| Change | Solved before → after | Total tokens before → after | Saved overall | Saved on common successes |
|---|---:|---:|---:|---:|
| Pruned tools on 17 dev tasks with thinking off | 17 → 17 | 73,086 → 75,501 | −3.3% | −3.3% |
| Show starter and retain editing tools | 33 → 32 | 71,833 → 70,620 | 1.7% | 7.4% |
| Show starter, start with an edit, restrict whole programs to `write` | 33 → 33 | 71,853 → 47,625 | 33.7% | 33.7% |
| Compact Lean proof feedback and preview conjunctions | 32 → 33 | 750,460 → 552,814 | 26.3% | 6.3% |
| Rank Lean names and label partial matches | 33 → 33 | 701,215 → 645,430 | 8.0% | −16.4% |
| Stop Pi on terminal proof feedback | 12 → 11 | 233,993 → 234,237 | −0.10% | 10.90% |

Simply including the starter left 23 initial reads in 33 tasks. Directing the policy to start with an edit and giving complete-program tasks a single checked submission tool eliminated all 33 initial reads. Calls fell from 66 to 35. In the Lean pilots, a small number of long proofs changed the totals substantially. The search experiment does not establish a token saving from ranking alone.

The termination pilot used a separate sample of 12 training tasks at reasoning off. On the new side Pi stopped at the first verified answer in all 11 successes, with provider-request counts matching metered turns. On the missed task Luna ended its own session with one attempt left. The hook never fired there. One workbook proof took 46,844 tokens on the new side compared with 1,365 before. Total usage was essentially flat. All 24 sessions replayed exactly, and the common grader independently confirmed the outcomes and all 84 rejected attempts.

## File and project editing

For each bundled extension we asked Luna to make a small two-site edit in a new project, once through the default project tools and once through `--file`. The independent check requires a successful run, the exact expected file contents, no other files and a successful Tree-sitter parse. All 19 extensions have tests for structural search, rewrite, literal edits, undo and lint checks. These probes cover editing behavior. They do not measure semantic correctness in every dialect.

| Revision | Thinking | Project | File | Combined tokens |
|---|---|---:|---:|---:|
| `b274031` | Low | 17/19 | 19/19 | 107,411 |
| `06766bf` | Low | 19/19 | 19/19 | 88,501 |
| `d83840f` | Low | 19/19 | 19/19 | 83,895 |
| `d83840f` | Off | 19/19 | 19/19 | 89,515 |

On the first run, two Jinja edits were missing or incomplete despite normal Pi exits. We made previews explicit and directed an authorized agent to save each requested change with `apply=true`. One CommonJS task took two failed search calls before recovering on the second run. The low run at `d83840f` had no tool errors. The off run had one failed `check` call after the TSX edit. These examples are small, and several extensions share the same task. Treat them as smoke checks. Reasoning off took more tokens here even though both settings made every edit.

Recheck the archived [extension runs](results/mcp/) with `python -m benchmarks.mcp_examples PATH.jsonl`. The earlier run returns an unsuccessful exit status for its two missed edits. Supply `--run` and a fresh path to sample new sessions.

## Multi-file and proof probes

The original Pi default (`search`, `references`, `transform`, `check`) had 48 top-level input properties. The new `agent` profile has eight actions with 24 properties. Serializing the tools array from `--schema` as compact UTF-8 JSON took 6,135 bytes originally, 2,848 at `06766bf` and 2,883 with literal search and the syntax fallback. These sizes describe the project interface. The gym uses focused tools.

With thinking off, seven additional fresh sessions passed the following checks on `06766bf`.

* In each of Python, Rust and TypeScript, rename an imported function in two files and preserve a same-named function in a third.
* In each of those languages, find a lint violation, migrate both call sites, then recheck. A sibling with matching calls must remain unchanged.
* In Lean, prove that the image of a compact set under a continuous function into a Hausdorff space is closed. Luna used `goals`, `lookup`, `signatures` and `prove`. Its proof `by exact (hs.image hf).isClosed` passed a second Lean process with only `propext`, `Classical.choice` and `Quot.sound`.

The six program fixtures matched the expected bytes and ran successfully, including compilation for TypeScript and Rust. The [recorded probes](results/mcp/projects-06766bf.jsonl) include the synthetic starting files, prompts, flags, public actions and resulting files. Local project paths are omitted and the system file is represented by its contents. These probes are separate from the paired study.
