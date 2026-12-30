# Transfer study

The long guided and single-space blocks showed a ceiling and substantially
shorter successful traces. On real Mathlib-only checkpoints both systems
struggled. This follow-up tests whether the speed advantage generalizes
and whether there is a gap in eventual completion at a similar level of
difficulty to the earlier single-space problems.

## Population and controls

Use the 52 modules in Transfers.lean at the pinned project revision, with
the same toolchain as LEAN_PROTOCOL.md. They have 652 public signatures
and 26 transfer rules recognized by the hypothesis index. These deliberately
constructed exercises follow those rules. For four rules use development
examples only. For each remaining rule use one joint conclusion and one
obstruction, with different premises. Keep all 44 test statements. Group
by the property being transported, combining the cases for normality,
full T4 and metacompactness across different maps (19 groups). Proofs
share many building blocks even across groups. Treat the tests as evidence
about this class of problems, not an estimate for general topology.

Both agents get exactly the same anonymous statement, imports, prompt,
substring lookup and verification diagnostics. The treatment adds emend
goals with chains that follow the map direction, link hypotheses on the
same map and share intermediate facts between conjunction subgoals. Lean
previews the two goals of a conjunction with constructor. The searcher
provides names, types and the suggested order, never reference proofs,
generated tactics, source comments, task ids or earlier episodes.

Include three no-model controls. Test infer_instance, exact? and one literal
rendering of the search result that binds explicit hypotheses by name and
uses assumption for missing arguments. Check all reference proofs separately.
Do not filter based on the result of any control.

## Paired analysis

Before the first test run fix seed 327, three slots, one pair per task,
gpt-6-luna at low thinking, 40 tool calls, 16 proof submissions, 12,000
generated tokens checked at message boundaries, 900 seconds. Reuse the
isolation rules of the other blocks. On infrastructure failure preserve
both records, rerun the full pair under unchanged conditions, and include
each task exactly once. Keep early stopping and agent errors as outcomes.

Report two endpoints. For completion use the independently checked success
at the full limit. For efficiency use the call number of the first verified
submission, assigning 41 to all failures including early abandonment.
The paired savings equal the sum of differences in success probabilities
over all 40 prefixes. A higher value is better. This second measure is new
and exploratory on all *earlier* blocks. It measures interaction cost.
A call can include more compiler work in the treatment arm.

For each endpoint compare equally weighted group means with the two-sided
exact grouped sign-flip test in score.py. Report unadjusted p and a 95%
percentile group bootstrap interval. Use a conservative 0.05/5 threshold
for the three earlier Lean tests plus these two endpoints. The 12 original
project checkpoints and programming blocks are descriptive. Report generated
tokens, actual call counts, wall-clock time and per-task wins separately.
Keep the distinction between improvements to an agent-plus-tools system
and evidence of model learning.
