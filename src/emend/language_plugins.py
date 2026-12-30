"""Language plugin ABCs and stub implementations.

Each language plugin composes three handlers:
- ``ImportHandler``: extract / add / remove import statements
- ``CommentHandler``: find docstrings and noqa-style comments
- ``PatternCompiler``: compile pattern strings to the Rust IR

Generic stubs (``NoOpImportHandler``, ``RegexCommentHandler``) serve languages
without a dedicated plugin; Python-specific handlers live in
``python_plugin.py``.

``NOQA_PATTERN`` is the canonical core regex for noqa suppression comments.
Importers should build their own ``re.compile`` using this string rather than
duplicating the pattern.
"""
from __future__ import annotations

import logging
import re
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
from typing import TYPE_CHECKING, Protocol

from emend.errors import BUG_EXCEPTIONS

if TYPE_CHECKING:
    from pathlib import Path

    from emend.analysis_snapshot import FileRevision, LanguageConfigRevision, ReferenceFact
    from emend.pattern import MetaVar
    from emend.component_selector import ExtendedSelector

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Canonical noqa pattern core
# ---------------------------------------------------------------------------

#: Core regex fragment that matches ``noqa`` followed by an optional tag list.
#: Does **not** include the comment-prefix (``#``, ``//``) — callers add that.
#:
#: Group 1 (optional): the tag string after the colon, e.g. ``"emend:deadcode"``.
NOQA_PATTERN: str = r'noqa\b(?:\s*:\s*(.*))?'


# ---------------------------------------------------------------------------
# ABCs
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ModuleChange:
    """The physical paths and configured import identities for one relocation."""

    project_root: str
    source: Path
    destination: Path
    old_module: str
    new_module: str


def module_specifiers(source, path, language_config, resolver, *, require_literal=False):
    """Yield the actual module nodes of static imports, re-exports and loader calls."""
    from emend import emend_core

    config = language_config["imports"]
    pattern = language_config["pattern_matching"]
    tree = emend_core.parse_source(source, path.suffix.lstrip("."))
    builtin_calls = set()
    if config.get("module_loader_calls"):
        builtin_calls = {start for qn, _, _, start, _, kind, _ in resolver.references_in_file(str(path))
                         if kind == "call" and qn.startswith("builtins.")}
    nodes = [tree.root]
    while nodes:
        node = nodes.pop()
        nodes.extend(node.children())
        module = None
        if node.kind in {config.get("import_from"), config.get("import_statement"),
                         language_config.get("exports", {}).get("export_statement")}:
            module = node.child_by_field_name(config["module_field"])
        elif node.kind == pattern.get("call"):
            function = node.child_by_field_name(pattern["func_field"])
            if function is not None and function.text() in config.get("module_loader_calls", ()):
                if function.kind == pattern["identifier"] and function.start_byte not in builtin_calls:
                    continue
                arguments = node.child_by_field_name(pattern["args_field"])
                args = arguments.named_children() if arguments is not None else []
                if not args or args[0].kind != pattern["string"]:
                    if require_literal:
                        raise ValueError("Cannot relocate a computed module import")
                    continue
                module = args[0]
        if module is not None:
            yield module


def relocate_relative_imports(source: str, old_path: str, new_path: str, project_root: str) -> str:
    """Keep outbound import targets stable when a module changes packages."""
    from pathlib import Path
    import os
    from emend import emend_core
    from emend.language_registry import detect_language, load_config
    from emend.project_config import module_name_for_file

    old, new = Path(old_path), Path(new_path)
    language = detect_language(old_path)
    if not language:
        raise ValueError(f"Unsupported module type: {old_path}")
    language_config = load_config(language)
    config = language_config.get("imports", {})
    resolution = config.get("resolution")
    if resolution not in {"python", "node"} or old.parent == new.parent:
        return source
    transform = emend_core.PyFileTransform(source)
    resolver = emend_core.PyScopeResolver(project_root, old.suffix.lstrip("."))
    resolver.index_file(str(old), source)
    for module in module_specifiers(source, old, language_config, resolver, require_literal=True):
        spelling = module.text()
        if resolution == "node" and "\\" in spelling:
            raise ValueError("Cannot relocate an escaped module specifier")
        if resolution == "python" and spelling.startswith("."):
            owner = module_name_for_file(old, project_root, language=language)
            package = owner if old.stem == "__init__" else owner.rpartition(".")[0]
            level = len(spelling) - len(spelling.lstrip("."))
            parts = package.split(".")
            if level > len(parts):
                raise ValueError(f"Relative import escapes source package: {spelling}")
            target = ".".join(parts[:len(parts) - level + 1] + [spelling[level:]]).rstrip(".")
        elif resolution == "node" and spelling[1:-1].startswith("."):
            relative = os.path.relpath(old.parent / spelling[1:-1], new.parent).replace(os.sep, "/")
            if not relative.startswith("."):
                relative = "./" + relative
            target = spelling[0] + relative + spelling[-1]
        else:
            continue
        transform.replace_range(module.start_byte, module.end_byte, target)
    return transform.apply()


class ImportHandler(ABC):
    """Abstract interface for import extraction and manipulation."""

    def prepare_module_change(self, change: ModuleChange) -> str:
        """Validate identifier-based modules and return a required substring in consumers."""
        from emend import emend_core

        name = change.destination.stem
        ext = change.source.suffix.lstrip(".")
        if not name.isidentifier() or emend_core.is_reserved_binding(ext, name, False):
            raise ValueError(f"Invalid module name {name!r}")
        return change.source.stem

    def rewrite_module(self, source: str, path: Path, resolver, change: ModuleChange) -> str:
        """Update imports, references and exports bound to a relocated file."""
        raise ValueError(f"Module relocation is unsupported for {path.suffix}")

    @abstractmethod
    def extract_imports(self, source: str) -> str:
        """Return all top-level import statements as a single string."""
        ...

    @abstractmethod
    def add_import_text(
        self, import_str: str, position: int, source_code: str
    ) -> str:
        """Return *source_code* with *import_str* inserted at *position*.

        *position* == 0 means prepend (after ``__future__`` imports);
        *position* == -1 means append (after the last import).
        """
        ...

    @abstractmethod
    def remove_import(self, source: str, module: str, name: str) -> str:
        """Return *source* with the import of *name* from *module* removed."""
        ...


class CommentHandler(ABC):
    """Abstract interface for comment and docstring operations."""

    @abstractmethod
    def find_docstrings(
        self, source: str, symbol_byte_range: tuple[int, int]
    ) -> list[tuple[int, int, str]]:
        """Return ``(start_byte, end_byte, text)`` for docstrings in *source*."""
        ...

    @abstractmethod
    def find_noqa_comments(self, source: str) -> dict[int, set[str] | None]:
        """Return ``{line_number: set_of_tags}`` for noqa-style comments.

        A value of ``None`` means "suppress all checks on this line".
        Line numbers are 1-based.
        """
        ...

    @abstractmethod
    def rename_in_docstrings(
        self, content: str, old_name: str, new_name: str
    ) -> str | None:
        """Replace *old_name* with *new_name* in all docstrings.

        Returns new content if changes were made, ``None`` otherwise.
        """
        ...


class PatternCompiler(ABC):
    """Abstract interface for compiling pattern strings to the Rust IR."""

    @abstractmethod
    def compile(self, pattern_str: str, *, extension: str | None = None) -> dict | None:
        """Return a Rust-IR dict for *pattern_str*, or ``None`` if unsupported."""
        ...


# ---------------------------------------------------------------------------
# LanguagePlugin dataclass
# ---------------------------------------------------------------------------

class CompilerReferences(Protocol):
    """Optional, versioned reference data from a language's own compiler."""

    def version(self, root: Path, source: Path, modified: int) -> int | None: ...

    def read(self, revision: FileRevision, stored_path: str, source: str) -> list[ReferenceFact] | None:
        """Return None for unusable artifacts, an empty list for a valid empty index."""
        ...


@lru_cache(maxsize=16)
def compiler_index(config: LanguageConfigRevision | None) -> CompilerReferences | None:
    """Load a provider only for a language present in this source inventory."""
    if config is None:
        return None
    from emend.language_registry import load_config

    language = load_config(config.language, config=config).get("language", {})
    if language.get("compiler_references"):
        return load_plugin(config.language).compiler_references
    return None


@dataclass(frozen=True)
class EditCandidate:
    path: Path
    selector: ExtendedSelector
    source: bytes
    # UTF-8 byte range of the replacement in the proposed source.
    start: int
    end: int
    # Request extra compiler context for explaining a rejected candidate.
    explain: bool = False


@dataclass(frozen=True)
class VerificationResult:
    verified: bool
    diagnostics: list[dict] = field(default_factory=list)
    details: dict = field(default_factory=dict)
    diff: str = ""
    applied: bool = False


class VerificationError(ValueError):
    """The verifier could not provide a trustworthy result."""


@dataclass
class LanguagePlugin:
    """Compose syntax handlers and optional compiler data for one language."""

    import_handler: ImportHandler
    comment_handler: CommentHandler
    pattern_compiler: PatternCompiler
    compiler_references: CompilerReferences | None = None
    edit_verifier: Callable[[EditCandidate, float], VerificationResult] | None = None


# ---------------------------------------------------------------------------
# Stub implementations
# ---------------------------------------------------------------------------

class NoOpImportHandler(ImportHandler):
    """Import handler that performs no operations (returns source unchanged)."""

    def prepare_module_change(self, change: ModuleChange) -> str:
        raise ValueError(f"Module relocation is unsupported for {change.source.suffix}")

    def extract_imports(self, source: str) -> str:
        return ""

    def add_import_text(
        self, import_str: str, position: int, source_code: str
    ) -> str:
        return source_code

    def remove_import(self, source: str, module: str, name: str) -> str:
        return source


class TreeSitterImportHandler(ImportHandler):
    """Read top-level import statements using their configured syntax nodes."""

    def __init__(self, language: str, extensions: list[str],
                 import_keywords: tuple[str, ...] | None = None) -> None:
        self._language = language
        self._extensions = extensions
        # Keywords that mark import lines in source (used as fallback and
        # for ``add_import_text`` / ``remove_import`` heuristics).
        self._import_keywords: tuple[str, ...] = import_keywords or ("import",)

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------

    def _ext(self) -> str:
        return self._extensions[0] if self._extensions else "ts"

    def _is_import_line(self, stripped: str) -> bool:
        """Return True if *stripped* (a ``str.strip()``-ed line) looks like an
        import statement for this language."""
        for kw in self._import_keywords:
            if stripped.startswith(kw + " ") or stripped.startswith(kw + "("):
                return True
            # Handle lines that begin with visibility modifiers (e.g. ``pub use``)
            # Use word-boundary check to avoid "use" matching "excuse".
            # Split on whitespace to get words (no regex needed for whole-word check).
            words = stripped.split()
            if stripped.startswith("pub ") and kw in words:
                return True
            if stripped.startswith("export ") and kw in words:
                return True
        # TypeScript/JavaScript re-exports: ``export { X } from 'Y'``
        # These act as imports and should be included.
        if stripped.startswith("export ") and " from " in stripped:
            return True
        return False

    # ------------------------------------------------------------------
    # ImportHandler API
    # ------------------------------------------------------------------

    def _statements(self, source: str):
        from emend import emend_core
        from emend.language_registry import load_config

        config = load_config(self._language)
        imports = config["imports"]
        nodes = emend_core.parse_source(source, self._ext()).root.children()

        def is_import(node) -> bool:
            if node.kind == imports["import_statement"]:
                return True
            # A re-export must actually name a source module.
            if node.kind == config.get("exports", {}).get("export_statement"):
                return node.child_by_field_name(imports["module_field"]) is not None
            if node.kind == config["symbols"].get("expression_statement_node"):
                expr = node.named_child(0)
                if expr and expr.kind == config["pattern_matching"].get("call"):
                    callee = expr.named_child(0)
                    return bool(callee and callee.text() in imports.get("module_loader_calls", ()))
            return False

        return nodes, [i for i, node in enumerate(nodes) if is_import(node)], config

    def extract_imports(self, source: str) -> str:
        nodes, indices, _ = self._statements(source)
        return "".join(nodes[i].text() + "\n" for i in indices)

    def add_import_text(
        self, import_str: str, position: int, source_code: str
    ) -> str:
        """Insert before the first import or after the last complete statement."""
        nodes, indices, config = self._statements(source_code)
        offset = 0
        if indices and position == 0:
            offset = nodes[indices[0]].start_byte
        else:
            # Some languages require header commands before all imports.
            if not indices:
                preamble = config["imports"].get("preamble_nodes", ())
                indices = [i for i, node in enumerate(nodes) if node.kind in preamble]
            if indices:
                i = indices[-1]
                comments = config.get("duplicates", {}).get("comment_nodes", ())
                while (i + 1 < len(nodes) and nodes[i + 1].kind in comments
                       and nodes[i + 1].start_point[0] == nodes[i].end_point[0]):
                    i += 1
                offset = nodes[i].end_byte
        raw = source_code.encode()
        before, after = raw[:offset].decode(), raw[offset:].decode()
        prefix = "\n" if before and not before.endswith("\n") else ""
        suffix = "" if after.startswith(("\r", "\n")) else "\n"
        return before + prefix + import_str.rstrip("\n") + suffix + after

    def remove_import(self, source: str, module: str, name: str) -> str:
        """Remove the import of *name* from *module*.

        Uses a simple heuristic: drop lines that contain both *module* and
        *name* and look like imports.

        Module is checked with ``in`` (it may appear as a quoted string or
        path fragment).  Name is checked as a whole word by splitting on
        punctuation/whitespace to avoid false positives on substrings.

        TODO: replace with tree-sitter byte-range editing once ``emend_core``
        exposes an ``import_node_range(source, module, name, ext)`` helper.
        That would correctly handle grouped imports such as
        ``import { A, B } from "mod"`` where only one name must be removed.
        """
        lines = source.splitlines(keepends=True)
        result: list[str] = []
        for line in lines:
            stripped = line.strip()
            # Split on common punctuation as well as whitespace so that
            # ``{ foo }`` yields the word ``foo`` and ``std::io;`` yields
            # both ``std`` and ``io`` (Rust path separator ``::`` acts as
            # a word boundary in identifier matching).
            words = stripped.replace(",", " ").replace("{", " ").replace(
                "}", " ").replace("(", " ").replace(")", " ").replace(
                "'", " ").replace('"', " ").replace("::", " ").replace(
                ";", " ").split()
            if (self._is_import_line(stripped)
                    and module in stripped
                    and name in words):
                continue
            result.append(line)
        return "".join(result)


class RegexCommentHandler(CommentHandler):
    """Generic comment handler for languages with a simple line-comment prefix.

    Recognises ``<prefix> noqa: tag1,tag2`` comments.  Does not handle
    block-style docstrings (returns empty list for ``find_docstrings``).

    The comment prefix can be supplied directly via *prefix*, or derived from
    a language name via *language* (reads ``config.toml``).  When neither is
    given, the prefix defaults to ``"#"``.
    """

    def __init__(
        self,
        prefix: str | None = None,
        *,
        language: str | None = None,
    ) -> None:
        if prefix is None:
            prefix = _get_comment_prefix(language or "")
        escaped = re.escape(prefix)
        # Match "noqa: tag1, tag2" with tags.  Capture the full remainder of
        # the line (``(.*)``) rather than a single non-whitespace run so that
        # space-separated tags (e.g. ``noqa: emend:a, emend:b``) are all kept,
        # mirroring PythonCommentHandler's canonical NOQA_PATTERN.
        self._noqa_tagged_pat = re.compile(
            escaped + r"\s*noqa:\s*(.*)"
        )
        # Match bare "noqa" (no colon, no tags) to suppress all checks
        self._noqa_bare_pat = re.compile(
            escaped + r"\s*noqa\s*$"
        )

    def find_docstrings(
        self, source: str, symbol_byte_range: tuple[int, int]
    ) -> list[tuple[int, int, str]]:
        return []

    def find_noqa_comments(self, source: str) -> dict[int, set[str] | None]:
        result: dict[int, set[str] | None] = {}
        for lineno, line in enumerate(source.splitlines(), 1):
            m = self._noqa_tagged_pat.search(line)
            if m:
                # Mirror PythonCommentHandler: only ``emend:``-prefixed tags
                # affect emend rules, and they are stored stripped of the
                # prefix.  A foreign-only tag like ``// noqa: E501`` must not
                # become a suppress-all and must not suppress emend rules, so
                # the line is simply not registered.
                tags = set()
                for t in m.group(1).split(","):
                    t = t.strip()
                    if t.startswith("emend:"):
                        tags.add(t[len("emend:"):])
                if tags:
                    result[lineno] = tags
            elif self._noqa_bare_pat.search(line):
                result[lineno] = None  # bare noqa suppresses all
        return result

    def rename_in_docstrings(
        self, content: str, old_name: str, new_name: str
    ) -> str | None:
        return None


class DocCommentHandler(RegexCommentHandler):
    """Extended comment handler with doc comment detection and renaming.

    Supports two doc comment styles:
    - ``"block"``: JSDoc-style ``/** ... */`` blocks (TypeScript/JavaScript)
    - ``"line"``: consecutive ``///`` or ``//!`` lines (Rust)
    """

    # JSDoc: /** ... */ (multiline, non-greedy)
    # TODO(phase-8): replace with tree-sitter ``comment`` node traversal once
    # ``emend_core`` exposes a helper that returns (start_byte, end_byte, text)
    # for all comment nodes in a source string.  JSDoc comments are ``comment``
    # nodes whose text starts with ``/**``; no regex needed at that point.
    _JSDOC_RE = re.compile(r'/\*\*.*?\*/', re.DOTALL)
    # Rust doc comments: consecutive lines starting with /// or //!
    # TODO(phase-8): replace with tree-sitter ``line_comment`` node traversal
    # (node text starting with ``///`` or ``//!``) once emend_core exposes it.
    _RUST_DOC_LINE_RE = re.compile(r'^[ \t]*(?:///|//!)', re.MULTILINE)

    def __init__(
        self,
        prefix: str | None = None,
        doc_style: str = "block",
        *,
        language: str | None = None,
    ) -> None:
        """
        Args:
            prefix: line comment prefix (e.g. ``//``); if omitted, *language*
                is used to read the prefix from ``config.toml``.
            doc_style: ``"block"`` for ``/** */`` style (JS/TS),
                ``"line"`` for ``///`` style (Rust)
            language: language name to look up prefix from config (used when
                *prefix* is not supplied).
        """
        super().__init__(prefix, language=language)
        self._doc_style = doc_style

    def _find_doc_comment_ranges(
        self, source: str
    ) -> list[tuple[int, int, str]]:
        """Return ``(start_byte, end_byte, text)`` for all doc comments."""
        results: list[tuple[int, int, str]] = []

        if self._doc_style == "block":
            for m in self._JSDOC_RE.finditer(source):
                text = m.group(0)
                start_byte = len(source[:m.start()].encode("utf-8"))
                end_byte = start_byte + len(text.encode("utf-8"))
                results.append((start_byte, end_byte, text))
        else:
            # "line" style: find runs of consecutive /// or //! lines
            lines = source.splitlines(keepends=True)
            i = 0
            while i < len(lines):
                if self._RUST_DOC_LINE_RE.match(lines[i]):
                    start_line = i
                    while i < len(lines) and self._RUST_DOC_LINE_RE.match(lines[i]):
                        i += 1
                    block_text = "".join(lines[start_line:i])
                    start_byte = len("".join(lines[:start_line]).encode("utf-8"))
                    end_byte = start_byte + len(block_text.encode("utf-8"))
                    results.append((start_byte, end_byte, block_text))
                else:
                    i += 1

        return results

    def find_docstrings(
        self, source: str, symbol_byte_range: tuple[int, int]
    ) -> list[tuple[int, int, str]]:
        """Return doc comments that fall within *symbol_byte_range*."""
        all_docs = self._find_doc_comment_ranges(source)
        start, end = symbol_byte_range
        return [
            (ds, de, text)
            for ds, de, text in all_docs
            if ds >= start and de <= end
        ]

    def rename_in_docstrings(
        self, content: str, old_name: str, new_name: str
    ) -> str | None:
        """Replace *old_name* with *new_name* inside doc comments.

        Returns new content if changes were made, ``None`` otherwise.
        """
        all_docs = self._find_doc_comment_ranges(content)
        if not all_docs:
            return None

        # Work on lines for simpler replacement
        lines = content.splitlines(keepends=True)
        # Build a set of line indices that belong to doc comments
        doc_line_indices: set[int] = set()
        running_byte = 0
        byte_to_line: list[int] = []
        for idx, line in enumerate(lines):
            line_bytes = len(line.encode("utf-8"))
            byte_to_line.append(running_byte)
            running_byte += line_bytes

        for ds, de, _text in all_docs:
            for idx, line_start in enumerate(byte_to_line):
                line_end = line_start + len(lines[idx].encode("utf-8"))
                if line_start < de and line_end > ds:
                    doc_line_indices.add(idx)

        changed = False
        word_pat = re.compile(r'\b' + re.escape(old_name) + r'\b')
        for idx in doc_line_indices:
            new_line = word_pat.sub(new_name, lines[idx])
            if new_line != lines[idx]:
                lines[idx] = new_line
                changed = True

        if changed:
            return "".join(lines)
        return None


class TreeSitterPatternCompiler(PatternCompiler):
    """Universal pattern compiler using tree-sitter for any language.

    This compiler works by:
    1. Replacing metavariables ($X, $...ARGS) with valid placeholders.
    2. Parsing the munged string with tree-sitter for the target language.
    3. Converting the tree-sitter CST to the Rust IR dict.
    4. Mapping placeholder nodes back to Metavar and Ellipsis nodes.
    """

    def __init__(self, language: str) -> None:
        self.language = language

    def compile(self, pattern_str: str, *, extension: str | None = None) -> dict | None:
        from emend import emend_core
        from emend.language_registry import get_extensions
        from emend.pattern import (
            MetaVar, _build_metavar_map_and_replace, is_oracle_type_constraint, parse_pattern,
        )

        # 1. Parse metavariables using native Rust parser
        try:
            pattern = parse_pattern(pattern_str)
        except BUG_EXCEPTIONS:
            raise
        except Exception:
            logger.debug("parse_pattern failed for %r", pattern_str, exc_info=True)
            return None

        for mv in pattern.metavars:
            constraint = mv.type_constraint
            if (constraint and not is_oracle_type_constraint(constraint)
                    and constraint.removeprefix("!") not in
                    ("int", "str", "call", "float", "identifier", "attr", "stmt")):
                return None

        temp_code, metavar_map = _build_metavar_map_and_replace(pattern, self.language)
        glob_name = None
        if self.language == "python":
            # Globs are emend syntax, so shield them before parsing Python.
            match = re.match(r"^(\s*(?:async\s+)?(?:def|class)\s+)([\w*?]+)", temp_code)
            if match:
                prefix, name = match.groups()
                rest = temp_code[match.end():]
                if "*" in name or "?" in name:
                    glob_name = name
                    name = "__GLOB_NAME__"
                    if not rest.lstrip().startswith("("):
                        rest = "(__META__GLOB_ELLIPSIS__)" + rest
                        metavar_map["__META__GLOB_ELLIPSIS__"] = MetaVar(
                            name="_GLOB_ELLIPSIS", ellipsis=True
                        )
                temp_code = prefix + name + rest
                if not temp_code.rstrip().endswith(":") and "\n" not in rest:
                    temp_code = temp_code.rstrip() + ":"

        # 3. Parse with tree-sitter via emend_core
        exts = get_extensions(self.language)
        ext = extension or (exts[0] if exts else "py")

        try:
            ir = emend_core.compile_pattern_treesitter(temp_code, ext)
            ir = self._fixup_ir(ir, metavar_map)
        except BUG_EXCEPTIONS:
            raise
        except Exception:
            logger.debug("compile_pattern_treesitter failed for %r", pattern_str, exc_info=True)
            return None

        if ir is not None and glob_name is not None:
            ir["name"] = {"type": "name_glob", "value": glob_name}
        return ir

    def _fixup_ir(self, ir: dict | list | str, metavar_map: dict[str, MetaVar]):
        if isinstance(ir, list):
            return [self._fixup_ir(item, metavar_map) for item in ir]
        if isinstance(ir, str):
            if ir in metavar_map:
                mv = metavar_map[ir]
                return mv.name
            return ir
        if not isinstance(ir, dict):
            return ir
        if ir.get("type") == "unsupported":
            raise ValueError("Unsupported pattern syntax")
        # Concrete grammars can put a placeholder in a text or value leaf
        # instead of an identifier, e.g. inside an HTML element.
        if ir.get("type") in ("name", "syntax"):
            val = ir.get("text") if ir["type"] == "syntax" else ir.get("value")
            if val == "__EMEND_SPREAD__":
                return {"type": "ellipsis"}
            if isinstance(val, str) and val in metavar_map:
                mv = metavar_map[val]
                if mv.name == "_":
                    return {"type": "any_expr"}

                tc = mv.type_constraint
                if tc and tc.removeprefix("!") in ("int", "str", "call", "float", "identifier", "attr", "stmt"):
                    return {"type": "type_constraint", "kind": tc, "name": mv.name}
                return {"type": "ellipsis" if mv.ellipsis else "metavar", "name": mv.name}

        # Recursively fixup all fields
        new_ir = {}
        for k, v in ir.items():
            if k == "names" and ir.get("type") in ("global", "nonlocal"):
                new_ir[k] = [
                    {"type": "metavar", "name": metavar_map[name].name}
                    if name in metavar_map else name for name in v
                ]
            elif k in ("name", "module", "asname") and isinstance(v, str) and v in metavar_map:
                # Fields that expect a name string but got a placeholder
                new_ir[k] = (metavar_map[v].name if ir.get("type") in ("star", "double_star")
                             else {"type": "metavar", "name": metavar_map[v].name})
            elif k == "value" and isinstance(v, str) and v in metavar_map:
                # 'value' usually expects an IR dict, but might have got a placeholder string
                # We fix it up by treating it as a Name node and then fixing that
                new_ir[k] = self._fixup_ir({"type": "name", "value": v}, metavar_map)
            else:
                new_ir[k] = self._fixup_ir(v, metavar_map)

        if new_ir.get("type") in ("pair", "spread"):
            value = new_ir.get("key" if new_ir["type"] == "pair" else "value")
            if isinstance(value, dict) and value.get("type") == "ellipsis":
                return value

        if new_ir.get("type") in ("funcdef", "lambda"):
            # Parameters use ParamPattern rather than expression captures.
            for index, param in enumerate(new_ir["params"]):
                kind = param.get("type")
                keyword_name = ir["params"][index].get("keyword_only_name")
                param.pop("keyword_only_name", None)
                if keyword_name in metavar_map:
                    kind = "ellipsis" if metavar_map[keyword_name].ellipsis else "any_expr"
                if new_ir["type"] == "funcdef" and kind in ("star", "double_star"):
                    mv = metavar_map.get(ir["params"][index].get("name"))
                    kind = "ellipsis" if mv and mv.ellipsis else "any_expr"
                elif kind in ("star", "double_star") and ir["params"][index].get("name") not in metavar_map:
                    param.pop("name", None)
                if kind in ("metavar", "any_expr", "ellipsis"):
                    new_ir["params"][index] = {
                        "type": "ellipsis" if kind == "ellipsis" else "any"
                    }

        # Post-process call args for ellipsis
        if new_ir.get("type") == "call" and "args" in new_ir:
            new_ir["exact_args"] = not any(
                isinstance(arg, dict) and arg.get("type") == "ellipsis"
                for arg in new_ir["args"]
            )

        return new_ir


# ---------------------------------------------------------------------------
# Plugin registry and loader
# ---------------------------------------------------------------------------

def _get_comment_prefix(language: str) -> str:
    """Return the line-comment prefix for *language*.

    Delegates to ``language_registry.get_comment_prefix``, which reads from
    the language's ``config.toml`` and falls back to ``"#"``.
    """
    from emend.language_registry import get_comment_prefix

    try:
        return get_comment_prefix(language)
    except BUG_EXCEPTIONS:
        raise
    except Exception:
        logger.debug("get_comment_prefix failed for %s", language, exc_info=True)
        return "#"


def _load_plugin_file(language: str, plugin_py: "Path") -> "LanguagePlugin | None":
    """Try to load a ``LanguagePlugin`` from a ``plugin.py`` path.

    Returns ``None`` if the file does not exist or has no ``create_plugin``
    function.
    """
    import importlib.util
    if not plugin_py.is_file():
        return None
    spec = importlib.util.spec_from_file_location(
        f"emend.plugins.{language}", plugin_py
    )
    if spec and spec.loader:
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        if hasattr(mod, "create_plugin"):
            return mod.create_plugin()
    return None


def load_plugin(language: str) -> "LanguagePlugin":
    """Return a ``LanguagePlugin`` for *language*.

    Returns the full Python plugin for ``"python"``; for other languages,
    tries built-in plugin files and entry-point plugins before falling back
    to a generic stub with the correct comment prefix.
    """
    if language == "python":
        from emend.python_plugin import create_python_plugin
        return create_python_plugin()

    from emend.language_registry import _find_languages_dir, _discover_entry_point_languages

    # Import packaged plugins by name so relative imports and runtime
    # annotation resolution work, and Python can reuse the module.
    lang_dir = _find_languages_dir()
    if lang_dir and language.isidentifier() and (lang_dir / language / "plugin.py").is_file():
        from importlib import import_module

        return import_module(f"emend.languages.{language}.plugin").create_plugin()

    # Third-party entry points provide a directory, not a module name.
    ep_langs = _discover_entry_point_languages()
    if language in ep_langs:
        plugin = _load_plugin_file(language, ep_langs[language] / "plugin.py")
        if plugin is not None:
            return plugin

    return LanguagePlugin(
        import_handler=NoOpImportHandler(),
        comment_handler=RegexCommentHandler(language=language),
        pattern_compiler=TreeSitterPatternCompiler(language),
    )
