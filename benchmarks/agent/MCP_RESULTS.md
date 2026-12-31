# Coding agents and the emend MCP

See the [tool sets by task](README.md#which-tools-can-the-model-use) and the [comparison protocol](MCP_PROTOCOL.md) for frozen revisions, reasoning levels, sampling, budgets, checks and commands. The [original gym study](RESULTS.md) covers the individual topology curricula and deterministic controls.

Both interactive conditions use emend. The archives call the editor or proof checker `raw` and the version with `rewrite` or `goals` and expanded feedback `emend`. Only the single answer has no tools. The results below are for GPT-6 Luna except in the [comparison across models](#repeating-the-main-comparisons-with-terra-and-sol).

## Choosing a configuration

Start with [`emend-pi --thinking low`](README.md#one-agent-with-pi). For an RL episode, use the [focused tools](README.md#first-episode) for the task. Three comparisons answer different questions.

* **Does specialized help improve verification?** At low, enabling goal-directed Lean retrieval, broader import search, structural editing and repeated-call hints saved 50.87% of tokens and verified 29 more tasks than the raw tools. The raw side still had compiler feedback, literal editing and checks. This measures the value of those additions. A shell-only agent was outside the comparison.
* **Is the revised harness cheaper than the previous one?** At low, two full comparisons saved 24.14% and 33.49%. The first gained two solves. The replication with automatic proof stopping lost eight. The savings extended beyond the exercises designed around these tools. We have no guarantee of equal accuracy.
* **Can Luna run with reasoning off?** Yes. With the same tools on both sides, off verified six more tasks but used 13.65% more tokens. Both estimates are uncertain. A lower reasoning level alone is a poor proxy for total context use.

For a new project, check the [results by language](#results-by-language). For experiments on hard mathematics, report the [original Topology by Example tests](#low-reasoning) separately. Constructed routes and transfers account for 86% of the token saving in the low specialized-tools comparison. A deterministic planner can already solve all the test routes and transfers.

The most recent Luna [full comparison](#completion-on-the-original-curriculum)
used specialized tools in both arms. The revised file instructions helped
on editing tasks. We saw fewer Lean successes in that sample. For a
comparison that changes only the tools, see the
[73 harder tasks](#adding-rewrite-or-goals-with-the-same-model-and-prompt).
On the 36 programs adding `rewrite` raised the count from 17 to 33,
with a 5.04% token saving. On the 37 proofs both policies solved six.

### Where the gains came from

The earlier [low-reasoning control](results/mcp/release-control.jsonl.gz)
used one revision and system prompt on both sides. The effect differed
sharply by which lemmas the worker could access.

| Task group | Verified with `raw` → `emend` | Total tokens saved | Tokens per verified task |
|---|---:|---:|---:|
| Lean with project imports (125) | 110 → 125 | 90.40% | 48,190 → 4,072 |
| Lean with Mathlib only (196) | 156 → 162 | 3.09% | 24,261 → 22,641 |
| File edits (174) | 160 → 168 | 49.80% | 6,052 → 2,893 |
| Standard I/O (360) | 360 → 360 | −0.05% | 1,510 → 1,511 |
| All (855) | 786 → 815 | 50.87% | 13,483 → 6,389 |

The Mathlib-only gain was 3.06 percentage points with a 95% family
interval of −1.05 to 11.76. The 15 extra project solves accounted for
most of the Lean improvement. The separately locked challenge excludes
the project imports. Tokens per verified task include failed sessions.

## Completion pilots at low reasoning

The [file prompt pilot](results/mcp/rewrite-pilot.jsonl.gz) asked Luna to name captures
by role, check units and a boundary, and undo a failed rewrite before trying another.
The model, tools, tasks and limits stayed fixed. We included the original editing
tests in development, so this is an exploratory comparison on familiar tasks.

| Language | Verified out of 42 | Total tokens before → after |
|---|---:|---:|
| Python | 41 → 42 | 132,539 → 111,179 |
| Rust | 39 → 41 | 114,592 → 115,718 |
| TypeScript | 40 → 42 | 160,126 → 99,987 |

Both arms solved all 72 training migrations. On the 54 editing tasks Luna went
from 48 to 53 solves, with five wins and zero losses. Across all 126 pairs, calls
fell from 254 to 187 and total tokens from 407,257 to 326,884. The 19.74% saving
has a wide 95% family interval (−4.17% to 39.77%). Only 62 tasks used fewer
tokens. The saving on the 120 common successes was 13.83%. The pass-rate change
was +3.97 percentage points (0.00 to 10.10). There were no retries. Independent
grading and exact replay agreed on all 252 sessions.

The [first Lean pilot](results/mcp/proof-pilot.jsonl.gz) missed its selection
criterion. On 24 practice proofs Luna fell from 20 to 17 solves. On the 24
workbook proofs it went from 22 to 23. Two wins and four losses gave 42 → 40,
a change of −4.17 points (95% family interval −18.18 to 3.92). Calls fell
from 316 to 271 and tokens from 920,112 to 806,850, saving 12.31%
(−11.73% to 46.79%). The 38 common successes saved 18.09%. Only five
families contributed, so the intervals are particularly uncertain.

Two infrastructure interruptions on one task superseded two whole pairs
with 216,521 recorded tokens. Counting only first attempts gives 41 → 39.
Independent grading checked all 96 retained outcomes and 332 rejected proofs.
All 92 direct replays and four sessions with Pi argument checks matched.

The [feedback pilot](results/mcp/feedback-train.jsonl.gz) also missed its
target. Practice went from 20 to 19 out of 24 and workbook from 114 to 113
out of 120. Four wins and six losses gave 134 → 132 out of 144, a change
of −1.39 points (95% family interval −11.76 to 0.00). Calls fell from 584
to 465 and tokens from 1,438,454 to 998,269. The 30.60% saving (5.84%
to 59.79%) includes failures. On the 128 common successes it was 25.93%.
This comparison also has only five families.

Two provider interruptions superseded two pairs, with 57,814 recorded
tokens. Counting those tokens gives 27.53% savings. Scoring first attempts
still gives 134 → 132. Independent grading agreed on all 288 outcomes
and 553 rejected proofs. Replay matched 285 sessions directly and three
more after checking Pi's four argument validation errors.

The [predicate pilot](results/mcp/predicate-train.jsonl.gz) added concepts from
local definitions and advice on contradictions and coercions. On all 164
training proofs, Luna solved 152 → 149. Practice stayed at 18/24 and bridges
at 20/20. Workbook fell from 114 to 111 of 120. Five wins and eight losses
gave a change of −1.83 points (95% interval −3.37 to 5.71 across nine
families). This missed the required gain on both practice and the full set.
We kept the original Lean prompt.

Calls fell from 675 to 623 and total tokens from 1,724,217 to 1,324,166,
saving 23.20% (3.04% to 62.41%). On the 144 shared successes the saving
was 14.76%. There were no retries. Independent grading confirmed all
328 outcomes and 667 rejections. Replay matched 326 sessions directly
and the remaining two with Pi argument checks.

## A reminder to keep proving

The [single reminder](MCP_PROTOCOL.md#one-reminder-after-a-voluntary-proof-stop)
kept the same model, tasks, tools and cumulative budget. The extension
could ask Luna to continue once after voluntarily stopping on a failed
proof. In [56 pairs](MCP_PROTOCOL.md#export-and-verify-the-selected-comparisons), Luna solved
28 → 26 with six gains and eight losses. Tokens rose from 3,707,121 to
4,026,343. Across 33 families, the pass-rate change was −3.57 points
(95% interval −15.09 to +11.43). Token use rose 8.61% (−8.97% to +27.93%).

| Suite | Solves before → after | Observed continuations | Recovered |
|---|---:|---:|---:|
| Practice (24) | 18 → 15 | 4 | 0 |
| Standalone (20) | 10 → 10 | 3 | 0 |
| Checkpoints (12) | 0 → 1 | 7 | 0 |

We can also compare each continued session with its own prefix. All
14 continued after an open, rejected proof. They used 40 further calls,
including 26 more proof proposals, and 384,845 extra provider tokens.
**None of those proposals verified.** All six wins against the other
arm came from sessions that had no observed continuation. We left the
reminder out of the selected policy.

Three interrupted pairs on two tasks were replaced. Scoring just the
first attempts gives 28 → 25. Including superseded tokens gives a 6.54%
increase. The independent grader confirmed all 112 outcomes and
1,077 rejected proposals. Of the 112 sessions, 106 reproduced exactly
in the gym. The remaining six matched when we included Pi's argument
checks before tool dispatch.

## A single answer without tools

We ran [the single-answer control](MCP_PROTOCOL.md#one-luna-response-without-tools)
on exactly the tasks in the local-model comparison. Luna received a task
and a starter file or theorem at low reasoning in a fresh Pi sandbox.
It could not inspect a workspace or call tools. We waited for it to exit
before submitting its JSON answer to the grader.

| Sample | Lean | Python | Rust | TypeScript | Solved | Total tokens |
|---|---:|---:|---:|---:|---:|---:|
| [Development](results/one-answer/direct-dev.jsonl.gz) | 0/11 | 2/2 | 2/2 | 2/2 | 6/17 | 16,745 |
| [Original tests](results/one-answer/direct-test.jsonl.gz) | 2/146 | 13/16 | 15/16 | 12/16 | 42/194 | 191,810 |
| [Challenge](results/one-answer/direct-challenge.jsonl.gz) | 0/37 | 10/12 | 9/12 | 6/12 | 25/73 | 95,848 |
| [Training sample](results/one-answer/direct-train.jsonl.gz) | 4/12 | 12/12 | 16/16 | 15/16 | 47/56 | 21,398 |

All 340 sessions ended normally, without retries. One Lean challenge reply
did not match the requested JSON format and received zero. Every recorded
action, observation, submission and reward replayed on the pinned build.
We checked that the session IDs were distinct across the paired runs,
probes and one-answer controls.

The original Lean test contained 114 project tasks and 32 Mathlib-only
proofs. Both direct successes used the project imports. In all 144 other
cases the model supplied a proof beginning with `by` and Lean rejected it.
On programming tasks, 40 of 48 original programs passed from one response.
This is a useful baseline for the cost of interactive programming.

### Trying one program first on the other two samples

We [fixed the rule](MCP_PROTOCOL.md#trying-a-single-program-first) after
looking at the challenge, before joining the original tests and the
training sample. We took the one-answer program if its public checks
passed. Otherwise we started a fresh episode with `rewrite` on the original file,
counting both sessions' tokens. The interactive data comes from the
selected arm of [the full comparison](#completion-on-the-original-curriculum).

| Programs | One answer | Editor with `rewrite` | Fallbacks | One answer then editor if needed | Tokens saved vs. starting with the editor |
|---|---:|---:|---:|---:|---:|
| Original tests (48) | 40 · 47,840 | 47 · 248,592 | 8 | 47 · 155,661 | 37.38% (15.76% to 69.76%) |
| Training sample (44) | 43 · 17,287 | 44 · 88,335 | 1 | 44 · 18,760 | 78.76% (72.26% to 83.54%) |

Each policy cell shows solves and total tokens. Every direct answer
accepted by the public gate passed the private tests in these samples.
The two-stage policy solved exactly the same programs as starting with
the editor. A wrong public pass would prevent a recovery. This retrospective
estimate gives the fallback a second budget. It also reuses sessions
collected at different times.

On the same original test split Luna went from 2 to 112 out of 114 Lean
tasks with project imports and from 0 to 9 out of 32 Mathlib-only tasks
when moving from one answer to the session with `goals`. The loop cost 3,169,835
tokens across the 146 proofs, compared with 143,970 for single responses.
There is no corresponding public test gate for these proofs. Lean can
check a submitted proof directly.

## Harder challenges

<a id="same-model-and-prompt-with-basic-or-specialized-tools"></a>

### Adding `rewrite` or `goals` with the same model and prompt

We ran [another 73 pairs](results/mcp/challenge-control.jsonl.gz) with
the selected revision and low reasoning on both sides. The `raw` arm
already had public checks, literal edits, proof submission, name lookup
and `signatures`. The `emend` arm added structural rewrites, repeated-call summaries
and the specialized Lean retrieval tools. The separate
[one-answer run](results/one-answer/direct-challenge.jsonl.gz) used the
same tasks and launcher at a different time.

| Task group | One answer, no tools | Editor or proof checker | Add `rewrite` or `goals` | Wins / losses from adding tools |
|---|---:|---:|---:|---:|
| Mathlib only (37) | 0 | 6 | 6 | 2 / 2 |
| Python (12) | 10 | 6 | 11 | 6 / 1 |
| Rust (12) | 9 | 5 | 10 | 7 / 2 |
| TypeScript (12) | 6 | 6 | 12 | 6 / 0 |
| **All (73)** | **25** | **23** | **39** | **21 / 5** |
| **Tokens** | **95,848** | **3,588,735** | **3,988,284** | |

**The net gain came entirely from programs.** Adding tools to the editor
or proof checker gained 21.92 percentage points overall (95% family interval 4.62 to
37.33). Usage rose by 11.13% (−10.26% to 36.31%), and tokens per verified
solution fell from 156,032 to 102,264. On the programs alone, 17 → 33 of
36 solved, a gain of 44.44 points (13.89 to 72.22). Total programming
tokens fell from 385,392 to 365,969, a 5.04% saving with considerable
uncertainty (−57.55% to 44.55%). All 36 agents with `rewrite` tried it.
With the literal editor, Luna submitted 68 whole-file writes.

**Hard Lean proofs remain hard.** Each tool arm solved six tasks, four
in common. The solve-rate interval for the difference is −10.81 to
10.81 points. The policy with `goals` missed 28 statements in both
of its runs. Across all four Luna sessions per theorem 27 statements went unsolved.
For example, the [dense discrete embedding theorem](https://github.com/DRMacIver/topology-by-example/blob/de360b1492ced1ef4763ee28d87023365a06d488/lean/TopologyByExample/Theorems/BanachCK/DiscreteBoundary.lean#L34)
asks whether the image of a dense embedding from a discrete space into
a T₁ space is precisely the set of isolated points. The four retained
sessions tried 64 distinct proofs. Lean rejected all of them.

**Cost matters.** Across the challenge, the larger tool set had 15 wins
and one loss against a single answer, using 41.6 times the tokens. A
[retrospective test](MCP_PROTOCOL.md#trying-a-single-program-first) on
programs kept the direct answer when public checks passed and otherwise
used a fresh tool session. The same 11 failures triggered either fallback.

| Challenge programs (36) | Solved | Total tokens |
|---|---:|---:|
| One answer | 25 | 61,089 |
| Always use the literal editor | 17 | 385,392 |
| Always use the editor with `rewrite` | 33 | 365,969 |
| One answer, then the literal editor if needed | 30 | 216,944 |
| One answer, then the editor with `rewrite` if needed | 34 | 138,802 |

Starting the editor with `rewrite` only after a failed check saved 62.07%. No accepted
public pass failed a hidden check here. This is where we chose the rule.
The fallback receives a second budget and starts from a clean copy,
without the first answer. Treat it separately from the single-session scores.

Three provider interruptions led to three complete replacement pairs.
The first-attempt counts were also 23 → 39. Including superseded usage
increases the token premium from 11.13% to 13.84%. Independent grading
verified all 146 retained outcomes and checked 896 rejected proofs.
All feedback and grades replayed, with 143 exact gym matches and three
sessions requiring Pi's field checks.

### Revised file instructions and lookup

We froze the selected policy before Luna first saw the 73 challenge
tasks. The [paired run](results/mcp/challenge-low.jsonl.gz) used low
reasoning with specialized tools on both sides. Only the file-editing
system messages changed. For Lean we retained the original prompt and
fixed search for implicit imports and overlapping terms.

| Tasks | Solved before → after | Wins / losses | Total tokens before → after |
|---|---:|---:|---:|
| Lean, Mathlib only (37) | 3 → 8 | 6 / 1 | 4,732,920 → 3,417,340 |
| Python (12) | 8 → 11 | 4 / 1 | 86,068 → 139,910 |
| Rust (12) | 6 → 11 | 5 / 0 | 136,483 → 226,877 |
| TypeScript (12) | 8 → 11 | 3 / 0 | 117,655 → 189,676 |
| **Total (73)** | **25 → 41** | **18 / 2** | **5,073,126 → 3,973,803** |

Across 49 families the solve rate rose by 21.92 percentage points
(95% family bootstrap interval 11.27 to 32.47). Total tokens fell by
21.67% (0.63% to 39.39%). The 23 shared successes used 46.76% fewer
tokens. Five interrupted pairs on four tasks were replaced in full.
Scoring only the first attempts gives 25 → 42. Including all reported
tokens from the superseded pairs gives a 20.26% saving.

**File editing.** Luna attempted structural rewrites on 29 → 36 tasks
and solved 22 → 33. The gain was 30.56 percentage points across 12
families (16.67 to 44.44). Total usage went **up 63.57%**. Three
unsolved sessions accounted for 304,861 of the revised 556,463 tokens.
The 21 shared successes cost 28.79% less.

**Proofs.** The gain of 13.51 points has a 95% interval of 0.00 to
27.03. Luna solved 0 → 1 by call four, 1 → 3 by call eight, 2 → 8 by
call sixteen and 3 → 8 by call forty. Both sides had the same 16-proof
allowance. Twenty-nine theorems still defeated the revised agent.

We replayed each side’s 37 Lean transcripts on the opposite build.
On each side 20 matched and 17 first differed at a lookup. All three
original successes and seven of the eight revised successes had
matching feedback. Five of the six gains and the single loss occurred
on tasks where **both** transcripts reproduced on the opposite build.
The solve counts alone are weak evidence for a causal effect from
the search changes. The one revised success with changed feedback was
`finiteDimensional_iff_real_image`. The second call returned three close
names in 173 characters instead of 1,583 characters of signatures.
Both builds returned the same `Module.finBasis` signature at call seven.

The independent grader checked 145 submissions and 890 rejected proofs.
On the original runtimes 143 sessions replayed exactly, two more matched
after reproducing Pi’s argument checks, and one had a scoring difference.
On `rust/editing/rolling` Luna reached the passing file on call two, kept
editing and restored the same file on call forty. That file independently
passed. The Pi session hit its call limit and retained zero credit under
the [recorded protocol](MCP_PROTOCOL.md#rebuild-and-replay-both-sides).

After seeing that case, we [tested a silent stop](MCP_PROTOCOL.md#replaying-the-challenge)
at the first passing public check. Replaying all 36 revised programs
cut seven sessions short and reduced the number of tool calls from 206
to 161. Hidden grades improved from 33 to 34, with no losses here.
Public checks can miss errors. We kept the original scores and left
the stop out of the policy.

## Repeating the main comparisons with Terra and Sol

We [repeated the two tool comparisons](MCP_PROTOCOL.md#repeating-the-comparisons-with-another-pi-model)
at low reasoning, keeping the task order, worker builds, prompts and
budgets fixed across models. Each arrow goes from the editor or proof
checker to the same tools with `rewrite` or `goals` and the accompanying
changes to hints, lookup and diagnostics. Both sides use emend. The
token saving covers all 855 original tasks, including failures.

| GPT model | Original 855 | Tokens saved | Harder migrations (36) | Harder proofs (37) |
|---|---:|---:|---:|---:|
| 6 Luna | 786 → 815 | 50.87% | 17 → 33 | 6 → 6 |
| 6.1 Terra | 854 → 854 | 36.14% | 36 → 36 | 31 → 36 |
| 6.1 Sol | 855 → 854 | 34.16% | 36 → 36 | 36 → 37 |
| 6.2 Sol | 855 → 854 | 36.76% | 36 → 36 | 37 → 37 |

On the harder migrations, Terra made 36 calls to `write` in one condition
and 36 to `rewrite` in the other. Those were all its tool calls. Its output
went from 33,121 to 2,743 tokens. Counting inputs too, it used 144,992
and 90,550 tokens respectively. On the harder proofs GPT-6.2 Sol used
`goals` just twice. The extra tools saved 19.6% across its 73 tasks.

One Terra proof session ended before emend received the first call
because Pi's Guardian extension lost its connection. The original count
was 30 → 36. The table uses an [isolated repeat](MCP_PROTOCOL.md#repeating-an-interrupted-pair)
of both sides in the same order, with Guardian off inside the sandbox.
Both passed. All five remaining disagreements favor the extra tools.
We have one retained pair per problem. Terra and both Sol versions
already solve almost all of these exercises with the smaller menu.

We ran the note experiment below on the same models. Both versions of Sol
proved all eleven fixed statements and formalized all three notes in
both interactive conditions, with and without proof sketches. In one
whole-note session Terra's second `write` never reached Lean. A fresh
attempt with Guardian off passed in four writes. Including that repeat,
Terra formalized just the mediant note in each interactive condition.
We kept the original and replacement measurements separately. The
newer studies are reported in aggregate.

## Formalizing three short mathematical notes

We ran **GPT-6 Luna at low reasoning** on three short notes. For
each, we asked Luna to formalize the whole note from an empty Lean
file. Separately we supplied definitions and fixed theorem statements,
one per session, and asked for proofs. We repeated both tests with the
informal proof blocks removed. We kept the abstracts, definitions,
statements and other prose. This evaluation is separate from the gym
and the [Qwen3-1.7B comparison](LOCAL.md).

| Task | Fixed goals | Mathematical content |
|---|---:|---|
| Alternating closures | 4 | Show that iterating two monotone, inflationary maps on subsets of a finite set reaches the least common fixed point above the starting set. |
| Stern–Brocot mediants | 4 | Prove a determinant invariant along tree paths and use it to show strict ordering and coprimality. |
| Finite worklist | 3 | Show that expanding the reachable set stabilizes within the vertex count and captures every reachable vertex. |

### Fixed statements

| Input | Tools | Verified / 11 | Closed / 11 | Tool calls | Total tokens |
|---|---|---:|---:|---:|---:|
| Proof blocks removed | None | 2 | 1 | 0 | 17,155 |
| Proof blocks removed | `prove`, `lookup`, `signatures` | 6 | 4 | 90 | 482,244 |
| Proof blocks removed | Also `goals` and imported search | 6 | 4 | 118 | 538,344 |
| Full paper | None | 2 | 1 | 0 | 18,501 |
| Full paper | `prove`, `lookup`, `signatures` | 7 | 5 | 70 | 327,600 |
| Full paper | Also `goals` and imported search | 8 | 7 | 74 | 293,297 |

A **verified** proof can use earlier claims as hypotheses. A **closed**
result also requires proofs of all prerequisites from the same arm and
input. We recompiled the terms in dependency order with Lean 4.37.1 and
`Init` only. Independently checked reference proofs were hidden from the
agent. Trying 15 automated proofs per goal solved one of the 11
goals. Some tactics were unavailable under these imports.

The one-answer control had no tools or feedback. Both interactive
sessions used the emend MCP with the same system prompt. They provided `prove` with Lean diagnostics and `signatures` to check exact
names. The supplied catalog was empty. The second menu added
`goals` and extended `lookup` to search imported declarations.

Eight claims had their own informal proof blocks. Showing the full
paper changed results on those eight from 0 → 0 in one answer,
4 → 5 without `goals` and 4 → 6 with it. No arm solved either
cardinality bound. Across both views, the arm without `goals` led 9 to 6 by
call four. By call 16 and at the end, the arm with `goals` led 14 to 13. Three
related notes and one sample per condition give little evidence of a
general advantage from a single extra solve.

### Whole papers

**None of 18 whole-paper attempts** faithfully formalized every result.
Both interactive conditions offered `write(source)` with Lean diagnostics.
The second added `read`, `edit`, `undo` and `rewrite`.
Three final files compiled. Manual review found that two had no
declarations and one proved only part of a note.

Given the statements and `goals`, Luna proved all four mediant-tree
claims. The assembled file passed Lean with standard axioms. The four
sessions used 31 calls, 25 proof proposals and 119,837 tokens in total.
A whole-paper session had one budget and had to choose representations
and statements. A comparison under a matched total budget remains open.

### Accounting

We ran 84 fresh sessions without retries, each limited to 900 seconds,
12,000 output tokens checked per message and up to 40 calls. Fixed
proof tasks allowed 16 proposals. Two output stops and one session
error counted as failures. Pi reported 2,065,035 tokens in total.
All 398 tool calls replayed. A fresh Lean process confirmed all 285
rejected proposals. We report only aggregates for this evaluation.

## Completion on the original curriculum

We ran [855 fresh pairs](MCP_PROTOCOL.md#export-and-verify-the-selected-comparisons) at low
reasoning with specialized tools on both sides. The selected revision
uses the new editor prompt and the Lean lookup changes. It keeps the
previous Lean prompt. The [improvement on the challenge](#revised-file-instructions-and-lookup)
did not carry over to the full task mix.

| Tasks | Solved before → after | Wins / losses | Total tokens before → after |
|---|---:|---:|---:|
| Lean with project imports (125) | 124 → 123 | 0 / 1 | 592,565 → 770,960 |
| Mathlib only (196) | 166 → 159 | 6 / 13 | 3,689,105 → 4,113,757 |
| File edits (174) | 168 → 173 | 6 / 1 | 437,613 → 500,176 |
| Standard I/O (360) | 359 → 359 | 1 / 1 | 549,089 → 546,125 |
| **Total (855)** | **817 → 814** | **13 / 16** | **5,268,372 → 5,931,018** |

The pass rate fell 0.35 points (95% family interval −1.58 to +1.02).
Total use rose 12.58% (−5.43% to +34.87%). Even on the 801 common
successes, use rose 10.86%. The 194 original tests alone gave 167 → 168.

**Programs.** The editing result replicated the pilot’s 48 → 53 of 54,
this time with six gains, one loss and 226,404 → 262,937 tokens. All 72
migrations passed again. Calls on those fell from 116 to 89 and tokens
from 144,705 to 130,667. All 36 Exercism and 12 Multi-SWE tasks passed
in both arms, at a combined cost of 66,504 → 106,572 tokens. Standard
I/O used the same prompt and tools. Two Rust tasks switched outcomes in
opposite directions.

**Lean.** The changes were 17 → 16 of 24 practice proofs, 10 → 8 of 20
standalone proofs, 2 → 1 of 12 checkpoints, 117 → 116 of 120 workbook
exercises and 20 → 18 of 20 bridges. The difference across all 321
proofs was −2.49 percentage points (−5.91 to −0.47). This interval
measures how the result depends on the task families in this sample.
Each policy ran only once per task.

We [replayed both sets of Lean actions on the opposite build](MCP_PROTOCOL.md#replaying-the-challenge).
Including Pi's argument checks, 286/321 earlier and 282/321 revised
sessions matched throughout. Every first difference was at `lookup`.
Of the 74 divergent sessions, 36 first differed on a query in which
one search term contained another. The other 38 had two terms with
neither contained in the other. The revised search can return a partial match for one of two
terms when neither declaration set matches both.

On 269 tasks both recorded sessions got identical feedback on either
build. Those tasks account for eight of the 14 lost proofs and four of
the six gains. The other 52 tasks had six losses and two gains. These
groups depend on the model's own queries. Replay checks the effect on
the recorded feedback. It cannot predict what Luna would have tried
after seeing a different answer.

Independent grading confirmed all 1,710 retained outcomes and 1,314
rejected proof proposals. Of the 1,710 sessions, 1,705 matched directly
on their recorded builds. The other five matched with Pi's argument
checks. Three interrupted pairs were replaced. The solve counts were
unchanged when scoring just the first attempts.

## Complete comparisons

Each row covers the same 855 tasks in fresh sessions. Positive savings mean fewer total provider tokens, including cache reads and failed sessions. A positive solve change means more independently verified submissions. The first two rows add specialized tools to a raw agent on the same revision. The third changes only reasoning. The fourth changes the file guidance and Lean lookup at low. The last five use the earlier harness with `rewrite` and `goals` at low as the baseline.

| Study | Comparison | Verified | Solve change in points (95% interval) | Total tokens saved (95% interval) |
|---|---|---:|---:|---:|
| [`release-control`](results/mcp/release-control.jsonl.gz) | Add specialized help · low | 786 → 815 | 3.39 (1.80 to 5.78) | 50.87% (37.16% to 63.10%) |
| [`control-off`](results/mcp/control-off.jsonl.gz) | Add specialized help · off | 795 → 813 | 2.11 (0.89 to 3.82) | 44.13% (30.47% to 56.79%) |
| [`release-effort`](results/mcp/release-effort.jsonl.gz) | Same tools · low → off | 807 → 813 | 0.70 (−0.33 to 1.72) | −13.65% (−37.77% to 2.42%) |
| [`completion-low`](#completion-on-the-original-curriculum) | File instructions and Lean lookup · low | 817 → 814 | −0.35 (−1.58 to 1.02) | −12.58% (−34.87% to 5.43%) |
| [`final-low`](results/mcp/final-low.jsonl.gz) | Repeat with proof stop · low | 823 → 815 | −0.94 (−1.85 to 0.00) | 33.49% (24.62% to 41.23%) |
| [`final-off`](results/mcp/final-off.jsonl.gz) | Repeat with proof stop · low → off | 822 → 808 | −1.64 (−3.73 to −0.21) | 10.50% (−8.87% to 25.17%) |
| [`direct-low`](results/mcp/direct-low.jsonl.gz) | Revise prompts and tools · low | 815 → 817 | 0.23 (−0.96 to 1.52) | 24.14% (13.17% to 34.04%) |
| [`direct-off`](results/mcp/direct-off.jsonl.gz) | Revise prompts and tools · low → off | 816 → 815 | −0.12 (−1.64 to 1.07) | 18.25% (5.22% to 29.41%) |
| [`low`](results/mcp/low.jsonl.gz) | Prune tools, fixed prompts · low | 820 → 817 | −0.35 (−1.38 to 0.62) | 12.27% (−3.78% to 26.19%) |

The intervals use 10,000 paired bootstrap draws of the 149 task families. Translations of a task stay together. Some families are large, including a single family of 120 workbook proofs. The intervals describe sensitivity to task mix. They do not measure model drift, establish equivalence, or adjust for multiple comparisons. We reused a known curriculum across iterations, so these are replications on familiar tasks. Luna is a proxy for a smaller model. A new policy needs its own evaluation.

### Time to a verified proof

Counting only four calls would change the conclusion about the size of the effect. In `release-control`, the agent with `goals` led by 89 proofs after four calls and by 21 at the end. The raw agent verified 111 additional proofs after call four. Even with specialized tools, 43 more successes came later.

| Study | By call 4 | By call 8 | By call 16 | Full budget | After call 4 |
|---|---:|---:|---:|---:|---:|
| `release-control` | 155 → 244 | 209 → 268 | 243 → 285 | 266 → 287 | 111 → 43 |
| `control-off` | 150 → 238 | 210 → 269 | 255 → 285 | 275 → 291 | 125 → 53 |
| `release-effort` | 230 → 236 | 263 → 263 | 279 → 284 | 284 → 291 | 54 → 55 |
| `completion-low` | 245 → 239 | 272 → 267 | 288 → 279 | 290 → 282 | 45 → 43 |
| `final-low` | 243 → 243 | 269 → 273 | 286 → 286 | 292 → 288 | 49 → 45 |
| `final-off` | 237 → 237 | 268 → 261 | 287 → 283 | 291 → 287 | 54 → 50 |
| `direct-low` | 238 → 243 | 262 → 267 | 282 → 284 | 286 → 290 | 48 → 47 |
| `direct-off` | 244 → 248 | 272 → 272 | 282 → 287 | 287 → 291 | 43 → 43 |
| `low` | 235 → 241 | 269 → 264 | 288 → 280 | 292 → 288 | 57 → 47 |

Each cell is before → after out of 321 Lean tasks. Every search, failed tool call and proof proposal counts. These are [checkpoints in the observed sessions](MCP_PROTOCOL.md#interpreting-tool-activity). We did not ask the model to optimize for a four-call budget.

### Sensitivity to retries

Each infrastructure error superseded the entire pair. Normal failures and budget stops stayed in the study. The [sensitivity check](MCP_PROTOCOL.md#interpreting-tool-activity) counts each task's first attempt, giving no credit on an interrupted side. The two rightmost columns charge all recorded attempts. An interrupted response can have incomplete usage.

| Study | Pairs superseded | Tasks retried | Verified on first attempt | Tokens in superseded pairs | All recorded tokens | Saved |
|---|---:|---:|---:|---:|---:|---:|
| release-control | 1 | 1 | 787 → 815 | 60,213 | 10,607,303 → 5,257,466 | 50.44% |
| control-off | 7 | 5 | 795 → 812 | 1,319,514 | 13,774,432 → 7,930,123 | 42.43% |
| release-effort | 3 | 3 | 806 → 813 | 594,563 | 6,358,169 → 6,999,628 | −10.09% |
| completion-low | 3 | 3 | 817 → 814 | 258,399 | 5,474,230 → 5,983,559 | −9.30% |
| final-low | 5 | 5 | 823 → 814 | 720,643 | 7,766,285 → 5,361,868 | 30.96% |
| final-off | 3 | 3 | 821 → 808 | 418,502 | 8,389,119 → 7,215,082 | 13.99% |
| direct-low | 1 | 1 | 815 → 816 | 147,820 | 8,078,811 → 6,231,432 | 22.87% |
| direct-off | 4 | 3 | 814 → 815 | 450,577 | 8,556,865 → 6,933,741 | 18.97% |
| low | 2 | 2 | 820 → 817 | 455,013 | 8,683,432 → 7,399,885 | 14.78% |

### Offline replay audit

We [replayed both sides](MCP_PROTOCOL.md#rebuild-and-replay-both-sides) of the first eight complete comparisons and seven pilots. The [completion study](#completion-on-the-original-curriculum) has a separate audit. Each retained episode counts once in the first row. The second row checks a subset of the same actions on the [reviewed build](MCP_PROTOCOL.md#compare-the-project-fixes-with-the-sampled-version). It adds no model samples.

| Runtime | Episodes | Direct match | Match with Pi checks | Interrupted | Feedback changed |
|---|---:|---:|---:|---:|---:|
| Recorded build of each archive | 14,342 | 14,292 | 46 | 2 | 2 |
| `f410a29` on six arms | 5,130 | 5,112 | 15 | 1 | 2 |

A direct match requires every recorded tool response, the submitted bytes and the reward to agree. For another 46 episodes, we reproduced 45 Pi argument rejections and three replies after the gym stopped. Two calls never reached the MCP because Pi's review service was unavailable. For those sessions we checked the preceding calls, submissions and zero rewards. In two [concurrent editing sessions](#concurrent-edits-in-two-sessions) ordered replay changed intermediate feedback but reproduced the final files and rewards.

On `f410a29` we checked both sides of `release-control` and `release-effort` and the revised sides of `final-low` and `final-off`. The counts in each category agreed with the recorded builds for all six arms. Only the same two concurrent sessions had different feedback.

The [independent grader](MCP_PROTOCOL.md#audit-an-archive) confirmed 14,336 submission grades and 13,177 rejected Lean proposals. Six programming sessions stopped at a budget limit. All six also [failed when graded separately](MCP_PROTOCOL.md#inspect-budget-stops). They remain failures in the reported results.

## Replication with the proof stop hook

These comparisons use a fresh baseline on `3211595` and the revised harness on `3b1552f`. The latter stops Pi when the verifier accepts the proof or rejects the last proposal. File tasks still allow further edits. Only project search changed between these gym runs and the selected `0905cb3` runtime. The two replication runs reuse the curriculum, with independent sessions for each arm of each run.

### Both policies at low

In [`final-low`](results/mcp/final-low.jsonl.gz) the revised harness saved **33.49% of total tokens** (95% family interval 24.62% to 41.23%). It verified **eight fewer tasks**. Eight pairs went in its favor and 16 against, a change of −0.94 percentage points (−1.85 to 0.00). We did not establish equal accuracy. Among the 807 common successes the saving was 42.26% (31.22% to 50.91%).

| Scope | Tasks | Verified before → after | Total tokens before → after | Saved overall | Saved on common successes |
|---|---:|---:|---:|---:|---:|
| All | 855 | 823 → 815 | 7,451,689 → 4,955,821 | 33.49% | 42.26% |
| Lean | 321 | 292 → 288 | 5,918,200 → 3,952,761 | 33.21% | 45.75% |
| Python | 174 | 174 → 172 | 467,518 → 306,427 | 34.46% | 38.01% |
| Rust | 180 | 178 → 177 | 529,544 → 353,398 | 33.26% | 37.89% |
| TypeScript | 180 | 179 → 178 | 536,427 → 343,235 | 36.01% | 35.04% |
| Test split | 194 | 170 → 167 | 4,304,714 → 2,980,530 | 30.76% | 38.23% |
| Programming | 534 | 531 → 527 | 1,533,489 → 1,003,060 | 34.59% | 36.93% |
| File edits | 174 | 171 → 169 | 555,969 → 458,756 | 17.49% | 22.34% |
| Complete programs | 360 | 360 → 358 | 977,520 → 544,304 | 44.32% | 44.47% |

Savings were spread across the gym. The new agent used fewer tokens on 795 pairs, with a median saving of 1,165 tokens. It made 2,143 calls versus 2,576. Cache reads fell by 1,634,380 tokens, other input by 846,805 and output by 14,683. The [652 tasks outside the constructed routes, transfers and SDK migrations](MCP_PROTOCOL.md#where-the-savings-come-from) went from 623 to 617 verified with 33.00% savings (22.29% to 41.77%).

On the 32 original Topology by Example test theorems, verification went from 12 to 11 with 29.46% savings (9.96% to 44.05%). The 12 hardest checkpoints went from one to two verified. The Pi review service interrupted the seventh call of the revised session on `lean/standalone/open_multiplicity`. Both sides failed that task. We repeated the pair with the original worker versions and Guardian disabled in fresh sandboxes. Lean rejected all 15 proof attempts in the first session and all 16 in the second. Substituting those sessions keeps the same solve counts and gives 32.70% savings. The table keeps the original counts.

The 111 SDK migrations went from 108 to 106 verified. All 63 other file edits passed on both sides. The revised agent also missed two complete programs. It resubmitted identical TypeScript after a public example failed. A Rust program passed the examples and failed a separate grading case. Neither session hit a limit.

### Original low versus revised off

In [`final-off`](results/mcp/final-off.jsonl.gz), **Luna lost 14 solves**. It gained 11 and lost 25, for a change of −1.64 percentage points (95% family interval −3.73 to −0.21). The overall saving of 10.50% has an interval of −8.87% to 25.17%. Restricting attention to the 797 common successes would make the saving look much larger at 36.12% (28.15% to 42.75%). The provider reported `none` for all 3,065 revised turns, with zero reasoning tokens.

| Scope | Tasks | Verified before → after | Total tokens before → after | Saved overall | Saved on common successes |
|---|---:|---:|---:|---:|---:|
| All | 855 | 822 → 808 | 8,013,405 → 7,172,294 | 10.50% | 36.12% |
| Lean | 321 | 291 → 287 | 6,500,983 → 5,690,551 | 12.47% | 34.53% |
| Python | 174 | 173 → 169 | 462,670 → 404,123 | 12.65% | 40.95% |
| Rust | 180 | 179 → 175 | 525,669 → 729,346 | −38.75% | 39.03% |
| TypeScript | 180 | 179 → 177 | 524,083 → 348,274 | 33.55% | 35.68% |
| Test split | 194 | 170 → 158 | 4,579,492 → 4,744,428 | −3.60% | 28.54% |
| Programming | 534 | 531 → 521 | 1,512,422 → 1,481,743 | 2.03% | 38.46% |
| File edits | 174 | 171 → 161 | 539,377 → 935,106 | −73.37% | 26.33% |
| Complete programs | 360 | 360 → 360 | 973,045 → 546,637 | 43.82% | 43.82% |

The 111 SDK migrations account for all 13 revised programming misses. They went from 109 to 98 verified. The other 63 file edits went from 62 to 63. Both sides solved all 360 complete programs. Across the 32 original test theorems each side solved 12, including zero and two hard project checkpoints respectively.

Two Rust tasks reached the 40-call cap. On `descending` Luna swapped the size and index, then kept wrapping earlier edits in new arithmetic. On `retries` it missed the initial attempt and cycled through several versions. The two runs used 403,080 tokens in total. The Pi protocol already counted these as failures. We also ran both final submissions through the grader separately. Both compiled and failed the first public case. In a separate offline check we replayed the first four calls of each, used `undo` to recover the original file and supplied the [reference template](#a-deterministic-check-of-the-migration-failures). Both recovered episodes passed and replayed exactly. These reference-guided recoveries earned no study credit.

## Isolating the reasoning setting

In [`release-effort`](results/mcp/release-effort.jsonl.gz) we changed just the reasoning setting on `0905cb3`. Turning it off **added six verified tasks and used 13.65% more tokens**. We saw 15 wins and nine losses, a change of +0.70 percentage points (95% family interval −0.33 to +1.72). The interval for token savings was −37.77% to +2.42%. Neither effect has a clear direction across task families.

| Scope | Tasks | Verified before → after | Total tokens before → after | Saved overall | Saved on common successes |
|---|---:|---:|---:|---:|---:|
| All | 855 | 807 → 813 | 5,973,828 → 6,789,406 | −13.65% | −14.17% |
| Lean | 321 | 284 → 291 | 4,867,383 → 5,388,437 | −10.71% | −24.65% |
| Python | 174 | 173 → 171 | 311,056 → 661,571 | −112.69% | −3.11% |
| Rust | 180 | 175 → 176 | 354,036 → 345,367 | 2.45% | 4.78% |
| TypeScript | 180 | 175 → 175 | 441,353 → 394,031 | 10.72% | −1.16% |
| Test split | 194 | 161 → 163 | 3,344,350 → 4,302,234 | −28.64% | −35.97% |
| Programming | 534 | 523 → 522 | 1,106,445 → 1,400,969 | −26.62% | 0.34% |
| File edits | 174 | 163 → 162 | 560,549 → 848,046 | −51.29% | 2.88% |
| Complete programs | 360 | 360 → 360 | 545,896 → 552,923 | −1.29% | −1.29% |

Pi recorded `none` for all 3,013 turns at off, with zero reasoning tokens. At low, the provider reported just 5,288 reasoning tokens in 2,939 turns. Turning reasoning off added 76 tool calls and 815,578 tokens, of which 745,363 were cache reads. The median pair used one more token at off.

* On 32 original Topology by Example test theorems, Luna verified nine at low and 13 at off, including one and two of the 12 hardest checkpoints respectively. The interval for the solve change spans −3.45 to +29.41 percentage points. These tasks used 507,161 more tokens at off.
* All complete programs passed at both settings. The 111 SDK migrations went from 102 to 99 verified. With the 92 constructed routes and transfers and the SDK migrations set aside, the other 652 tasks went from 614 to 622, using 8.93% more tokens at off.
* Three sessions reached 40 calls. At low, TypeScript `capacity` tried 20 different rewrites and undid 19. At off, Python `descending` made 15 rewrites and 12 whole-file submissions, spending 337,257 tokens. [Separate grading](MCP_PROTOCOL.md#inspect-budget-stops) confirmed both final files failed. Lean `lindelof_of_proper` used 20 lookups and 15 rejected proof proposals at off. Both sides failed each of these three tasks.
* The primary analysis retains all three pairs. Dropping just the Python pair reduces the apparent Python cost increase from 112.69% to 9.73%. Dropping all three pairs leaves a 9.03% increase over 852 tasks, with the same solve counts. These exclusions are exploratory.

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

## Revised instructions and tools at low reasoning

In `direct-low`, both policies used low reasoning. The new one saw the starter file immediately and used the shorter tool list, revised prompts and automatic checks. The Lean tools returned more targeted compiler feedback. The Pi stop hook came later. Total tokens fell by **24.14%** with a 95% family interval of 13.17% to 34.04%. The change in verified rate was +0.23 percentage points (−0.96 to +1.52). The data support a token saving. They leave open a small change in accuracy in either direction.

| Scope | Tasks | Verified before → after | Total tokens before → after | Saved overall | Saved on common successes |
|---|---:|---:|---:|---:|---:|
| All | 855 | 815 → 817 | 8,053,167 → 6,109,256 | 24.14% | 23.37% |
| Lean | 321 | 286 → 290 | 6,512,306 → 5,139,777 | 21.08% | 13.24% |
| Python | 174 | 173 → 172 | 487,101 → 291,390 | 40.18% | 41.79% |
| Rust | 180 | 179 → 178 | 524,685 → 341,967 | 34.82% | 37.34% |
| TypeScript | 180 | 177 → 177 | 529,075 → 336,122 | 36.47% | 36.31% |
| Test split | 194 | 167 → 166 | 4,658,127 → 3,663,448 | 21.35% | 11.54% |
| File edits | 174 | 170 → 167 | 567,575 → 421,984 | 25.65% | 27.94% |
| Complete programs | 360 | 359 → 360 | 973,286 → 547,495 | 43.75% | 43.74% |

Luna gained 15 solves and lost 13. On the 802 tasks both policies solved, the new policy used fewer tokens on 626. Its aggregate common-success saving had a 95% interval of 12.76% to 31.92%. It made 2,263 calls versus 2,638, with four calls flagged as errors on each side. Reads fell from 543 to 13. Whole-program tasks accounted for 359 fewer calls. Savings on that group include the effect of removing a near-universal initial read and exposing only `write`.

Lean savings varied substantially. The 12 project checkpoints had only one success on each side. On the 20 standalone theorems the two policies solved nine and ten, with six in common. On transfers, solves fell from 48 to 47 and total tokens rose 31.70%. Across all 321 Lean tasks the median change was nine extra tokens. A few expensive tasks matter much more to the aggregate than to the median.

One infrastructure error superseded a pair with 147,820 measured tokens. An independent grader confirmed all 1,710 retained outcomes and 1,382 rejected proof submissions. Offline replay matched 852 original and 851 revised sessions directly. The other seven reproduced with six Pi argument rejections and one response after the final proof attempt.

## Revised instructions and tools with reasoning off

`direct-off` compared the original low policy with the revised policy at off in fresh sessions. On all 3,194 revised turns the provider reported `none`, with zero reasoning tokens. Luna saved **18.25%** overall (95% family interval 5.22% to 29.41%) and **25.25%** on the 802 common successes (13.83% to 34.81%). The change in solve rate was −0.12 percentage points (−1.64 to +1.07). This comparison changes both the harness and reasoning.

| Scope | Tasks | Verified before → after | Total tokens before → after | Saved overall | Saved on common successes |
|---|---:|---:|---:|---:|---:|
| All | 855 | 816 → 815 | 8,275,200 → 6,764,829 | 18.25% | 25.25% |
| Lean | 321 | 287 → 291 | 6,690,460 → 5,592,793 | 16.41% | 15.17% |
| Python | 174 | 173 → 170 | 504,541 → 323,722 | 35.84% | 39.01% |
| Rust | 180 | 178 → 177 | 564,152 → 491,549 | 12.87% | 39.77% |
| TypeScript | 180 | 178 → 177 | 516,047 → 356,765 | 30.87% | 37.55% |
| Test split | 194 | 169 → 166 | 4,868,570 → 4,100,185 | 15.78% | 19.44% |
| File edits | 174 | 169 → 164 | 606,300 → 622,284 | −2.64% | 28.04% |
| Complete programs | 360 | 360 → 360 | 978,440 → 549,752 | 43.81% | 43.81% |

The biggest savings came from complete programs. File editing lost six tasks and gained one. The family interval for that subgroup was −6.58 to −0.49 percentage points. Nine of the ten revised misses were in the test editing suite. All ten were normal exits with no tool errors. One failed Rust session used 146,846 tokens in 31 calls. We included it at full cost. On the 12 difficult Lean project checkpoints the two sides solved one and three. On the 20 standalone theorems they solved twelve and ten.

Four superseded pairs on three tasks used another 450,577 recorded tokens. Both sides of each affected pair were discarded and rerun. The retained sessions include two stops at the call limit and one at the output limit. Calls marked as errors fell from six to one, while rejected Lean proofs rose from 649 to 720.

The independent grader confirmed all 1,710 retained outcomes and 1,369 rejected proof proposals. The gym reproduced 853 original sessions and 854 revised sessions directly. The three other sessions matched when replay included Pi's argument checks.

### A deterministic check of the migration failures

On `3b1552f`, `0905cb3`, `fb6c7fb` and `f410a29`, a [control with the correct rewrite templates](MCP_PROTOCOL.md#check-whether-the-tools-can-express-the-migrations) produced the exact reference file and earned the hidden-test reward on all 111 SDK migrations. Each episode used a single `rewrite` followed by `finish`. Each language contributed 24 training tasks and 13 development or test tasks. This establishes that the tools can express the required changes, including reordered and repeated captures under arithmetic operators. Luna had to infer the templates itself.

The selected revision `780b469` passed the same check on all 111
original clients and all 36 harder clients. Each language contributed
12 harder cases with three arguments and nested expressions. A single
rewrite produced the exact reference file in all 147 cases. We excluded
these answer-key runs from every model score.

## What the specialized tools add

The active controls keep the harness revision, prompts, grading and reasoning setting fixed. Both agents have working tools. The `emend` condition also has goal-directed Lean retrieval, expanded imported search where available, structural rewriting and repeated-call hints. The 360 complete programs have identical inputs on both sides. See the [protocol](MCP_PROTOCOL.md#isolate-the-specialized-assistance-at-low-reasoning).

### Reasoning off

In [`control-off`](results/mcp/control-off.jsonl.gz) at `06766bf`, the added tools saved **44.13%** of tokens (95% family interval 30.47% to 56.79%) and gained 18 verified tasks (+2.11 percentage points, +0.89 to +3.82). Luna gained 24 and lost six. On the 789 common successes it saved 59.10% (44.05% to 71.06%). The median paired saving was only one token. A small set of expensive task families accounts for much of the aggregate effect.

| Scope | Tasks | Verified before → after | Total tokens before → after | Saved overall | Saved on common successes |
|---|---:|---:|---:|---:|---:|
| All | 855 | 795 → 813 | 13,077,836 → 7,307,205 | 44.13% | 59.10% |
| Lean | 321 | 275 → 291 | 10,563,503 → 6,070,311 | 42.54% | 64.99% |
| Python | 174 | 169 → 171 | 622,427 → 341,842 | 45.08% | 41.77% |
| Rust | 180 | 176 → 175 | 867,804 → 469,515 | 45.90% | 40.99% |
| TypeScript | 180 | 175 → 176 | 1,024,102 → 425,537 | 58.45% | 43.42% |
| Test split | 194 | 147 → 160 | 9,866,649 → 4,699,640 | 52.37% | 81.45% |
| Programming | 534 | 520 → 522 | 2,514,333 → 1,236,894 | 50.81% | 42.11% |
| File edits | 174 | 160 → 162 | 1,961,557 → 685,701 | 65.04% | 66.51% |
| Complete programs | 360 | 360 → 360 | 552,776 → 551,193 | 0.29% | 0.29% |

The 92 routes and transfers went from 82 to 91 verified and saved 4,752,139 tokens. The 111 SDK migrations went from 98 to 100 and saved 1,272,917. Luna used `rewrite` on 109 of those migrations. On the remaining 652 tasks the agent with the added tools solved 622 versus 615 and used **4.47% more** tokens. This [breakdown](MCP_PROTOCOL.md#where-the-savings-come-from) is exploratory.

On the 32 original test theorems from Topology by Example, solves rose from nine to ten and tokens rose 21.86%. Each side solved just one of the 12 hard checkpoints, and they solved different ones. On the identical complete programs the token interval ran from −1.63% to +2.07%, with 360 verified in each arm.

In the session with `goals` on `lean/practice/isTotallyDisconnected_of_injective`, Pi's review service was unavailable for the eighth call. We repeated both sessions in fresh sandboxes with Guardian disabled. Both proofs passed, changing 795 → 813 to 795 → 814 if we substitute the rerun. The table keeps the original counts. With the literal editor, the Rust `units` and TypeScript `descending` sessions exhausted a call or output budget. Both final files compiled and failed the first case when graded [separately](MCP_PROTOCOL.md#inspect-budget-stops).

### Low reasoning

In [`release-control`](results/mcp/release-control.jsonl.gz) both agents used low reasoning on `0905cb3`. Adding specialized help saved **50.87%** of tokens (95% family interval 37.16% to 63.10%) and improved verification by 3.39 percentage points (1.80 to 5.78). Luna gained 41 tasks and lost 12. It made 2,165 tool calls versus 3,657. On 774 common successes the saving was 61.63% (51.83% to 69.70%). Across the full gym the median saving per task was zero. The agent with the added tools used fewer tokens on 420 tasks.

| Scope | Tasks | Verified before → after | Total tokens before → after | Saved overall | Saved on common successes |
|---|---:|---:|---:|---:|---:|
| All | 855 | 786 → 815 | 10,597,685 → 5,206,871 | 50.87% | 61.63% |
| Lean | 321 | 266 → 287 | 9,085,621 → 4,176,796 | 54.03% | 73.04% |
| Python | 174 | 168 → 171 | 478,610 → 312,501 | 34.71% | 29.71% |
| Rust | 180 | 175 → 179 | 511,257 → 377,458 | 26.17% | 32.12% |
| TypeScript | 180 | 177 → 178 | 522,197 → 340,116 | 34.87% | 34.70% |
| Test split | 194 | 143 → 167 | 7,670,656 → 2,970,780 | 61.27% | 79.00% |
| Programming | 534 | 520 → 528 | 1,512,064 → 1,030,075 | 31.88% | 32.36% |
| File edits | 174 | 160 → 168 | 968,334 → 486,091 | 49.80% | 56.07% |
| Complete programs | 360 | 360 → 360 | 543,730 → 543,984 | −0.05% | −0.05% |

The [exploratory breakdown](MCP_PROTOCOL.md#where-the-savings-come-from) shows how much the choice of exercises matters.

* On the 92 constructed routes and transfers Luna went from 77 to 92 verified. This group contributed 4,636,855 tokens, **86% of the net saving**. All six sessions without `goals` that ran out of calls were in this group.
* On the 111 SDK migrations Luna went from 98 to 105 verified and saved 487,901 tokens. It used `rewrite` on 108. Across all 174 file edits, savings were 49.80% (32.34% to 61.62%). On the 360 programs with identical tools the two sides were just 254 tokens apart, with an interval from −0.41% to +0.29%.
* On the remaining 652 exercises outside routes, transfers and SDK migrations, Luna went from 611 to 618 verified. The 5.65% saving had an interval of −10.08% to 18.85%. Looking just at the 229 Lean tasks outside routes and transfers, solves went from 189 to 195 with a 6.66% saving (−10.72% to 22.10%).
* On 32 original Topology by Example test theorems, solves rose from eight to 11. The verification interval for the change was −6.45 to +25.71 percentage points. The 20 standalone theorems went from eight to ten, and the 12 hard checkpoints from zero to one (`disjoint_of_open_extensions`). Token savings on these 32 were 2.45% (−26.96% to 24.11%). These data leave substantial uncertainty about transfer to difficult new mathematics.

#### Concurrent edits in two sessions

With the literal editor, five edits in the Rust `width` session and one in the Python `dev_order` session returned generic errors. Luna repeated each failed call with the same arguments and succeeded. Both arms earned the reward on both tasks. The two raw sessions used 32,105 and 21,690 tokens respectively. Both pairs stay in the table. Excluding them changes the result to 784 → 813 on 853 tasks with 50.68% savings.

For Rust we sent the first edit and read, then submitted the next 11 edits concurrently to a fresh copy of the same task. In four runs on `05c94c1`, four to eight edits failed per run. The server reported 23 stale writes and three file lock conflicts. Sequential delivery passed. The server now orders actions within each workspace, including checks and undo. All 12 repeat batches on the revised code passed every intermediate check and the hidden grade. Three further repetitions on the clean `fb6c7fb` install also passed.

For Python we sent two initial edits and then the ten remaining distinct edits together. Four runs on `0905cb3` had four to six conflicts each. All eight batches on `fb6c7fb` passed every intermediate check and the hidden grade.

[Ordered playback of all 19 Rust and 13 Python calls](MCP_PROTOCOL.md#concurrent-edits-in-the-original-server) reproduced both final files and rewards. Feedback changed on Rust calls 4–19 and Python calls 3–5 because the edits worked on the first attempt. Neither session passed exact replay.

## Offline controls on the selected build

The starting states were identical on all 855 tasks on `3b1552f`, `0905cb3` and `f410a29`. The [reset check](MCP_PROTOCOL.md#isolate-the-reasoning-setting) produced the same `initial.jsonl` SHA-256 on each build, `c97284810068652cdf6832f97b11f49980645a9e75b3ec6dda70b4fed04a71f5`.

On `0905cb3` and `f410a29` the [active control check](MCP_PROTOCOL.md#isolate-the-specialized-assistance-at-low-reasoning) found identical observations on all 360 complete programs. The `emend` policy gained `goals` on the 321 Lean tasks and `rewrite` on the 174 file edits. It also saw repeated-call hints on 112 files, including all 111 SDK migrations. The full `observations.jsonl` files matched byte for byte, with SHA-256 `c782eb151d5a6ee446f3cac5b8c69a66c128daf23e12d03e7fca8c1d7c001858`. The earlier `06766bf` had the same counts and all 855 Pi system prompts agreed. Its standalone gym instructions predate the guidance on `finish`, giving SHA-256 `4d4217a47de956f84051bd392f5858d21b967112c369ab584ac4ef0f0a542476`.

On `0905cb3` the [fixture checks](REPRODUCE.md) covered all 855 tasks. They establish that each task has at least one accepted submission.

* All 534 programming reference solutions passed. Every unchanged starter failed. We also checked old clients against their old SDK when supplied.
* Lean checked all 176 public reference proofs, including 56 statements from Topology by Example. Re-extraction reproduced the three pinned project datasets and six signature catalogs byte for byte.
* All four constructed books compiled. All 142 reference proofs passed separately in their individual exercises. The model-free planner solved all 40 test routes and all 44 test transfers. This is an important limitation on what Luna's success on these tasks implies.
* The three remaining Lean development tasks have no packaged reference proof. We independently graded the three accepted `direct-low` submissions with `goals` instead.

One historical solver result differed. On `paths_biconnected` the [earlier control](results/controls.json) records a miss for `exact?`. It succeeded in this run and in ten fresh checks each on `3211595` and `0905cb3`. Plain Lean suggested `BiconnectedSpace.totallyPathDisconnectedSpace`. The original cause is unknown. The historical record is unchanged. This auxiliary solver check is separate from replaying the agents' recorded proofs.

## Training experiments

These are paired tuning runs. None of these sessions contribute to the complete comparisons. The code experiments reused a fixed selection of 33 training tasks. The first two Lean experiments reused 36 training tasks with thinking off. Every pair and every repetition started with fresh sessions.

| Change | Solved before → after | Total tokens before → after | Saved overall | Saved on common successes |
|---|---:|---:|---:|---:|
| Pruned tools on 17 dev tasks with thinking off | 17 → 17 | 73,086 → 75,501 | −3.3% | −3.3% |
| Show starter and retain editing tools | 33 → 32 | 71,833 → 70,620 | 1.7% | 7.4% |
| Show starter, start with an edit, restrict whole programs to `write` | 33 → 33 | 71,853 → 47,625 | 33.7% | 33.7% |
| Compact Lean proof feedback and preview conjunctions | 32 → 33 | 750,460 → 552,814 | 26.3% | 6.3% |
| Rank Lean names and label partial matches | 33 → 33 | 701,215 → 645,430 | 8.0% | −16.4% |
| Shorten the Lean prompt on all 164 training tasks | 155 → 148 | 2,059,458 → 1,778,556 | 13.64% | 36.71% |
| Stop Pi on terminal proof feedback | 12 → 11 | 233,993 → 234,237 | −0.10% | 10.90% |

Simply including the starter left 23 initial reads in 33 tasks. Directing the policy to start with an edit and giving complete-program tasks a single checked submission tool eliminated all 33 initial reads. Calls fell from 66 to 35. In the Lean pilots, a small number of long proofs changed the totals substantially. The search experiment does not establish a token saving from ranking alone.

We rejected the brief prompt under the [training rule](MCP_PROTOCOL.md#follow-up-on-proof-prompts). It cut calls to `goals` from 87 to 44. Practice solves fell from 21 to 16 and workbook solves from 115 to 113. Bridge solves held at 19. The savings did not meet the accuracy requirement. One infrastructure error superseded a pair with 170,633 recorded tokens. The original instructions remain the default. The independent grader confirmed all 328 outcomes and 723 rejections. Replay matched 325 sessions directly and the other three with Pi argument checks. Archive validation still knows the exact brief prompt.

The termination pilot used a separate sample of 12 training tasks at reasoning off. On the new side Pi stopped at the first verified answer in all 11 successes, with provider-request counts matching metered turns. On the missed task Luna ended its own session with one attempt left. The hook never fired there. One workbook proof took 46,844 tokens on the new side compared with 1,365 before. Total usage was essentially flat. All 24 sessions replayed exactly, and the common grader independently confirmed the outcomes and all 84 rejected attempts.

## File and project editing

The offline [migration test](../../tests/test_emend/test_mcp_migrations.py) uses the same selective examples as the agent probes below. Run `make test-mcp` to repeat it without a provider. Each extension appears five times in a multilingual project, with LF, CRLF, CR, mixed endings and no final newline. The tests run real stdio clients for the `agent` and `core` profiles.

On `0905cb3` the checker and directory search missed both Rust calls following a comment in the CR-only file. On `fb6c7fb`, `70b7e44` and `f410a29` both profiles found all 190 intended matches across 95 files, using directory and glob scopes. Previews preserved the originals. Applying each rewrite produced the exact expected bytes, including the original line endings. A second application changed nothing. The unified `core` migration also produced those files in one pass. These are deterministic checks of the tools.

We then exercised symbol changes across two files in Python, Rust and TypeScript. A comment ending in a lone carriage return could hide a definition or caller during a rename. A file that could not be decoded as UTF-8 could also leave a partial reference index. The [regression tests](../../tests/test_emend/test_mcp_server.py) passed on `70b7e44` and `f410a29`. Symbol search, reference lookup, component replacement and rename agreed on the original bytes, including a non-ASCII comment and mixed line endings. Reference lookup and rename stopped on an unreadable caller, even with a cached partial index. Repairing that file restored both actions. A broken CSS file in the same project did not block them.

We also renamed `models` to `entities` through the general MCP profile in three [executable projects](../../tests/test_emend/test_mcp_migrations.py) on `70b7e44` and `f410a29`. In each project the preview listed the affected files and left them unchanged. After applying the rename, Python resolved a package export and a dynamic import, TypeScript compiled a re-export and a `.js` import for Node, and Rust compiled module declarations, grouped imports and aliases. All three programs printed the original string `models`.

For each bundled extension we asked Luna to make a small two-site edit in a new project, once through the default project tools and once through `--file`. The independent check requires a successful run, the exact expected file contents, no other files and a successful Tree-sitter parse. All 19 extensions have tests for structural search, rewrite, literal edits, undo and lint checks. These probes cover editing behavior. They do not measure semantic correctness in every dialect.

| Revision | Thinking | Project | File | Combined tokens |
|---|---|---:|---:|---:|
| `b274031` | Low | 17/19 | 19/19 | 107,411 |
| `06766bf` | Low | 19/19 | 19/19 | 88,501 |
| `d83840f` | Low | 19/19 | 19/19 | 83,895 |
| `d83840f` | Off | 19/19 | 19/19 | 89,515 |
| `3b1552f` | Low | 19/19 | 19/19 | 86,555 |
| `3b1552f` | Off | 19/19 | 19/19 | 93,289 |
| `0905cb3` | Low | 19/19 | 19/19 | 84,702 |
| `0905cb3` | Off | 19/19 | 19/19 | 92,740 |

On the first run, two Jinja edits were missing or incomplete despite normal Pi exits. We made previews explicit and directed an authorized agent to save each requested change with `apply=true`. One CommonJS task took two failed search calls before recovering on the second run. The low run at `d83840f` had no tool errors. The off run had one failed `check` call after the TSX edit. These examples are small, and several extensions share the same task. Treat them as smoke checks. Reasoning off took more tokens here even though both settings made every edit.

Recheck the archived [extension runs](results/mcp/) with `python -m benchmarks.mcp_examples PATH.jsonl`. The command returns an unsuccessful exit status if any edit was missed. Supply `--run` and a fresh path to sample new sessions.

### Choosing between exact text and structural edits

The `selective` cases add nested expressions, comments, strings and similar names that must stay unchanged. A global literal edit can produce a valid parse and a wrong result. These are development checks on repeated cases. Each suite below combines 19 project sessions and 19 focused file sessions.

| Revision | Thinking | Basic exact | Calls | Tokens | Selective exact | Calls | Tokens |
|---|---|---:|---:|---:|---:|---:|---:|
| `3b1552f` | Low | 38/38 | 69 | 86,555 | 37/38 | 76 | 97,672 |
| `3b1552f` | Off | 38/38 | 76 | 93,289 | 34/38 | 78 | 97,823 |
| `fd68ba1` | Low | 35/38 | 75 | 99,918 | 33/38 | 65 | 90,186 |
| `fd68ba1` | Off | 36/38 | 76 | 102,342 | 35/38 | 70 | 97,068 |
| `919bf12` | Low | 37/38 | 69 | 92,596 | 38/38 | 68 | 94,729 |
| `919bf12` | Off | 37/38 | 75 | 99,476 | 38/38 | 63 | 88,498 |
| `b07c351` | Low | 38/38 | 70 | 93,920 | 36/38 | 67 | 94,117 |
| `b07c351` | Off | 38/38 | 76 | 100,761 | 38/38 | 73 | 98,139 |
| `0905cb3` | Low | 38/38 | 67 | 84,702 | 36/38 | 74 | 92,998 |
| `0905cb3` | Off | 38/38 | 74 | 92,740 | 31/38 | 84 | 104,449 |
| `a14cad2` | Low | 38/38 | 73 | 90,925 | 34/38 | 75 | 93,263 |
| `a14cad2` | Off | 37/38 | 79 | 98,680 | 35/38 | 84 | 104,884 |
| `ba4e39d` | Low | — | — | — | 36/38 | 88 | 110,471 |
| `2a48e82` | Low | 37/38 | 82 | 100,371 | 34/38 | 72 | 94,881 |
| `ba1f58b` | Low | 38/38 | 76 | 97,193 | 36/38 | 76 | 100,362 |
| `ba1f58b` | Off | 37/38 | 79 | 100,411 | 35/38 | 75 | 98,218 |

At `3b1552f` all five missed edits involved a Jinja comment or a SQL string. A single structural rewrite can solve each selective task. We verified the [example patterns](../../docs/commands.rst#work-with-the-agent-profile) on the selected wheel through `agent` and `core` over stdio. For each extension we checked search, lint, preview, the exact edit, the other files and the final search and lint results. We tried shared instructions on bare names, captures and exact text. They worked in all 76 project sessions. We rejected this version because of the focused editor. Ten of its thirteen missed edits were whole-file writes that dropped the final newline. The other three changed the wrong occurrences.

At `919bf12` we directed the single-file agent to begin with a local change, gave an example of a bare name and reminded it about the final newline. All 76 selective edits succeeded. In both basic runs, one Datalog edit matched the declaration as well as the two requested facts. That failed the basic-edit requirement at each setting. The project tools also gained a fallback from a bare name to structural uses when no declaration is in scope.

At `b07c351` we called out declaration matches explicitly. Luna completed 150 of 152 edits, but at low reasoning it still changed a Jinja comment twice. Its 36 selective successes at low fell short of the original 37. The original prompts and editing tool descriptions were restored. The independent search corrections remain.

We kept **`0905cb3`**, the original instructions with the search corrections. Its selective checks are fresh runs. Luna made all 76 basic edits correctly after selection, with no calls marked as errors. On the selective checks it got 18/19 project and 18/19 focused edits right at low, and 17/19 and 14/19 at off. The variation across these runs is a reason to require tests or review before publishing an edit.

At `a14cad2` a broad literal edit reported whether matches lay inside comments, literals or other text. Across all four checks the notice appeared six times, all in focused selective sessions. None used `undo` and all six ended with incorrect edits. The off run improved on selective edits, but the low run missed its minimum of 37. A basic Datalog edit at off also changed a declaration. The four checks used 387,752 tokens, 3.31% more than `3b1552f`. We removed the diagnostic. These observations do not show that the notice caused those mistakes. It appeared only after a risky edit had already been attempted.

On the [later file prompt](results/mcp/selective-low-ba4e39d.jsonl) both
misses were focused Jinja edits that changed a comment. At `2a48e82` we
added a hint in the focused source view when structural and literal counts
differed. All six focused Jinja sessions across both suites passed.
Two HTML writes dropped a final newline, one in each suite. In the
selective project check, three broad edits also changed a Jinja comment,
a SQL string or unrelated CSS text. The CSS session reported an error.
Keep these small, repeated checks separate from the gym estimates.

At `ba1f58b` we clarified the scope of literal edits and asked the file
agent to preserve the final newline. At low, the basic score returned to
38 and the selective score matched `0905cb3` at 36. With thinking off
the basic score fell by one and the selective score rose by four.
Across both settings, three project edits changed Jinja comments and three
focused rewrites introduced extra parentheses (Rust, CommonJS and ES modules).
The exact-file check rejects all six. There were no further newline misses.
These probes cannot establish an overall improvement on unseen edits.

### Finding the file

In the separate [discovery check](MCP_PROTOCOL.md#project-discovery) the prompt omitted the file path. Both revisions used reasoning off. There was no local definition to find. An exact edit had to change two uses and keep a literal or comment intact.

| Revision | Exact edits | Tool calls | Search calls | Calls marked as errors | Tokens |
|---|---:|---:|---:|---:|---:|
| `3b1552f` | 19/19 | 81 | 22 | 5 | 101,067 |
| `0905cb3` | 18/19 | 80 | 21 | 3 | 100,312 |

On the missed `.htm` task Luna located the file, read it and changed the comment as well as the visible text. The separate `.html` session passed. Automatic bare-name search now returns code uses if no declaration is found. A deterministic check found both uses in all 19 files of a mixed project. These few sessions give no evidence that the fallback improved model performance.

### Results by language

Luna ran the five [extension checks](MCP_PROTOCOL.md#extension-checks) on `0905cb3` in separate sessions. The two basic and two selective columns each count the project and focused file modes together. Selective tasks contain text that looks like a target but must stay unchanged. Discovery uses the project tools only and omits the filename. Each entry counts exact edits over attempts.

| Language | Extensions | Basic low | Basic off | Selective low | Selective off | Discovery off |
|---|---|---:|---:|---:|---:|---:|
| CSS | .css | 2/2 | 2/2 | 2/2 | 0/2 | 1/1 |
| Datalog | .dl, .datalog | 4/4 | 4/4 | 4/4 | 4/4 | 2/2 |
| HTML | .html, .htm | 4/4 | 4/4 | 4/4 | 4/4 | 1/2 |
| Jinja | .jinja, .jinja2, .j2 | 6/6 | 6/6 | 4/6 | 3/6 | 3/3 |
| Lean | .lean | 2/2 | 2/2 | 2/2 | 2/2 | 1/1 |
| Python | .py, .pyi | 4/4 | 4/4 | 4/4 | 4/4 | 2/2 |
| Rust | .rs | 2/2 | 2/2 | 2/2 | 2/2 | 1/1 |
| SQL | .sql | 2/2 | 2/2 | 2/2 | 1/2 | 1/1 |
| TypeScript / JavaScript | .ts, .tsx, .js, .jsx, .mjs, .cjs | 12/12 | 12/12 | 12/12 | 11/12 | 6/6 |

Both selective misses at low changed a Jinja comment. At off the misses also included editing a longer CSS class name and changing string literals in SQL and JavaScript. All ten misses across these five checks produced parseable code. For repeatable migrations, test the [structural pattern](../../docs/commands.rst#work-with-the-agent-profile) against both wanted and unwanted examples before running it across a project.

## Multi-file and proof probes

The original Pi default (`search`, `references`, `transform`, `check`) had 48 top-level input properties. The new `agent` profile has eight actions with 24 properties. Serializing the tools array from `--schema` as compact UTF-8 JSON took 6,135 bytes originally, 2,848 at `06766bf`, 2,883 at `3b1552f` and **2,894 bytes** at `0905cb3`. These sizes describe the project interface. The gym uses focused tools.

With thinking off, seven additional fresh sessions passed the following checks on `06766bf`.

* In each of Python, Rust and TypeScript, rename an imported function in two files and preserve a same-named function in a third.
* In each of those languages, find a lint violation, migrate both call sites, then recheck. A sibling with matching calls must remain unchanged.
* In Lean, prove that the image of a compact set under a continuous function into a Hausdorff space is closed. Luna used `goals`, `lookup`, `signatures` and `prove`. Its proof `by exact (hs.image hf).isClosed` passed a second Lean process with only `propext`, `Classical.choice` and `Quot.sound`.

The six program fixtures matched the expected bytes and ran successfully, including compilation for TypeScript and Rust. The [recorded probes](results/mcp/projects-06766bf.jsonl) include the synthetic starting files, prompts, flags, public actions and resulting files. Local project paths are omitted and the system file is represented by its contents. These probes are separate from the paired study.

We [repeated all seven checks on the frozen runtime](results/mcp/projects-3b1552f.jsonl) at reasoning off. The six programs again matched exactly and ran successfully. The Lean session made four metered requests and ended on the accepted proof. The separate compiler confirmed the same three standard axioms. Combined usage was 39,257 tokens across 31 calls, with zero calls marked as errors. The proof illustrates the ability to stop as soon as the verifier succeeds. It had the full budget of 40 calls and 16 proof attempts.

On [the selected build](results/mcp/projects-0905cb3.jsonl) the same seven tasks passed with reasoning off. Luna made 32 calls, none marked as errors, and used 39,675 tokens. Offline replay reproduced all three sets of project checks, including exact file contents, program execution and independent proof verification. The SHA-256 of the selected archive is `5775dfea62e5612c5b5ec399956e31b75df64cafb3eaf9ca5fa998792842f9ca`.

We also [ran those 32 actions against the reviewed runtime](MCP_PROTOCOL.md#compare-the-project-fixes-with-the-sampled-version) at `fb6c7fb`, `70b7e44` and `f410a29`. All seven checks passed with the same resulting files, error flags and proof. This uses recorded actions and adds no model samples.

For the [Pi quickstart](README.md#one-agent-with-pi), we also ran the proof wrapper directly on `TopologyByExample.MapFibres.finite_of_injective` with the existing proof masked at `0905cb3`. With reasoning off Luna submitted seven proposals in 11 calls and used 14,277 tokens. Independent compilation of the full module with the accepted answer gave only the three standard axioms. The original source digest stayed unchanged. This is a separate demonstration on a practice theorem, excluded from all study scores.
