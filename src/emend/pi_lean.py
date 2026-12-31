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
from emend.pi import agent_args, check_model, run_agent
from emend.pi_sandbox import compiler_box, python_command, read_staged
from emend.project_config import LAKEFILES


# Preserve the module path from the Lake package without exposing the checkout.
MATHLIB_MOUNT = "/mathlib/Mathlib"


PROOF_PROMPT = r"""Start with goals and work backwards from the conclusion.
Look up one theorem at a time with one or two fragments, e.g. lookup(query="IsCompact image").
Check exact names together with signatures(names=["IsCompact.image"]) when available.
Submit the whole term after := with prove. For tactics include by, e.g. prove(proof="by\n  exact h").
If an error repeats, check the definitions and implicit arguments before retrying.
Use ordinary proof terms only. No sorry, admit, native_decide, commands, IO or new axioms."""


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

    def extract(self, source: bytes) -> str | None:
        """Accept changes to the proof only, including whitespace at its boundaries."""
        head = self.original[:self.start].rstrip()
        tail = self.original[self.end:].lstrip()
        source = source.rstrip() if not tail else source
        if not source.startswith(head) or not source.endswith(tail) or len(source) < len(head) + len(tail):
            return None
        return source[len(head):len(source) - len(tail)].decode().strip()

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


def mathlib_sources(search: list[Path]) -> Path | None:
    """Match sources to the first compiled Mathlib in Lean's search path."""
    for lib in search:
        if not (lib / "Mathlib").is_dir():
            continue
        if lib.parts[-4:] != (".lake", "build", "lib", "lean"):
            return None
        source = lib.parents[3] / "Mathlib"
        return source if source.is_dir() and not source.is_symlink() else None
    return None


def _checked(cmd, data: bytes) -> bytes:
    result = subprocess.run(cmd, input=data, capture_output=True, timeout=180)
    if result.returncode:
        message = (result.stderr or result.stdout).decode(errors="replace")[-1200:]
        raise ValueError(f"Lean sandbox exited {result.returncode}. {message}")
    return result.stdout


def solve(args, task: str, prompt: str | None):
    """Stage a masked theorem. Verify only the final proof on a fresh snapshot."""
    from emend.pi_workspace import check_menu, project_server, workspace

    project = args.project.resolve(strict=True)
    target = Target.read(project, args.proof)
    tool = Path(__file__).parent / "languages/lean/Premises.lean"
    system = (prompt or PROOF_PROMPT) + (
        f"\nEdit only the target proof in {target.relative}. A successful prove call saves it. "
        f"Use up to {args.max_calls} tools, including up to {args.attempts} calls to prove. "
        "The final file will be verified independently.")
    lean = toolchain(project)
    sources = mathlib_sources(lean[1])
    mounts = []
    if sources and sources != project / "Mathlib" and not target.path.is_relative_to(sources):
        mounts.append((sources, MATHLIB_MOUNT))
        system += (" Mathlib sources are read-only under /mathlib (e.g. Mathlib.Topology.Basic"
                   f" is {MATHLIB_MOUNT}/Topology/Basic.lean). Use search for definitions, rg for text"
                   " and signatures to check exact names against the imports.")
    flags = agent_args(args.model, args.thinking, system, task + "\n\n" + target.statement + " by sorry")
    with tempfile.TemporaryDirectory(prefix="emend-proof-") as tmp:
        folder = Path(tmp) / "work"
        source = target.stage(folder)
        index = Path(tmp) / "catalog"
        index.write_bytes(_checked([*compiler_box(folder, lean=lean), "--", "lean", "--run", str(tool),
                                    "--stdin"], target.masked))
        server = project_server(compiler_box(folder, lean=lean, writable=True, mounts=mounts),
                                target=target.selector, catalog=index, attempts=args.attempts)
        native = compiler_box(folder, lean=lean, writable=True, emend=False, mounts=mounts)
        with workspace(native, server, condition="lean",
                       max_calls=args.max_calls, max_output=args.max_output) as prefix:
            result = run_agent([*prefix, *flags], timeout=args.timeout,
                               max_calls=args.max_calls, max_output=args.max_output)
        result.update(verified=False, applied=False)
        check_model(result, args.model)
        if result["status"] != "ok":
            return result
        check_menu(result, "lean")
        proof = target.extract(read_staged(source, target.masked))
        if not proof or proof == "by sorry":
            result.update(status="unsolved", error="No proof or changes outside the selected proof.")
            return result
        fresh = Path(tmp) / "verify"
        target.stage(fresh)
        worker = [*python_command(), "-m", "emend.pi_lean", target.selector, "verify"]
        replay = _checked([*compiler_box(fresh, lean=lean), "--", *worker], proof.encode())
        if not replay:
            result.update(status="unsolved", error="Lean rejected the final proof.")
            return result
        if replay != target.splice(proof):
            raise ValueError("Replayed proof did not produce the expected source")
        result.update(proof=proof, verified=True)
        if args.apply and replay != target.original:
            target.publish(proof)
            result["applied"] = True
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
            return
        sys.stdout.buffer.write(target.splice(proof))


if __name__ == "__main__":
    _worker()
