"""Tests for pattern parsing."""
import pytest
from emend.pattern import parse_pattern, MetaVar
from emend.transform import find_pattern


class TestPatternParsing:
    def test_simple_metavar(self):
        pat = parse_pattern("print($MSG)")
        assert len(pat.metavars) == 1
        assert pat.metavars[0].name == "MSG"

    def test_multiple_metavars(self):
        pat = parse_pattern("func($A, $B)")
        assert len(pat.metavars) == 2

    def test_ellipsis_metavar(self):
        pat = parse_pattern("func($...ARGS)")
        assert pat.metavars[0].ellipsis is True

    def test_anonymous_metavar(self):
        pat = parse_pattern("func($_, $X)")
        assert pat.metavars[0].name == "_"

    def test_typed_metavar(self):
        pat = parse_pattern("print($MSG:str)")
        assert pat.metavars[0].type_constraint == "str"

    def test_no_metavars(self):
        pat = parse_pattern("print('hello')")
        assert len(pat.metavars) == 0


class TestCompilePattern:
    """Tests for compile_pattern_to_rust_ir() function."""

    @pytest.mark.parametrize("pattern", ["f($X) blah", "return $X nonsense", "[x for x in]", "f("])
    def test_reject_malformed_pattern(self, pattern):
        from emend.pattern import compile_pattern_to_rust_ir

        assert compile_pattern_to_rust_ir(pattern) is None

    def test_compile_simple_call(self):
        """Compile a simple function call pattern."""
        from emend.pattern import compile_pattern_to_rust_ir

        ir = compile_pattern_to_rust_ir("print('hello')")
        assert ir is not None
        assert ir["type"] == "call"

    def test_compile_with_metavar(self):
        """Compile pattern with a single metavariable."""
        from emend.pattern import compile_pattern_to_rust_ir

        ir = compile_pattern_to_rust_ir("print($X)")
        assert ir is not None
        assert ir["type"] == "call"
        assert ir["args"][0] == {"type": "metavar", "name": "X"}

    def test_compile_multiple_metavars(self):
        """Compile pattern with multiple metavariables."""
        from emend.pattern import compile_pattern_to_rust_ir

        ir = compile_pattern_to_rust_ir("func($A, $B)")
        assert ir is not None
        assert len(ir["args"]) == 2

    def test_compile_ellipsis_returns_ir(self):
        """Compile ellipsis pattern returns IR with ellipsis node."""
        from emend.pattern import compile_pattern_to_rust_ir

        ir = compile_pattern_to_rust_ir("func($...ARGS)")
        assert ir is not None
        assert ir["type"] == "call"
        assert ir["args"][0] == {"type": "ellipsis", "name": "ARGS"}

    def test_compile_mixed_ellipsis_returns_ir(self):
        """Compile pattern with mixed captures returns correct IR."""
        from emend.pattern import compile_pattern_to_rust_ir

        ir = compile_pattern_to_rust_ir("func($X, $...REST)")
        assert ir is not None
        assert ir["args"][0] == {"type": "metavar", "name": "X"}
        assert ir["args"][1] == {"type": "ellipsis", "name": "REST"}

    def test_compile_dict_ellipsis_single(self):
        """A single dict with key:value plus ellipsis metavar compiles."""
        from emend.pattern import compile_pattern_to_rust_ir

        ir = compile_pattern_to_rust_ir('{"k": 1, $...A}')
        assert ir is not None
        assert ir["type"] == "dict"

    def test_compile_repeated_dict_ellipsis(self):
        """Same ellipsis metavar in two dict literals compiles correctly.

        Regression: the dict-context `: None` fix-up only processed the first
        occurrence of the placeholder, leaving later occurrences as bare
        identifiers (invalid dict syntax) so compilation returned None.
        """
        from emend.pattern import compile_pattern_to_rust_ir

        ir = compile_pattern_to_rust_ir('f({"k": 1, $...A}, {"k": 2, $...A})')
        assert ir is not None
        assert ir["type"] == "call"
        assert len(ir["args"]) == 2
        for arg in ir["args"]:
            assert arg["type"] == "dict"
            # Each dict should carry the ellipsis capture for A.
            assert any(
                el.get("type") == "ellipsis" and el.get("name") == "A"
                for el in arg["elements"]
            )


class TestOracleTypeConstraint:
    """Tests for :type[...] / :returns[...] oracle constraints in patterns."""

    def test_returns_single_level_nesting(self):
        pat = parse_pattern("$X:returns[Dict[str, int]]")
        assert pat.metavars[0].type_constraint == "returns[Dict[str, int]]"

    def test_returns_double_level_nesting(self):
        """Regression: two levels of bracket nesting must parse fully."""
        pat = parse_pattern("$X:returns[Dict[str, List[int]]]")
        assert pat.metavars[0].type_constraint == "returns[Dict[str, List[int]]]"

    def test_type_double_level_nesting_split(self):
        """The constraint splits into kind + inner type, preserving nesting."""
        from emend.pattern import parse_oracle_type_constraint

        pat = parse_pattern("$X:type[Optional[Dict[str, int]]]")
        tc = pat.metavars[0].type_constraint
        assert tc == "type[Optional[Dict[str, int]]]"
        kind, inner = parse_oracle_type_constraint(tc)
        assert kind == "type"
        assert inner == "Optional[Dict[str, int]]"


# ---------------------------------------------------------------------------
# The shared compiler must produce executable patterns in every language
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("extension, source", [
    ("py", "func(1)\nfunc(2, 3)\nother(4)\n"),
    ("ts", "func(1);\nfunc(2, 3);\nother(4);\n"),
    ("rs", "fn main() { func(1); func(2, 3); other(4); }"),
])
@pytest.mark.parametrize("pattern, captures", [
    ("func($X)", [{"X": "1"}]),
    ("func($_)", [{}]),
    ("func($...ARGS)", [{"ARGS": "1"}, {"ARGS": "2, 3"}]),
])
def test_shared_compiler_matching(tmp_path, extension, source, pattern, captures):
    path = tmp_path / f"sample.{extension}"
    path.write_text(source)
    assert [match.captures for match in find_pattern(pattern, str(path))] == captures


@pytest.mark.parametrize("extension, pattern, source, captures", [
    ("py", "x = $V", "x = 1\ny = 2\n", {"V": "1"}),
    ("py", "import $M", "import pathlib\nx = 1\n", {"M": "pathlib"}),
    ("py", "from __future__ import $X", "from __future__ import annotations\nfrom typing import Any\n", {"X": "annotations"}),
    ("ts", "console.log($X)", "console.log(1); console.warn(2);", {"X": "1"}),
    ("rs", "Vec::new()", "fn main() { Vec::new(); Vec::empty(); Map::new(); }", {}),
    ("rs", "$X.parse::<i32>()",
     "fn main() { text.parse::<i32>(); text.parse::<u32>(); text.into::<i32>(); }", {"X": "text"}),
])
def test_shared_compiler_statements(tmp_path, extension, pattern, source, captures):
    path = tmp_path / f"sample.{extension}"
    path.write_text(source)
    assert [match.captures for match in find_pattern(pattern, str(path))] == [captures]


class TestTypeConstraintSyntax:
    """Constraint syntax pinned against grammars/pattern.lark."""

    @pytest.mark.parametrize("pattern, constraint", [
        ("$X:int", "int"),
        ("f($X:int)", "int"),
        ("f($X:!str, $Y)", "!str"),
        ("$X:str.upper()", "str"),
        ("{$K:int: $V}", "int"),
    ])
    def test_simple_constraint_ends_at_a_word_boundary(self, pattern, constraint):
        assert parse_pattern(pattern).metavars[0].type_constraint == constraint

    @pytest.mark.parametrize("pattern", [
        "$X:integer",
        "{$K:int_value}",
        "x[$A:strlen]",
        "($X:string) => $Y",
        "def f($X:intern): pass",
        "$X:any1",
        "$X:!integer",
    ])
    def test_constraint_keyword_inside_a_longer_word_is_code(self, pattern):
        """``$X:string`` is ``$X`` followed by the code ``:string``, not ``$X:str`` + ``ing``."""
        from emend.pattern import _build_metavar_map_and_replace

        parsed = parse_pattern(pattern)
        assert parsed.metavars[0].type_constraint is None
        code, _ = _build_metavar_map_and_replace(parsed, "python")
        name = parsed.metavars[0].name
        assert code == pattern.replace(f"${name}", f"__META_{name}__").replace("$Y", "__META_Y__")

    def test_reference_grammar_lists_exactly_the_simple_constraints_the_parser_accepts(self):
        import importlib.resources
        import re

        text = importlib.resources.read_text("emend.grammars", "pattern.lark")
        (line,) = [l for l in text.splitlines() if l.startswith("SIMPLE_TYPE_CONSTRAINT:")]
        keywords = re.search(r"\(\?:([a-z|]+)\)", line).group(1).split("|")
        assert sorted(keywords) == sorted(
            ["expr", "stmt", "identifier", "int", "str", "float", "call", "attr", "any"]
        )
        # The word boundary the parser enforces is written into the terminal.
        assert "(?![A-Za-z0-9_])" in line
        for keyword in keywords:
            assert parse_pattern(f"$X:{keyword}").metavars[0].type_constraint == keyword
            assert parse_pattern(f"$X:!{keyword}").metavars[0].type_constraint == f"!{keyword}"
            assert parse_pattern(f"$X:{keyword}_").metavars[0].type_constraint is None
        for unknown in ("number", "bool", "Int", "expression"):
            assert parse_pattern(f"$X:{unknown}").metavars[0].type_constraint is None

    @pytest.mark.parametrize("constraint", [
        "type[int]",
        "returns[Dict[str, List[int]]]",
        "returns[Dict[str, List[Optional[Tuple[int, str]]]]]",
        "type[]",
    ])
    def test_oracle_constraint_brackets_nest_to_any_depth(self, constraint):
        parsed = parse_pattern(f"f($X:{constraint}, $Y)")
        assert [(m.name, m.type_constraint) for m in parsed.metavars] == [("X", constraint), ("Y", None)]

    @pytest.mark.parametrize("pattern", ["$X:type[int", "$X:returns[Dict[str, int]", "$X:type [int]"])
    def test_unbalanced_oracle_constraint_is_code(self, pattern):
        """The grammar falls back to ``":"`` as a code chunk; no error, no constraint."""
        assert parse_pattern(pattern).metavars[0].type_constraint is None

    def test_reference_grammar_names_the_parser_it_documents(self):
        import importlib.resources

        text = importlib.resources.read_text("emend.grammars", "pattern.lark")
        assert "rust/src/syntax.rs" in text
        assert "nest to any depth" in text
