# Statement-only Lean evaluation

Frozen after the two Topology blocks and development on four additional
exercises. The earlier control verified 29/30 at the long limit. A new
question is whether an ordered list of premises improves success when there
is no informal proof sketch.

## Population and comparisons

Use all 40 test statements in Routes.lean, grouping by the 20 paired topic
prefixes. These are new exercises constructed by composing public implications
of Topology by Example. They are deliberately in the domain of the new
retriever. They are multi-step, single-space consequences and obstructions.
Many use related implications and equivalent typeclass encodings. The 20
topics are only approximate clusters. Do not claim a representative sample
of arbitrary Lean proofs, or 40 new results for the upstream project.
Retain easy cases, including those solved by typeclass inference.

Keep the TBE version, grader, isolation, prompts within a pair, and **long**
budgets of the earlier protocol. Use 28 public modules with 427 theorem
signatures. Pass only the anonymized statement and imports. No descriptive
names, docstrings, reference proofs, earlier workbooks or other tasks.
Use one pair per task, seed 313, three slots, gpt-6-luna at low thinking.
Never use another attempt on an agent failure. Keep any infrastructure errors
as separate records and replace the entire affected pair in clean sessions.

Both agents have lookup by fragments of the same theorem name/type catalog
and the same proof checker. Emend adds goals, a candidate sequence of lemma
signatures derived by composing compiler-classified implications, and ranked
fallback suggestions on initial or failed proof states. No generated tactics
or reference proof text pass through these tools.

Separately report the same tasks with no model, one try each using
`infer_instance`, `exact?` and a literal, deterministic script from the
retrieved path. This last control uses only compiler goal state and the same
catalog, never reference terms. A large gain over substring search may come
entirely from ordinary code. Compare that result directly with the agent.
Check each reference independently in the same environment.

## Analysis

The primary endpoint is a verified proof at the full 40 calls, 16
submissions, 12k generated tokens and 900 seconds per arm. Count failures
against each arm. Report the absolute paired change, exact two-sided test
by swapping labels for whole topics, and a topic bootstrap interval as in
LEAN_PROTOCOL.md. Use a conservative threshold of 0.05/3 for the three
Lean blocks so far, alongside unadjusted values. Counts at earlier calls,
task-level McNemar, tool and token use, time, stopping and lint warnings
are descriptive. Score this block separately, without pooling repetitions
or picking the strongest endpoint.
