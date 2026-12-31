# Lean pilot protocol

Recorded before running the 30 workbook problems with Luna. The three other
tasks in tasks.py were used for prompt and retrieval development. Repeats of those
pilots are development data only.

## Question

Can a small agent formalize short implications in Topology by Example more
often within a small number of interactions if it can look up lemmas by
compiler goal? Both arms see the same task, informal argument, system prompt,
model, thinking level, proof checker and substring lookup over the same public
theorem signatures. Raw gets compiler messages. Emend additionally offers
goal-directed lookup and gives structured proof states and suggestions after
failed attempts. It does not generate proof scripts or run an automatic solver.

## Design

- Use `de360b1492ced1ef4763ee28d87023365a06d488` of Topology by Example, its
  prebuilt libraries, Lean 4.37.0-rc1, and the 12 modules in tasks.py.
  Only 274 public theorem types go into the index. No proof terms are indexed.
- Use all 30 new statements in Topology.lean, grouped by the 15 prefixes before
  the underscore. Control proofs must pass both the workbook and individual
  isolated checks. No claim that these implications are new to mathematics.
- One paired trial per task, seeded order 301, three concurrent slots, fresh
  Pi process, no saved session, no project configuration, new MCP process,
  new temporary project and private socket for each arm. No previous attempts
  or answer files are mounted. Compiler libraries are shared read-only.
  Repeated prompts may benefit from provider prefix caching.
- Use openai-codex/gpt-6-luna at low thinking, 165 s, 9 tool calls, 4 proposed
  proofs, 3000 generated tokens checked at message boundaries. The overrun
  response may be billed. A session can correct errors within this budget.
  Do not select a best run. Timeouts and exhausted budgets are outcomes.
  Disclose infrastructure failures separately, replacing only broken pairs
  with both arms on fresh sessions if required. Never silently drop pairs.
- The primary endpoint is an independently verified proof in the first **four
  tool calls** of the nine-call protocol. This measures early success with
  room for two lookups, a proposal and a correction. The secondary endpoint
  is success at the full budget. Also report prefix curves, tokens and
  wall time. This is not a separate four-call prompt.
- Check the submitted term with emend's exact component verifier, then compile
  the original statement plus only that term using standalone Lean in another
  offline sandbox. Check `#print axioms` on the target against propext,
  Classical.choice and Quot.sound. Report warnings separately.
- Use paired differences and a two-sided exact whole-family label swap test,
  with a 95% percentile interval from 10,000 family bootstrap draws.
  Report exact McNemar as the task-level sensitivity analysis. Use 0.05
  for the primary endpoint. The secondary measures are descriptive.
  This fixed set is a sample of related implication proofs in one project.
  It cannot establish generalization to other projects or smaller checkpoints.

## Long-session follow-up

Specified after the short block and before starting the follow-up. The nine-call
results were 28/30 in each arm. Repeat **all** 30 pairs with seed 304, three
slots, up to 40 tool calls, 16 proof submissions, 12,000 generated tokens at
message boundaries and 900 seconds. Use the identical catalog, model, tools and
prompts, with just the call and submission numbers updated. The endpoint for
this follow-up is verified success at the **full** budget. Report early
success curves and voluntary stops separately. Score this independently,
without pooling attempts or choosing the better result for a task.
