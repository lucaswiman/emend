# Programming protocol

Frozen after development on dev_order and dev_empty. No scored tasks were used
to choose how to present the tools.

## Design

Use the 16 test specifications from programs.py in each of Python, Rust and
TypeScript. Pair the original single-file text editor against the same editor
plus emend. The 12 SDK migrations vary the API contract and require changing
12 nested calls in place. Four small algorithm repairs test where the extra
interface could be distracting. These are related, generated exercises. The
three translations are repeated measurements and the migrations share one
client shape. They do not give us 48 independent projects.

Both arms can read, edit literal text (including all occurrences), replace the
file, undo and check their work. Both get the same system prompt and automatic
public checks. Emend adds repeated-call patterns on read, structural matches
and rewrite. The editor can only touch the one source file. The task, public
tests and a compiler are in a new disposable offline namespace per session.
Hidden expected outputs and the oracle stay out of the interactive workspace.

Use one fresh pair per task and language. Same isolation, randomized schedule
and long budget as the Lean follow-up with three slots and seed 307. Each Pi
agent uses openai-codex/gpt-6-luna at low thinking and gets up to 40 tool
calls, 12,000 output tokens checked at message boundaries, 900 seconds.
No best-of selection. If there is an infrastructure failure retain and report
it, and if needed rerun both arms together as a separate replacement pair.

## Endpoints

Primary outcome is completion within budget plus successful structural checks
and exact outputs for the independent grader. Two cases are public. The grader
checks all 13 migration or 11 repair inputs. It fixes signatures and surrounding
code and requires all 12 direct SDK calls. It checks examples, not equivalence
on every possible input. Before scoring, run the controls that accept reference
solutions, reject unchanged starters and verify the original SDK behavior.

Report correctness, median generated tokens, tool counts, structural tool use
and wall time by language and task category. Also compare paired output token
use when both pass. These are descriptive transfer checks for the Lean
experiment. Do not pool languages to count more independent successes.
