"""Verify a proposed component with the language's compiler before publication."""
from __future__ import annotations

from dataclasses import replace
import math
from pathlib import Path

import emend.emend_core as _rust
from emend.component_selector import ExtendedSelector
from emend.edit_session import _generate_diff, current_edit_session, encode_like, publish_verified_source
from emend.language_plugins import EditCandidate, VerificationError, VerificationResult, load_plugin


def verify_component_edit(
    selector: ExtendedSelector,
    value: str,
    *,
    apply: bool = False,
    timeout: float = 60,
    explain: bool = False,
) -> VerificationResult:
    """Check one exact replacement. Only publish a successful, unchanged snapshot.

    The compiler sees the full candidate in memory, even for a no-op or a dry
    run. Compiler rejection returns diagnostics. Invocation failures raise
    VerificationError and never fall back to a syntax-only edit.
    """
    if current_edit_session() is not None:
        raise ValueError("Verified edits require a standalone source snapshot")
    if (not selector.symbol_path or not selector.component or selector.has_wildcards()
            or selector.has_file_glob() or selector.accessor is not None
            or selector.pseudo_class or selector.type_filter or selector.line_start is not None):
        raise ValueError("Verification requires one exact symbol component")
    if not value.strip():
        raise ValueError("Verification requires a non-empty replacement")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Verification timeout must be finite and positive")
    verifier = load_plugin(selector.language).edit_verifier
    if verifier is None:
        raise ValueError(f"Compiler verification is unsupported for {selector.language}")

    path = Path(selector.file_path).resolve(strict=True)
    before = path.read_bytes()
    source = before.decode("utf-8")
    start, end = _rust.require_component_range(source, selector, selector.extension)
    # Keep byte offsets through verification and publication. The compiler
    # may accept custom proof syntax outside the static grammar.
    replacement = encode_like(before, value)
    proposed = before[:start] + replacement + before[end:]
    candidate = EditCandidate(path, selector, proposed, start, start + len(replacement), explain=explain)
    report = verifier(candidate, timeout)
    publish = apply and report.verified and proposed != before
    if publish:
        publish_verified_source(path, before, proposed)
    elif path.read_bytes() != before:
        raise VerificationError(f"Source changed during verification: {selector.file_path}")
    if proposed == before:
        return report
    diff = _generate_diff(selector.file_path, source, proposed.decode())
    return replace(report, diff=diff, applied=publish)


def initial_proof_state(selector: ExtendedSelector, *, timeout: float = 60, explain: bool = False) -> dict:
    """Elaborate the declaration with the selected proof masked in memory."""
    from emend.language_registry import load_config

    if selector.component not in (None, "proof"):
        raise ValueError("Expected one theorem or its [proof] selector")
    placeholder = load_config(selector.language)["language"].get("proof_placeholder")
    if not placeholder:
        raise ValueError(f"Proof states are unsupported for {selector.language}")
    result = verify_component_edit(replace(selector, component="proof"), placeholder,
                                   timeout=timeout, explain=explain)
    state = result.details.get("proof_state")
    if state and state["phase"] == "initial":
        return state
    reason = next((d["message"] for d in result.diagnostics if d["severity"] == "error"),
                  "the compiler returned no initial goals")
    raise VerificationError(f"Cannot inspect the proof: {reason}")
