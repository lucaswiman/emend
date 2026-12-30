# Upstream Lean checkpoints

These 12 tasks are a descriptive stress test for the 40-call setting.
Freeze the set before the first model run. Use the exact spans in
`public_data.CHECKPOINTS` from nine Topology by Example modules with
Mathlib-only prerequisites. Selection requires a self-contained proof
with the listed imports and local variables. Exclude proofs that need
earlier declarations from the same file. This is a convenience sample.
It does not measure the fraction of the project Luna can formalize.

Give the same imports, variables, anonymized statement, system prompt
and limits to both arms. Withhold proof text, theorem name, documentation,
other exercises and the project's build directory. Both arms have substring
search of 1,366 signatures from the 18 shared Mathlib imports, Lean
`#check` on up to six names, and compiler diagnostics for submitted
proofs. Emend adds the goal state with ranked premises or a chain and
suggestions on failed proposals. The independent verifier uses the original
statement and audits the axioms. All 12 upstream proofs passed both
checks. The single tactic `exact?` solved zero.

Use gpt-6-luna, low thinking, seed 317, three concurrent slots, one
fresh pair per task. Keep the earlier long budget of 40 tool calls, 16
proof submissions, 12,000 generated tokens and 900 seconds. Count early
stopping and exhausted budgets. Preserve infrastructure errors and replace
the affected **pair** in fresh sandboxes with the same inputs. Do not
retry unsuccessful proofs outside their original session.

Report success at the full limit, paired discordances, calls and tokens
including failures. This small block is for locating the ceiling and
classifying failures. Do not pool its observations with the easier suites
or infer significance from selected tasks or early cutoffs.
