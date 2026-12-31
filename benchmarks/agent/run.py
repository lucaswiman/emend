"""Run one predeclared block of paired, independent Pi episodes."""
import argparse
import concurrent.futures
import hashlib
import json
from pathlib import Path
import random
import subprocess
import tempfile
from datetime import datetime, timezone

from emend.file_context import with_source
from emend.pi import agent_args, run_agent
from emend.pi_lean import proof_instructions
from emend.pi_sandbox import connection, python_command
from .curriculum import SPLITS, index_for, release, select
from .isolate import offline, read_sources, runtime, write_sources
from .programs import SUFFIX


DIR = Path(__file__).resolve().parent
SHORT = {"timeout": 165, "max_output": 3000, "max_calls": 9, "attempts": 4}
LONG = {"timeout": 900, "max_output": 12000, "max_calls": 40, "attempts": 16}
BASE = """You are the coding agent in a fresh private workspace. Work through the available tools.
You have {max_calls} tool calls total. Submit your solution with the tools, not in chat.
Read errors and correct failed submissions. When done, stop immediately with one sentence."""
LEAN = """Replace just the proof. You have {attempts} proof submissions. Use only ordinary Lean proofs.
No sorry, admit, native_decide, commands, declarations, external IO or new axioms.
Find public signatures with the available search tools. Prefer goal-based retrieval if available.
Use intermediate facts as local instances with have : Class X := lemmaName.
Do not pass implicit {{arguments}} positionally. Use (X := X) if needed.
Use prove with the entire proof beginning with by. Stop on VERIFIED."""
ROUTES = """
Start with goals if available. Otherwise look up fragments of the desired conclusion
and work backwards, checking each missing hypothesis. Prefer a short chain of existing
theorems to unfolding definitions. Use each step in order. Write have, not haveI or letI.
For a negation use intro, then derive a contradiction with the negative hypothesis.
If a search misses, try one short fragment of a different name."""
TRANSFERS = """
For a map, derive the property on its original space, use the transfer theorem with the
explicit map hypotheses in order, then derive the consequences on the other space.
For paired goals establish the common facts once and finish with exact ⟨..., ...⟩.
For a negative goal introduce the missing instance, derive the forbidden conclusion, then
apply the negative hypothesis. Check both the type and direction of each map."""
# Keep the read-first prompts for validation of the original studies.
READ_FIRST = """Use read to inspect your file. For repeated calls, if rewrite is available, try it FIRST.
It works for Python, Rust and TypeScript. One rewrite changes every occurrence.
Example: pattern="old($A, $B)", replacement="new(($A) + 1, $B)". Nested arguments work.
Otherwise edit literal text or write the full file. Parenthesize compound expressions.
Edits run two public checks automatically.
Check that your solution also covers edge cases. Keep all function signatures unchanged."""
PROOF = """Replace just the Lean proof. Up to {attempts} submissions.
Use goals if available. Use lookup for fragments of names or types. It covers a subset of Mathlib.
Use signatures for exact names outside that index. Translate the goal into smaller claims.
For a witness construct it with refine and solve each obligation. Use the compiler's local
context and errors to repair your proof. When stuck try a genuinely different strategy.
No sorry, admit, native_decide, commands, declarations, IO or extra axioms.
Use prove with your entire proof beginning with by. Stop on VERIFIED."""
READ_STDIO = """Use read to inspect the starter and write to submit the whole program.
No third-party libraries or external state. Follow the input and output formats exactly.
Edits run the two public tests. Think through edge cases before you finish."""
INLINE_CODE = """The editable source is below. For repeated calls try rewrite first if available.
Preserve arguments and signatures. Parenthesize a capture if applying a new operator to it.
Otherwise use edit for exact text or write for the full file. Edits run two public checks.
Check edge cases before finishing."""
INLINE_STDIO = """Use write to submit the complete program. The starter is below.
Follow the I/O format exactly. No external state or third-party libraries.
Edits run two public tests. Consider edge cases before finishing."""
CODE = """Start with an edit. The full file is below. Use read only after a change.
For repeated calls use rewrite if available. Keep arguments verbatim and parenthesize
captures under a new operator. Otherwise edit unique text or write the whole file.
Keep signatures unchanged. Edits run two public tests. Consider edge cases."""
STDIO = """Submit the entire program with write. Follow the I/O format exactly.
Use only the standard library. Check edge cases. If either public test fails, send
the full corrected program with write."""
# Retained to verify the two training archives that used the short prompt.
BRIEF = """Try a short direct proof first if clear. For missing context use goals if available.
Use lookup for 1–3 name fragments and signatures for exact names.
Repair the first error. If stuck, switch tactics or prove a smaller fact.
Use ordinary Lean. No sorry, admit, native_decide, commands, IO or new axioms.
Use prove with the entire proof starting with by. Stop on VERIFIED.
You have {max_calls} tool calls including up to {attempts} proof submissions."""
REWRITE_GUIDE = """For repeated calls, use one rewrite first if available. Match all sites together.
Name captures by role, e.g. cost($PRICE, $QUANTITY). Derive each new argument
from the old roles in order. Check units and a boundary example. Preserve arguments
verbatim and parenthesize captures under new operators. If a rewrite fails a check,
undo it before retrying with a corrected rule on the original calls."""
REPAIR = REWRITE_GUIDE + """
The full source is below. Use read only after a change. For local changes edit
unique text or write the file. Keep signatures. Fix failing public tests before stopping."""
# Preserve the exact prompts of the three completion pilots for export.
GUIDED = """Fill just the selected Lean proof. If a direct proof is apparent, try it now.
Otherwise use goals if available. Read definitions and work backward from the target.
Use signatures to check several exact names at once. Use lookup for two concepts
together, e.g. "IsCompact image". Check the hypotheses before applying a lemma.
Build a partial proof with refine and ?_ to see what remains. Keep the steps that
worked. Use have for intermediate facts. Repair the first error. If stuck, change
strategy instead of guessing new spellings. Try simp_all or grind on small goals.
For polynomial goals try ring, or nlinarith with sign facts such as sq_nonneg x.
Use ordinary proofs only. No sorry, admit, native_decide, commands, IO or new axioms."""
PREDICATE = """Fill just the selected Lean proof. Try a short direct proof if clear.
Before a long proof check for contradictory hypotheses, coercions and the
inferred types of division and exponents. Try simp_all or grind on small goals.
Use goals if available. Work backward from the target through definitions.
Use lookup for two concepts together. Check several names at once with
signatures. Match the direction and hypotheses before applying a lemma.
Use refine with ?_ for partial progress and have for intermediate facts.
Keep working steps. Repair the first error. If stuck, change strategy.
For polynomial goals try ring or nlinarith with sign facts such as sq_nonneg x.
Use ordinary proofs only. No sorry, admit, native_decide, commands, IO or new axioms."""
PRESENTATION = "repair"


def sha(data):
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def worker(folder, task, arm, mode, index, budget):
    cmd = offline(folder, task.language, writable=mode == "serve" and task.language != "lean",
                  mathlib_only=task.mathlib_only)
    script = "worker.py" if task.language == "lean" else "program_worker.py"
    cmd.extend(["--ro-bind", str(DIR / script), "/worker.py"])
    if task.language == "lean":
        cmd.extend(["--ro-bind", str(index), "/signatures"])
    elif mode == "serve":
        cmd.extend(["--ro-bind", str(DIR / "file_actions.py"), "/policy/file_actions.py"])
    extra = [str(budget["attempts"])] if task.language == "lean" else []
    if task.mathlib_only:
        extra.append("inspect")
    return [*cmd, "--", "prlimit", "--cpu=125", "--fsize=67108864", "--", *python_command(),
            "/worker.py", mode, task.language, arm, *extra]


def grading_input(task, files, proof):
    if task.language == "lean":
        return proof
    if files["public.json"] != task.files["public.json"]:
        raise ValueError("Agent modified public fixtures")
    data = json.loads(task.tests)
    keys = ("cases", "endpoint", "prelude", "functions", "fixed", "kind", "count")
    return json.dumps({k: data[k] for k in keys if k in data})


def grade(task, arm, files, proof, index, budget=LONG, *, verify_edit=False):
    # The independent grader never sees the agent's writable filesystem.
    with tempfile.TemporaryDirectory(prefix="emend-grade-") as tmp:
        workspace = Path(tmp) / "grade"
        write_sources(workspace, files)
        if task.language == "lean" and not proof:
            return {"verified": False, "reason": "no accepted proof"}
        mode = "control" if verify_edit else "grade"
        response = subprocess.run(worker(workspace, task, arm, mode, index, budget),
                                  input=grading_input(task, files, proof), text=True,
                                  capture_output=True, timeout=130 if verify_edit else 75)
        if response.returncode:
            raise RuntimeError(f"grader error: {response.stderr[-1000:]}")
        return json.loads(response.stdout)


def task_prompt(task, arm):
    if task.language == "lean":
        return task.prompt
    target = json.loads(task.files["public.json"])["file"]
    return with_source(task.prompt, Path(target), task.files[target], assist=arm == "emend")


def system(task, budget, *, presentation=PRESENTATION, gym=False):
    ending = ("A verified proof ends the episode. Calling finish early scores zero."
              if task.language == "lean" else "Call finish when ready to grade your file.")
    if presentation == "brief":
        if task.mathlib_only:
            return BRIEF.format(**budget) + ("\n" + ending if gym else "")
        presentation = "direct"
    if presentation in {"guided", "predicate"}:
        if task.mathlib_only:
            guide = GUIDED if presentation == "guided" else PREDICATE
            prompt = proof_instructions(budget["max_calls"], budget["attempts"], guide)
            return prompt + ("\n" + ending if gym else "")
        presentation = "repair"
    base = BASE
    if gym:
        base = "You have {max_calls} tool calls. Read feedback and correct failed submissions. " + ending
    versions = {"read": (READ_FIRST, READ_STDIO), "inline": (INLINE_CODE, INLINE_STDIO),
                "direct": (CODE, STDIO), "repair": (REPAIR, STDIO)}
    if presentation not in versions:
        raise ValueError(f"Unknown prompt presentation: {presentation}")
    if task.language != "lean":
        code, stdio = versions[presentation]
        language = stdio if json.loads(task.files["public.json"]).get("kind") == "stdio" else code
        return (base + "\n" + language).format(**budget)
    language = LEAN
    if task.suite in ("routes", "transfers"):
        language += ROUTES
    if task.suite == "transfers":
        language += TRANSFERS
    if task.mathlib_only:
        language = PROOF
        if task.suite in {"practice", "standalone"}:
            language += """
If a direct proof is apparent, try it now. Otherwise inspect goals if available.
Use lookup for two short fragments together, e.g. "IsCompact image".
Search by names of mathematical concepts. If a name is unknown, look it up
before guessing a new spelling. When stuck prove a smaller intermediate fact."""
    return (base + "\n" + language).format(**budget)


def episode(task, arm, out, index, model, thinking, budget):
    from emend.mcp.proof import accepted_proof

    trial = out / f"{task.name}-{arm}"
    trial.mkdir(mode=0o700)
    prompt = system(task, budget)
    request = task_prompt(task, arm)
    result: dict = {
        "task": task.name, "arm": arm, "family": task.family, "split": task.split,
        "language": task.language, "budget": budget, "model": model, "thinking": thinking,
        "started": datetime.now(timezone.utc).isoformat(), "start": sha(task.files),
        "system": prompt, "presentation": PRESENTATION,
        "task_hash": sha([task.prompt, task.tests]), "prompt_hash": sha(request),
        "status": "error", "verified": False,
    }
    try:
        with tempfile.TemporaryDirectory(prefix="emend-trial-") as tmp:
            workspace = Path(tmp) / "trial"
            write_sources(workspace, task.files)
            flags = agent_args(model, thinking, prompt, request, "--tools", "mcp__emend__*")
            server = worker(workspace, task, arm, "serve", index, budget)
            with connection(server, proof=task.language == "lean") as prefix:
                limits = {k: budget[k] for k in ("timeout", "max_output", "max_calls")}
                result.update(run_agent([*prefix, *flags], **limits))
            files = read_sources(workspace, task.files)
            if result.get("model") != model:
                raise ValueError(f"Unexpected model: {result.get('model')}")
            if result["status"] != "error":
                proof = accepted_proof(result["calls"])
                if task.language == "lean":
                    result["proof"] = proof
                    result["first_success"] = next(
                        (j for j, call in enumerate(result["calls"], 1) if accepted_proof([call])), None)
                    if files != task.files:
                        raise ValueError("Source changed during proof search")
                else:
                    result["files"] = files
                if task.language != "lean" and result["status"] != "ok":
                    result.update(verified=False, reason="Session ended at a budget limit")
                else:
                    result.update(grade(task, arm, files, proof, index, budget))
            result["end"] = sha(files)
    except Exception as error:
        result.update(status="error", error=str(error), verified=False)
    with (trial / "result.json").open("x") as dest:
        json.dump(result, dest, ensure_ascii=False, indent=2)
    print(task.name, arm, result["status"], result["verified"], len(result.get("calls", [])),
          result.get("output"), result.get("seconds"), result.get("error", "")[:240], flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--split", default="dev", choices=SPLITS)
    parser.add_argument("--language", default="lean", choices=["lean", *SUFFIX])
    parser.add_argument("--suite", help="Required for train. Defaults to editing for code, "
                        "standalone for challenge proofs and topology for other Lean tasks.")
    parser.add_argument("--level", type=int)
    length = parser.add_mutually_exclusive_group()
    length.add_argument("--long", dest="short", action="store_false", help="40 calls, 16 proofs, 12k tokens, 15 min (default)")
    length.add_argument("--short", action="store_true", help="Original pilot limits of 9 calls and 4 proofs")
    parser.set_defaults(short=False)
    parser.add_argument("--tasks", nargs="+")
    parser.add_argument("--index", type=Path)
    parser.add_argument("--model", default="gpt-6-luna")
    parser.add_argument("--thinking", default="low")
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--seed", type=int, default=301)
    parser.add_argument("--arms", nargs="+", default=["raw", "emend"], choices=["raw", "emend"])
    args = parser.parse_args()
    budget = SHORT if args.short else LONG
    if args.split == "train" and not args.suite:
        parser.error("Choose one training suite with --suite")
    lean_suite = "standalone" if args.split == "challenge" else "topology"
    suite = args.suite or (lean_suite if args.language == "lean" else "editing")
    try:
        tasks = select(split=args.split, language=args.language, suite=suite, level=args.level)
    except ValueError as error:
        parser.error(str(error))
    selected = [t for t in tasks if not args.tasks or t.name in args.tasks]
    if not selected or (args.tasks and len(selected) != len(args.tasks)):
        parser.error("No matching task or invalid split")
    if args.language != "lean" and args.index:
        parser.error("Only Lean uses a signature index")
    index = args.index.resolve() if args.index else index_for(selected[0])
    if index and not index.is_file():
        parser.error(f"No such signature index: {index}")
    if len(set(args.arms)) != len(args.arms) or args.jobs < 1:
        parser.error("Provide distinct arms and a positive number of jobs")
    rng = random.Random(args.seed)
    rng.shuffle(selected)
    schedule = [(task, arm) for task in selected for arm in rng.sample(args.arms, len(args.arms))]
    manifest = {"schedule": [(t.name, a) for t, a in schedule],
                "seed": args.seed, "model": args.model, "budget": budget,
                "thinking": args.thinking, "jobs": args.jobs,
                "release": release(args.split), "runtime": runtime(selected[0]), "suite": suite,
                "index_sha256": hashlib.sha256(index.read_bytes()).hexdigest() if index else None}
    args.out.mkdir(parents=True, exist_ok=False, mode=0o700)
    (args.out / "manifest.json").write_text(json.dumps(manifest, indent=2))
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        fs = [pool.submit(episode, t, a, args.out, index, args.model, args.thinking, budget)
              for t, a in schedule]
    return int(any(f.result()["status"] == "error" for f in fs))


if __name__ == "__main__":
    raise SystemExit(main())
