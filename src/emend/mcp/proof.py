"""A small, opt-in MCP surface for a single Lean theorem."""

from __future__ import annotations

from pathlib import Path
import json
import subprocess
from typing import Annotated

from mcp.server import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from emend.cli_output import format_proof_state
from emend.component_selector import parse_extended_selector
from emend.language_plugins import VerificationError
from emend.languages.lean.premises import (
    format_signatures, joint_plan, library_index, plan, relevant, search_library, simple_name,
)
from emend.transform import initial_proof_state, verify_component_edit

STANDARD_AXIOMS = {"propext", "Classical.choice", "Quot.sound"}
MAX_NAMES = 8


def opening_state(selector):
    """For conjunctions, preview constructor's subgoals using Lean itself."""
    state = initial_proof_state(selector)
    if len(state["goals"]) == 1 and "∧" in state["goals"][0]["goal"]:
        report = verify_component_edit(selector, "by constructor")
        preview = report.details.get("proof_state")
        if preview and len(preview["goals"]) == 2:
            return preview
    return state


def recommendations(state, catalog):
    goals = state["goals"]
    context = format_proof_state(state, compact=True)
    path = joint_plan(catalog, goals[:2])
    scope = "both goals" if path and len(goals) == 2 else "the first goal"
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
    alternatives = relevant(catalog, goals, limit=5)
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
    proc = subprocess.run(["lean", "--stdin", "--json"], input=source, text=True,
                          capture_output=True, timeout=45)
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


def proof_server(target: str, catalog: list[dict], *, assist=True, attempts=16, inspect=False):
    """All proposals are in-memory. The controller decides what to publish."""
    selector = parse_extended_selector(target)
    app = MCPServer("emend")
    remaining = attempts
    state = None
    imported = None

    @app.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def lookup(query: str) -> str:
        """Find theorems by name or type. Separate required fragments with spaces, e.g. "IsCompact image"."""
        nonlocal imported
        query = query.strip()
        words = query.casefold().split()
        if not words:
            return "Give a short name or a few concept names."
        for item in catalog:
            if item["name"] == query:
                return format_signatures([item])
        matches = [d for d in catalog if all(w in (d["name"] + " " + d["type"]).casefold() for w in words)]
        matches.sort(key=lambda i: (query.casefold() not in i["name"].casefold(), len(i["type"])))
        hits = matches[:6]
        result = format_signatures(hits)
        if len(hits) < len(matches):
            result += f"\nShowing {len(hits)} of {len(matches)} local matches. Narrow the query for more."
        if inspect and assist and len(words) <= 6 and len(query) <= 200:
            path = Path(selector.file_path)
            if imported is None:
                imported = library_index(path)
            seen = {d["name"] for d in hits}
            names = [s for s in search_library(imported, query) if s not in seen]
            if names:
                return "\n".join(filter(None, [result, check_names(path, names)]))
        return result or "No matching signature. Try a shorter name fragment."

    if inspect:
        @app.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def signatures(names: Annotated[list[str], Field(min_length=1, max_length=MAX_NAMES)]) -> str:
            """Run Lean #check on 1–8 exact names, including Mathlib lemmas outside lookup."""
            try:
                return check_names(Path(selector.file_path), names)
            except ValueError as error:
                return str(error)

    if assist:
        @app.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def goals() -> str:
            """Get full hypotheses, goals and suggested lemmas, initially or after a failed proof."""
            nonlocal state
            if state is None:
                state = opening_state(selector)
            return recommendations(state, catalog)

    @app.tool()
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
            report = verify_component_edit(selector, proof, timeout=45)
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
        diagnostics = [f'{d["line"]}:{d["column"]} {d["message"]}' for d in report.diagnostics
                       if d["severity"] == "error"]
        feedback = "\n".join(dict.fromkeys(diagnostics))
        if len(feedback) > 1200:
            feedback = feedback[:1199] + "…"
        if assist and state:
            goal = "⊢ " + state["goals"][0]["goal"]
            if goal not in feedback:
                feedback += "\n" + goal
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
