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
from emend.languages.lean.verification import lean_command
from emend.languages.lean.premises import (
    format_signatures, joint_plan, library_index, nearby_names, plan, related_names, relevant,
    search_library, simple_name,
)
from emend.mcp.dispatch import EmendServer
from emend.transform import initial_proof_state, verify_component_edit

STANDARD_AXIOMS = {"propext", "Classical.choice", "Quot.sound"}
MAX_NAMES = 8
MAX_RESULTS = 6


def opening_state(selector, *, explain=False):
    """Use the outer conjuncts printed by Lean, preserving the common context."""
    state = initial_proof_state(selector, explain=explain)
    if len(state["goals"]) == 1 and "conjuncts" in state["goals"][0]:
        goal = state["goals"][0].copy()
        parts = goal.pop("conjuncts")
        return dict(state, preview="constructor", goals=[
            dict(goal, case=case, goal=part) for case, part in zip(("left", "right"), parts)
        ])
    return state


def recommendations(state, catalog, *, library=None):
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
    if focus := goals[0].get("focus"):
        if focus["definitions"]:
            context += "\nDefinitions and fields:\n" + "\n".join(focus["definitions"])
        if library and (focus["target"] or focus["context"]):
            names = related_names(library(), focus, MAX_RESULTS)
            if names:
                return context + "\nRelated names (use signatures for types):\n" + ", ".join(names)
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

    def location(d):
        line, column = d["line"], d["column"]
        if not start:
            return f"{line}:{column}"
        offset = line - start["line"]
        pos = column - start["column"] if offset == 0 else column
        if 0 <= offset < len(lines) and 0 <= pos <= len(lines[offset]):
            return f"proof {offset + 1}:{pos}"
        return f"file {line}:{column}"

    errors = (f'{location(d)} {d["message"]}' for d in report.diagnostics if d["severity"] == "error")
    message = "\n".join(dict.fromkeys(errors))
    # Lean can reprint every binder on each failure. Only elide complete
    # hypothesis lines confirmed by the current state and already displayed.
    context = {s for g in state["goals"] for s in hypothesis_lines(g)} if state else set()
    repeated = context & shown
    message = "\n".join(line for line in message.split("\n") if line not in repeated)
    if len(message) > 1200:
        message = message[:1199] + "…"
    shown.update(context.intersection(message.split("\n")))
    return message


def _repair_hint(diagnostics, library):
    """Use compiler diagnostics, never a guess about the submitted source."""
    message = next((d["message"] for d in diagnostics if d["severity"] == "error"), "")
    if message.startswith("No goals to be solved"):
        return "Remove the extra tactic at this location and resubmit with prove."
    if message.startswith("Invalid field `"):
        # Lean gives the missing qualified name after the field itself.
        message = message.partition("The environment does not contain ")[2]
    elif not message.startswith(("Unknown identifier `", "Unknown constant `")):
        return ""
    name = message.partition("`")[2].partition("`")[0]
    if len(name) < 4 or not simple_name(name):
        return ""
    names = nearby_names(library(), name)
    return ("Check these names with signatures: " + ", ".join(names)) if names else ""


def proof_server(target: str, catalog: list[dict], *, assist=True, attempts=16, inspect=False):
    """All proposals are in-memory. The controller decides what to publish."""
    selector = parse_extended_selector(target)
    app = EmendServer("emend")
    remaining = attempts
    state = None
    imported = None
    tried_import = False
    shown = set()

    declarations = {item["name"]: item for item in catalog}
    local_index = {name: (name + " " + item["type"]).casefold() for name, item in declarations.items()}

    def library(*, explicit=False):
        # A failed import can cost 40 seconds. Only explicit lookup retries it.
        nonlocal imported, tried_import
        if imported is None and (explicit or not tried_import):
            tried_import = True
            try:
                imported = library_index(Path(selector.file_path))
            except (OSError, ValueError, subprocess.TimeoutExpired):
                if explicit:
                    raise
        return imported or {}

    @app.action(read_only=True)
    def lookup(query: str) -> str:
        """Find theorems by name or type. Use 1–3 fragments, e.g. "IsCompact image"."""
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
                candidates, coverage = search_library(library(explicit=True), words, MAX_RESULTS)
                best = max(score, coverage)
                if 0 < best < len(words):
                    nearest = (candidates if coverage == best else []) + (local if score == best else [])
                    names = ", ".join(list(dict.fromkeys(nearest))[:MAX_RESULTS])
                    return f"Closest names ({best}/{len(words)} terms). Use signatures for types.\n{names}"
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
        def signatures(names: Annotated[list[str], Field(min_length=1, max_length=MAX_NAMES)]) -> str:
            """Run Lean #check on 1–8 exact names, including Mathlib lemmas outside lookup."""
            try:
                return check_names(Path(selector.file_path), names)
            except subprocess.TimeoutExpired:
                return "Lean timed out checking these names. Try a shorter list."
            except (ValueError, OSError) as error:
                return str(error)

    if assist:
        @app.action(read_only=True)
        def goals() -> str:
            """Get full hypotheses, goals and suggested lemmas, initially or after a failed proof."""
            nonlocal state
            if state is None:
                state = opening_state(selector, explain=inspect)
            shown.update(line for g in state["goals"] for line in hypothesis_lines(g))
            return recommendations(state, catalog, library=library if inspect else None)

    @app.action()
    def prove(proof: str) -> str:
        """Test a complete proof term, e.g. 'by simp'. First verified success wins. Do not include the declaration."""
        nonlocal remaining, state
        if remaining <= 0:
            return "No submissions remaining."
        if not proof.strip():
            return "Provide a nonempty proof string."
        remaining -= 1
        rejected = f"Rejected. {remaining} attempt{'s' if remaining != 1 else ''} left."
        state = None
        try:
            report = verify_component_edit(selector, proof, timeout=45, explain=assist and inspect)
        except VerificationError as error:
            if not isinstance(error.__cause__, subprocess.TimeoutExpired):
                raise
            return f"{rejected} {error}. Try a smaller step."
        if report.verified:
            extra = set(report.details["axioms"]) - STANDARD_AXIOMS
            if not extra:
                remaining = 0
                return "VERIFIED"
            return f"{rejected} Disallowed dependencies: {sorted(extra)}"
        state = report.details.get("proof_state")
        feedback = _diagnostics(report, proof, shown=shown, state=state if assist else None)
        if assist and state:
            goal = "⊢ " + state["goals"][0]["goal"]
            if goal not in feedback:
                feedback += "\n" + (goal if len(goal) <= 400 else goal[:399] + "…")
        if remaining and assist and inspect and (hint := _repair_hint(report.diagnostics, library)):
            feedback += "\n" + hint
        return f"{rejected}\n{feedback}"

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
