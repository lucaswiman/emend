"""Tests for extended selector parsing."""
import pytest
from emend.component_selector import parse_extended_selector, ExtendedSelector


@pytest.mark.parametrize("query, expected", [
    ("file.py::func", ExtendedSelector("file.py", ["func"])),
    ("file.py::Class.method", ExtendedSelector("file.py", ["Class", "method"])),
    ("src/module/file.py::func[params]",
     ExtendedSelector("src/module/file.py", ["func"], "params")),
    ("file.py:42", ExtendedSelector("file.py", [], line_start=42, line_end=42)),
    ("file.py:10-20", ExtendedSelector("file.py", [], line_start=10, line_end=20)),
    ("path.to.file.SomeSymbol", ExtendedSelector("", ["path", "to", "file", "SomeSymbol"])),
    ("path.to.file.SomeSymbol[params][0]",
     ExtendedSelector("", ["path", "to", "file", "SomeSymbol"], "params", 0)),
])
def test_selector_structure(query, expected):
    assert parse_extended_selector(query) == expected


@pytest.mark.parametrize("component", ["params", "returns", "decorators", "bases", "body"])
def test_components(component):
    assert parse_extended_selector(f"file.py::func[{component}]") == ExtendedSelector(
        "file.py", ["func"], component,
    )


@pytest.mark.parametrize("pseudo_class", [
    None, "KEYWORD_ONLY", "POSITIONAL_ONLY", "POSITIONAL_OR_KEYWORD",
])
@pytest.mark.parametrize("component, accessor", [("params", None), ("params", "ctx"), ("decorators", 0)])
def test_accessor_and_pseudo_class(component, accessor, pseudo_class):
    query = f"file.py::func[{component}]"
    if accessor is not None:
        query += f"[{accessor}]"
    if pseudo_class is not None:
        query += f":{pseudo_class}"
    assert parse_extended_selector(query) == ExtendedSelector(
        "file.py", ["func"], component, accessor, pseudo_class,
    )


def test_extended_selector_line_range():
    """ExtendedSelector has line_range property."""
    sel = ExtendedSelector(
        file_path="test.py", symbol_path=[], line_start=10, line_end=20,
    )
    assert sel.line_range == (10, 20)


def test_extended_selector_line_range_none():
    """line_range is None when line_start/end not set."""
    sel = ExtendedSelector(file_path="test.py", symbol_path=["func"])
    assert sel.line_range is None


# ---------------------------------------------------------------------------
# Accessors that spell a component keyword
# ---------------------------------------------------------------------------

_COMPONENT_KEYWORDS = ["params", "returns", "decorators", "bases", "body", "imports"]


@pytest.mark.parametrize("accessor", _COMPONENT_KEYWORDS)
@pytest.mark.parametrize("component", ["params", "decorators", "bases", "body"])
def test_accessor_spelling_a_component_keyword_is_still_an_accessor(component, accessor):
    """``[params][body]`` selects the parameter named ``body``.

    The bracket group directly after a component is always its accessor,
    whatever it spells; dropping it would widen the selector to the whole
    component (``edit rm f[params][body]`` would remove every parameter).
    """
    assert parse_extended_selector(f"file.py::func[{component}][{accessor}]") == ExtendedSelector(
        "file.py", ["func"], component, accessor,
    )


def test_accessor_spelling_a_component_keyword_keeps_its_pseudo_class():
    assert parse_extended_selector("a.py::Foo[params][params]:KEYWORD_ONLY") == ExtendedSelector(
        "a.py", ["Foo"], "params", "params", "KEYWORD_ONLY",
    )
    assert parse_extended_selector("pkg.mod.Foo[params][returns]") == ExtendedSelector(
        "", ["pkg", "mod", "Foo"], "params", "returns",
    )


@pytest.mark.parametrize("selector", [
    "a.py::Foo[params][body][0]",      # accessor, then a bracket that is no component
    "a.py::Foo[params][body][x]",
    "a.py::Foo[params][0][1]",
    "Foo[decorators][returns][x]",
])
def test_bracket_after_an_accessor_must_be_a_component(selector):
    with pytest.raises(ValueError):
        parse_extended_selector(selector)


def test_component_may_follow_an_accessor():
    """A further ``[component]`` after the accessor still parses (the first one wins)."""
    assert parse_extended_selector("a.py::Foo[params][0][body]") == ExtendedSelector(
        "a.py", ["Foo"], "params", 0,
    )
    assert parse_extended_selector("a.py::Foo[params][body][body]") == ExtendedSelector(
        "a.py", ["Foo"], "params", "body",
    )


_REQUEST_SOURCE = "def request(url, params, body=None, *, returns=1):\n    return url\n"


def _request_signature(path):
    """Positional and keyword-only parameter names of ``request`` in *path*."""
    import ast

    func = ast.parse(path.read_text()).body[0]
    return [a.arg for a in func.args.args], [a.arg for a in func.args.kwonlyargs]


@pytest.fixture
def request_file(tmp_path):
    path = tmp_path / "a.py"
    path.write_text(_REQUEST_SOURCE)
    return path


@pytest.mark.parametrize("name, expected", [
    ("params", "params"),
    ("body", "body=None"),
    ("returns", "returns=1"),
])
def test_find_parameter_named_like_a_component(request_file, name, expected):
    from typer.testing import CliRunner
    from emend.cli import app

    result = CliRunner().invoke(app, ["find", f"{request_file}::request[params][{name}]"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == expected


@pytest.mark.parametrize("name, positional, keyword_only", [
    ("params", ["url", "body"], ["returns"]),
    ("body", ["url", "params"], ["returns"]),
])
def test_edit_rm_parameter_named_like_a_component(request_file, name, positional, keyword_only):
    from typer.testing import CliRunner
    from emend.cli import app

    result = CliRunner().invoke(
        app, ["edit", "rm", f"{request_file}::request[params][{name}]", "--apply"],
    )
    assert result.exit_code == 0, result.output
    assert _request_signature(request_file) == (positional, keyword_only)


def test_edit_rm_keyword_only_parameter_named_like_a_component(request_file):
    """Only ``returns`` goes; the positional parameters stay.

    Compared as text: removing the last keyword-only parameter currently
    leaves the bare ``*`` behind, whatever the parameter is called.
    """
    from typer.testing import CliRunner
    from emend.cli import app

    result = CliRunner().invoke(
        app, ["edit", "rm", f"{request_file}::request[params][returns]", "--apply"],
    )
    assert result.exit_code == 0, result.output
    signature = request_file.read_text().splitlines()[0]
    assert signature.startswith("def request(url, params, body=None")
    assert "returns" not in signature


@pytest.mark.parametrize("name, positional, keyword_only", [
    ("params", ["url", "query", "body"], ["returns"]),
    ("body", ["url", "params", "payload"], ["returns"]),
    ("returns", ["url", "params", "body"], ["result"]),
])
def test_edit_set_parameter_named_like_a_component(request_file, name, positional, keyword_only):
    from typer.testing import CliRunner
    from emend.cli import app

    replacement = {"params": "query", "body": "payload=None", "returns": "result=1"}[name]
    result = CliRunner().invoke(
        app,
        ["edit", "set", f"{request_file}::request[params][{name}]", replacement, "--apply"],
    )
    assert result.exit_code == 0, result.output
    assert _request_signature(request_file) == (positional, keyword_only)


def test_edit_rm_rejects_bracket_after_accessor(request_file):
    """``[params][body][0]`` used to be a parse error; it must not edit anything."""
    from typer.testing import CliRunner
    from emend.cli import app

    result = CliRunner().invoke(
        app, ["edit", "rm", f"{request_file}::request[params][body][0]", "--apply"],
    )
    assert result.exit_code != 0
    assert request_file.read_text() == _REQUEST_SOURCE
