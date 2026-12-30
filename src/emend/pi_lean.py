"""Ask Pi to fill exactly one Lean proof in a private compiler workspace."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from emend import emend_core
from emend.component_selector import parse_extended_selector
from emend.edit_session import encode_like, publish_verified_source
from emend.pi import agent_args, run_agent
from emend.pi_sandbox import compiler_box, connection, python_command
from emend.project_config import LAKEFILES


PROOF_PROMPT = """Fill just the selected Lean proof. Try a short direct proof if clear.
Before a long proof check for contradictory hypotheses, coercions and the
inferred types of division and exponents. Try simp_all or grind on small goals.
Use goals if available. Work backward from the target through definitions.
Use lookup for two concepts together. Check several names at once with
signatures. Match the direction and hypotheses before applying a lemma.
Use refine with ?_ for partial progress and have for intermediate facts.
Keep working steps. Repair the first error. If stuck, change strategy.
For polynomial goals try ring or nlinarith with sign facts such as sq_nonneg x.
Use ordinary proofs only. No sorry, admit, native_decide, commands, IO or new axioms."""


def proof_instructions(max_calls: int, attempts: int, prompt: str | None = None) -> str:
    calls = "call" if max_calls == 1 else "calls"
    proofs = "submission" if attempts == 1 else "submissions"
    return (prompt or PROOF_PROMPT) + (
        "\nUse prove with the entire proof beginning with by. Stop on VERIFIED. "
        f"Budget is {max_calls} tool {calls} including up to {attempts} {proofs}.")


@dataclass(frozen=True)
class Target:
    """A single snapshot covering both the user-visible goal and publication."""
    path: Path
    relative: Path
    selector: str
    original: bytes
    statement: str
    start: int
    end: int

    @classmethod
    def read(cls, project: Path, selector: str) -> Target:
        root = project.resolve()
        sel = parse_extended_selector(selector)
        if (sel.language != "lean" or sel.component != "proof" or not sel.symbol_path
                or sel.accessor is not None or sel.has_wildcards() or sel.has_file_glob()
                or sel.pseudo_class or sel.type_filter or sel.line_start is not None):
            raise ValueError("Use one exact file.lean::Namespace.theorem[proof] selector")
        path = (root / sel.file_path).resolve()
        relative = path.relative_to(root)
        original = path.read_bytes()
        text = original.decode()
        start, end = emend_core.require_component_range(text, sel, sel.extension)
        for item in emend_core.declaration_ranges(text, "proof", "lean"):
            if item["component"] == (start, end):
                statement = original[item["declaration"][0]:start].decode().strip()
                return cls(path, relative, str(relative) + "::" + selector.partition("::")[2],
                           original, statement, start, end)
        raise ValueError("Cannot locate the declaration for this proof")

    @property
    def masked(self) -> bytes:
        return self.splice("by sorry")

    def splice(self, proof: str) -> bytes:
        return self.original[:self.start] + encode_like(self.original, proof) + self.original[self.end:]

    def publish(self, proof: str):
        publish_verified_source(self.path, self.original, self.splice(proof))

    def stage(self, folder: Path) -> Path:
        source = folder / self.relative
        source.parent.mkdir(parents=True, mode=0o700)
        # Anchor Lean's module name at the project root. The compiler binary
        # and search path have already been resolved, no Lake build is needed.
        (folder / "lean-toolchain").touch()
        source.write_bytes(self.masked)
        return source


def toolchain(project: Path):
    """Resolve the trusted project's toolchain on the host, before generating code."""
    cmd = ["lake", "env"] if any((project / p).exists() for p in LAKEFILES) else []
    script = (
        "import json, os, subprocess; "
        "prefix = subprocess.check_output(['lean', '--print-prefix'], text=True).strip(); "
        "print(json.dumps([prefix, os.environ.get('LEAN_PATH', '')]))"
    )
    raw = subprocess.check_output([*cmd, sys.executable, "-I", "-c", script],
                                  cwd=project, timeout=90, text=True)
    prefix, search = json.loads(raw.splitlines()[-1])
    binary = (Path(prefix) / "bin/lean").resolve(strict=True)
    import os
    libs = [(project / part).resolve() for part in search.split(os.pathsep) if part]
    if any(project.is_relative_to(lib) for lib in libs):
        raise ValueError("Use compiled Lean library paths in LEAN_PATH, excluding the checkout itself")
    return binary, libs


def _checked(cmd, data: bytes) -> bytes:
    result = subprocess.run(cmd, input=data, capture_output=True, timeout=180)
    if result.returncode:
        message = (result.stderr or result.stdout).decode(errors="replace")[-1200:]
        raise ValueError(f"Lean sandbox exited {result.returncode}. {message}")
    return result.stdout


def solve(args, task: str, prompt: str | None):
    """Give Pi a socket only. Replay the accepted proposal on a fresh snapshot."""
    from emend.mcp.proof import accepted_proof

    project = args.project.resolve(strict=True)
    target = Target.read(project, args.proof)
    tool = Path(__file__).parent / "languages/lean/Premises.lean"
    system = proof_instructions(args.max_calls, args.attempts, prompt)
    flags = agent_args(args.model, args.thinking, system, task + "\n\n" + target.statement + " by sorry")
    with tempfile.TemporaryDirectory(prefix="emend-proof-") as tmp:
        folder = Path(tmp) / "work"
        source = target.stage(folder)
        box = compiler_box(folder, lean=toolchain(project))
        catalog = _checked([*box, "--", "lean", "--run", str(tool), "--stdin"], target.masked)
        index = Path(tmp) / "catalog"
        index.write_bytes(catalog)
        worker = [*python_command(), "-m", "emend.pi_lean", target.selector]
        with connection([*box, "--ro-bind", str(index), "/catalog", "--", *worker,
                         "serve", str(args.attempts)], proof=True) as prefix:
            result = run_agent([*prefix, *flags], timeout=args.timeout,
                               max_calls=args.max_calls, max_output=args.max_output)
        result.update(verified=False, applied=False)
        proof = accepted_proof(result["calls"])
        if result["status"] == "ok" and proof and result.get("model") == args.model:
            source.write_bytes(target.original)
            replay = _checked([*box, "--", *worker, "verify"], proof.encode())
            if replay != target.splice(proof):
                raise ValueError("Replayed proof did not produce the expected source")
            result.update(proof=proof, verified=True)
            if args.apply and replay != target.original:
                target.publish(proof)
                result["applied"] = True
        elif result["status"] == "ok":
            result.update(status="unsolved", error="No verified proof was submitted.")
        return result


def _worker():
    from emend.mcp.proof import STANDARD_AXIOMS, serve
    from emend.transform import verify_component_edit

    selector, mode, *rest = sys.argv[1:]
    if mode == "serve":
        serve(selector, "/catalog", True, int(rest[0]), inspect=True)
    elif mode == "verify":
        target = Target.read(Path.cwd(), selector)
        proof = sys.stdin.buffer.read().decode()
        report = verify_component_edit(parse_extended_selector(selector), proof)
        if not report.verified or set(report.details["axioms"]) - STANDARD_AXIOMS:
            raise ValueError("The proposed proof did not pass re-verification")
        sys.stdout.buffer.write(target.splice(proof))


if __name__ == "__main__":
    _worker()
