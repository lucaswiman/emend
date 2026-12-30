"""Immutable, file-independent views of native symbol records.

The syntax collector and scope resolver have different contracts (notably
signature whitespace and parameter symbols). Normalize their records here,
without pretending those two native inventories are interchangeable.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields, replace


@dataclass(frozen=True, slots=True)
class SymbolProjection:
    name: str
    kind: str
    path: tuple[str, ...] = ()
    line: int = 0
    end_line: int = 0
    col_offset: int = 0
    start_byte: int | None = None
    end_byte: int | None = None
    signature: str | None = None
    type_annotation: str | None = None
    returns: str | None = None
    decorators: tuple[str, ...] = ()
    decorator_line_start: int | None = None
    param_names: tuple[str, ...] = ()
    parameters: tuple[str, ...] = ()
    bases: tuple[str, ...] = ()
    children: tuple['SymbolProjection', ...] = ()

    @classmethod
    def from_dict(cls, record: dict) -> 'SymbolProjection':
        values = {name: record[name] for name in _FIELDS if name in record}
        for name in ("path", "decorators", "param_names", "bases"):
            values[name] = tuple(record.get(name) or ())
        if "path" not in record:
            values["path"] = (record["name"],)
        values["children"] = project_symbols(record.get("children", ()))
        values["parameters"] = tuple(_extract_params_from_signature(record.get("signature")))
        return cls(**values)

    @property
    def local_name(self) -> str:
        return ".".join(self.path)

    def walk(self, depth=1, parent=None):
        """Lookup order and nearest enclosing class, excluding references."""
        if self.kind != "reference":
            yield self, depth, parent
            for child in self.children:
                yield from child.walk(depth + 1, self.name if self.kind == "class" else parent)

    def nested(self, max_depth=None):
        from emend.component_selector import NestedSymbol

        return NestedSymbol(
            self.name, self.kind, self.line, self.end_line, self.col_offset,
            list(self.path), list(self.decorators), self.decorator_line_start,
            list(self.param_names),
            [child.nested(None if max_depth is None else max_depth - 1)
             for child in self.children if child.kind not in ("variable", "reference")]
            if max_depth is None or max_depth > 0 else [],
            start_byte=self.start_byte, end_byte=self.end_byte,
        )


_FIELDS = frozenset(field.name for field in fields(SymbolProjection))
_FIELD_ORDER = tuple(field.name for field in fields(SymbolProjection))
_TUPLE_FIELDS = frozenset({"path", "decorators", "param_names", "parameters", "bases"})


def project_symbols(records) -> tuple[SymbolProjection, ...]:
    return tuple(SymbolProjection.from_dict(record) for record in records)


def symbols_to_rows(symbols: tuple[SymbolProjection, ...]) -> list[list]:
    """Flatten projections to JSON-compatible rows, one value per field."""
    return [
        [
            symbols_to_rows(symbol.children) if name == "children"
            else list(getattr(symbol, name)) if name in _TUPLE_FIELDS
            else getattr(symbol, name)
            for name in _FIELD_ORDER
        ]
        for symbol in symbols
    ]


def symbols_from_rows(rows) -> tuple[SymbolProjection, ...]:
    """Rebuild projections written by :func:`symbols_to_rows`.

    Raises ``ValueError`` when *rows* does not have that exact shape.
    """
    if not isinstance(rows, list):
        raise ValueError("symbol rows must be a list")
    symbols = []
    for row in rows:
        if not isinstance(row, list) or len(row) != len(_FIELD_ORDER):
            raise ValueError("symbol row has the wrong shape")
        values = dict(zip(_FIELD_ORDER, row))
        for name in _TUPLE_FIELDS:
            if not isinstance(values[name], list):
                raise ValueError(f"symbol field {name} must be a list")
            values[name] = tuple(values[name])
        values["children"] = symbols_from_rows(values["children"])
        symbols.append(SymbolProjection(**values))
    return tuple(symbols)


def symbol_hierarchy(records, module_path: str, separator: str = "."):
    """Localize flat or nested resolver paths and attach missing-parent roots."""
    prefix = tuple(module_path.split(separator))
    symbols = {}

    def flatten(items):
        for item in items:
            yield item
            yield from flatten(item.children)

    for symbol in flatten(project_symbols(records)):
        path = symbol.path
        if path[:len(prefix)] == prefix:
            path = path[len(prefix):]
        if path:
            symbols[path] = replace(symbol, name=path[-1], path=path, children=())
    children = {path: [] for path in symbols}
    roots = []
    for path in sorted(symbols, key=len):
        (children[path[:-1]] if path[:-1] in symbols else roots).append(path)

    def build(path):
        return replace(symbols[path], children=tuple(build(child) for child in children[path]))

    return tuple(build(path) for path in roots)


@dataclass
class SymbolInfo:
    """Information about a discovered symbol."""

    path: str  # Full selector path like "file.py::Class.method"
    name: str
    kind: str  # 'class', 'function', 'async_function', 'method', 'async_method'
    line: int
    end_line: int
    decorators: list[str] = field(default_factory=list)
    parameters: list[str] = field(default_factory=list)
    returns: str | None = None
    parent: str | None = None
    bases: list[str] = field(default_factory=list)
    depth: int = 1
    # Preserve segment boundaries for quoted names containing dots.
    path_parts: tuple[str, ...] = field(default=(), compare=False, repr=False)
    span: tuple[int, int] | None = field(default=None, compare=False, repr=False)

    def to_dict(self) -> dict:
        """Convert to dictionary for JSON serialization."""
        required = ("path", "name", "kind", "line", "end_line")
        optional = ("decorators", "parameters", "returns", "parent", "bases")
        return {name: getattr(self, name) for name in (*required, *optional)
                if name in required or getattr(self, name)}


def _extract_params_from_signature(signature: str | None) -> list[str]:
    """Parse parameter strings from Rust signature like '(x: int, y, *args, **kwargs) -> str'."""
    if not signature:
        return []
    sig = signature.partition(" -> ")[0].strip()
    if sig.startswith("(") and sig.endswith(")"):
        sig = sig[1:-1]
    # Split on top-level commas only — a comma inside brackets/parens (e.g. in
    # ``b: Dict[str, int]`` or a default like ``x=(1, 2)``) is part of a single
    # parameter and must not split it.
    params: list[str] = []
    depth = 0
    current: list[str] = []
    for ch in sig:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            params.append("".join(current))
            current = []
            continue
        current.append(ch)
    params.append("".join(current))
    return [p.strip() for p in params if p.strip()]


def _symbol_info_view(symbols, filepath, depth=1, parent=None, *, names_only=False):
    return [
        SymbolInfo(
            path=f"{filepath}::{sym.local_name}", name=sym.name, kind=sym.kind,
            path_parts=sym.path,
            span=(sym.start_byte, sym.end_byte) if sym.start_byte is not None and sym.end_byte is not None else None,
            line=sym.line, end_line=sym.end_line,
            decorators=[f"@{dec}" for dec in sym.decorators],
            parameters=list(sym.param_names if names_only else sym.parameters),
            returns=sym.returns, parent=enclosing_class,
            bases=list(sym.bases), depth=level,
        )
        for root in symbols
        for sym, level, enclosing_class in root.walk(depth, parent)
    ]
