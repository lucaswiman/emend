"""A small, opt-in MCP surface for a single Lean theorem."""

from __future__ import annotations

from pathlib import Path
import json
import subprocess
from typing import Annotated

from pydantic import Field

from emend.cli_output import format_proof_state, hypothesis_lines
from emend.component_selector import parse_extended_selector
from emend.language_plugins import VerificationError
from emend.languages.lean.verification import STANDARD_AXIOMS, lean_command
from emend.languages.lean.premises import (
    format_signatures, joint_plan, library_index, missing_terms, plan, relevant, search_library, simple_name,
)
from emend.mcp.dispatch import EmendServer
from emend.transform import initial_proof_state, verify_component_edit

MAX_NAMES = 8
MAX_RESULTS = 6


def opening_state(selector):
    """Use the outer conjuncts printed by Lean, preserving the common context."""
    state = initial_proof_state(selector)
    if len(state["goals"]) == 1 and "conjuncts" in state["goals"][0]:
        goal = state["goals"][0].copy()
        parts = goal.pop("conjuncts")
        return dict(state, preview="constructor", goals=[
            dict(goal, case=case, goal=part) for case, part in zip(("left", "right"), parts)
        ])
    return state


def recommendations(state, catalog):
    goals = state["goals"]
    context = format_proof_state(state, compact=True)
    if preview := state.get("preview"):
        context = f"Preview after {preview}. Submit the whole proof.\n" + context
    path = joint_plan(catalog, goals[:2])
    scope = "the first goal"
    if path and len(goals) >= 2:
        scope = "both goals" if len(goals) == 2 else "the first two goals"
    if not path and len(goals) > 1:
        path = plan(catalog, goals[0])
    if path:
        if any(item.get("maps") for item in path) or any(
                " → " in ty for ty in goals[0]["hypotheses"].values()):
            def step(item):
                maps = " using " + ", ".join(item["maps"]) if item.get("maps") else ""
                return f"{item['head']} {item['carrier']}{maps} via {format_signatures([item])}"
            suggestions = "\n".join(step(item) for item in path)
        else:
            suggestions = format_signatures(path)
        return (context + f"\nCandidate chain for {scope} in premise order. "
                "Check all arguments with Lean.\n" + suggestions)
    alternatives = relevant(catalog, goals, limit=3)
    if not alternatives:
        return context
    return context + "\nPossible premises:\n" + format_signatures(alternatives)


def check_names(path: Path, names: list[str]) -> str:
    """Ask Lean for the types of known names outside the retrieval index."""
    if not 1 <= len(names) <= MAX_NAMES or not all(map(simple_name, names)):
        raise ValueError(f"Give 1–{MAX_NAMES} simple or qualified names, without expressions")
    source = path.read_text().rstrip() + "\n"
    line = source.count("\n")
    source += "".join(f"#check {name}\n" for name in dict.fromkeys(names))
    command, root = lean_command(path, "--stdin", "--json")
    proc = subprocess.run(command, cwd=root, input=source, text=True, capture_output=True, timeout=40)
    answers = []
    for raw in proc.stdout.split("\n"):
        if not raw:
            continue
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        if (isinstance(record, dict) and record.get("pos", {}).get("line", 0) > line
                and record.get("severity") in ("information", "error")):
            answers.append(record["data"][:650])
    if not answers:
        raise ValueError("Lean returned no results for these names")
    return "\n".join(answers)


def _diagnostics(report, proof, *, shown, state):
    """Use coordinates in the submitted text. Lean's columns are zero based."""
    start = report.details.get("proof_start")
    lines = proof.replace("\r\n", "\n").split("\n")

    excerpt = ""

    def location(d):
        nonlocal excerpt
        line, column = d["line"], d["column"]
        if not start:
            return f"{line}:{column}"
        offset = line - start["line"]
        pos = column - start["column"] if offset == 0 else column
        if 0 <= offset < len(lines) and 0 <= pos <= len(lines[offset]):
            if not excerpt:
                # Quote the candidate, since a rejected proof is never in the file.
                source = lines[offset]
                lo = max(0, min(pos - 80, len(source) - 160))
                sample = ("…" if lo else "") + source[lo:lo + 160] + ("…" if len(source) > lo + 160 else "")
                excerpt = f"{offset + 1} | {sample}\n"
            return f"proof {offset + 1}:{pos}"
        return f"file {line}:{column}"

    errors = (f'{location(d)} {d["message"]}' for d in report.diagnostics if d["severity"] == "error")
    message = "\n".join(dict.fromkeys(errors))
    # Lean can reprint every binder on each failure. Only elide complete
    # hypothesis lines confirmed by the current state and already displayed.
    context = {s for g in state["goals"] for s in hypothesis_lines(g)} if state else set()
    repeated = context & shown
    message = excerpt + "\n".join(line for line in message.split("\n") if line not in repeated)
    if len(message) > 1200:
        message = message[:1199] + "…"
    shown.update(context.intersection(message.split("\n")))
    return message


def proof_server(target: str, catalog: list[dict], *, assist=True, attempts=16, inspect=False, save_to=None):
    """Optionally save accepted proofs in a staged Pi workspace."""
    selector = parse_extended_selector(target)
    app = EmendServer("emend")
    remaining = attempts
    state = None
    imported = None
    shown = set()

    declarations = {item["name"]: item for item in catalog}
    local_index = {name: (name + " " + item["type"]).casefold() for name, item in declarations.items()}

    @app.action(read_only=True)
    def lookup(query: Annotated[str, Field(description="1–3 name or type fragments, e.g. IsCompact image.")]) -> str:
        """Find theorems by fragments of their names or constants in their types."""
        nonlocal imported
        query = query.strip()
        if query in declarations:
            return format_signatures([declarations[query]])
        words = tuple(dict.fromkeys(query.casefold().split()))
        if not words or len(words) > 8 or len(query) > 200:
            return "Give a short name or a few concept names."

        local, score = search_library(local_index, words, MAX_RESULTS)
        extra = ""
        if inspect and assist:
            path = Path(selector.file_path)
            try:
                if imported is None:
                    imported = library_index(path)
                candidates, coverage = search_library(imported, words, MAX_RESULTS)
                best = max(score, coverage)
                if 0 < best < len(words):
                    nearest = {}
                    for names, hits, index in ((local, score, local_index), (candidates, coverage, imported)):
                        if hits == best:
                            for name in names:
                                nearest.setdefault(name, index[name])
                    lines = [f"Closest names ({best}/{len(words)} terms). Try fewer terms or use signatures for types."]
                    for name in list(nearest)[:3]:
                        missing = ", ".join(missing_terms(nearest[name], words))
                        lines.append(f"{name} (missing {missing})")
                    return "\n".join(lines)
                if candidates and coverage >= score:
                    # Reserve at least half the slots for equally relevant local hits.
                    keep = min(len(local), MAX_RESULTS // 2) if coverage == score else 0
                    names = [s for s in candidates if s not in local][:MAX_RESULTS - keep]
                    if names:
                        extra = check_names(path, names)
                        local = local[:MAX_RESULTS - len(names)] if coverage == score else []
                        score = coverage
            except subprocess.TimeoutExpired:
                extra = "Imported lookup timed out. Try signatures with a specific name."
            except (ValueError, OSError) as error:
                extra = f"Imported lookup unavailable. {error}"

        result = format_signatures([declarations[name] for name in local])
        notice = f"Closest matches ({score}/{len(words)} terms)." if 0 < score < len(words) else ""
        result = "\n".join(filter(None, [notice, result, extra]))
        return result or "No matching signature. Try a shorter name fragment."

    if inspect:
        @app.action(read_only=True)
        def signatures(names: Annotated[list[str], Field(
            min_length=1, max_length=MAX_NAMES, description="Exact names, e.g. ['IsCompact.image'].")]) -> str:
            """Run Lean #check on up to eight exact theorem or definition names in the current imports."""
            try:
                return check_names(Path(selector.file_path), names)
            except subprocess.TimeoutExpired:
                return "Lean timed out checking these names. Try a shorter list."
            except (ValueError, OSError) as error:
                return str(error)

    if assist:
        @app.action(read_only=True)
        def goals() -> str:
            """Show hypotheses, goals and any suggested lemmas at the start or after a failed prove call."""
            nonlocal state
            if state is None:
                state = opening_state(selector)
            shown.update(line for g in state["goals"] for line in hypothesis_lines(g))
            return recommendations(state, catalog)

    @app.action()
    def prove(proof: Annotated[str, Field(
        description="Term after :=. For tactics include by and indent, e.g. 'by\\n  exact h'.")]) -> str:
        """Check a complete proof without the declaration. First verified success wins."""
        nonlocal remaining, state
        if remaining <= 0:
            return "No submissions remaining."
        if not proof.strip():
            return "Provide a nonempty proof string."
        remaining -= 1
        rejected = f"Rejected. {remaining} attempt{'s' if remaining != 1 else ''} left."
        state = None
        if save_to:
            from emend.pi_sandbox import read_staged
            before = read_staged(save_to.path, save_to.original)
            if save_to.extract(before) is None:
                return f"{rejected} Restore changes outside the target proof before saving."
        try:
            report = verify_component_edit(selector, proof, timeout=45)
        except VerificationError as error:
            if not isinstance(error.__cause__, subprocess.TimeoutExpired):
                raise
            return f"{rejected} {error}. Try a smaller step."
        if report.verified:
            extra = set(report.details["axioms"]) - STANDARD_AXIOMS
            if not extra:
                if save_to:
                    from emend.edit_session import publish_verified_source
                    publish_verified_source(save_to.path, before, save_to.splice(proof))
                    return "Verified and saved."
                remaining = 0
                return "VERIFIED"
            return f"{rejected} Disallowed dependencies: {sorted(extra)}"
        state = report.details.get("proof_state")
        feedback = _diagnostics(report, proof, shown=shown, state=state if assist else None)
        if not proof.lstrip().startswith("by") and any(
            d["severity"] == "error" and d["message"].startswith("Unknown identifier")
            for d in report.diagnostics
        ):
            feedback += "\nIf using tactics, start the proof with 'by' and indent the steps below it."
        if assist and state:
            goal = "⊢ " + state["goals"][0]["goal"]
            if goal not in feedback:
                feedback += "\n" + (goal if len(goal) <= 400 else goal[:399] + "…")
        return f"{rejected}\n{feedback}"

    if save_to:
        app._tool_manager.get_tool("prove").description = (
            "Check and save a complete proof. On failure return Lean diagnostics without changing the file.")
    return app


def accepted_proof(calls):
    """Recover only tool inputs confirmed by a successful verifier response."""
    for call in calls:
        if (call["tool"] == "mcp__emend__prove" and call.get("error") is False
                and call.get("result") == "VERIFIED"):
            return call["args"]["proof"]
    return None


def serve(target, index, assist, attempts, *, inspect=False):
    data = [json.loads(line) for line in Path(index).read_text().splitlines()] if index else []
    proof_server(target, data, assist=assist, attempts=attempts, inspect=inspect).run()
