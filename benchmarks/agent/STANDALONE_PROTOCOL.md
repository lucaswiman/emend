# Independent theorem replication

This is a descriptive check for generalization beyond the constructed
exercise books. The original checkpoint block used 12 unaided statements
from nine source modules. Keep those results as they were. After looking
at that block we added search over transitive imports and tried the prompt
and interface on eight **training** tasks, four per iteration.

## Selection

Take all 20 statements in the pinned standalone dataset. These are the first
selected theorems in 20 other source modules. Each has a relatively short
reference proof, an independently compilable statement, Mathlib-only
prerequisites and no dependency on an earlier theorem from that file. The
modules were selected for these properties, before any model outcomes.
The 24 upstream training examples, 12 earlier checkpoints and these 20
have disjoint source modules. Topics and some prerequisites still overlap.
Keep the entire sample regardless of how the baselines perform.

Supply the same anonymous theorem, section variables and imports to each
arm. Hide all documentation, target names, project sources, previous
attempts, compiled Topology by Example modules and the reference proof.
Both agents have the 1,366-signature checkpoint index, exact name checks
and proof verification. Emend adds goals, premise suggestions, and a search
over all transitive imports through the existing lookup tool. This last
search indexes the constants in theorem types only. The first search
includes the cost of building this in-memory index.

## Measurement

Use gpt-6-luna with low thinking, seed 341 and three slots. Use the same
long limits as the transfer block. One fresh session per arm per theorem.
Count unsuccessful stops and budget exhaustion. Keep any provider failures,
rerun both arms of affected pairs and score each task just once.
Use the original statement and fresh Lean axiom audit for proof acceptance.
Compare complete proofs, discordant pairs, interactions, generated tokens
and elapsed time. Count search use. Report the no-model controls `exact?`
and `grind` separately. These tasks vary considerably in subject and
difficulty. Do not pool with the previous checkpoint results, fit a new
threshold to this sample, or infer that the model acquired a skill.
