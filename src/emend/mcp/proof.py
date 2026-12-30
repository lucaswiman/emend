"""A small, opt-in MCP surface for a single Lean theorem."""

from __future__ import annotations

from pathlib import Path
import json

from mcp.server import MCPServer
from mcp.types import ToolAnnotations

from emend.cli_output import format_proof_state
from emend.component_selector import parse_extended_selector
from emend.languages.lean.premises import format_signatures, plan, relevant
from emend.transform import initial_proof_state, verify_component_edit

STANDARD_AXIOMS = {"propext", "Classical.choice", "Quot.sound"}


def recommendations(state, catalog):
    if state["goals"] and (path := plan(catalog, state["goals"][0])):
        return (format_proof_state(state) + "\nCandidate chain for the first goal in premise order. "
                "Check all arguments with Lean.\n" + format_signatures(path))
    return (format_proof_state(state) + "\nPossible premises (check all arguments):\n"
            + format_signatures(relevant(catalog, state["goals"])))


def proof_server(target: str, catalog: list[dict], *, assist=True, attempts=4):
    """All proposals are in-memory. The controller decides what to publish."""
    selector = parse_extended_selector(target)
    app = MCPServer("emend")
    remaining = attempts
    state = None

    @app.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def lookup(query: str) -> str:
        """Find imported theorem types by case-insensitive substring. Separate required fragments with spaces."""
        words = query.casefold().split()
        matches = [d for d in catalog if all(w in (d["name"] + " " + d["type"]).casefold() for w in words)]
        matches.sort(key=lambda i: (query.casefold() not in i["name"].casefold(), len(i["type"])))
        if not matches:
            return "No matching signature. Try a shorter name fragment."
        return f"{len(matches)} results, showing up to 12\n" + format_signatures(matches[:12])

    if assist:
        @app.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def goals() -> str:
            """Show live goals and an ordered chain of imported lemmas or ranked alternatives."""
            nonlocal state
            if state is None:
                state = initial_proof_state(selector)
            return recommendations(state, catalog)

    @app.tool()
    def prove(proof: str) -> str:
        """Test a complete proof term, e.g. 'by simp'. First verified success wins. Do not include the declaration."""
        nonlocal remaining, state
        if remaining <= 0:
            return "No submissions remaining."
        remaining -= 1
        report = verify_component_edit(selector, proof, timeout=45)
        if report.verified:
            extra = set(report.details["axioms"]) - STANDARD_AXIOMS
            if not extra:
                remaining = 0
                return "VERIFIED"
            return f"Rejected dependencies: {sorted(extra)}"
        state = report.details.get("proof_state")
        diagnostics = [f'{d["line"]}:{d["column"]} {d["message"]}' for d in report.diagnostics
                       if d["severity"] == "error"]
        feedback = "\n".join(diagnostics)[:1700]
        if assist and state:
            feedback += "\n" + recommendations(state, catalog)
        return f"Rejected. {remaining} attempts left.\n{feedback}"

    return app


def accepted_proof(calls):
    """Recover only tool inputs confirmed by a successful verifier response."""
    for call in calls:
        if (call["tool"] == "mcp__emend__prove" and call.get("error") is False
                and call.get("result") == "VERIFIED"):
            return call["args"]["proof"]
    return None


def serve(target, index, assist, attempts):
    data = [json.loads(line) for line in Path(index).read_text().splitlines()] if index else []
    proof_server(target, data, assist=assist, attempts=attempts).run()
