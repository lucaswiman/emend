"""The source view shared by single-file MCP, Pi and offline policies."""
from collections import Counter
from pathlib import Path
from string import ascii_uppercase

from emend.language_registry import detect_language, load_config


def call_patterns(path: Path, source: str) -> list[str]:
    """Suggest patterns for repeated calls, counting nested arguments structurally."""
    from emend.transform import find_pattern

    language = detect_language(path)
    if not language:
        return []
    syntax = load_config(language).get("pattern_matching", {})
    if not syntax.get("call") or syntax.get("concrete_syntax"):
        return []
    counts = Counter()
    for match in find_pattern("$F($...ARGS)", str(path), source_override=source):
        fn = match.captures["F"]
        arity = len(match.capture_spans.get("ARGS", []))
        if fn.isidentifier() and 1 <= arity <= 8:
            args = ", ".join("$" + c for c in ascii_uppercase[:arity])
            counts[f"{fn}({args})"] += 1
    return [f"{n} × {pattern}" for pattern, n in counts.most_common(6) if n > 1]


def file_view(path: Path, source: str, *, assist: bool) -> str:
    if assist and (patterns := call_patterns(path, source)):
        return (source + "\n--- End of source ---\n"
                "Repeated calls for rewrite(pattern, replacement)\n" + "\n".join(patterns))
    return source


def with_source(task: str, path: Path, source: str, *, assist: bool) -> str:
    """Show the editable starter without consuming a tool call."""
    return f"{task}\n\nEditable source ({path})\n" + file_view(path, source, assist=assist)
