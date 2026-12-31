"""Trusted entry point inside a single disposable compiler sandbox."""
import json
import subprocess
import sys
from pathlib import Path

from emend.languages.lean.verification import STANDARD_AXIOMS


def check_proof(proof):
    """Fresh plain Lean process, independent of the interactive proof verifier."""
    source = Path("Task.lean").read_text()
    if not source.endswith("by sorry\n"):
        raise ValueError("Corrupt fixture")
    # An open namespace can make Classical.choice and an unrelated axiom
    # both print as "choice". Qualify names only after elaborating the proof.
    audit_command = "\nset_option pp.fullNames true\n#print axioms trial\n"
    code = source.removesuffix("by sorry\n") + proof + audit_command
    proc = subprocess.run(["lean", "--stdin", "--json"], input=code,
                          capture_output=True, timeout=55, text=True)
    diagnostics = [json.loads(s) for s in proc.stdout.split("\n") if s]
    messages = [d["data"] for d in diagnostics if d.get("severity") == "information"
                and d.get("pos", {}).get("line") == code.count("\n")]
    if proc.returncode or len(messages) != 1:
        return {"verified": False, "errors": diagnostics[:3], "stderr": proc.stderr[-500:]}
    audit = messages[0]
    prefix = "'trial' depends on axioms: ["
    if audit == "'trial' does not depend on any axioms":
        axioms = []
    elif audit.startswith(prefix) and audit.endswith("]"):
        axioms = [s.strip() for s in audit[len(prefix):-1].split(",")]
    else:
        raise ValueError("Missing Lean axiom audit")
    return {"verified": set(axioms) <= STANDARD_AXIOMS, "axioms": axioms,
            "warnings": [d["data"] for d in diagnostics if d["severity"] == "warning"]}


def grade_proof(proof, *, verify_edit):
    """Charge compiler timeouts to the submitted proof, never resample it."""
    from emend.language_plugins import VerificationError

    try:
        if verify_edit:
            from emend.component_selector import parse_extended_selector
            from emend.transform import verify_component_edit

            selector = parse_extended_selector("Task.lean::trial[proof]")
            if not verify_component_edit(selector, proof).verified:
                return {"verified": False}
        return check_proof(proof)
    except VerificationError as exc:
        if not isinstance(exc.__cause__, subprocess.TimeoutExpired):
            raise
    except subprocess.TimeoutExpired:
        pass
    return {"verified": False, "reason": "Candidate timed out."}


if __name__ == "__main__":
    mode, language, arm, attempts, *extra = sys.argv[1:]
    if language == "lean":
        target = "Task.lean::trial[proof]"
        if mode == "serve":
            from emend.mcp.proof import serve
            serve(target, "/signatures", arm == "emend", int(attempts), inspect="inspect" in extra)
        elif mode == "state":
            from emend.component_selector import parse_extended_selector
            from emend.mcp.proof import opening_state
            print(json.dumps(opening_state(parse_extended_selector(target))))
        elif mode in ("control", "grade"):
            print(json.dumps(grade_proof(sys.stdin.read(), verify_edit=mode == "control")))
    else:
        raise ValueError("unknown language")
