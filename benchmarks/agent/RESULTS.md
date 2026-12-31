# What did the harness buy Luna?

For the later complete-gym token and reasoning comparisons, see the [MCP study](MCP_RESULTS.md). The results below use the earlier frozen interfaces.

On the 44 constructed problems that transfer a property along a map, the agent with emend solved **44**, compared with **32** with ordinary signature search and Lean diagnostics. All 12 discordant pairs went the same way. The first model-free rendering of the same planner already solved **40**. Correcting a mistake in that rendering brought it to **44**. For this task family, a deterministic solver is a compelling first step.

The 12 harder theorems from the project produced **one** assisted proof and **zero** baseline proofs. The additional 20 original theorems produced **12** assisted and **10** baseline proofs. The data support a narrow gain from specialized tools. Generalization to other projects and smaller models remains open. We used the same hosted model alias throughout and did no model training.

## Design

One fresh `gpt-6-luna` session at low thinking per arm per task. The two arms got the same starting bytes, task prompt, system prompt and limits. `raw` is an active control. For Lean it has theorem signature search, compiler feedback and, on original project tasks, exact name checks. For programs it has literal editing, whole-file write, undo and public checks. Emend adds goal-directed premise selection or structural editing. On the last Lean block emend also searches the types of transitively imported theorems.

The long budget was 40 tool calls, 16 Lean proposals, 12,000 generated tokens checked at message boundaries and 900 seconds. The first pilot used nine calls, four proposals, 3,000 tokens and 165 seconds. Its primary endpoint was the four-call prefix. The long follow-up repeated every pair in fresh sessions. We never chose the best run for a task. [Reproduction instructions](REPRODUCE.md) describe the split, seeds, environment and audits.

| Protocol and frozen commit | Seed | Tasks | Baseline | Emend | Emend only / baseline only | Group p |
|---|---:|---:|---:|---:|---:|---:|
| [Guided pilot, four-call endpoint](LEAN_PROTOCOL.md) `958404b` | 301 | 30 | 22 | 23 | 6 / 5 | 1 |
| Same pilot, all nine calls | 301 | 30 | 28 | 28 | 0 / 0 | 1 |
| [Guided follow-up](LEAN_PROTOCOL.md#long-session-follow-up) `a8e025a` | 304 | 30 | 29 | 30 | 1 / 0 | 1 |
| [Single-space implications](ROUTES_PROTOCOL.md) `f922044` | 313 | 40 | 37 | 40 | 3 / 0 | .25 |
| [Hard project checkpoints](CHECKPOINT_PROTOCOL.md) `559f2fa` | 317 | 12 | 0 | 1 | 1 / 0 | 1 |
| [Transfers and obstructions](TRANSFER_PROTOCOL.md) `8fc3125` | 327 | 44 | 32 | 44 | 12 / 0 | .00195 |
| [Additional original theorems](STANDALONE_PROTOCOL.md) `f4e6c2b` | 341 | 20 | 10 | 12 | 4 / 2 | .6875 |

A group is a family of related exercises, or the source module for an original theorem. The analysis averages within groups before comparing arms. The p values are unadjusted, two-sided exact swaps of the labels for whole groups. The original-theorem studies are descriptive. The transfer protocol specified .01 for its two endpoints, accounting for the three earlier Lean comparisons. Despite grouping, prerequisites overlap and the constructed tasks favor the planner. These are fixed sets, with no claim that group membership removes all dependence.

On transfers, the mean gain across 19 equally weighted groups was **27.63 percentage points** (95% group bootstrap interval 14.47–40.79). By task the gain was 12/44, or 27.27 points (exact McNemar p = .000488). The mean saving was **17.09 restricted calls** per group (95% interval 12.25–21.80, group p = .0000305). This assigns the first verified call number to successes and 41 to failures, including early abandonment. A call can include more compiler work with emend.

## Real theorem difficulty

The original targets had their identifiers changed to `trial`. The agent saw the statement, variable declarations and imports. The compiled project, other proof text, target name, previous sessions, documentation and reference stayed outside its environment. Each original proof passed the component verifier and a separate Lean run with an axiom audit. Both `exact?` and `grind` solved zero of 12 and zero of 20 when tried once per theorem.

* In [ComponentInclusions](https://github.com/DRMacIver/topology-by-example/blob/de360b1492ced1ef4763ee28d87023365a06d488/lean/TopologyByExample/Theorems/ComponentInclusions.lean#L33), the target characterizes bijectivity on connected components by connected preimages. Both agents stopped without a proof after 15 proposals each, using 27 and 32 tool calls.
* In [FiniteComponentMaps](https://github.com/DRMacIver/topology-by-example/blob/de360b1492ced1ef4763ee28d87023365a06d488/lean/TopologyByExample/Theorems/FiniteComponentMaps.lean#L33), both agents proved the finite-component surjection result, using 14 and 9 calls. These are different statements under different protocols.
* [Local closedness](https://github.com/DRMacIver/topology-by-example/blob/de360b1492ced1ef4763ee28d87023365a06d488/lean/TopologyByExample/Theorems/CompactNeighbourhoods.lean#L34) was the single assisted success in the hard set. The accepted proof came on call 12 after nine proposals.

Six of the 20 additional theorems defeated both arms. Their original names are `eq_of_isOpen_retract`, `exists_isCompact_isOpen_preimage`, `isOpenEmbedding_of_unique_preimages`, `lindelof_of_proper`, `nonempty_Ioo` and `t0Space`. Their source modules and lines are in [the selection](public_data.py). These are useful stress tests. A single failure per arm establishes no upper bound on what a model could eventually do.

After the first hard block, we tried the broader search on eight training tasks from separate modules. The first four used an additional tool that Luna ignored. We folded the search into `lookup` and tried four other training tasks. The later 20 test statements came from 20 other modules. They were selected for self-contained statements and relatively short proofs. Changing both the selection and the interface prevents attributing a difference between the two studies to search alone.

## Interaction cost

Values separated by a slash are baseline / emend. Each entry is a median over all scored sessions in that arm, including failures. Input, cache reads and output are the separate Pi usage counters. Timing includes tool execution, can vary with provider and host load, and excludes the final offline audit. Warnings count successful sessions with at least one Lean warning.

| Lean study | Calls | Input | Cache reads | Generated tokens | Seconds | With warnings |
|---|---:|---:|---:|---:|---:|---:|
| Guided pilot | 4 / 2.5 | 3330.5 / 2614 | 1519.5 / 1854.5 | 149.5 / 107.5 | 16.99 / 19.51 | 15 / 14 |
| Guided long | 4 / 2 | 3349 / 2564.5 | 3036.5 / 1230 | 166 / 103 | 16.95 / 17.98 | 19 / 12 |
| Single-space | 9 / 2 | 5249 / 2335.5 | 18710.5 / 1256 | 385 / 129.5 | 30.24 / 15.67 | 16 / 1 |
| Hard project | 18.5 / 18.5 | 8560.5 / 13582.5 | 71739.5 / 113342 | 2338.5 / 2079 | 144.90 / 139.15 | 0 / 1 |
| Transfers | 15 / 2 | 5981.5 / 2136 | 50678 / 3377 | 838 / 185 | 48.24 / 16.25 | 11 / 3 |
| Additional original | 13.5 / 14 | 6660 / 8808 | 29032.5 / 50520 | 1687.5 / 2392.5 | 113.54 / 146.86 | 2 / 3 |

The number of proofs accepted by a given call helps distinguish speed from eventual success. Each row comes from the same sessions as the completion table. The prefixes below are descriptive except for the four-call pilot endpoint and the final endpoints specified in the individual protocols.

| Lean study | 2 calls | 4 calls | 9 calls | 16 calls | 24 calls | 40 calls |
|---|---:|---:|---:|---:|---:|---:|
| Guided pilot | 5 / 15 | 22 / 23 | 28 / 28 | — | — | — |
| Guided long | 2 / 16 | 20 / 25 | 28 / 30 | 29 / 30 | 29 / 30 | 29 / 30 |
| Single-space | 0 / 35 | 1 / 40 | 21 / 40 | 31 / 40 | 34 / 40 | 37 / 40 |
| Hard project | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 1 | 0 / 1 | 0 / 1 |
| Transfers | 0 / 36 | 0 / 37 | 13 / 39 | 22 / 41 | 30 / 43 | 32 / 44 |
| Additional original | 0 / 0 | 1 / 2 | 4 / 8 | 8 / 10 | 10 / 12 | 10 / 12 |

The pilot had one assisted failure at the call limit. The single-space block had two baseline failures at the call limit. The other failures through the transfer block had a normal Pi stop, including all 12 missed transfers. Normal stop can still mean the agent used all 16 proof submissions. All 18 missed sessions in the additional original-theorem study stopped normally. Baseline agents used `lookup` in 17 sessions (63 calls) and assisted agents in 16 (59 calls). The assisted agents used `goals` in 19. The extra search and feedback cost more at the median. Four assisted-only and two baseline-only completions gave a 10-point observed gain, with a 95% group bootstrap interval from −15 to +35 points. The mean restricted call saving of 4.45 had a 95% interval from −1.85 to 10.60.

### How much did the model contribute?

[Model-free checks](results/controls.json) retain the exact successful task ids. `infer_instance` and `exact?` solved 2 and 4 of the 40 single-space exercises. A one-shot script that rendered the ordered plan as Lean solved 40/40. The corresponding transfer counts were 0/44, 4/44 and 40/44. In four negative goals the script used the wrong carrier when a contradiction was available on a different space. Correcting the renderer alone brought the script to 44/44. This post-study correction left every agent outcome unchanged. The agents got names, signatures and suggested dependencies. They never got that rendering or a reference solution.

The searcher is useful for this narrow class even if no model is available. The fair baseline for a future trained policy should include the deterministic solver. Track separately what the policy solves after that solver fails. Keep the full test population and freeze the solver first.

## Programming

The [programming study](PROGRAM_PROTOCOL.md) used `7282c6e`, seed 307. The 12 migrations per language change a repeated SDK call at 12 sites. The four repairs per language fix algorithms. All six language-by-category comparisons had a median of two calls per arm.

| Task | Passed baseline / emend | Median output | Median seconds | Rewrites used | Median paired output saved |
|---|---:|---:|---:|---:|---:|
| Python migrations | 10 / 12 | 686 / 96 | 20.34 / 11.91 | 11 of 12 | 591.5 |
| Rust migrations | 9 / 12 | 715 / 89.5 | 22.57 / 12.68 | 12 of 12 | 628 |
| TypeScript migrations | 10 / 12 | 715 / 90 | 23.36 / 13.02 | 12 of 12 | 586.5 |
| Python repairs | 4 / 4 | 98.5 / 100.5 | 9.69 / 10.73 | 3 of 4 | −6 |
| Rust repairs | 4 / 4 | 123 / 110.5 | 9.28 / 10.91 | 2 of 4 | 13 |
| TypeScript repairs | 4 / 4 | 94.5 / 93.5 | 11.05 / 11.38 | 3 of 4 | 0 |

Rewrites used counts assisted sessions invoking `rewrite`. Paired savings use only tasks both solved. All 48 assisted sessions passed, versus 14/16, 13/16 and 14/16 in the respective baseline arms. The exact paired p values by language were .50, .25 and .50. These are ports of related exercises with a shared migration shape. Treat the large output savings on repetitive edits as the clearest result. The four repairs have too little headroom to measure an accuracy gain. Public training tasks were checked with reference implementations and broken starters. They were kept out of the scored programming comparison.

## What was retained

The [nine blocks](results/studies.json) include 224 scored pairs on 194 distinct held-out tasks. Thirty guided statements were used twice under different budgets. The [archive](results/) stores hashed session ids, settings, tool counts, usage, submitted code and failed proposals on unsolved tasks. It leaves out raw events and model messages. `python -m benchmarks.agent.results` checks the hashes and paired coverage, then recomputes the summaries. `--regrade` runs offline compilers and tests.

There were three provider interruptions, one in each of the following pairs. The original six rows are retained as `excluded`. Each replacement started both arms in new sessions. Other losses stayed in the data.

| Pair | Blocked arm | Replacement |
|---|---|---|
| TypeScript `origin` | Baseline | Both passed |
| Lean `exists_lt_lowerBound_of_frontier` | Baseline | Neither passed |
| Lean `lindelof_of_proper` | Emend | Neither passed |

All studies used three concurrent slots. The TypeScript replacement specified two for the two remaining sessions. The manifest records that difference. Each session used its own Pi process with session persistence disabled, a new MCP server, private socket, temporary files and a fresh offline grader. Host scheduling and provider prefix caches could be shared. Public exercises may occur in pretraining data. These conditions cannot guarantee independence of the model's prior knowledge.

Eight tool errors within scored sessions were retained. Four had invalid arguments, two were failed signature checks and two were proof calls that returned errors after about 45 seconds. Both affected terms failed independently under plain Lean. These are separate from the 636 normal proof rejections in unsuccessful sessions. The Lean grader compiles the original statement and proposed proof, then permits only `propext`, `Classical.choice` and `Quot.sound` in `#print axioms`. A warning alone does not fail a proof. The programming grader checks signatures and behavior on finite cases. Passing cannot establish full program equivalence.
