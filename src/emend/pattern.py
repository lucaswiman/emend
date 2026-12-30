"""Pattern parsing with metavariables."""
from __future__ import annotations
from dataclasses import dataclass
import re as _re

from emend import emend_core


@dataclass
class MetaVar:
    name: str
    ellipsis: bool = False
    type_constraint: str | None = None


@dataclass
class Pattern:
    raw: str
    metavars: list[MetaVar]

    def oracle_constraints(self, oracle) -> dict[str, tuple[str, str]]:
        constraints = {
            mv.name: parse_oracle_type_constraint(mv.type_constraint)
            for mv in self.metavars if is_oracle_type_constraint(mv.type_constraint)
        }
        if constraints and oracle is None:
            raise ValueError("Type-constrained matching requires a type oracle")
        return constraints


def parse_pattern(pattern_str: str) -> Pattern:
    """Parse pattern with metavariables.

    Args:
        pattern_str: Pattern string with metavariables like "print($MSG)"

    Returns:
        Pattern object with raw string and extracted metavariables
    """
    raw_metavars = emend_core.parse_pattern_metavars(pattern_str)
    return Pattern(
        raw=pattern_str,
        metavars=[
            MetaVar(name=name, ellipsis=ellipsis, type_constraint=tc)
            for name, ellipsis, tc in raw_metavars
        ],
    )


def is_oracle_type_constraint(constraint: str | None) -> bool:
    """Check if a type constraint requires the TypeOracle (type[X] or returns[X])."""
    if constraint is None:
        return False
    return constraint.startswith("type[") or constraint.startswith("returns[")


def parse_oracle_type_constraint(constraint: str) -> tuple[str, str]:
    """Parse an oracle type constraint like 'type[Connection]' or 'returns[Optional[str]]'."""
    bracket_pos = constraint.index("[")
    kind = constraint[:bracket_pos]
    # Extract the inner type string, handling nested brackets
    inner = constraint[bracket_pos + 1:-1]
    return kind, inner



_COMPOUND_HEADER_RE = _re.compile(
    r"^\s*(?:if|elif|while|for|with|async\s+for|async\s+with)\s+.*:\s*$"
)

# ---------------------------------------------------------------------------
# Rust IR compiler (for tree-sitter fast path)
# ---------------------------------------------------------------------------

def _build_metavar_map_and_replace(
    pattern: Pattern, language: str = "python"
) -> tuple[str, dict[str, MetaVar]]:
    """Shared step 1 of pattern compilation: replace metavars with placeholders.

    Returns (temp_code, metavar_map) where metavar_map maps placeholder names
    to MetaVar objects.
    """
    temp_code, entries = emend_core.replace_pattern_metavars(pattern.raw, language)
    metavar_map = {
        placeholder: MetaVar(name=name, ellipsis=ellipsis, type_constraint=tc)
        for placeholder, name, ellipsis, tc in entries
    }
    return temp_code, metavar_map


def compile_pattern_to_rust_ir(pattern_str: str, language: str = "python", *, extension: str | None = None) -> dict | None:
    """Compile a pattern through its language plugin using tree-sitter."""
    from emend.language_plugins import load_plugin

    compiler = load_plugin(language).pattern_compiler
    return compiler.compile(pattern_str, extension=extension) if compiler is not None else None


def compile_constraint_to_rust_ir(
    constraint: str | None, language: str = "python", *, extension: str | None = None
) -> dict | None:
    """Compile an inside/not_inside constraint string to Rust IR dict."""
    if constraint is None:
        return None

    from emend.language_registry import load_config
    contexts = load_config(language).get("pattern_matching", {}).get("context_nodes")
    if contexts:
        trimmed = constraint.strip()
        if trimmed in contexts:
            return {"type": "node_kind_match", "kinds": [trimmed]}
        if trimmed and all(c.isalnum() or c == "_" for c in trimmed):
            raise ValueError(f"Unknown inside/not_inside constraint: {constraint!r}")
        return compile_pattern_to_rust_ir(trimmed, language=language, extension=extension)

    if constraint == "def":
        return {
            "type": "funcdef",
            "name": {"type": "any_expr"},
            "params": [{"type": "ellipsis"}],
            "decorators": [{"type": "ellipsis"}],
        }

    if constraint == "async def":
        return {
            "type": "funcdef",
            "name": {"type": "any_expr"},
            "params": [{"type": "ellipsis"}],
            "decorators": [{"type": "ellipsis"}],
            "is_async": True,
        }

    if constraint == "class":
        return {
            "type": "classdef",
            "name": {"type": "any_expr"},
            "bases": [{"type": "ellipsis"}],
            "decorators": [{"type": "ellipsis"}],
        }

    for keyword in ("async def", "def", "class"):
        if constraint.startswith(keyword + " "):
            name_pattern = constraint[len(keyword) + 1:].strip()
            name_pattern = name_pattern.rstrip(":").strip()
            name_ir = (
                {"type": "name_glob", "value": name_pattern}
                if "*" in name_pattern
                else {"type": "name", "value": name_pattern}
            )
            if keyword == "class":
                return {
                    "type": "classdef",
                    "name": name_ir,
                    "bases": [{"type": "ellipsis"}],
                    "decorators": [{"type": "ellipsis"}],
                }
            return {
                "type": "funcdef",
                "name": name_ir,
                "params": [{"type": "ellipsis"}],
                "decorators": [{"type": "ellipsis"}],
                "is_async": keyword == "async def",
            }

    # Simple keyword constraints for compound statements
    # Use NodeKindMatch to match related tree-sitter node types
    if constraint == "if":
        return {
            "type": "node_kind_match",
            "kinds": ["if_statement", "conditional_expression"],
        }

    if constraint == "for":
        return {
            "type": "node_kind_match",
            "kinds": [
                "for_statement",
                "list_comprehension",
                "set_comprehension",
                "dictionary_comprehension",
                "generator_expression",
            ],
        }

    if constraint == "while":
        return {
            "type": "node_kind_match",
            "kinds": ["while_statement"],
        }

    if constraint == "try":
        return {
            "type": "node_kind_match",
            "kinds": ["try_statement"],
        }

    if constraint == "with":
        return {
            "type": "node_kind_match",
            "kinds": ["with_statement"],
        }

    stripped = constraint.rstrip()
    if stripped.endswith(":"):
        ir = compile_pattern_to_rust_ir(stripped, language=language, extension=extension)
        if ir is not None:
            return ir

    # Users often omit the trailing colon on compound statement headers;
    # normalise before trying the pattern compiler.
    if not stripped.endswith(":") and _COMPOUND_HEADER_RE.match(stripped + ":"):
        ir = compile_pattern_to_rust_ir(stripped + ":", language=language, extension=extension)
        if ir is not None:
            return ir

    return None
