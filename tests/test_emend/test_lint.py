"""Tests for lint command with pattern macros."""

import pytest
import yaml

from emend.lint import (
    load_rules,
    expand_macros,
    LintRule,
    LintViolation,
    run_lint,
    parse_noqa_comments,
)
from emend.checks.rules_config import path_matches_glob


def _write_config(tmp_path, config_dict, name="patterns.yaml"):
    """Helper to write a YAML config file under ``.emend/``."""
    config_file = tmp_path / ".emend" / name
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text(yaml.dump(config_dict))
    return config_file


def _write_rules_config(tmp_path, config_dict):
    """Write the unified ``rules.yaml`` config file."""
    return _write_config(tmp_path, config_dict, name="rules.yaml")


def _no_print_rule(message="No print", **kwargs):
    """Build the canonical no-print ``LintRule``, overriding fields as needed."""
    return LintRule(
        name="no-print",
        find="print($...ARGS)",
        message=message,
        **kwargs,
    )


def test_load_rules_reads_deadcode_from_rule_block(tmp_path):
    config = {
        "rules": {
            "deadcode-defaults": {
                "deadcode": {
                    "enabled": True,
                    "include-private": True,
                    "entry-point-names": "main",
                },
            },
        },
    }
    config_file = _write_rules_config(tmp_path, config)

    rules, _, deadcode = load_rules(str(config_file))

    assert rules == []
    assert deadcode is not None
    assert deadcode.enabled is True
    assert deadcode.include_private is True
    assert deadcode.entry_point_names == ["main"]


def test_lint_basic_rule(tmp_path):
    """lint reports violations for basic pattern rules."""
    test_file = tmp_path / "example.py"
    test_file.write_text(
        "x = 1\n"
        "print('hello')\n"
        "y = 2\n"
        "print('world')\n"
    )

    rules = [
        LintRule(
            name="no-print",
            find="print($...ARGS)",
            message="Use logger instead of print",
        ),
    ]

    violations = run_lint(rules, [str(test_file)])
    assert len(violations) == 2
    assert all(v.rule_name == "no-print" for v in violations)
    assert all(v.message == "Use logger instead of print" for v in violations)
    assert violations[0].line == 2
    assert violations[1].line == 4
    assert all(v.file_path == str(test_file) for v in violations)


def test_lint_macro_expansion(tmp_path):
    """lint expands macros in rule patterns."""
    macros = {
        "api_call": "requests.$METHOD($URL, $...KWARGS)",
    }

    pattern = "{api_call}"
    expanded = expand_macros(pattern, macros)
    assert expanded == "requests.$METHOD($URL, $...KWARGS)"

    # Multiple macros in one pattern
    macros2 = {
        "print_call": "print($...ARGS)",
    }
    pattern2 = "{print_call}"
    expanded2 = expand_macros(pattern2, macros2)
    assert expanded2 == "print($...ARGS)"


def test_lint_macro_in_rules(tmp_path):
    """lint rule patterns use macro expansion from config."""
    test_file = tmp_path / "example.py"
    test_file.write_text(
        "print('debug info')\n"
        "x = 1\n"
    )

    config = {
        "macros": {
            "print_call": "print($...ARGS)",
        },
        "rules": {
            "no-print": {
                "find": "{print_call}",
                "message": "Use logger instead of print",
            },
        },
    }

    config_file = _write_config(tmp_path, config)
    rules, macros, _ = load_rules(str(config_file))
    assert len(rules) == 1
    assert rules[0].find == "print($...ARGS)"

    violations = run_lint(rules, [str(test_file)])
    assert len(violations) == 1
    assert violations[0].rule_name == "no-print"


def test_lint_macro_expansion_in_not_inside_and_replace(tmp_path):
    """Macros in not-inside and replace fields must be expanded."""
    config = {
        "macros": {
            "try_block": "try:",
            "log_call": "logger.info($...ARGS)",
        },
        "rules": {
            "no-print": {
                "find": "print($...ARGS)",
                "not-inside": "{try_block}",
                "replace": "{log_call}",
                "message": "Use logger instead of print",
            },
        },
    }

    config_file = _write_rules_config(tmp_path, config)
    rules, macros, _ = load_rules(str(config_file))
    assert len(rules) == 1
    assert rules[0].not_inside == "try:", (
        f"not_inside macro not expanded: got {rules[0].not_inside!r}"
    )
    assert rules[0].replace == "logger.info($...ARGS)", (
        f"replace macro not expanded: got {rules[0].replace!r}"
    )


def test_load_rules_unified_rules_yaml_match_and_fix(tmp_path):
    test_file = tmp_path / "example.py"
    test_file.write_text("print('debug')\n")

    config_file = tmp_path / ".emend" / "rules.yaml"
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text(yaml.dump({
        "rules": {
            "no-print": {
                "match": "print($...ARGS)",
                "fix": "logger.info($...ARGS)",
                "message": "Use logger instead of print",
            },
        },
    }))

    rules, macros, _ = load_rules(str(config_file))
    assert len(rules) == 1
    assert rules[0].find == "print($...ARGS)"
    assert rules[0].replace == "logger.info($...ARGS)"

    violations = run_lint(rules, [str(test_file)])
    assert len(violations) == 1


def test_unified_rule_files_scope_filters_matches(tmp_path):
    allowed = tmp_path / "src" / "allowed.py"
    allowed.parent.mkdir()
    allowed.write_text("print('yes')\n")
    blocked = tmp_path / "tests" / "blocked.py"
    blocked.parent.mkdir()
    blocked.write_text("print('no')\n")

    rules = [
        LintRule(
            name="no-print",
            find="print($...ARGS)",
            message="No print",
            files=["*/src/*.py"],
        ),
    ]

    violations = run_lint(rules, [str(allowed), str(blocked)])
    assert len(violations) == 1
    assert violations[0].file_path == str(allowed)


@pytest.mark.parametrize("relative, pattern, expected", [
    ("tests/unit.py", "tests", True),
    ("tests_helper.py", "tests", False),
    ("src/main.py", "src/**/*.py", True),
    ("src/pkg/main.py", "src/**/*.py", True),
    ("src/pkg/main.py", "src/*.py", False),
    ("foo/x/y/bar.py", "foo/*/bar.py", False),
    ("src/main.js", "src/**/*.py", False),
])
def test_path_glob_is_component_aware(tmp_path, relative, pattern, expected):
    assert path_matches_glob(tmp_path / relative, pattern, project_root=tmp_path) is expected


def test_lint_not_inside(tmp_path):
    """lint respects not-inside constraints."""
    test_file = tmp_path / "example.py"
    test_file.write_text(
        "def process():\n"
        "    print('processing')\n"
        "\n"
        "def test_process():\n"
        "    print('test output')\n"
    )

    rules = [
        LintRule(
            name="no-print",
            find="print($...ARGS)",
            message="Use logger instead of print",
            not_inside="def",
        ),
    ]

    # not_inside="def" means find prints NOT inside any def — module level only
    # Both prints are inside def, so no violations
    violations = run_lint(rules, [str(test_file)])
    assert len(violations) == 0

    # Now test with a module-level print
    test_file2 = tmp_path / "example2.py"
    test_file2.write_text(
        "print('module level')\n"
        "def func():\n"
        "    print('in func')\n"
    )

    violations2 = run_lint(rules, [str(test_file2)])
    assert len(violations2) == 1
    assert violations2[0].line == 1


def test_lint_not_within_with_statement_pattern(tmp_path):
    """lint not-within supports 'with EXPR:' patterns (with trailing colon)."""
    test_file = tmp_path / "example.py"
    test_file.write_text(
        "import db\n"
        "\n"
        "# Outside with block - should be flagged\n"
        "db.execute('SELECT 1')\n"
        "\n"
        "with transaction.atomic():\n"
        "    # Inside with block - should NOT be flagged\n"
        "    db.execute('SELECT 2')\n"
        "\n"
        "# Outside again - should be flagged\n"
        "db.execute('SELECT 3')\n"
    )

    rules = [
        LintRule(
            name="raw-query-outside-transaction",
            find="db.execute($...ARGS)",
            message="db.execute outside transaction.atomic",
            not_inside="with transaction.atomic($...A):",
        ),
    ]

    violations = run_lint(rules, [str(test_file)])
    # Only the two calls outside the with block should be flagged
    assert len(violations) == 2
    flagged_lines = {v.line for v in violations}
    assert 4 in flagged_lines  # db.execute('SELECT 1')
    assert 11 in flagged_lines  # db.execute('SELECT 3')
    # The call inside the with block (line 8) should NOT be flagged
    assert 8 not in flagged_lines


def test_lint_not_within_with_statement_pattern_no_colon(tmp_path):
    """lint not-within supports 'with EXPR' patterns without trailing colon.

    Bug: 'with transaction.atomic($...A)' (no colon) raised ValueError:
    Unknown inside/not_inside constraint.
    """
    test_file = tmp_path / "example.py"
    test_file.write_text(
        "import db\n"
        "\n"
        "# Outside with block - should be flagged\n"
        "db.execute('SELECT 1')\n"
        "\n"
        "with transaction.atomic():\n"
        "    # Inside with block - should NOT be flagged\n"
        "    db.execute('SELECT 2')\n"
        "\n"
        "# Outside again - should be flagged\n"
        "db.execute('SELECT 3')\n"
    )

    rules = [
        LintRule(
            name="raw-query-outside-transaction",
            find="db.execute($...ARGS)",
            message="db.execute outside transaction.atomic",
            # No trailing colon - this previously raised ValueError
            not_inside="with transaction.atomic($...A)",
        ),
    ]

    violations = run_lint(rules, [str(test_file)])
    # Only the two calls outside the with block should be flagged
    assert len(violations) == 2
    flagged_lines = {v.line for v in violations}
    assert 4 in flagged_lines  # db.execute('SELECT 1')
    assert 11 in flagged_lines  # db.execute('SELECT 3')
    # The call inside the with block (line 8) should NOT be flagged
    assert 8 not in flagged_lines


def test_lint_fix(tmp_path):
    """lint --fix applies replace rules."""
    test_file = tmp_path / "example.py"
    test_file.write_text(
        "x = 1\n"
        "print('hello')\n"
        "y = 2\n"
    )

    rules = [
        LintRule(
            name="no-print",
            find="print($...ARGS)",
            message="Use logger instead of print",
            replace="logger.info($...ARGS)",
        ),
    ]

    violations = run_lint(rules, [str(test_file)], fix=True)
    # Should still report violations even when fixing
    assert len(violations) == 1
    assert violations[0].rule_name == "no-print"

    # File should be modified
    content = test_file.read_text()
    assert "logger.info('hello')" in content
    assert "print('hello')" not in content
    # Other lines untouched
    assert "x = 1" in content
    assert "y = 2" in content


def test_lint_custom_config(tmp_path):
    """lint reads config from --config path."""
    test_file = tmp_path / "code.py"
    test_file.write_text("assert x == 1\n")

    config = {
        "rules": {
            "no-bare-assert": {
                "find": "assert $X",
                "message": "Use pytest assertions instead",
            },
        },
    }

    config_file = _write_config(tmp_path, config)
    rules, macros, _ = load_rules(str(config_file))
    assert len(rules) == 1
    assert rules[0].name == "no-bare-assert"
    assert rules[0].message == "Use pytest assertions instead"

    violations = run_lint(rules, [str(test_file)])
    assert len(violations) == 1
    assert violations[0].rule_name == "no-bare-assert"


def test_lint_multiple_files(tmp_path):
    """lint processes multiple files."""
    file1 = tmp_path / "a.py"
    file1.write_text("print('a')\n")

    file2 = tmp_path / "b.py"
    file2.write_text("print('b')\nx = 1\nprint('c')\n")

    rules = [
        LintRule(
            name="no-print",
            find="print($...ARGS)",
            message="No print",
        ),
    ]

    violations = run_lint(rules, [str(file1), str(file2)])
    assert len(violations) == 3


def test_lint_multiple_rules(tmp_path):
    """lint can check multiple rules at once."""
    test_file = tmp_path / "example.py"
    test_file.write_text(
        "print('debug')\n"
        "assert x == 1\n"
    )

    rules = [
        LintRule(
            name="no-print",
            find="print($...ARGS)",
            message="No print",
        ),
        LintRule(
            name="no-bare-assert",
            find="assert $X",
            message="Use pytest assertions",
        ),
    ]

    violations = run_lint(rules, [str(test_file)])
    assert len(violations) == 2
    rule_names = {v.rule_name for v in violations}
    assert rule_names == {"no-print", "no-bare-assert"}


def test_lint_no_violations(tmp_path):
    """lint returns empty list when no violations."""
    test_file = tmp_path / "clean.py"
    test_file.write_text("x = 1\ny = 2\n")

    rules = [
        LintRule(
            name="no-print",
            find="print($...ARGS)",
            message="No print",
        ),
    ]

    violations = run_lint(rules, [str(test_file)])
    assert len(violations) == 0


def test_lint_filter_by_rule(tmp_path):
    """run_lint can filter to only specific rules."""
    test_file = tmp_path / "example.py"
    test_file.write_text(
        "print('debug')\n"
        "assert x == 1\n"
    )

    rules = [
        LintRule(
            name="no-print",
            find="print($...ARGS)",
            message="No print",
        ),
        LintRule(
            name="no-bare-assert",
            find="assert $X",
            message="Use pytest assertions",
        ),
    ]

    violations = run_lint(rules, [str(test_file)], rule_filter="no-print")
    assert len(violations) == 1
    assert violations[0].rule_name == "no-print"


def test_load_rules_missing_file():
    """load_rules raises error for missing config file."""
    with pytest.raises(FileNotFoundError):
        load_rules("/nonexistent/path/patterns.yaml")


def test_lint_violation_fields(tmp_path):
    """LintViolation contains all expected fields."""
    test_file = tmp_path / "example.py"
    test_file.write_text("print('hello')\n")

    rules = [
        LintRule(
            name="no-print",
            find="print($...ARGS)",
            message="Use logger instead",
        ),
    ]

    violations = run_lint(rules, [str(test_file)])
    assert len(violations) == 1
    v = violations[0]
    assert v.rule_name == "no-print"
    assert v.message == "Use logger instead"
    assert v.file_path == str(test_file)
    assert v.line == 1
    assert "print" in v.match_text


# --- parse_noqa_comments unit tests ---


@pytest.mark.parametrize("source, expected", [
    # Bare # noqa suppresses all rules (None sentinel).
    ("x = 1  # noqa\n", {1: None}),
    # emend:rule-name extracts the rule name.
    ("x = 1  # noqa: emend:no-print\n", {1: {"no-print"}}),
    # Multiple emend rules.
    ("x = 1  # noqa: emend:no-print, emend:no-assert\n", {1: {"no-print", "no-assert"}}),
    # Only emend-prefixed rules are picked up from a mixed list.
    ("x = 1  # noqa: E501, emend:no-print\n", {1: {"no-print"}}),
    # A non-emend noqa has no effect.
    ("x = 1  # noqa: E501\n", {}),
    # noqa inside a string literal is not detected.
    ('x = "# noqa"\n', {}),
    # Case-insensitive keyword.
    ("x = 1  # NOQA\n", {1: None}),
    ("x = 1  # Noqa: emend:my-rule\n", {1: {"my-rule"}}),
    # Spacing variations around the keyword and colon.
    ("x = 1  #noqa\n", {1: None}),
    ("x = 1  #  noqa:emend:r1\n", {1: {"r1"}}),
])
def test_parse_noqa_comments(source, expected):
    assert parse_noqa_comments(source) == expected


# --- Integration tests (find mode) ---


def test_noqa_suppresses_all_rules(tmp_path):
    """Bare # noqa suppresses all lint rules on that line."""
    test_file = tmp_path / "example.py"
    test_file.write_text(
        "print('hello')  # noqa\n"
        "print('world')\n"
    )

    rules = [
        LintRule(
            name="no-print",
            find="print($...ARGS)",
            message="No print",
        ),
    ]

    violations = run_lint(rules, [str(test_file)])
    assert len(violations) == 1
    assert violations[0].line == 2


def test_noqa_suppresses_specific_rule(tmp_path):
    """# noqa: emend:rule-name suppresses only that rule."""
    test_file = tmp_path / "example.py"
    test_file.write_text(
        "print('hello')  # noqa: emend:no-print\n"
        "assert x == 1\n"
    )

    rules = [
        LintRule(name="no-print", find="print($...ARGS)", message="No print"),
        LintRule(name="no-assert", find="assert $X", message="No assert"),
    ]

    violations = run_lint(rules, [str(test_file)])
    # print suppressed by noqa, assert not suppressed
    assert len(violations) == 1
    assert violations[0].rule_name == "no-assert"


def test_noqa_specific_rule_does_not_suppress_other(tmp_path):
    """# noqa: emend:no-print does NOT suppress no-assert on the same line."""
    test_file = tmp_path / "example.py"
    test_file.write_text(
        "print('hello')  # noqa: emend:other-rule\n"
    )

    rules = [
        LintRule(name="no-print", find="print($...ARGS)", message="No print"),
    ]

    violations = run_lint(rules, [str(test_file)])
    assert len(violations) == 1
    assert violations[0].rule_name == "no-print"


def test_noqa_partial_suppression(tmp_path):
    """One line noqa'd, another not — only unsuppressed line reported."""
    test_file = tmp_path / "example.py"
    test_file.write_text(
        "print('a')  # noqa: emend:no-print\n"
        "x = 1\n"
        "print('b')\n"
    )

    rules = [
        LintRule(name="no-print", find="print($...ARGS)", message="No print"),
    ]

    violations = run_lint(rules, [str(test_file)])
    assert len(violations) == 1
    assert violations[0].line == 3


def test_noqa_multiline_statement(tmp_path):
    """# noqa on a multi-line statement suppresses matches on inner lines."""
    test_file = tmp_path / "example.py"
    test_file.write_text(
        "result = (  # noqa: emend:no-print\n"
        "    print('hello')\n"
        ")\n"
    )

    rules = [
        LintRule(name="no-print", find="print($...ARGS)", message="No print"),
    ]

    violations = run_lint(rules, [str(test_file)])
    assert len(violations) == 0


def test_noqa_inside_string_not_suppressed(tmp_path):
    """# noqa inside a string literal does NOT suppress violations."""
    test_file = tmp_path / "example.py"
    test_file.write_text(
        'x = "# noqa"\n'
        "print('hello')\n"
    )

    rules = [
        LintRule(name="no-print", find="print($...ARGS)", message="No print"),
    ]

    violations = run_lint(rules, [str(test_file)])
    assert len(violations) == 1
    assert violations[0].line == 2


# --- Integration tests (fix mode) ---


def test_noqa_fix_suppresses_line(tmp_path):
    """# noqa prevents fix on that line; other lines still fixed."""
    test_file = tmp_path / "example.py"
    test_file.write_text(
        "print('keep')  # noqa\n"
        "print('fix')\n"
    )

    rules = [
        LintRule(
            name="no-print",
            find="print($...ARGS)",
            message="No print",
            replace="logger.info($...ARGS)",
        ),
    ]

    violations = run_lint(rules, [str(test_file)], fix=True)
    content = test_file.read_text()
    assert "print('keep')  # noqa" in content
    assert "logger.info('fix')" in content
    assert "print('fix')" not in content
    assert violations[0].match_text == "1 replacement(s) applied"


@pytest.mark.parametrize("extension,comment,end", [("py", "#", ""), ("ts", "//", ";")])
def test_multiline_fixes_follow_suppressions_and_preserve_other_edits(tmp_path, extension, comment, end):
    path = tmp_path / f"example.{extension}"
    keep = f"old(2){end}  {comment} noqa\r\n"
    path.write_bytes(f"first(1){end}\r\n{keep}old(3){end}\r\n".encode())
    rules = [
        LintRule(name="split", find="first($X)", message="Expand", replace="start(\n    $X\n)"),
        LintRule(name="upgrade", find="old($X)", message="Upgrade", replace="modern(\n    $X\n)"),
    ]
    violations = run_lint(rules, [str(path)], fix=True)
    assert path.read_bytes() == (
        f"start(\r\n    1\r\n){end}\r\n{keep}modern(\r\n    3\r\n){end}\r\n".encode()
    )
    assert [v.rule_name for v in violations] == ["split", "upgrade"]


def test_empty_migration_replacement_deletes_only_the_match(tmp_path):
    path = tmp_path / "client.py"
    path.write_text("deprecated(1)\nstay(2)\n")
    rules = [
        LintRule("cleanup", "deprecated($X)", "Remove", replace=""),
        LintRule("advice", "stay($X)", "Review"),
    ]
    assert {v.rule_name for v in run_lint(rules, [str(path)], fix=True)} == {"cleanup", "advice"}
    assert path.read_text() == "\nstay(2)\n"


def test_bulk_fix_keeps_all_originals_if_a_later_edit_is_invalid(tmp_path):
    files = [tmp_path / "a.py", tmp_path / "b.py"]
    sources = ["old(1)\n", "other(2)\n"]
    for path, source in zip(files, sources):
        path.write_text(source)
    rules = [
        LintRule(name="first", find="old($X)", message="Upgrade", replace="modern($X)"),
        LintRule(name="second", find="other($X)", message="Upgrade", replace="modern($TYPO)"),
    ]
    with pytest.raises(ValueError, match="TYPO"):
        run_lint(rules, [str(p) for p in files], fix=True, strict_files=True)
    assert [p.read_text() for p in files] == sources


def test_noqa_fix_all_suppressed(tmp_path):
    """When all matches are suppressed, file is unchanged."""
    test_file = tmp_path / "example.py"
    original = "print('a')  # noqa\nprint('b')  # noqa\n"
    test_file.write_text(original)

    rules = [
        LintRule(
            name="no-print",
            find="print($...ARGS)",
            message="No print",
            replace="logger.info($...ARGS)",
        ),
    ]

    violations = run_lint(rules, [str(test_file)], fix=True)
    assert test_file.read_text() == original
    assert len(violations) == 0


def test_noqa_fix_no_noqa_unchanged(tmp_path):
    """Existing fix behavior unchanged when no noqa comments present."""
    test_file = tmp_path / "example.py"
    test_file.write_text(
        "x = 1\n"
        "print('hello')\n"
        "y = 2\n"
    )

    rules = [
        LintRule(
            name="no-print",
            find="print($...ARGS)",
            message="No print",
            replace="logger.info($...ARGS)",
        ),
    ]

    violations = run_lint(rules, [str(test_file)], fix=True)
    assert len(violations) == 1
    content = test_file.read_text()
    assert "logger.info('hello')" in content
    assert "print('hello')" not in content


def test_lint_fix_union_to_pipe_simple(tmp_path):
    """lint --fix converts Union[X, Y] to X | Y (no string args)."""
    test_file = tmp_path / "example.py"
    test_file.write_text(
        "from typing import Union\n"
        "x: Union[int, str]\n"
        "y: Union[float, bool]\n"
    )

    rules = [
        LintRule(
            name="union-to-pipe",
            find="Union[$X:!str, $Y:!str]",
            message="Use X | Y syntax instead of Union[X, Y]",
            replace="$X | $Y",
        ),
    ]

    violations = run_lint(rules, [str(test_file)], fix=True)
    assert len(violations) == 1
    content = test_file.read_text()
    assert "int | str" in content
    assert "float | bool" in content
    assert "Union[" not in content


def test_lint_fix_union_to_pipe_deferred_string_first(tmp_path):
    """lint --fix converts Union['MyClass', int] to 'MyClass | int'."""
    test_file = tmp_path / "example.py"
    test_file.write_text(
        "from typing import Union\n"
        'x: Union["MyClass", int]\n'
    )

    rules = [
        LintRule(
            name="union-with-deferred",
            find="Union[$X:str, $Y]",
            message="Union with deferred annotation",
            replace='"${X.content} | $Y"',
        ),
    ]

    violations = run_lint(rules, [str(test_file)], fix=True)
    assert len(violations) == 1
    content = test_file.read_text()
    assert '"MyClass | int"' in content
    assert "Union[" not in content


def test_lint_fix_union_to_pipe_deferred_string_second(tmp_path):
    """lint --fix converts Union[int, 'MyClass'] to 'int | MyClass'."""
    test_file = tmp_path / "example.py"
    test_file.write_text(
        "from typing import Union\n"
        'x: Union[int, "MyClass"]\n'
    )

    rules = [
        LintRule(
            name="union-with-deferred-2",
            find="Union[$X, $Y:str]",
            message="Union with deferred annotation",
            replace='"$X | ${Y.content}"',
        ),
    ]

    violations = run_lint(rules, [str(test_file)], fix=True)
    assert len(violations) == 1
    content = test_file.read_text()
    assert '"int | MyClass"' in content
    assert "Union[" not in content


def test_lint_fix_union_to_pipe_both_deferred(tmp_path):
    """lint --fix converts Union['Foo', 'Bar'] to 'Foo | Bar'."""
    test_file = tmp_path / "example.py"
    test_file.write_text(
        "from typing import Union\n"
        'x: Union["Foo", "Bar"]\n'
    )

    rules = [
        LintRule(
            name="union-both-deferred",
            find="Union[$X:str, $Y:str]",
            message="Union with both deferred",
            replace='"${X.content} | ${Y.content}"',
        ),
    ]

    violations = run_lint(rules, [str(test_file)], fix=True)
    assert len(violations) == 1
    content = test_file.read_text()
    assert '"Foo | Bar"' in content
    assert "Union[" not in content


def test_lint_union_to_pipe_config_file(tmp_path):
    """Union-to-pipe rules work end-to-end loaded from a YAML config."""
    test_file = tmp_path / "example.py"
    test_file.write_text(
        "from typing import Union\n"
        "a: Union[int, str]\n"
        'b: Union["MyClass", int]\n'
    )

    config = {
        "rules": {
            "union-to-pipe": {
                "find": "Union[$X:!str, $Y:!str]",
                "message": "Use X | Y syntax instead of Union[X, Y]",
                "replace": "$X | $Y",
            },
            "union-to-pipe-deferred": {
                "find": "Union[$X:str, $Y]",
                "message": "Union with deferred annotation",
                "replace": '"${X.content} | $Y"',
            },
        },
    }

    config_file = _write_config(tmp_path, config)
    rules, macros, _ = load_rules(str(config_file))

    violations = run_lint(rules, [str(test_file)], fix=True)
    assert len(violations) >= 1
    content = test_file.read_text()
    assert "int | str" in content
    assert '"MyClass | int"' in content


def test_load_rules_dict_form_flow_rules_do_not_crash(tmp_path):
    """Dict-form flow rules (with type_constraint) should not crash load_rules.

    Regression test for defect #9: emend lint crashes with TypeError when
    flow rules use dict-form from/to with type_constraint.
    """
    config = {
        "rules": {
            "typed-flow-rule": {
                "flow": {
                    "from": {
                        "pattern": "$R.get($KEY)",
                        "type_constraint": "Redis",
                    },
                    "to": {
                        "pattern": "$R.set($KEY, $VAL)",
                        "type_constraint": "Redis",
                    },
                },
                "message": "typed flow",
            },
            "lint-rule": {
                "match": "$X.objects.get($...ARGS)",
                "message": "match rule",
            },
        },
    }
    config_file = _write_rules_config(tmp_path, config)

    rules, macros, deadcode = load_rules(str(config_file))

    assert {r.name for r in rules} == {"typed-flow-rule", "lint-rule"}
    typed_rule = next(r for r in rules if r.name == "typed-flow-rule")
    assert typed_rule.flows_from == "$R.get($KEY)"
    assert typed_rule.flows_to == "$R.set($KEY, $VAL)"


def test_lint_dict_form_flow_rules_do_not_crash_run_lint(tmp_path):
    """Running lint with dict-form flow rules should not crash.

    Regression test for defect #9: the full run_lint path with a mix of
    dict-form flow rules and plain match rules.
    """
    config = {
        "rules": {
            "typed-flow": {
                "flow": {
                    "from": {
                        "pattern": "$R.get($KEY)",
                        "type_constraint": "Redis",
                    },
                    "to": "$R.set($KEY, $VAL)",
                },
                "message": "typed flow",
            },
            "simple-match": {
                "match": "print($X)",
                "message": "no print",
            },
        },
    }
    config_file = _write_rules_config(tmp_path, config)
    test_file = tmp_path / "app.py"
    test_file.write_text("print('hello')\n")

    rules, _, _ = load_rules(str(config_file))
    violations = run_lint(rules, [str(test_file)])

    # The match rule should fire; the flow rule should not crash.
    assert any(v.rule_name == "simple-match" for v in violations)


def test_lint_cmd_respects_language_for_file_resolution(tmp_path):
    """lint_cmd should pass the language setting to resolve_files.

    When the user sets --language, only files of that language should be
    collected.  Previously lint_cmd passed language=None, collecting
    files of ALL languages regardless of the --language flag.
    """
    from unittest.mock import patch
    from emend.cli_checks import lint_cmd
    from emend.cli_base import _state

    # Create a rules.yaml so lint_cmd doesn't abort with "config not found"
    rules_dir = tmp_path / ".emend"
    rules_dir.mkdir()
    (rules_dir / "rules.yaml").write_text("rules: {}\n")

    py_file = tmp_path / "app.py"
    py_file.write_text("x = 1\n")

    ts_file = tmp_path / "app.ts"
    ts_file.write_text("const x = 1;\n")

    old_lang = _state["language"]
    _state["language"] = "typescript"
    try:
        captured_language = {}

        original_resolve = __import__("emend.cli_base", fromlist=["resolve_files"]).resolve_files

        def spy_resolve(path, language=None):
            captured_language["value"] = language
            return original_resolve(path, language=language)

        with patch("emend.cli_checks.resolve_files", side_effect=spy_resolve):
            try:
                lint_cmd(str(tmp_path), config=str(rules_dir / "rules.yaml"))
            except SystemExit:
                pass

        assert captured_language.get("value") == "typescript", (
            f"lint_cmd should pass language=_lang to resolve_files, "
            f"got language={captured_language.get('value')!r}"
        )
    finally:
        _state["language"] = old_lang
