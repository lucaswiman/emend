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
        elif mode == "control":
            from emend.component_selector import parse_extended_selector
            from emend.transform import verify_component_edit
            proof = sys.stdin.read()
            report = verify_component_edit(parse_extended_selector(target), proof)
            print(json.dumps(check_proof(proof) if report.verified else {"verified": False}))
        elif mode == "grade":
            print(json.dumps(check_proof(sys.stdin.read())))
    else:
        raise ValueError("unknown language")
