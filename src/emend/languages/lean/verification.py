"""On-demand verification using the project's Lean frontend and environment."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
from typing import Literal

import msgspec

from emend.project_config import LAKEFILES, PROJECT_MARKERS, find_project_root
from emend.language_plugins import EditCandidate, VerificationError, VerificationResult


class _Focus(msgspec.Struct):
    target: list[str]
    context: list[str]
    definitions: list[str]


class _Goal(msgspec.Struct):
    goal: str
    locals: list[tuple[str, str, str | None]]
    case: str | None
    conjuncts: tuple[str, str] | None = None
    focus: _Focus | None = None


class _State(msgspec.Struct):
    phase: Literal["initial", "before", "after"]
    line: int
    column: int
    goals: list[_Goal]


class _Report(msgspec.Struct):
    emendVerification: Literal[1]
    version: str
    status: Literal["checked", "rejected", "notFound", "noRange", "importFailed"]
    proof_state: _State | None = None
    theorem: str = ""
    axioms: list[str] | None = None
    nameEnd: int = 0
    end: int = 0


class _Position(msgspec.Struct):
    line: int
    column: int


class _Diagnostic(msgspec.Struct):
    severity: Literal["error", "warning"]
    data: str
    pos: _Position
    endPos: _Position | None = None
    kind: str | None = None


def _proof_state(state: _State) -> dict:
    """Retain Lean's local declaration order, including shadowed binders."""
    if not state.goals or state.line < 1 or state.column < 0:
        raise VerificationError("Invalid Lean proof state")
    goals = []
    for g in state.goals:
        hyps = {name: typ for name, typ, _ in g.locals}
        if len(hyps) != len(g.locals) or not g.goal:
            raise VerificationError("Invalid Lean goal or duplicate hypothesis")
        goal: dict = {"hypotheses": hyps, "goal": g.goal}
        if g.focus is not None:
            goal["focus"] = msgspec.to_builtins(g.focus)
        if g.conjuncts:
            goal["conjuncts"] = list(g.conjuncts)
        if g.case:
            goal["case"] = g.case
        values = {name: val for name, _, val in g.locals if val is not None}
        if values:
            goal["values"] = values
        goals.append(goal)
    return {"phase": state.phase, "line": state.line, "column": state.column, "goals": goals}


def _run(command: list[str], cwd: Path, source: bytes, timeout: float) -> tuple[int, bytes, bytes]:
    # Lake can spawn Lean as a child. Stop the entire group on timeout so a
    # model retry doesn't leave a previous compiler consuming resources.
    try:
        proc = subprocess.Popen(
            command, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, start_new_session=(os.name == "posix"),
        )
    except FileNotFoundError as error:
        raise VerificationError(
            f"Cannot find {command[0]!r}. Install the project's Lean toolchain to use --verify."
        ) from error
    except OSError as error:
        raise VerificationError(f"Cannot start Lean verification: {error}") from error
    with proc:
        try:
            stdout, stderr = proc.communicate(source, timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
            try:
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except ProcessLookupError:
                pass
            proc.wait()
            if isinstance(error, KeyboardInterrupt):
                raise
            raise VerificationError(f"Lean verification timed out after {timeout:g}s") from error
    return proc.returncode, stdout, stderr


def _result(code: int, stdout: bytes, stderr: bytes, filename: str) -> tuple[_Report, list[dict]]:
    """Separate frontend diagnostics from the helper's final acknowledgement."""
    reports, diagnostics = [], []
    for line in stdout.splitlines():
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue  # Lake and user commands can also write to stdout.
        if not isinstance(record, dict):
            continue
        try:
            if "emendVerification" in record:
                reports.append(msgspec.convert(record, type=_Report))
            elif record.get("severity") in ("warning", "error"):
                d = msgspec.convert(record, type=_Diagnostic)
                diagnostics.append({
                    "file": filename, "line": d.pos.line, "column": d.pos.column,
                    "end_line": d.endPos.line if d.endPos else None,
                    "end_column": d.endPos.column if d.endPos else None,
                    "severity": d.severity, "kind": d.kind, "message": d.data,
                })
        except msgspec.ValidationError as error:
            raise VerificationError(f"Invalid Lean verification result: {error}") from error
    if len(reports) != 1 or code != (0 if reports[0].status == "checked" else 1):
        # Lean prints frontend errors on stdout, even when Lake or elan
        # also wrote a warning to stderr.
        output = b"\n".join(filter(None, [stderr, stdout])).decode(errors="replace").strip()[-1500:]
        raise VerificationError(f"Lean verifier failed (exit {code}). {output}".rstrip())
    if not reports[0].version:
        raise VerificationError("Missing Lean version in verification result")
    return reports[0], diagnostics


def lean_command(path: Path, *args: str) -> tuple[list[str], Path]:
    """Locate a file's Lean toolchain consistently for proofs and premise lookup."""
    root = find_project_root(path, markers=PROJECT_MARKERS["lean"])
    lake = any((root / name).is_file() for name in LAKEFILES)
    return (["lake", "env"] if lake else []) + ["lean", *args], root


def verify_proof(candidate: EditCandidate, timeout: float) -> VerificationResult:
    """Elaborate a candidate file and audit its selected theorem for sorryAx."""
    selector = candidate.selector
    if selector.component != "proof" or candidate.path.suffix != ".lean":
        raise ValueError("Lean verification requires a .lean theorem [proof] selector")

    command, root = lean_command(candidate.path)
    # Pass name segments as separate arguments. In particular, «a.b» names
    # one segment and cannot be recovered from a dotted string.
    parts = [p[1:-1] if p.startswith("«") and p.endswith("»") else p for p in selector.symbol_path]
    raw = candidate.source
    prefix = raw[:candidate.start].replace(b"\r\n", b"\n")
    value = raw[candidate.start:candidate.end].replace(b"\r\n", b"\n")
    source = raw.replace(b"\r\n", b"\n")
    # Lean positions and the static syntax tree both use UTF-8 byte offsets.
    start = len(prefix) + len(value) - len(value.lstrip())
    end = len(prefix) + len(value.rstrip())
    command.extend(["--run", str(Path(__file__).with_name("Verify.lean"))])
    if candidate.explain:
        command.append("--explain")
    command.extend([str(start), str(end), str(candidate.path.relative_to(root)), *parts])
    report, diagnostics = _result(*_run(command, root, source, timeout), selector.file_path)

    origin = {"line": prefix.count(b"\n") + 1, "column": len(prefix.rsplit(b"\n", 1)[-1].decode())}
    details: dict = {"compiler": "lean", "version": report.version, "proof_start": origin}
    if report.proof_state is not None:
        details["proof_state"] = _proof_state(report.proof_state)
    status = report.status
    if status == "importFailed":
        reason = next((d["message"] for d in diagnostics if d["severity"] == "error"), "unknown error")
        raise VerificationError(f"Lean could not import the module dependencies: {reason}")
    if status == "rejected" and any(d["severity"] == "error" for d in diagnostics):
        return VerificationResult(False, diagnostics, details)
    if status == "checked":
        if (not report.theorem or report.axioms is None
                or not 0 < report.nameEnd < report.end <= len(source)):
            raise VerificationError("Invalid Lean verification result")
        details.update(theorem=report.theorem, axioms=report.axioms)
        if not (report.nameEnd <= len(prefix) and end <= report.end):
            kind, message = "proofRange", "Replacement extends beyond the selected proof"
        elif "sorryAx" in report.axioms:
            kind, message = "sorryAx", "Proof depends on sorryAx, directly or through another declaration"
        else:
            return VerificationResult(not any(d["severity"] == "error" for d in diagnostics),
                                      diagnostics, details)
    elif status in ("notFound", "noRange"):
        kind, message = status, "Lean could not locate the selected theorem in this module"
    else:
        raise VerificationError("Lean did not return a complete verification result")
    diagnostics.append({
        "severity": "error", "kind": kind, "message": message, "file": selector.file_path,
        **origin,
    })
    return VerificationResult(False, diagnostics, details)
