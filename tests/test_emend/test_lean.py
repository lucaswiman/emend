"""Lean syntax works without Lean installed. Compiler fixtures model lean -i."""
import json
import os

import pytest
from typer.testing import CliRunner

from emend import emend_core
from emend.analysis_store import AnalysisStore
from emend.cli import app
from emend.component_selector import parse_extended_selector as selector
from emend.language_registry import detect_language, get_extensions
from emend.lint import LintRule, run_lint
from emend.transform import (
    find_impact, find_pattern, find_references, get_component, get_symbol_source,
    remove_symbol, rename_symbol, replace_pattern, set_component,
)


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "Demo.lean"
    path.write_text("""import Foo.Basic
namespace A.B
section Inner
@[simp] theorem eq₁ (α : Type) (x : α) : x = x := by
  rfl
end Inner
def twice (n : Nat) := n + n
end A.B
namespace C
theorem eq₁ : True := by trivial
end C
namespace A.B
theorem zero' : twice 0 = 0 := by rfl
end A.B
""")
    return path


def test_dotted_section_opens_one_scope_per_segment():
    code = """namespace Out
section A.B
theorem a : True := trivial
end A.B
section C.D
end D
theorem b : True := trivial
end C
theorem c : True := trivial
end Out
theorem d : True := trivial
"""
    syms = emend_core.collect_symbols_from_str(code, ext="lean")
    assert [".".join(s["path"]) for s in syms] == ["Out.a", "Out.b", "Out.c", "d"]


def test_grammar_and_namespace_paths(source):
    assert detect_language(source) == "lean"
    assert get_extensions("lean") == ["lean"]
    assert emend_core.parse_file(str(source)).language == "lean"
    syms = emend_core.collect_symbols_from_str(source.read_text(), ext="lean")
    assert [(s["kind"], ".".join(s["path"])) for s in syms] == [
        ("theorem", "A.B.eq₁"), ("def", "A.B.twice"),
        ("theorem", "C.eq₁"), ("theorem", "A.B.zero'"),
    ]
    assert syms[0]["param_names"] == ["α", "x"]
    assert syms[0]["returns"] == "x = x"
    assert get_symbol_source(selector(f"{source}::A.B.eq₁")).startswith("@[simp] theorem")
    assert get_component(selector(f"{source}::A.B.zero'[proof]")) == "by rfl"
    assert get_component(selector(f"{source}::C.eq₁[proof]")) == "by trivial"
    with pytest.raises(ValueError):
        get_component(selector(f"{source}::eq₁[proof]"))
    with pytest.raises(ValueError):
        get_component(selector(f"{source}::A.B.twice[proof]"))


@pytest.mark.parametrize(("path", "original", "replacement"), [
    ("eq₁[statement]", "x = x", "x = id x"),
    ("eq₁[proof]", "by\n  rfl", "by rfl"),
    ("eq₁[binders]", "(α : Type) (x : α)", "(α : Type) (x y : α)"),
    ("eq₁[attributes]", "@[simp]", "@[simp, grind]"),
    ("twice[body]", "n + n", "2 * n"),
])
def test_component_edits_are_exact_and_dry_by_default(source, path, original, replacement):
    sel = selector(f"{source}::A.B.{path}")
    before = source.read_text()
    assert get_component(sel) == original
    assert replacement in set_component(sel, replacement)
    assert source.read_text() == before
    set_component(sel, replacement, apply=True)
    assert source.read_text() == before.replace(original, replacement, 1)


def test_patterns_and_rewrite(source):
    matches = find_pattern("theorem $N $...ARGS : $T := $P", str(source))
    assert [m.captures["N"] for m in matches] == ["eq₁", "eq₁", "zero'"]
    assert matches[0].captures["ARGS"] == "(α : Type) (x : α)"
    assert matches[1].captures["ARGS"] == ""
    assert matches[0].captures["P"] == "by\n  rfl"
    assert [m.matched_text for m in find_pattern("$X = $X", str(source))] == ["x = x"]
    assert [m.captures["X"] for m in find_pattern("twice $X", str(source))] == ["0"]
    assert find_pattern("import $MOD", str(source))[0].captures == {"MOD": "Foo.Basic"}
    before = source.read_text()
    _, count = replace_pattern("twice $X", "double $X", str(source), apply=True)
    assert count == 1
    assert source.read_text() == before.replace("twice 0", "double 0")


def test_cli_search(source):
    runner = CliRunner()
    summary = runner.invoke(app, ["find", str(source)])
    assert summary.exit_code == 0 and "theorem A.B.eq₁" in summary.output
    result = runner.invoke(app, ["find", "twice $X", str(source), "--output=json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["matches"][0]["captures"] == {"X": "0"}
    result = runner.invoke(app, ["find", f"{source}::A.B.*[proof]", "--output=json"])
    assert result.exit_code == 0, result.output
    assert [m["symbol"] for m in json.loads(result.stdout)] == ["A.B.eq₁", "A.B.zero'"]
    result = runner.invoke(app, ["-L", "lean", "find", "twice $X", str(source.parent), "--output=count"])
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "1"


@pytest.mark.parametrize(("file", "language", "source", "kind", "symbol", "returns", "value"), [
    ("Demo.py", "lean", "namespace Ω\ntheorem t : True := by sorry\nend Ω\n", "theorem", "Ω.t", "True", "by trivial"),
    ("Demo.lean", "python", "def foo() -> int:\n    return 0\n", "function", "foo", "int", "return 1"),
])
def test_explicit_language_selects_the_same_grammar_for_lookups_and_edits(
    tmp_path, file, language, source, kind, symbol, returns, value,
):
    path = tmp_path / file
    path.write_text(source)

    def run(*args):
        result = CliRunner().invoke(app, ["-L", language, *args])
        assert result.exit_code == 0, result.output
        return result.stdout

    assert symbol in run("find", str(path))
    rows = json.loads(run("find", str(path), f"--kind={kind}", "-o", "json"))
    assert [r["path"] for r in rows] == [f"{path}::{symbol}"]
    run("edit", "set", f"{path}::*[body]", value, f"--returns={returns}", "--apply")
    assert run("find", f"{path}::{symbol}[body]").strip() == value


def test_list_cons_is_an_operator_in_scoped_patterns(tmp_path):
    path = tmp_path / "Cons.lean"
    path.write_text("def cons (x : Nat) (xs : List Nat) := x :: xs\n")
    result = CliRunner().invoke(app, ["find", "$X :: $XS", str(path), "-o", "json"])
    assert result.exit_code == 0, result.output
    match, = json.loads(result.stdout)["matches"]
    assert match["captures"] == {"X": "x", "XS": "xs"}


def test_lint_and_migration(tmp_path):
    source = tmp_path / "Demo.lean"
    source.write_text("""-- sorry
def s := "sorry"
theorem t : True := by sorry
theorem u : True := by sorry -- noqa: emend:no-sorry
def f := oldAPI 42
""")
    other = tmp_path / "Demo.py"
    other.write_text("sorry\n")
    result = CliRunner().invoke(app, ["find", "sorry", str(source), "--output=count"])
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "2"
    rule = LintRule(name="no-sorry", language="lean", find="sorry", message="Complete proof")
    assert [v.line for v in run_lint([rule], [str(source), str(other)])] == [3]
    config = tmp_path / "rules.yaml"
    config.write_text("""rules:
  migrate:
    language: lean
    find: 'oldAPI $X'
    replace: 'newAPI $X'
    message: Use newAPI
""")
    result = CliRunner().invoke(app, ["check", str(source), "--config", str(config), "--fix", "--json"])
    assert result.exit_code == 1, result.output
    assert [v["rule"] for v in json.loads(result.stdout)] == ["migrate"]
    assert "newAPI 42" in source.read_text()


def test_unsupported_semantic_rename(source):
    before = source.read_text()
    with pytest.raises(ValueError, match="unsupported"):
        rename_symbol(selector(f"{source}::A.B.twice"), "double", apply=True)
    assert source.read_text() == before


def _ilean(path, module, entries, version=6):
    refs = [] if version == 6 else {}
    for owner, name, definition, usages in entries:
        record = {"definition": definition, "usages": usages}
        if version == 6:
            refs.extend([[0, owner, name], record])
        else:
            refs[json.dumps({"c": {"m": owner, "n": name}})] = record
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": version, "module": module, "references": refs}))


@pytest.mark.parametrize("version", [5, 6])
def test_compiler_references_and_transitive_impact(tmp_path, version):
    (tmp_path / "lakefile.toml").touch()
    src = tmp_path / "Foo" / "Basic.lean"
    src.parent.mkdir()
    src.write_text("namespace A\ndef f := 1\nend A\n")
    consumer = tmp_path / "Main.lean"
    consumer.write_text("import Foo.Basic\nopen A\ndef 𝒙 := f\ndef g := 𝒙\n")
    _ilean(src.with_suffix(".ilean"), "Foo.Basic", [
        ("Foo.Basic", "A.f", [1, 4, 1, 5], []),
    ], version)
    index = tmp_path / ".lake/build/lib/lean/Main.ilean"
    _ilean(index, "Main", [
        ("Foo.Basic", "A.f", None, [[2, 10, 2, 11, "𝒙"]]),
        ("Main", "𝒙", [2, 4, 2, 6], [[3, 9, 3, 11, "g"]]),
    ], version)
    target = selector(f"{src}::A.f")
    assert sorted((r.line, r.column, r.is_definition) for r in find_references(target)) == [
        (2, 4, True), (3, len("def 𝒙 := ".encode()), False)
    ]
    assert len(list(find_references(target, reads_only=True))) == 1
    graph = AnalysisStore.open(tmp_path).query_facts()
    assert graph.imports_in("Main.lean")[0].imported_module == "Foo.Basic"
    assert graph.callers_datalog("Foo.Basic.A.f") == []
    assert graph.impact_closure({"Foo.Basic.A.f"})["impacted"] == {"Main.𝒙", "Main.g"}
    result = find_impact([target])
    assert {e.kind for e in result.edges} == {"depends_on"}
    assert set(result.impacted_symbols) == {f"{consumer}::𝒙", f"{consumer}::g"}
    assert find_impact([target], max_depth=1).impacted_symbols == [f"{consumer}::𝒙"]


def test_compiler_index_invalidation_and_overlays(tmp_path, caplog):
    path = tmp_path / "Main.lean"
    path.write_text("def f := 0\ndef g := f\n")
    target = selector(f"{path}::f")
    store = AnalysisStore.open(tmp_path)

    def reads():
        return [(r.line, r.column) for r in find_references(target, reads_only=True)]

    assert not reads()
    index = path.with_suffix(".ilean")
    entries = [("Main", "f", [0, 4, 0, 5], [[1, 9, 1, 10, "g"]])]
    _ilean(index, "Main", entries)
    assert reads() == [(2, 9)]
    store.update_overlay(path, "def f := 0\ndef g := 1\n", 1)
    assert not reads()
    store.remove_overlay(path)
    assert reads() == [(2, 9)]
    os.utime(index, ns=(1, 1))
    assert not reads()
    _ilean(index, "Main", entries)
    assert reads() == [(2, 9)]
    index.unlink()
    assert not reads()
    _ilean(index, "Wrong", entries)
    assert not reads()
    index.write_text("{")
    assert not reads()
    # Valid JSON with an out-of-bounds end column. A warm query must
    # report that the index is incomplete even after another file changes.
    _ilean(index, "Main", [("Main", "f", None, [[1, 9, 1, 11, "g"]])])
    assert not reads()
    (tmp_path / "Other.py").write_text("value = 1\n")
    caplog.clear()
    assert not reads()
    assert "lake build" in caplog.text
    caplog.clear()
    _ilean(index, "Main", entries)
    assert reads() == [(2, 9)]
    assert "lake build" not in caplog.text
    path.write_text("def f := 0\ndef g := 2\n")
    newer = max(path.stat().st_mtime_ns, index.stat().st_mtime_ns + 1_000_000)
    os.utime(path, ns=(newer, newer))
    assert not reads()


def test_explicit_index_includes_compiler_references(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "lakefile.toml").touch()
    folder = tmp_path / "src"
    folder.mkdir()
    path = folder / "Main.lean"
    path.write_text("def f := 0\ndef g := f\n")
    _ilean(path.with_suffix(".ilean"), "src.Main", [
        ("src.Main", "f", [0, 4, 0, 5], [[1, 9, 1, 10, "g"]]),
    ])
    result = CliRunner().invoke(app, ["tool", "index", ".", "--type-engine=none"])
    assert result.exit_code == 0, result.output
    published = AnalysisStore.open(tmp_path).published_facts()
    assert published is not None
    assert published.impact_closure({"src.Main.f"})["impacted"] == {"src.Main.g"}
    target = selector(f"{path}::f")
    assert [r.line for r in find_references(target, reads_only=True)] == [2]
    assert find_impact([target]).impacted_symbols == [f"{path}::g"]


@pytest.mark.parametrize("replacement", [
    "(", "trivial\ndef extra := 1", "trivial\nwhere x := 1", "by\n  exact by", "by -- missing",
])
def test_invalid_proof_edit_preserves_source(tmp_path, replacement):
    path = tmp_path / "Demo.lean"
    before = "theorem t : True := by trivial\n"
    path.write_text(before)
    with pytest.raises(ValueError):
        set_component(selector(f"{path}::t[proof]"), replacement, apply=True)
    assert path.read_text() == before


def test_unindexed_refs_report_partial_results(tmp_path, caplog):
    path = tmp_path / "Demo.lean"
    path.write_text("def f := 1\n")
    assert not list(find_references(selector(f"{path}::f")))
    assert "lake build" in caplog.text


def test_type_declarations_and_explicit_names(tmp_path):
    path = tmp_path / "Types.lean"
    path.write_text("""namespace Demo
structure Pair where
  x : Nat
  y : Nat
inductive Choice where
  | left | right
abbrev One := Nat
axiom ax : True
opaque hidden : Nat
instance choiceInhabited : Inhabited Choice where
  default := .left
def Pair.sum (p : Pair) := p.x + p.y
def «a.b» := 1
end Demo
""")
    symbols = emend_core.collect_symbols_from_str(path.read_text(), ext="lean")
    assert [s["kind"] for s in symbols] == [
        "structure", "inductive", "abbrev", "axiom", "opaque", "instance", "def", "def",
    ]
    assert get_component(selector(f"{path}::Demo.Pair.sum[body]")) == "p.x + p.y"
    assert get_component(selector(f"{path}::Demo.«a.b»[body]")) == "1"


def test_mutual_and_private_declarations_in_nested_namespaces(tmp_path):
    path = tmp_path / "Scopes.lean"
    path.write_text("""namespace A.B
mutual
  def f := 1
  def g := f
end
private def h := g
def useH := h
end B
def i := 1
end A
namespace C
namespace D
def j := 1
end C.D
def k := 1
""")
    symbols = emend_core.collect_symbols_from_str(path.read_text(), ext="lean")
    assert [".".join(s["path"]) for s in symbols] == [
        "A.B.f", "A.B.g", "A.B.h", "A.B.useH", "A.i", "C.D.j", "k"
    ]
    assert [s["name"] for s in symbols if not s["is_public"]] == ["h"]
    _ilean(path.with_suffix(".ilean"), "Scopes", [
        ("Scopes", "A.B.g", [3, 6, 3, 7], [[5, 17, 5, 18, "_private.Scopes.0.A.B.h"]]),
        ("Scopes", "_private.Scopes.0.A.B.h", [5, 12, 5, 13], [[6, 12, 6, 13, "A.B.useH"]]),
    ])
    refs = find_references(selector(f"{path}::A.B.h"), reads_only=True)
    assert [r.line for r in refs] == [7]
    assert set(find_impact([selector(f"{path}::A.B.g")]).impacted_symbols) == {
        f"{path}::A.B.h", f"{path}::A.B.useH"
    }


def test_structured_declaration_queries(source):
    runner = CliRunner()

    def lookup(query, *filters):
        result = runner.invoke(app, ["find", query, *filters, "--output=json"])
        assert result.exit_code == 0, result.output
        return json.loads(result.stdout)

    rows = lookup(str(source))
    assert lookup(f"{source}::*") == rows
    listing = runner.invoke(app, ["find", f"{source}::*"])
    assert listing.exit_code == 0, listing.output
    assert listing.stdout.count("theorem ") == 3 and listing.stdout.count("def ") == 1
    assert len(rows) == 4 and rows[0]["parameters"] == ["α", "x"]
    assert lookup(str(source), "--has-param=x") == [rows[0]]
    assert lookup(f"{source}::A.B.eq*") == [rows[0]]
    assert lookup(f"{source}::C.eq₁") == [rows[2]]
    assert lookup(f"{source}::C.eq₁[proof]") == [{"symbol": "C.eq₁", "value": "by trivial"}]
    result = runner.invoke(app, ["find", f"{source}::A.B.eq*", "--output=count"])
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "1"
    (source.parent / "Other.lean").write_text("theorem other : True := by trivial\n")
    result = runner.invoke(app, ["-L", "lean", "find", str(source.parent), "--kind=theorem", "-o", "json"])
    assert result.exit_code == 0, result.output
    assert len(json.loads(result.stdout)) == 4
    glob = f"{source.parent}/*.lean::*[proof]"
    rows = lookup(glob)
    assert {row["file"] for row in rows} == {str(source), str(source.parent / "Other.lean")}
    assert {r["symbol"] for r in rows} == {"C.eq₁", "A.B.eq₁", "A.B.zero'", "other"}
    directory = runner.invoke(app, [
        "-L", "lean", "find", f"{source.parent}::*[proof]", "-o", "json",
    ])
    assert directory.exit_code == 0, directory.output
    assert json.loads(directory.stdout) == rows
    result = runner.invoke(app, ["find", glob, "-o", "count"])
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == str(len(rows))


def test_matching_filters_declarations_before_formatting(tmp_path):
    path = tmp_path / "Filter.lean"
    path.write_text(
        'namespace Ω\ndef s := "sorry"\ntheorem ok : True := by trivial\n'
        'theorem todo : True := by sorry\nend Ω\n'
    )

    def lookup(symbol, *args):
        result = CliRunner().invoke(app, ["find", f"{path}{symbol}", "--matching", "sorry", *args])
        assert result.exit_code == 0, result.output
        return result.stdout.strip()

    assert lookup("::Ω.*") == "theorem todo : True := by sorry"
    assert lookup("::*", "-o", "selector") == f"{path}::Ω.todo"
    assert lookup("::Ω.*[proof]") == "by sorry"
    assert lookup("::Ω.ok", "-o", "count") == "0"
    rows = json.loads(lookup("", "--kind=theorem", "-o", "json"))
    assert [row["name"] for row in rows] == ["todo"]


def test_tactic_sequences_and_rewrites(tmp_path):
    path = tmp_path / "Steps.lean"
    path.write_text("""def f (n : Nat) := n
theorem t (n : Nat) : f n = n := by
  rw [f]
  exact rfl
""")
    assert find_pattern("rw [$X]", str(path))[0].captures["X"] == "f"
    assert find_pattern("by $...TS", str(path))[0].captures["TS"] == "rw [f]\n  exact rfl"
    before = path.read_text()
    _, count = replace_pattern("exact $X", "exact id $X", str(path), apply=True)
    assert count == 1
    assert path.read_text() == before.replace("exact rfl", "exact id rfl")


def test_enclosing_declaration_and_tactic_filters(tmp_path):
    path = tmp_path / "Contexts.lean"
    path.write_text("""def first x y := x
def stub : Nat := sorry
example : True := by sorry
theorem t : True := by sorry
theorem s : True := sorry
""")
    assert emend_core.collect_symbols_from_str(path.read_text(), ext="lean")[0]["param_names"] == ["x", "y"]

    def lines(context):
        return [m.line for m in find_pattern("sorry", str(path), inside=context)]

    assert lines("by") == [3, 4]
    assert lines("theorem") == [4, 5]
    assert lines("def") == [2]
    assert lines("theorem $N : $T := by $P") == [4]
    rule = LintRule(name="no-sorry", language="lean", find="sorry",
                    not_inside="example", message="Complete this declaration")
    assert sorted(v.line for v in run_lint([rule], [str(path)])) == [2, 4, 5]


def test_lake_discovery_excludes_builds_and_packages(tmp_path):
    from emend.file_collection import collect_all_source_files, detect_project_languages
    from emend.project_config import find_project_root

    (tmp_path / "lakefile.toml").touch()
    assert "lean" in detect_project_languages(str(tmp_path))
    hidden = tmp_path / ".lake" / "packages" / "Other"
    hidden.mkdir(parents=True)
    (hidden / "Dep.lean").touch()
    module = tmp_path / "Lib" / "Basic.lean"
    module.parent.mkdir()
    module.touch()
    assert find_project_root(module) == tmp_path
    assert collect_all_source_files(str(tmp_path), ["lean"]) == [str(module)]


@pytest.mark.parametrize("embedded", [
    "/-\ntheorem fake : True := sorry\n-/",
    '  "line\ntheorem fake : True := sorry\n"',
])
def test_recover_declarations_after_an_unparseable_proof(tmp_path, embedded):
    path = tmp_path / "Recovery.lean"
    before = (
        "namespace Ω\ndef prev := 0\ntheorem broken : True := by\n  " + "(" * 32
        + f"\n{embedded}\n"
        + 'theorem later (n : Nat) : n = n := by rfl\nend Ω\n'
    )
    path.write_text(before)
    assert not emend_core.validate_syntax(before, "lean", fragment=False)
    syms = emend_core.collect_symbols_from_str(before, ext="lean")
    assert [s["path"] for s in syms] == [["Ω", "prev"], ["Ω", "later"]]
    assert before.encode()[syms[1]["start_byte"]:syms[1]["end_byte"]].decode() == before.splitlines()[7]
    assert [m.line for m in find_pattern("by rfl", str(path))] == [8]
    assert not find_pattern("sorry", str(path))
    proof = selector(f"{path}::Ω.later[proof]")
    assert get_component(proof) == "by rfl"
    with pytest.raises(ValueError):
        set_component(proof, "(", apply=True)
    assert path.read_text() == before
    set_component(proof, "by simp", apply=True)
    assert path.read_text() == before.replace("by rfl", "by simp")


def test_namespace_in_a_damaged_command(tmp_path):
    # A second argument to a custom command can absorb several following
    # commands into an error node. Only real top-level scope tokens count.
    path = tmp_path / "Scopes.lean"
    src = """assert_not_exists A B
/-
namespace Fake
-/
open Function
universe u v
namespace Outer.Inner
variable {α : Type u} {s t : Set α}
theorem target : True := trivial
end Outer.Inner
theorem outside : True := trivial
"""
    path.write_text(src)
    symbols = emend_core.collect_symbols_from_str(src, ext="lean")
    assert [s["path"] for s in symbols] == [["Outer", "Inner", "target"], ["outside"]]
    assert get_component(selector(f"{path}::Outer.Inner.target[proof]")) == "trivial"


def test_incomplete_tactic_span_is_reparsed_before_an_edit(tmp_path):
    path = tmp_path / "Demo.lean"
    proof = "by\n  refine ?_\n  have H := trivial\n  exact H"
    source = f"""theorem prev : True :=
      (by
        exact trivial)
theorem demo : True := {proof}
theorem later : True := trivial
"""
    path.write_text(source)
    target = selector(f"{path}::demo[proof]")
    assert get_component(target) == proof
    symbols = emend_core.collect_symbols_from_str(source, ext="lean")
    assert source.encode()[symbols[1]["start_byte"]:symbols[1]["end_byte"]].endswith(b"exact H")
    set_component(target, "by trivial", apply=True)
    assert path.read_text() == source.replace(proof, "by trivial")


@pytest.mark.parametrize("proof", [
    "by simpa [id] using h",
    "by simpa only [id] using (id h)",
])
def test_inline_simpa_using_is_part_of_the_selected_proof(tmp_path, proof):
    path = tmp_path / "Using.lean"
    original = (
        "namespace Demo\n"
        f"theorem same (p : Prop) (h : p) : p := {proof} -- keep this\n"
        "theorem other : True := trivial\nend Demo\n"
    )
    path.write_text(original)
    target = selector(f"{path}::Demo.same[proof]")
    assert get_component(target) == proof
    symbol = emend_core.collect_symbols_from_str(original, ext="lean")[0]
    assert original.encode()[:symbol["end_byte"]].endswith(proof.encode())
    set_component(target, "by exact h", apply=True)
    assert path.read_text() == original.replace(proof, "by exact h")


def test_incomplete_inline_proof_tail_refuses_ambiguous_edit(tmp_path):
    path = tmp_path / "Incomplete.lean"
    original = "theorem t (P : Prop) (h : P) : P := by simpa using\n"
    path.write_text(original)
    with pytest.raises(ValueError):
        set_component(selector(f"{path}::t[proof]"), "by exact h", apply=True)
    assert path.read_text() == original


@pytest.mark.parametrize("tail", [
    "", " -- TODO", "\n#check True", "\n#eval 1", "\nend", "\nend Demo",
    "\nprivate def x := 1", "\nvariable (x : Nat)", "\nset_option pp.all true",
    "\ndef x := 1", "\n/- comment -/\nnoncomputable def x := 1",
])
def test_bare_tactic_preserves_following_commands(tmp_path, tail):
    path = tmp_path / "Todo.lean"
    source = f"namespace Demo\ntheorem t : True := by{tail}\ntheorem other : True := trivial\n"
    path.write_text(source)
    target = selector(f"{path}::Demo.t[proof]")
    assert get_component(target) == "by"
    assert get_symbol_source(selector(f"{path}::Demo.t")).strip() == "theorem t : True := by"
    last = emend_core.collect_symbols_from_str(source, ext="lean")[-1]
    assert last["path"] == (["other"] if tail.startswith("\nend") else ["Demo", "other"])
    set_component(target, "by trivial", apply=True)
    assert path.read_text() == source.replace(":= by", ":= by trivial")


@pytest.mark.parametrize("tail", ["def x := 1", "end N"])
def test_replace_bare_tactic_preserves_following_commands(tmp_path, tail):
    path = tmp_path / "Demo.lean"
    source = f"namespace N\ntheorem t : True := by\n{tail}\n"
    path.write_text(source)
    replace_pattern("theorem t : $T := $P", "theorem t : $T := by sorry", str(path), apply=True)
    assert path.read_text() == source.replace(":= by", ":= by sorry")


def test_remove_unfinished_declaration_in_damaged_file(tmp_path):
    path = tmp_path / "Demo.lean"
    tail = "def x := 1\n\ndef broken : True := (\n"
    path.write_text("theorem t : True := by\n" + tail)
    remove_symbol(selector(f"{path}::t"), apply=True)
    assert path.read_text() == tail


@pytest.mark.parametrize("name", ["foo?", "«a.b»", "«*»"])
def test_find_and_edit_literal_names(tmp_path, name):
    path = tmp_path / "Demo.lean"
    before = f"def {name} : Nat := 1\ndef fooX : Nat := 2\n"
    path.write_text(before)
    result = CliRunner().invoke(app, [
        "edit", "set", f"{path}::{name}[body]", "0", "--returns=Nat", "--apply",
    ])
    assert result.exit_code == 0, result.output
    assert path.read_text() == before.replace(":= 1", ":= 0")
    for args in ([name, str(path)], [f"{path}::{name}", "--kind=def"]):
        result = CliRunner().invoke(app, ["find", *args])
        assert result.exit_code == 0 and name in result.output and "fooX" not in result.output


def test_unsupported_command_is_not_part_of_a_proof(tmp_path):
    path = tmp_path / "Unknown.lean"
    source = "theorem t : True := by\nrun_cmd do pure ()\n"
    path.write_text(source)
    with pytest.raises(ValueError):
        set_component(selector(f"{path}::t[proof]"), "by trivial", apply=True)
    assert not find_pattern("theorem t : $T := $P", str(path))
    assert path.read_text() == source


def test_duplicate_declarations_are_searchable_but_cannot_be_edited(tmp_path):
    path = tmp_path / "Demo.lean"
    before = "theorem t : True := by trivial\ntheorem t : True := by exact True.intro\n"
    path.write_text(before)
    assert len(emend_core.collect_symbols_from_str(before, ext="lean")) == 2
    (tmp_path / "Other.lean").write_text("theorem t : True := by trivial\n")
    result = CliRunner().invoke(app, ["find", f"{tmp_path}/*.lean::t"])
    assert result.exit_code == 2 and f"No reliable source range for {path}::t" in result.output
    result = CliRunner().invoke(app, ["find", f"{path}::t", "--matching", "trivial", "-o", "count"])
    assert result.exit_code == 2 and "No reliable source range" in result.output
    with pytest.raises(ValueError):
        set_component(selector(f"{path}::t[proof]"), "by sorry", apply=True)
    with pytest.raises(ValueError):
        remove_symbol(selector(f"{path}::t"), apply=True)
    assert path.read_text() == before


@pytest.mark.parametrize("pattern", ["*", "N.*"])
def test_filtered_replacements_use_one_snapshot_per_file(tmp_path, pattern):
    path = tmp_path / "Demo.lean"
    before = "namespace N\ndef foo : Nat := 1234\ndef bar : Bool := true\ndef baz : Nat := 12\nend N\n"
    path.write_text(before)
    args = ["edit", "set", f"{path}::{pattern}[body]", "0", "--returns=Nat"]
    preview = CliRunner().invoke(app, args)
    assert preview.exit_code == 0 and path.read_text() == before
    applied = CliRunner().invoke(app, [*args, "--apply"])
    assert applied.exit_code == 0 and applied.stdout == preview.stdout
    assert applied.stdout.count("--- ") == 1
    assert path.read_text() == before.replace("1234", "0").replace("12", "0")


def test_filtered_edits_do_not_publish_a_partial_migration(tmp_path):
    path = tmp_path / "Demo.lean"
    before = "def good : Nat := 1\ndef dup : Nat := 2\ndef dup : Nat := 3\n"
    path.write_text(before)
    result = CliRunner().invoke(app, [
        "edit", "set", f"{path}::*[body]", "0", "--returns=Nat", "--apply",
    ])
    assert result.exit_code == 2
    assert path.read_text() == before


def test_multiline_delimiters_and_literals_at_column_zero_remain_searchable_and_editable(tmp_path):
    path = tmp_path / "Multiline.lean"
    before = (
        "theorem t : True := by\n  exact (\n    trivial\n)\n"
        "def f : Nat :=\n1 +\n2\n"
        "def pair : Nat × Nat := ⟨1,\n2⟩\n"
    )
    path.write_text(before)
    assert [m.line for m in find_pattern("trivial", str(path))] == [3]
    assert get_component(selector(f"{path}::t[proof]")).endswith(")")
    assert get_component(selector(f"{path}::f[body]")) == "1 +\n2"
    assert get_component(selector(f"{path}::pair[body]")) == "⟨1,\n2⟩"
    set_component(selector(f"{path}::f[body]"), "3", apply=True)
    assert "def f : Nat :=\n3\n" in path.read_text()


@pytest.mark.parametrize("prefix", ["private ", "@[simp]\n", "private\n", "@[simp] private\n", "public "])
def test_recovery_handles_bare_by_plus_broken_and_modifier_led_declarations(tmp_path, prefix):
    path = tmp_path / "RecoverAll.lean"
    before = (
        "namespace Ω\n"
        "theorem todo : True := by\n"
        f"{prefix}theorem broken : True := by\n  " + "(" * 32 + "\n"
        "end Ω\n"
        "theorem later : True := by rfl\n"
    )
    path.write_text(before)
    syms = emend_core.collect_symbols_from_str(before, ext="lean")
    assert [s["path"] for s in syms] == [["Ω", "todo"], ["later"]]
    assert get_component(selector(f"{path}::later[proof]")) == "by rfl"
    # Filtered edits through EditSession also succeed on recovered files.
    result = CliRunner().invoke(app, [
        "edit", "set", f"{path}::later[proof]", "by trivial", "--returns=True", "--apply",
    ])
    assert result.exit_code == 0, result.output
    assert "theorem later : True := by trivial" in path.read_text()


@pytest.mark.parametrize("filters", [[], ["--returns=p"]])
def test_set_simpa_using_succeeds_and_bare_by_at_eof_is_rejected(tmp_path, filters):
    path = tmp_path / "Simpa.lean"
    before = "theorem t (p : Prop) (h : p) : p := by exact h\n"
    path.write_text(before)
    result = CliRunner().invoke(app, [
        "edit", "set", f"{path}::t[proof]", "by simpa [id] using h", *filters, "--apply",
    ])
    assert result.exit_code == 0, result.output
    assert path.read_text() == "theorem t (p : Prop) (h : p) : p := by simpa [id] using h\n"
    with pytest.raises(ValueError, match="complete declaration component"):
        set_component(selector(f"{path}::t[proof]"), "by", apply=True)
    assert path.read_text() == "theorem t (p : Prop) (h : p) : p := by simpa [id] using h\n"


def test_namespace_named_root_is_an_ordinary_segment():
    # The _root_ escape applies to declaration names, not the namespace command.
    source = (
        "namespace A\nnamespace _root_.B\ndef f := 1\n"
        "end _root_.B\ndef g := 2\nend A\n"
    )
    assert [s["path"] for s in emend_core.collect_symbols_from_str(source, ext="lean")] == [
        ["A", "_root_", "B", "f"], ["A", "g"],
    ]


@pytest.mark.parametrize("proof", ["by trivial -- done", "/- ok -/ by trivial /- done -/"])
def test_filtered_proof_comments_stay_inside_each_replacement(tmp_path, proof):
    path = tmp_path / "Demo.lean"
    source = "theorem α : True := by sorry\ntheorem β : True := by sorry\n"
    path.write_text(source)
    result = CliRunner().invoke(app, [
        "edit", "set", f"{path}::*[proof]", proof, "--returns=True", "--apply",
    ])
    assert result.exit_code == 0, result.output
    assert path.read_text() == source.replace("by sorry", proof)


def test_syntax_edit_cannot_hide_another_command_in_a_comment(tmp_path):
    path = tmp_path / "Demo.lean"
    source = "theorem a : True := by sorry theorem b : True := trivial\n"
    path.write_text(source)
    with pytest.raises(ValueError):
        set_component(selector(f"{path}::a[proof]"), "by trivial -- done", apply=True)
    assert path.read_text() == source


def test_lean_path_with_spaces_is_not_a_pattern(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "My File.lean"
    path.write_text("def foo := 1\n")
    for query in (str(path), f"{path}:1", f"{path}::foo"):
        result = CliRunner().invoke(app, ["-L", "lean", "find", query])
        assert result.exit_code == 0 and "foo" in result.stdout, result.output


def test_module_imports_component_and_scoped_find_without_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "Imports.lean"
    path.write_text("import Foo.Basic\ntheorem t : True := by sorry\n")
    res_imp = CliRunner().invoke(app, ["find", f"{path}::[imports]"])
    assert res_imp.exit_code == 0, res_imp.output
    assert "import Foo.Basic" in res_imp.stdout
    res_sorry = CliRunner().invoke(app, ["-L", "lean", "find", "sorry", "--output=count"])
    assert res_sorry.exit_code == 0, res_sorry.output
    assert res_sorry.stdout.strip() == "1"


def test_import_commands_use_syntax_and_preserve_the_module_header(tmp_path):
    path = tmp_path / "Header.lean"
    header = "/- Ω\nimport Fake\n-/\nmodule\nprelude\n"
    imports = "public import Foo\nimport all Bar"
    tail = " -- (\ntheorem t : True := trivial\n"
    source = header + imports + tail
    path.write_text(source)
    target = f"{path}::[imports]"
    assert get_component(selector(target)).strip() == imports
    runner = CliRunner()
    result = runner.invoke(app, ["find", target, "-o", "json"])
    assert json.loads(result.stdout) == [{"symbol": "", "value": imports}]
    for at, expected in [
        ([], source.replace("theorem", "import New\ntheorem")),
        (["--at=0"], header + "import New\n" + imports + tail),
    ]:
        path.write_text(source)
        result = runner.invoke(app, ["edit", "add", target, "import New", *at, "--apply"])
        assert result.exit_code == 0, result.output
        assert path.read_text() == expected

    path.write_text(header + "def n := 1\n")
    result = runner.invoke(app, ["edit", "add", target, "import New", "--apply"])
    assert result.exit_code == 0
    assert path.read_text() == header + "import New\ndef n := 1\n"


@pytest.mark.parametrize("context", ["theorm", "namespace", "section"])
def test_unknown_within_constraint_is_rejected_for_lean(tmp_path, context):
    path = tmp_path / "Demo.lean"
    path.write_text(
        "namespace N\nsection S\ntheorem t : True := by sorry\n"
        "end S\nend N\ntheorem u : True := by sorry\n"
    )
    with pytest.raises(ValueError, match="Unknown inside/not_inside constraint"):
        find_pattern("sorry", str(path), inside=context)
    before = path.read_text()
    result = CliRunner().invoke(app, [
        "edit", "replace", "sorry", "trivial", str(path), "--not-within", context, "--apply",
    ])
    assert result.exit_code == 2
    assert path.read_text() == before


def test_lean_unsupported_operations_and_deadcode_skip(tmp_path):
    from emend.transform import find_dead_code, move_symbol, safe_delete

    path = tmp_path / "Demo.lean"
    path.write_text("def unused := 1\n")
    assert list(find_dead_code(str(tmp_path))) == []
    with pytest.raises(ValueError, match="unsupported"):
        move_symbol(selector(f"{path}::unused"), str(tmp_path / "Other.lean"))
    with pytest.raises(ValueError, match="unsupported"):
        safe_delete(selector(f"{path}::unused"), cascade=True)


def test_cli_edit_infers_non_lean_languages_without_dash_l(tmp_path):
    ts = tmp_path / "app.ts"
    ts.write_text("function greet(name: string): string {\n  console.log(name);\n  return name;\n}\n")
    found = CliRunner().invoke(app, ["find", "console.log($X)", str(ts), "--output=json"])
    assert found.exit_code == 0, found.output
    assert json.loads(found.stdout)["matches"][0]["captures"] == {"X": "name"}
    glob_res = CliRunner().invoke(app, ["find", f"{tmp_path}/*.ts::greet"])
    assert glob_res.exit_code == 0 and "function greet" in glob_res.stdout
    removed = CliRunner().invoke(app, ["edit", "rm", f"{ts}::greet", "--apply"])
    assert removed.exit_code == 0, removed.output
    assert "greet" not in ts.read_text()


def test_python_wildcard_json_and_single_component_matching(tmp_path):
    py = tmp_path / "mod.py"
    py.write_text(
        "def foo_one() -> int:\n    print(1)\n    return 1\n"
        "def bar_two() -> int:\n    return 2\n"
    )
    res = CliRunner().invoke(app, ["find", f"{py}::foo_*", "--output=json"])
    assert res.exit_code == 0, res.output
    assert [r["name"] for r in json.loads(res.stdout)] == ["foo_one"]
    res_match = CliRunner().invoke(app, ["find", f"{py}::foo_one[returns]", "--matching", "print($X)"])
    assert res_match.exit_code == 0, res_match.output
    assert res_match.stdout.strip() == "int"
    res_nomatch = CliRunner().invoke(app, ["find", f"{py}::bar_two[returns]", "--matching", "print($X)"])
    assert res_nomatch.exit_code == 0, res_nomatch.output
    assert res_nomatch.stdout.strip() == ""


def test_detached_facts_preserves_invalid_compiler_indexes(tmp_path):
    path = tmp_path / "Main.lean"
    path.write_text("def f := 0\n")
    path.with_suffix(".ilean").write_text("{")
    store = AnalysisStore.open(tmp_path)
    detached = store.detached_facts()
    try:
        assert str(path.resolve()) in detached.invalid_compiler_indexes()
    finally:
        detached.close()


@pytest.mark.parametrize("keyword,name,middle", [
    ("theorem", "Sub.second", ["Ω", "Sub", "second"]),
    ("lemma", "_root_.Global.second", ["Global", "second"]),
    ("@[simp] theorem", "second", ["Ω", "second"]),
    ("protected theorem", "second", ["Ω", "second"]),
    ("public theorem", "second", ["Ω", "second"]),
    ("public\ntheorem", "second", ["Ω", "second"]),
    ("public -- attached to this theorem\ntheorem", "second", ["Ω", "second"]),
    ("@[simp] private\ntheorem", "second", ["Ω", "second"]),
    ("private theorem", "second", ["Ω", "second"]),
    ("private\ntheorem", "second", ["Ω", "second"]),
])
def test_nested_proof_error_keeps_following_declaration_in_the_index(
    tmp_path, keyword, name, middle
):
    # A closing parenthesis at the end of an indented tactic can cause
    # tree-sitter to consume the next declaration as part of the proof.
    path = tmp_path / "Nested.lean"
    src = f"""namespace Ω
theorem first : True := by
  have h := id (α := True ∧ True ∧ True) (by
    exact ⟨True.intro, by trivial, True.intro⟩)
  trivial
  /-
theorem fake : True := by trivial
  -/
{keyword} {name}
    (p : Prop) (a : p) (b : p)
    {{q : Prop}} (c : q) (d : p) :
    p ∧ q := by
  have aux : p := by
    exact a
  exact ⟨aux, c⟩

theorem third : True := by trivial
end Ω
"""
    in_module = keyword.startswith("public")
    if in_module:
        src = "module\n" + src
    path.write_text(src)
    expected = [["Ω", "first"], middle, ["Ω", "third"]]
    symbols = emend_core.collect_symbols_from_str(src, ext="lean")
    assert [s["path"] for s in symbols] == expected
    assert symbols[1]["line"] == 9 + in_module
    assert symbols[1]["end_byte"] is None
    assert symbols[1]["is_public"] is ("private" not in keyword)
    items = emend_core.declaration_ranges(src, "proof", "lean")
    assert [d["path"] for d in items] == expected
    assert items[1]["kind"] == "theorem"
    # A name alone cannot justify a source edit.
    for item in items[:2]:
        assert item["declaration"] is None and item["component"] is None
        with pytest.raises(ValueError):
            set_component(selector(f"{path}::{'.'.join(item['path'])}[proof]"), "by trivial", apply=True)
    assert path.read_text() == src
    assert get_component(selector(f"{path}::Ω.third[proof]")) == "by trivial"


def test_module_visibility_inherits_public_sections_until_end():
    src = """module
public import Init.Data.Nat

def hidden := 5
public def visible := 1
namespace N
def inner := 7
public section A.B
def shown := 4
private def fixed := 4
namespace Z
def inherited := 2
end Z
end B
def remaining := 2
end A
def again := 5
end N
def last := 1
"""
    symbols = emend_core.collect_symbols_from_str(src, ext="lean")
    assert [".".join(s["path"]) for s in symbols if s["is_public"]] == [
        "visible", "N.shown", "N.Z.inherited", "N.remaining",
    ]
    assert [s["name"] for s in symbols if not s["is_public"]] == [
        "hidden", "inner", "fixed", "again", "last",
    ]


def test_wrapped_mutual_opener_preserves_section_visibility_and_namespace():
    src = """module
public import Init.Data.Nat
namespace A
public section
set_option pp.universes true in
mutual
def one := 1
def two := 2
end
def visible := one + two
end
def hidden := 3
end A
"""
    assert [(s["path"], s["is_public"]) for s in emend_core.collect_symbols_from_str(src, ext="lean")] == [
        (["A", "one"], True),
        (["A", "two"], True),
        (["A", "visible"], True),
        (["A", "hidden"], False),
    ]


@pytest.mark.parametrize("ending", ["end unknown", "end $name", "end\n\nunknownCmd"])
def test_damaged_scope_does_not_discard_an_enclosing_public_section(ending):
    # A malformed named end doesn't match an anonymous section. A separate
    # unrecognized command after a bare end can parse as its name.
    src = f"""module
public section
{ending}
def x := 1
"""
    x, = emend_core.collect_symbols_from_str(src, ext="lean")
    assert x["is_public"] is ("\n" not in ending)


def test_local_commands_preserve_the_name_without_offering_a_partial_edit(tmp_path):
    path = tmp_path / "Options.lean"
    src = """module
namespace Local
open Classical in
set_option pp.universes true in
public theorem visible : True := by simpa using True.intro

open Classical in
def hidden := True

def plain := False
end Local
"""
    path.write_text(src)
    symbols = emend_core.collect_symbols_from_str(src, ext="lean")
    assert [s["path"] for s in symbols] == [["Local", k] for k in ("visible", "hidden", "plain")]
    assert [s["is_public"] for s in symbols] == [True, False, False]
    assert [s["line"] for s in symbols] == [5, 8, 10]
    assert [s["end_byte"] is None for s in symbols] == [True, True, False]
    with pytest.raises(ValueError):
        set_component(selector(f"{path}::Local.visible[proof]"), "by exact True.intro", apply=True)
    assert get_component(selector(f"{path}::Local.plain[body]")) == "False"
    assert path.read_text() == src


@pytest.mark.parametrize("scope", ["namespace A.B", "public section A.B"])
def test_indented_end_name_closes_every_segment(scope):
    src = f"module\n{scope}\ndef first := 1\nend\n  A.B\ndef last := 2\n"
    _, last = emend_core.collect_symbols_from_str(src, ext="lean")
    assert last["path"] == ["last"]
    assert not last["is_public"]


def test_public_modifier_survives_root_error():
    src = "module\npublic theorem broken : True := by\n  " + "(" * 32 + "\npublic theorem last : True := by trivial\n"
    last, = emend_core.collect_symbols_from_str(src, ext="lean")
    assert last["path"] == ["last"]
    assert last["is_public"]


def test_truncated_local_class_command_is_not_a_declaration():
    src = "variable (X) in\nclass abbrev MyClass (X : Type) := Inhabited X\n"
    assert all(s["name"] != "abbrev" for s in emend_core.collect_symbols_from_str(src, ext="lean"))


def test_reparse_scope_swallowed_by_preceding_open():
    src = """assert_not_exists A.B C.D E F

open Function (Surjective)

namespace N

variable {R : Type*}

def test := 1
end N
"""
    declaration, = emend_core.collect_symbols_from_str(src, ext="lean")
    assert declaration["path"] == ["N", "test"]


def test_malformed_local_command_cannot_publish_a_declaration():
    src = "module\nopen $typeName (a) in\ninstance derived : Top $typeName := foo"
    assert emend_core.collect_symbols_from_str(src, ext="lean") == []


def test_local_binder_changes_preserve_visibility():
    src = """module
namespace Foo
variable {p : Prop} (q : Prop)
variable (p) in
theorem fromGiven (h : p) : p := h
include q
omit q in
public theorem always : True := by trivial
end Foo
"""
    symbols = emend_core.collect_symbols_from_str(src, ext="lean")
    assert [(s["path"], s["is_public"], s["end_byte"]) for s in symbols] == [
        (["Foo", "fromGiven"], False, None),
        (["Foo", "always"], True, None),
    ]


def test_command_keyword_misparsed_as_an_identifier(tmp_path):
    # The mathematical notation puts the following "def" in an application
    # inside ERROR. Recover the name only, keeping the earlier range closed.
    code = "namespace N\ndef f (n : Int) := |n|\ndef next := 1\nend N\n"
    f, nxt = emend_core.collect_symbols_from_str(code, ext="lean")
    assert [f["path"], nxt["path"]] == [["N", "f"], ["N", "next"]]
    assert f["end_byte"] is nxt["end_byte"] is None
    assert nxt["line"] == 3
    path = tmp_path / "Abs.lean"
    path.write_text(code)
    with pytest.raises(ValueError):
        set_component(selector(f"{path}::N.next[body]"), "2", apply=True)
    assert path.read_text() == code


def test_recover_names_from_a_damaged_module_tail():
    # Valid Lean with Mathlib. The static grammar loses all declarations
    # after a tactic with nested norm and absolute value notation.
    code = '''namespace N
theorem first : True := by
  have h (x : ℝ) : ‖x‖ ≤ ‖x‖ := (le_refl _).trans (le_refl _)
  trivial
theorem second (x : ℝ) (p q : ℕ) : True := by
  have H : True := by
    exact (by trivial)
  have z : ¬|‖x‖ ^ p| ≤ ‖x‖ ^ q → 1 ≤ ‖x‖ → True := by
    have h : 0 ≤ ‖x‖ ^ p := by positivity
    simp
  trivial

/-
def bogusComment := 0
-/
def label := "line
def bogusString := 0
"
def outer : Nat :=
  helper
where
  helper := 1
end N
namespace S
def found : Inhabited Nat where
  default := 0
end S
'''
    items = emend_core.collect_symbols_from_str(code, ext="lean")
    assert [item["path"] for item in items] == [
        ["N", "first"], ["N", "second"], ["N", "label"], ["N", "outer"], ["S", "found"],
    ]
    assert [item["line"] for item in items[-3:]] == [16, 19, 25]
    for item in emend_core.declaration_ranges(code, "body", "lean")[-3:]:
        assert item["declaration"] is None and item["component"] is None
