# Source data and adaptations

This directory contains **controller-side** data. Do not mount it into an
agent workspace. References are for positive controls. Hidden examples are
for grading. Public tasks can be in a model's pretraining data.

* [Topology by Example](https://github.com/DRMacIver/topology-by-example/tree/de360b1492ced1ef4763ee28d87023365a06d488/lean/TopologyByExample/Theorems)
  by David R. MacIver, copyright 2026, Apache 2.0. The excerpt from
  `OrderTopologyNotMeagre` is by Deklan Webster, copyright 2026, Apache 2.0.
  `tbe.jsonl` contains 12 original stress-test checkpoints. `practice.jsonl`
  adds 24 training proofs, and `standalone.jsonl` takes a single theorem
  from each of 20 other modules. The family is the module path, start is
  the upstream line and id is the original theorem. We combined imports,
  retained local variables, renamed the target and separated its proof.
  All three use the same 18-module signature index. The last two also
  import the original exercise's Mathlib prerequisites. Their difficulty
  levels approximate proof length, before any model trials.
  The separate [challenge](../challenge/theorems.jsonl) uses the same
  license, attribution, pinned revision and extraction procedure as
  `standalone.jsonl`. We reviewed 42 candidate modules with longer proofs.
  Four did not have the required import block and one failed the proof
  control. We retained all 37 that passed. See the
  [line selections](../challenge/verify.py). The challenge clients are
  original exercises with one independent numeric oracle per SDK change.
* [Lean Workbook](https://huggingface.co/datasets/internlm/Lean-Workbook/tree/2e066e310b2c6d2c27616927ae131f82901c8f1c)
  from InternLM, Apache 2.0. We selected 120 algebra rows
  from the workbook split, renamed each target, changed the import block,
  separated its proof and checked compatibility with our Lean toolchain.
  The original theorem names are retained as ids. Levels use reference
  proof lengths as a rough proxy for difficulty. Two training rows,
  `lean_workbook_982` and `lean_workbook_6412`, differ only in spacing
  in the theorem statement. The locked release keeps both, giving 119
  statements after removing whitespace. They share the algebra family.
  Challenge verification checks the new statements for whitespace-only
  variants of each other and of the four earlier public Lean datasets.
  This check cannot detect all mathematically equivalent formulations.
* [OpenEuroLLM Code RLVR](https://huggingface.co/datasets/openeurollm/oellm-code-rlvr/tree/ef3c674ce28617d14e8b265e6106d1c36d2c8c3c)
  by Birger Moell, copyright 2026, Apache 2.0. See OpenEuroLLM-NOTICE.txt.
  We sampled the training shard only, kept two semantic groups per family
  and difficulty, separated public and withheld I/O cases and preserved
  original ids and Python references. The I/O contract permits independent
  Rust and TypeScript solutions. These are our ports of the exercises.
* [Exercism problem specifications](https://github.com/exercism/problem-specifications/tree/b16732a05e6796c6873c302e6df2a56d5fab140c/exercises)
  carry the MIT license in Exercism-LICENSE.txt. The canonical tests are
  public exercise data. We adapt 73 integer cases from eight exercises
  to a common function interface. Cases retain their UUIDs. Booleans
  become 0 or 1. Additional tests and task descriptions are local.
* [ByteDance Seed Multi-SWE-RL](https://huggingface.co/datasets/ByteDance-Seed/Multi-SWE-RL/tree/9777648932daa214ba18c70c81e85821b5836f32/data_20240601_20250331)
  provides the issue identities and motivating behaviors for `multiswe.yaml`.
  The [dataset notice](https://huggingface.co/datasets/ByteDance-Seed/Multi-SWE-RL#license)
  specifies CC0 for ByteDance's rights and preserves the licenses of
  upstream projects. Each key records the original organization, repository
  and pull request number. Each digest identifies the exact training row.
  These twelve single-function reproductions have locally written prompts,
  code and test vectors. No repository files, upstream patches, test suites
  or container images are bundled. Results apply to the narrower behaviors
  specified in each prompt. They cannot be compared with repository scores.
* The signatures directory contains Lean-generated metadata from the above
  Topology by Example revision and
  [Mathlib](https://github.com/leanprover-community/mathlib4/tree/d747d5237e0ed5c590edf2e8a9bf17702373c0a4)
  (Mathlib contributors, Apache 2.0). Only public theorem names, types
  and derived retrieval features are included. No proof terms.

The Apache 2.0 license is included in Apache-2.0.txt. The source URLs and
licenses apply to their respective upstream data. The environment and
the choice of subsets are local to this experiment.
