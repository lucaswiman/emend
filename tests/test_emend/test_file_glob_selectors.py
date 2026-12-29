"""Tests for file glob selectors and compositionality improvements."""

import json
import pytest
from typer.testing import CliRunner
from pathlib import Path
from emend.cli import app
from emend.component_selector import parse_extended_selector, ExtendedSelector
from emend.transform import cmd_lookup, cmd_edit, cmd_add


# ============================================================================
# ExtendedSelector file glob methods
# ============================================================================


class TestExtendedSelectorFileGlob:
    @pytest.mark.parametrize("selector, expected", [
        ("*.py::func", True),
        ("**/*.py::func", True),
        ("test_?.py::func", True),
        ("file.py::func", False),
        ("file.py::Test*", False),
    ])
    def test_has_file_glob(self, selector, expected):
        assert parse_extended_selector(selector).has_file_glob() is expected

    def test_expand_file_glob(self, tmp_path):
        (tmp_path / "a.py").write_text("x = 1\n")
        (tmp_path / "b.py").write_text("y = 2\n")
        (tmp_path / "c.txt").write_text("not python\n")

        sel = ExtendedSelector(file_path=str(tmp_path / "*.py"), symbol_path=["x"])
        result = sel.expand_file_glob()
        assert len(result) == 2
        assert all(f.endswith(".py") for f in result)

    def test_expand_file_glob_no_matches(self, tmp_path):
        sel = ExtendedSelector(file_path=str(tmp_path / "nonexistent_*.py"), symbol_path=[])
        with pytest.raises(FileNotFoundError, match="No files match"):
            sel.expand_file_glob()

    def test_expand_file_glob_recursive(self, tmp_path):
        (tmp_path / "sub").mkdir()
        (tmp_path / "a.py").write_text("x = 1\n")
        (tmp_path / "sub" / "b.py").write_text("y = 2\n")

        sel = ExtendedSelector(file_path=str(tmp_path / "**/*.py"), symbol_path=["x"])
        result = sel.expand_file_glob()
        assert len(result) == 2

    @pytest.mark.parametrize(
        ("language", "expected"),
        [
            (None, {".py", ".ts", ".rs"}),
            ("python", {".py"}),
            ("typescript", {".ts"}),
            ("rust", {".rs"}),
        ],
    )
    def test_expand_file_glob_language_filter(self, tmp_path, language, expected):
        for name in ("a.py", "b.ts", "c.rs", "notes.txt"):
            (tmp_path / name).write_text("x = 1\n")

        sel = ExtendedSelector(file_path=str(tmp_path / "*"), symbol_path=[])
        result = sel.expand_file_glob(language=language)
        assert {Path(path).suffix for path in result} == expected

    def test_with_file_path(self):
        sel = ExtendedSelector(
            file_path="**/*.py",
            symbol_path=["func"],
            component="params",
            accessor="x",
        )
        concrete = sel.with_file_path("specific.py")
        assert concrete.file_path == "specific.py"
        assert concrete.symbol_path == ["func"]
        assert concrete.component == "params"
        assert concrete.accessor == "x"

    def test_parse_glob_selector(self):
        sel = parse_extended_selector("**/*.py::TestClass")
        assert sel.file_path == "**/*.py"
        assert sel.symbol_path == ["TestClass"]
        assert sel.has_file_glob()

    def test_parse_glob_selector_with_component(self):
        sel = parse_extended_selector("test_*.py::func[params]")
        assert sel.file_path == "test_*.py"
        assert sel.symbol_path == ["func"]
        assert sel.component == "params"
        assert sel.has_file_glob()


# ============================================================================
# cmd_lookup with file globs
# ============================================================================


class TestLookupFileGlob:
    def test_lookup_glob_show_source(self, tmp_path):
        (tmp_path / "a.py").write_text("def hello():\n    return 'a'\n")
        (tmp_path / "b.py").write_text("def hello():\n    return 'b'\n")

        result = cmd_lookup(
            file_or_pattern=str(tmp_path / "*.py"),
            selector_str=f"{tmp_path / '*.py'}::hello",
        )
        assert "return 'a'" in result
        assert "return 'b'" in result

    def test_lookup_glob_get_component(self, tmp_path):
        (tmp_path / "a.py").write_text("def hello(x: int):\n    pass\n")
        (tmp_path / "b.py").write_text("def hello(y: str):\n    pass\n")

        result = cmd_lookup(
            file_or_pattern=str(tmp_path / "*.py"),
            selector_str=f"{tmp_path / '*.py'}::hello[params]",
        )
        assert "x: int" in result
        assert "y: str" in result

    def test_lookup_glob_skips_missing_symbols(self, tmp_path):
        (tmp_path / "a.py").write_text("def hello():\n    pass\n")
        (tmp_path / "b.py").write_text("def other():\n    pass\n")

        result = cmd_lookup(
            file_or_pattern=str(tmp_path / "*.py"),
            selector_str=f"{tmp_path / '*.py'}::hello",
        )
        assert "hello" in result
        assert "other" not in result

    def test_lookup_glob_no_matches_raises(self, tmp_path):
        (tmp_path / "a.py").write_text("x = 1\n")

        with pytest.raises(ValueError, match="No symbols found"):
            cmd_lookup(
                file_or_pattern=str(tmp_path / "*.py"),
                selector_str=f"{tmp_path / '*.py'}::nonexistent",
            )

    def test_lookup_glob_with_symbol_wildcard(self, tmp_path):
        """Both file glob + symbol wildcard should work."""
        (tmp_path / "a.py").write_text("def test_one():\n    pass\ndef test_two():\n    pass\n")
        (tmp_path / "b.py").write_text("def test_three():\n    pass\n")

        result = cmd_lookup(
            file_or_pattern=str(tmp_path / "*.py"),
            selector_str=f"{tmp_path / '*.py'}::test_*",
        )
        assert "test_one" in result
        assert "test_two" in result
        assert "test_three" in result

    def test_lookup_glob_line_selector_rejected(self, tmp_path):
        """Line selectors with globs should be rejected."""
        (tmp_path / "a.py").write_text("x = 1\n")

        with pytest.raises(ValueError, match="Line selectors cannot be combined"):
            cmd_lookup(
                file_or_pattern=str(tmp_path),
                selector_str=f"{tmp_path / '*.py'}:10",
            )

    def test_lookup_query_mode_with_glob(self, tmp_path):
        """Query mode (with --kind etc.) should support globs in file_or_pattern."""
        (tmp_path / "a.py").write_text("def hello():\n    pass\n\ndef world():\n    pass\n")
        (tmp_path / "b.py").write_text("class Foo:\n    pass\n")

        result = cmd_lookup(
            file_or_pattern=str(tmp_path / "*.py"),
            kind=["function"],
            count=True,
        )
        assert result.strip() == "2"

    @pytest.mark.parametrize("filters", [{}, {"kind": ["method"]}])
    def test_wildcard_query_only_reports_selected_symbols(self, tmp_path, filters):
        path = tmp_path / "a.py"
        path.write_text(
            "class A:\n    def f(self): pass\n\nclass B:\n    def g(self): pass\n"
        )
        result = cmd_lookup(str(path), f"{path}::A.*", paths_only=True, **filters)
        assert result.splitlines() == [f"{path}::A.f"]

    def test_directory_summary_skips_undecodable_files(self, tmp_path):
        (tmp_path / "a.py").write_text("def first(): pass\n")
        (tmp_path / "b.py").write_bytes(b'x = "\xe9"\n')
        (tmp_path / "c.py").write_text("def last(): pass\n")
        result = CliRunner().invoke(app, ["find", str(tmp_path), "--output=summary"])
        assert result.exit_code == 0, result.output
        assert "first" in result.stdout and "last" in result.stdout
        single = CliRunner().invoke(app, ["find", str(tmp_path / "b.py"), "--output=summary"])
        assert single.exit_code == 2


# ============================================================================
# cmd_edit with file globs
# ============================================================================


class TestEditFileGlob:
    @pytest.mark.parametrize("returns_filter", [None, ["str"]])
    def test_edit_glob_returns(self, tmp_path, returns_filter):
        (tmp_path / "a.py").write_text("def hello() -> str:\n    return 'hi'\n")
        (tmp_path / "b.py").write_text("def hello() -> str:\n    return 'bye'\n")
        (tmp_path / "c.py").write_text("def other() -> str:\n    pass\n")

        result = cmd_edit(
            selector_str=f"{tmp_path / '*.py'}::hello[returns]",
            value="int",
            apply=True,
            returns_filter=returns_filter,
        )
        for name, greeting in (("a.py", "hi"), ("b.py", "bye")):
            assert (tmp_path / name).read_text() == f"def hello() -> int:\n    return '{greeting}'\n"
        assert result.count("+def hello() -> int:") == 2
        assert (tmp_path / "c.py").read_text() == "def other() -> str:\n    pass\n"

    def test_component_matching_does_not_select_a_different_overload(self, tmp_path):
        path = tmp_path / "a.py"
        path.write_text(
            "@overload\ndef f(x: int) -> int: ...\n"
            "@overload\ndef f(x: bytes) -> str: ...\n"
        )
        result = CliRunner().invoke(app, [
            "find", f"{path}::*[returns]", "--matching", "bytes", "-o", "json",
        ])
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == []

    def test_returns_filter_edits_a_repeated_path_once(self, tmp_path):
        """Overloads share a path, which selects the first definition."""
        path = tmp_path / "a.py"
        path.write_text(
            "@overload\ndef f(x: int) -> str: ...\n"
            "@overload\ndef f(x: bytes) -> str: ...\n"
            "def g() -> str: ...\n"
            "@overload\ndef h(x: int) -> bool: ...\n"
            "@overload\ndef h(x: bytes) -> str: ...\n"
        )
        cmd_edit(f"{path}::*[returns]", "int", apply=True, returns_filter=["str"])
        assert path.read_text() == (
            "@overload\ndef f(x: int) -> int: ...\n"
            "@overload\ndef f(x: bytes) -> str: ...\n"
            "def g() -> int: ...\n"
            "@overload\ndef h(x: int) -> bool: ...\n"
            "@overload\ndef h(x: bytes) -> str: ...\n"
        )

    @pytest.mark.parametrize("returns_filter", [None, ["str"]])
    def test_edit_glob_no_match(self, tmp_path, returns_filter):
        (tmp_path / "a.py").write_text("x = 1\n")

        with pytest.raises(ValueError, match="No symbols found"):
            cmd_edit(
                selector_str=f"{tmp_path / '*.py'}::nonexistent[returns]",
                value="int",
                returns_filter=returns_filter,
            )


# ============================================================================
# cmd_add with file globs
# ============================================================================


class TestAddFileGlob:
    def test_returns_filter_cannot_add_unconditional_imports(self, tmp_path):
        path = tmp_path / "foo.py"
        original = "def foo() -> int: return 0\n"
        path.write_text(original)
        with pytest.raises(ValueError, match="--returns"):
            cmd_add(f"{tmp_path}/*.py::[imports]", "import math", returns_filter=["str"], apply=True)
        assert path.read_text() == original

    def test_add_glob_decorator(self, tmp_path):
        (tmp_path / "a.py").write_text("def hello():\n    pass\n")
        (tmp_path / "b.py").write_text("def hello():\n    pass\n")

        result = cmd_add(
            selector_str=f"{tmp_path / '*.py'}::hello[decorators]",
            value="@staticmethod",
            apply=True,
        )
        assert "@staticmethod" in (tmp_path / "a.py").read_text()
        assert "@staticmethod" in (tmp_path / "b.py").read_text()


# ============================================================================
# --in selector support
# ============================================================================



# ============================================================================
# --matching flag
# ============================================================================


def test_typescript_return_annotation_and_parameters_are_distinct(tmp_path):
    path = tmp_path / "test.ts"
    path.write_text("function greet(name: string): string { return name; }\n")
    out = CliRunner().invoke(app, ["find", str(path), "--kind=function", "--output=json"])
    assert out.exit_code == 0, out.output
    row, = json.loads(out.stdout)
    assert row["returns"] == "string"
    assert row["parameters"] == ["name: string"]


class TestMatchingFlag:
    def test_glob_matching_selects_only_symbols_containing_the_pattern(self, tmp_path):
        (tmp_path / "a.py").write_text("def a():\n    print(1)\n\ndef b():\n    pass\n")
        (tmp_path / "b.py").write_text("def b():\n    print(2)\n")
        (tmp_path / "c.py").write_text("x = 1\n")
        scope = str(tmp_path / "*.py")
        result = cmd_lookup(scope, f"{scope}::*", matching="print($X)")
        assert "print(1)" in result and "print(2)" in result and "pass" not in result
        assert cmd_lookup(scope, f"{scope}::a", matching="print($X)").strip() == "def a():\n    print(1)"


# ============================================================================
# --output-selectors flag
# ============================================================================


class TestOutputSelectors:
    def test_output_selectors_find(self, tmp_path):
        """Test that --output-selectors outputs selectors instead of line numbers."""
        test_file = tmp_path / "test.py"
        test_file.write_text(
            "def hello():\n    print('hi')\n\n"
            "def world():\n    print('bye')\n"
        )

        from emend.transform import find_pattern
        from emend.ast_utils import find_nested_definitions, find_symbol_by_line

        matches = find_pattern("print($X)", str(test_file))
        assert len(matches) == 2

        # Verify that find_symbol_by_line correctly maps lines to symbols
        symbols = find_nested_definitions(str(test_file))
        sym1 = find_symbol_by_line(symbols, matches[0].line)
        sym2 = find_symbol_by_line(symbols, matches[1].line)
        assert sym1 is not None
        assert sym2 is not None
        assert sym1.path == ["hello"]
        assert sym2.path == ["world"]


# ============================================================================
# Validation: reject file globs in non-applicable commands
# ============================================================================


class TestRejectFileGlobs:
    def test_reject_glob_find_references(self):
        from emend.cli_base import _reject_file_glob
        with pytest.raises(ValueError, match="not supported for find-references"):
            _reject_file_glob("**/*.py::func", "find-references")

    def test_reject_glob_rename(self):
        from emend.cli_base import _reject_file_glob
        with pytest.raises(ValueError, match="not supported for rename"):
            _reject_file_glob("*.py::func", "rename")

    def test_reject_glob_move(self):
        from emend.cli_base import _reject_file_glob
        with pytest.raises(ValueError, match="not supported for move"):
            _reject_file_glob("**/*.py::func", "move")

    def test_reject_glob_callers(self):
        from emend.cli_base import _reject_file_glob
        with pytest.raises(ValueError, match="not supported for callers"):
            _reject_file_glob("*.py::func", "callers")

    def test_reject_glob_callees(self):
        from emend.cli_base import _reject_file_glob
        with pytest.raises(ValueError, match="not supported for callees"):
            _reject_file_glob("*.py::func", "callees")

    def test_no_reject_for_concrete_path(self):
        from emend.cli_base import _reject_file_glob
        # Should not raise for concrete paths
        _reject_file_glob("file.py::func", "find-references")

    def test_no_reject_symbol_wildcard(self):
        from emend.cli_base import _reject_file_glob
        # Symbol wildcards are fine (the * is after ::)
        _reject_file_glob("file.py::Test*", "find-references")


# ============================================================================
# resolve_files helper
# ============================================================================


class TestResolveFiles:
    def test_resolve_many_files_uses_default_for_empty_paths(self, tmp_path):
        from emend.cli_base import resolve_many_files

        default_file = tmp_path / "default.py"
        default_file.write_text("x = 1\n")

        files, is_multi = resolve_many_files([], default=str(default_file))

        assert files == [default_file]
        assert not is_multi

    def test_resolve_directory(self, tmp_path):
        from emend.cli_base import resolve_files
        (tmp_path / "a.py").write_text("x = 1\n")
        (tmp_path / "b.py").write_text("y = 2\n")
        (tmp_path / "sub").mkdir()
        (tmp_path / "sub" / "c.py").write_text("z = 3\n")

        files, is_multi = resolve_files(str(tmp_path))
        assert is_multi
        assert len(files) == 3

    def test_resolve_glob(self, tmp_path):
        from emend.cli_base import resolve_files
        (tmp_path / "a.py").write_text("x = 1\n")
        (tmp_path / "b.py").write_text("y = 2\n")
        (tmp_path / "c.txt").write_text("z = 3\n")

        files, is_multi = resolve_files(str(tmp_path / "*.py"))
        assert is_multi
        assert len(files) == 2

    def test_resolve_single_file(self, tmp_path):
        from emend.cli_base import resolve_files
        (tmp_path / "a.py").write_text("x = 1\n")

        files, is_multi = resolve_files(str(tmp_path / "a.py"))
        assert not is_multi
        assert len(files) == 1
