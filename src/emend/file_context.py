"""Structural source hints, syntax checks and starter-file formatting."""
from collections import Counter
from pathlib import Path
from string import ascii_uppercase

from emend.language_registry import detect_language, grammar_extension, load_config


def syntax_issue(path: Path, source: str) -> str | None:
    """Return a one-based location in the current or proposed source."""
    from emend.emend_core import first_syntax_error

    if point := first_syntax_error(source, grammar_extension(path)):
        return f"{path}:{point[0]}:{point[1]}"
    return None


def _rewrite_hints(path: Path, source: str) -> str:
    """Suggest patterns only when the parser sees repeated sites."""
    from emend.transform import find_pattern

    language = detect_language(path)
    if not language:
        return ""
    syntax = load_config(language).get("pattern_matching", {})
    if syntax.get("concrete_syntax"):
        # A bare identifier can match a template expression without editing
        # identical text in comments. Contrast the literal edit's exact count.
        hits = find_pattern("$F:identifier", str(path), source_override=source)
        counts = Counter(m.captures["F"] for m in hits)
        differences = [
            f"{name}: {n} identifiers, {total} literal matches"
            for name, n in counts.most_common(6)
            if n > 1 and len(name) > 1 and name.isidentifier() and (total := source.count(name)) > n
        ]
        if differences:
            return ("To rename identifiers, use rewrite with bare names as pattern and replacement. "
                    "Literal edits also match other text.\n" + "\n".join(differences))
        return ""
    if not syntax.get("call"):
        return ""
    counts = Counter()
    for match in find_pattern("$F($...ARGS)", str(path), source_override=source):
        fn = match.captures["F"]
        arity = len(match.capture_spans.get("ARGS", []))
        if fn.isidentifier() and 1 <= arity <= 8:
            args = ", ".join("$" + c for c in ascii_uppercase[:arity])
            counts[f"{fn}({args})"] += 1
    # Keep every suggestion usable verbatim as the pattern argument.
    calls = [pattern for pattern, n in counts.most_common(6) if n > 1]
    heading = "Repeated calls for rewrite(pattern, replacement). One pattern per line, most frequent first."
    return "\n".join([heading, *calls]) if calls else ""


def file_view(path: Path, source: str, *, assist: bool) -> str:
    if assist and (hints := _rewrite_hints(path, source)):
        return source + "\n--- End of source ---\n" + hints
    return source


def with_source(task: str, path: Path, source: str, *, assist: bool) -> str:
    """Show the editable starter without consuming a tool call."""
    return f"{task}\n\nEditable source ({path})\n" + file_view(path, source, assist=assist)
