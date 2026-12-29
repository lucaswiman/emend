"""Component access, modification, and diff generation."""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import emend.emend_core as _rust

from ..component_selector import ExtendedSelector
from emend.edit_session import _generate_diff, read_source, write_source

_LIST_COMPONENTS = frozenset({"params", "decorators", "bases", "imports"})
_PARAMETER_KINDS = frozenset(
    {"POSITIONAL_ONLY", "POSITIONAL_OR_KEYWORD", "KEYWORD_ONLY"}
)


def _finish_transform(
    selector: ExtendedSelector, original: str, updated: str | None, apply: bool,
) -> str:
    if updated is None:
        name = ".".join(selector.symbol_path)
        raise ValueError(f"Overlapping edits to {selector.file_path}::{name}[{selector.component}]")
    if apply:
        write_source(selector.file_path, updated, extension=selector.extension)
    return _generate_diff(selector.file_path, original, updated)


def get_component(selector: ExtendedSelector) -> str:
    """Return a selected component's source text."""
    source_code = read_source(selector.file_path)

    if not selector.symbol_path and selector.component == "imports":
        from .project_iter import _get_imports
        return _get_imports(source_code, language=selector.language)
    return _rust.component_text(source_code, selector, selector.extension)


def declaration_components(
    selector: ExtendedSelector,
    source: str,
    allowed: set[tuple[str, ...]] | None,
    matching: str | None,
) -> Iterator[tuple[str, str]]:
    """Read all requested fields from one parse, with the same spans as edits."""
    from emend.ast_utils import matches_symbol_path
    from .patterns import _body_filter

    if selector.accessor is not None:
        raise ValueError("Declaration components do not support accessors")
    data = source.encode()
    contains = _body_filter(matching, selector.file_path, source, selector.language) if matching else None
    for item in _rust.declaration_ranges(source, selector.component, selector.extension):
        path = item["path"]
        if allowed is not None and tuple(path) not in allowed:
            continue
        if not matches_symbol_path(path, selector.symbol_path):
            continue
        name = ".".join(path)
        if item["declaration"] is None:
            raise ValueError(f"No reliable source range for {selector.file_path}::{name}")
        span = item["component"]
        if span and (contains is None or contains(item["declaration"])):
            yield name, data[slice(*span)].decode().strip()


def set_component(selector: ExtendedSelector, value: str, apply: bool = False) -> str:
    """Set value of component. Returns diff."""
    return set_components([selector], value, apply)


def set_components(selectors: list[ExtendedSelector], value: str, apply: bool) -> str:
    """Set the same field on one file's matching symbols."""
    from emend.language_registry import load_config

    selector = selectors[0]
    ext = selector.extension
    source_code = read_source(selector.file_path)

    if load_config(selector.language).get("symbols", {}).get("namespaces"):
        new_code = _rust.set_declaration_components(source_code, selectors, value, ext)
    else:
        replacement = value
        stripped = value.strip()
        if selector.component == "returns" and stripped and not stripped.startswith("->"):
            replacement = f" -> {stripped}"
        elif (selector.component == "decorators" and stripped
              and not stripped.startswith("@") and "\n" not in stripped):
            replacement = f"@{stripped}"
        elif selector.component == "body" and not value.startswith("\n"):
            replacement = "\n    " + stripped.replace("\n", "\n    ")
        transform = _rust.PyFileTransform(source_code)
        for target in selectors:
            start, end = _rust.require_component_range(source_code, target, ext)
            transform.replace_range(start, end, replacement)
        new_code = transform.apply()

    return _finish_transform(selector, source_code, new_code, apply)


def _parameter_insertion(
    items_info: list[tuple[str, int, int]],
    insert_idx: int,
    value: str,
    target_kind: str | None,
) -> tuple[int, str]:
    """Place a parameter within Python's legal signature partitions."""
    names = [item[0] for item in items_info]
    positional_separator = names.index("/") if "/" in names else None
    keyword_separator = names.index("*") if "*" in names else None
    vararg = next(
        (
            i
            for i, name in enumerate(names)
            if name.startswith("*") and not name.startswith("**") and name != "*"
        ),
        None,
    )
    kwarg = next(
        (i for i, name in enumerate(names) if name.startswith("**")), None
    )

    if target_kind == "POSITIONAL_ONLY":
        if positional_separator is None:
            return 0, f"{value}, /"
        return min(insert_idx, positional_separator), value

    if target_kind == "KEYWORD_ONLY":
        if keyword_separator is None and vararg is None:
            return kwarg if kwarg is not None else len(items_info), f"*, {value}"
        boundary = keyword_separator if keyword_separator is not None else vararg
        assert boundary is not None
        insert_idx = max(insert_idx, boundary + 1)
        if kwarg is not None:
            insert_idx = min(insert_idx, kwarg)
        return insert_idx, value

    # An unclassified parameter appended after ``*`` is keyword-only; only
    # **kwargs is an unconditional end-of-signature boundary.  The explicit
    # POSITIONAL_OR_KEYWORD mode must also stay before the other partitions.
    if target_kind is None:
        if kwarg is not None:
            insert_idx = min(insert_idx, kwarg)
        return insert_idx, value

    if keyword_separator is not None:
        insert_idx = min(insert_idx, keyword_separator)
    elif vararg is not None:
        insert_idx = min(insert_idx, vararg)
    if kwarg is not None:
        insert_idx = min(insert_idx, kwarg)
    if positional_separator is not None:
        insert_idx = max(insert_idx, positional_separator + 1)
    return insert_idx, value


def _list_insertion(component: str, value: str, *, before: bool) -> str:
    if component == "decorators":
        return f"@{value}\n" if before else f"\n@{value}"
    return f"{value}, " if before else f", {value}"


def add_to_component(
    selector: ExtendedSelector,
    value: str,
    position: int = -1,
    before: str | None = None,
    after: str | None = None,
    apply: bool = False,
    kind: str | None = None,
) -> str:
    """Add item to list component. Returns diff."""
    # Validate mutually exclusive position options
    if before is not None and after is not None:
        raise ValueError("Cannot specify both --before and --after")

    # Validate that component is a list type
    if selector.component not in _LIST_COMPONENTS:
        raise ValueError(f"Component '{selector.component}' is not a list component")

    # Validate that accessor is None
    if selector.accessor is not None:
        raise ValueError("add_to_component requires accessor must be None")

    # Validate kind parameter
    if kind is not None:
        if selector.component != "params":
            raise ValueError("'kind' parameter can only be used with 'params' component")
        if kind not in _PARAMETER_KINDS:
            allowed = ", ".join(sorted(_PARAMETER_KINDS))
            raise ValueError(f"Invalid kind value: {kind}. Must be one of: {allowed}")

    source_code = read_source(selector.file_path)
    ext = selector.extension

    from .project_iter import _add_import_text
    # Handle module-level imports component
    if selector.component == "imports" and not selector.symbol_path:
        return _add_import_text(value, position, Path(selector.file_path), apply, source_code,
                                language=selector.language, extension=ext)

    items_info = _rust.get_symbol_component_list_items(
        source_code,
        selector.symbol_path,
        selector.component,
        ext=ext,
    )

    if items_info is None:
        _rust.require_component_range(source_code, selector, ext)
        raise ValueError(f"Cannot list items of {selector.component}")

    # Calculate insertion index in the items list
    items = [item[0] for item in items_info]
    if before is not None:
        try:
            insert_idx = items.index(before)
        except ValueError as error:
            raise ValueError(
                f"{selector.component.capitalize()[:-1]} '{before}' not found"
            ) from error
    elif after is not None:
        try:
            insert_idx = items.index(after) + 1
        except ValueError as error:
            raise ValueError(
                f"{selector.component.capitalize()[:-1]} '{after}' not found"
            ) from error
    elif position == -1:
        insert_idx = len(items)
    elif position < -1:
        raise ValueError("position must be -1 or a non-negative index")
    else:
        insert_idx = position

    transform = _rust.PyFileTransform(source_code)

    val_to_add = value.strip()
    if selector.component == "decorators" and val_to_add.startswith("@"):
        val_to_add = val_to_add[1:]

    if not items_info:
        replacement = val_to_add
        if selector.component == "decorators":
            replacement = f"@{val_to_add}\n"
        elif selector.component == "bases":
            replacement = f"({val_to_add})"
        elif selector.component == "params":
            target_kind = kind or selector.pseudo_class
            if target_kind == "KEYWORD_ONLY":
                replacement = f"*, {val_to_add}"
            elif target_kind == "POSITIONAL_ONLY":
                replacement = f"{val_to_add}, /"
            else:
                replacement = val_to_add
        
        cont_start, cont_end = _rust.require_component_range(source_code, selector, ext)
        transform.replace_range(cont_start, cont_end, replacement)
    else:
        if selector.component == "params":
            insert_idx, val_to_add = _parameter_insertion(
                items_info, insert_idx, val_to_add, kind or selector.pseudo_class
            )

        if insert_idx >= len(items_info):
            transform.insert_after(
                items_info[-1][2],
                _list_insertion(selector.component, val_to_add, before=False),
            )
        else:
            transform.insert_before(
                items_info[insert_idx][1],
                _list_insertion(selector.component, val_to_add, before=True),
            )

    return _finish_transform(selector, source_code, transform.apply(), apply)


def remove_component(selector: ExtendedSelector, apply: bool = False) -> str:
    """Remove component or item. Returns diff."""
    from .patterns import remove_symbol

    if selector.component is None:
        return remove_symbol(selector, apply=apply)

    if selector.component in ("body", "proof", "statement"):
        raise ValueError(f"Cannot remove {selector.component} component")

    source_code = read_source(selector.file_path)

    start_byte, end_byte = _rust.require_component_range(source_code, selector, selector.extension)
    transform = _rust.PyFileTransform(source_code)
    source_bytes = source_code.encode("utf-8")

    if selector.accessor is not None:
        i = end_byte
        while i < len(source_bytes) and source_bytes[i : i + 1] in (
            b" ", b"\t", b"\n", b"\r"
        ):
            i += 1

        if i < len(source_bytes) and source_bytes[i : i + 1] == b",":
            j = i + 1
            while j < len(source_bytes) and source_bytes[j : j + 1] in (b" ", b"\t"):
                j += 1
            transform.remove_range(start_byte, j)
        else:
            i = start_byte
            while i > 0 and source_bytes[i - 1 : i] in (
                b" ", b"\t", b"\n", b"\r"
            ):
                i -= 1

            if i > 0 and source_bytes[i - 1 : i] == b",":
                j = i - 1
                while j > 0 and source_bytes[j - 1 : j] in (b" ", b"\t"):
                    j -= 1
                transform.remove_range(j, end_byte)
            else:
                if selector.component == "decorators":
                    i = start_byte
                    while i > 0 and source_bytes[i - 1 : i] not in (b"\n", b"\r", b"@"):
                        i -= 1
                    if i > 0 and source_bytes[i - 1 : i] == b"@":
                        i -= 1

                    j = end_byte
                    while j < len(source_bytes) and source_bytes[j : j + 1] in (b" ", b"\t"):
                        j += 1
                    if j < len(source_bytes) and source_bytes[j : j + 1] in (b"\n", b"\r"):
                        j += 1
                        if source_bytes[j - 1 : j + 1] == b"\r\n":
                            j += 1
                    transform.remove_range(i, j)
                else:
                    transform.remove_range(start_byte, end_byte)
    else:
        if selector.component == "returns":
            transform.remove_range(start_byte, end_byte)
        elif selector.component == "bases":
            i = start_byte
            while i > 0 and source_bytes[i - 1 : i] in (b" ", b"\t"):
                i -= 1

            j = end_byte
            while j < len(source_bytes) and source_bytes[j : j + 1] in (b" ", b"\t"):
                j += 1

            if (
                i > 0
                and source_bytes[i - 1 : i] == b"("
                and j < len(source_bytes)
                and source_bytes[j : j + 1] == b")"
            ):
                transform.remove_range(i - 1, j + 1)
            else:
                transform.remove_range(start_byte, end_byte)
        else:
            transform.remove_range(start_byte, end_byte)

    return _finish_transform(selector, source_code, transform.apply(), apply)


def _extract_string_content_from_text(text: str, ext: str = "py") -> str | None:
    """Extract the inner content of a string literal from source text.

    For a string like ``"MyClass"`` or ``'MyClass'`` returns ``MyClass``.
    Returns None for non-string text or complex strings that cannot be
    trivially unwrapped (f-strings, concatenated strings).
    """
    import emend.emend_core as _rust
    return _rust.parse_string_literal(text, ext)
