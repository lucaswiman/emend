"""The native Datalog engine evaluates CozoScript the way CozoDB 0.7.6 did.

Every expected value below was produced by running the same script through
``cozo-embedded==0.7.6`` (the engine this one replaces).  A query the engine
cannot evaluate has to raise an ordinary exception: a policy ``datalog`` check
turns each returned row into a violation, so a silently empty or different
result is a check that silently passes.
"""

from __future__ import annotations

import math
import time

import pytest

from emend.emend_core import PyFactDb

BS = chr(92)  # one backslash, spelled so that no layer re-escapes it


@pytest.fixture
def db():
    database = PyFactDb()
    yield database
    database.close()


def rows(db, query, params=None):
    return db.run(query, params)["rows"]


def rejected(db, query, match=None, params=None):
    """*query* raises an ordinary exception and the database stays usable."""
    with pytest.raises(Exception, match=match) as caught:
        db.run(query, params)
    assert isinstance(caught.value, Exception)
    assert db.run("?[a] <- [[1]]")["rows"] == [[1]]
    return str(caught.value)


A123 = "a[x] <- [[1], [2], [3]]\n"


class TestLayout:
    """Newlines are whitespace, as in CozoScript; rules.yaml queries wrap."""

    def test_newline_inside_an_expression(self, db):
        assert rows(db, A123 + "?[x] := a[x],\n   (x == 1 ||\n    x == 2)") == [[1], [2]]

    def test_newline_inside_a_list_and_a_call(self, db):
        assert rows(db, A123 + "?[x] := a[x], is_in(x,\n  [1,\n   2])") == [[1], [2]]

    def test_newline_before_a_comma(self, db):
        assert rows(db, A123 + "?[x] := a[x]\n   , x > 1") == [[2], [3]]

    def test_newline_inside_the_head_and_before_the_body(self, db):
        assert rows(db, A123 + "?[x,\n  y]\n :=\n a[x], y = 1") == [[1, 1], [2, 1], [3, 1]]

    def test_rules_still_end_at_the_next_rule(self, db):
        assert rows(db, A123 + "b[x] := a[x], x > 1\nc[x] := b[x], x < 3\n?[x] := c[x]") == [[2]]

    def test_options_on_their_own_lines(self, db):
        assert rows(db, A123 + "?[x] := a[x]\n:order -x\n:limit 2\n:offset 1") == [[2], [1]]

    def test_trailing_commas(self, db):
        assert rows(db, A123 + "?[x,] := a[x,], is_in(x, [1, 2,],), x > 1,") == [[2]]
        assert rows(db, "v[x] <- [[1,], [2,],]\n?[x] := v[x]") == [[1], [2]]

    def test_a_doubled_comma_is_rejected(self, db):
        rejected(db, A123 + "?[x] := a[x], x != 1,,")
        rejected(db, A123 + "?[x,,] := a[x]")

    def test_block_and_line_comments(self, db):
        query = A123 + "?[x] := a[x], /* not\nthis */ x > 1 # nor this\n# or this"
        assert rows(db, query) == [[2], [3]]

    def test_unterminated_block_comment_is_rejected(self, db):
        rejected(db, A123 + "?[x] := a[x] /* open", match="comment")

    def test_double_slash_is_not_a_comment(self, db):
        rejected(db, "?[a] := a = 1 // x")

    def test_enclosing_braces(self, db):
        assert rows(db, "{?[a] := a = 1}") == [[1]]


class TestNumericLiterals:
    def test_forms(self, db):
        row, = rows(db, "?[a, b, c, d, e] := a = 1e3, b = 5., c = 0x1F, d = 1_000, e = 1.5e-1")
        assert row == [1000.0, 5.0, 31, 1000, 0.15]
        assert [type(cell) for cell in row] == [float, float, int, int, float]

    def test_integer_out_of_range_is_rejected(self, db):
        rejected(db, "?[a] := a = 99999999999999999999", match="integer")

    def test_leading_dot_is_rejected(self, db):
        rejected(db, "?[a] := a = .5")


class TestNegatedGroups:
    """``not (...)`` is De Morgan's law over its atoms, as in CozoScript."""

    def test_single_atom_group_equals_the_bare_negation(self, db):
        query = A123 + "c[x] <- [[1]]\n?[x] := a[x], not {}"
        assert rows(db, query.format("c[x]")) == [[2], [3]]
        assert rows(db, query.format("(c[x])")) == [[2], [3]]

    def test_group_of_two_atoms(self, db):
        query = A123 + "c[x] <- [[1]]\nd[x] <- [[1], [2]]\n?[x] := a[x], not (c[x], d[x])"
        assert rows(db, query) == [[2], [3]]

    def test_group_written_before_the_atom_that_binds_its_variable(self, db):
        query = A123 + "c[x] <- [[1]]\nd[x] <- [[1], [2]]\n?[x] := not (c[x], d[x]), a[x]"
        assert rows(db, query) == [[2], [3]]

    def test_local_variables_are_existential_per_atom(self, db):
        # Cozo: x=1 has some b[1, k] and some c[1, k], so both negations fail.
        query = (A123 + "b[x, k] <- [[1, 10]]\nc[x, k] <- [[1, 20]]\n"
                 "?[x] := a[x], not (b[x, k], c[x, k])")
        assert rows(db, query) == [[2], [3]]

    def test_group_of_predicates(self, db):
        assert rows(db, A123 + "?[x] := a[x], not (x == 1, x == 2)") == [[1], [2], [3]]
        assert rows(db, A123 + "?[x] := a[x], not (x > 1 && x < 3)") == [[1], [3]]

    def test_double_negation(self, db):
        assert rows(db, A123 + "c[x] <- [[1]]\n?[x] := a[x], not (not c[x])") == [[1]]

    def test_negated_disjunction(self, db):
        query = A123 + "c[x] <- [[1]]\nd[x] <- [[2]]\n?[x] := a[x], not (c[x] or d[x])"
        assert rows(db, query) == [[3]]

    def test_stored_relation_in_a_group(self, db):
        db.put_relations({"entry_point_name": [["two"]]})
        query = ("n[x] <- [['one'], ['two']]\n"
                 "?[x] := n[x], not {}")
        assert rows(db, query.format("*entry_point_name[x]")) == [["one"]]
        assert rows(db, query.format("(*entry_point_name[x])")) == [["one"]]

    def test_negated_atom_with_an_unbound_variable_is_existential(self, db):
        query = A123 + "b[x, k] <- [[1, 10], [5, 50]]\n?[x] := a[x], not b[x, {}]"
        assert rows(db, query.format("k")) == [[2], [3]]
        assert rows(db, query.format("_")) == [[2], [3]]

    def test_negated_constant_atom(self, db):
        assert rows(db, A123 + "c[x] <- [[5]]\n?[x] := a[x], not c[5]") == []
        assert rows(db, A123 + "c[x] <- [[5]]\n?[x] := a[x], not c[6]") == [[1], [2], [3]]

    @pytest.mark.parametrize("body", [
        "a[x], not d[k]",
        "a[x], not d[_]",
        "not a[x]",
        "a[x], not (b[x, k], d[k])",
        "a[x], not x = 2",
        "a[x], not (y = x, y == 2)",
        "a[x], not (b[x, k], k > 20)",
    ])
    def test_unsafe_negation_is_rejected(self, db, body):
        query = A123 + "b[x, k] <- [[1, 10], [2, 30]]\nd[k] <- [[30]]\n?[x] := " + body
        rejected(db, query, match="unsafe negation|unbound")


class TestDisjunction:
    def test_or_between_atoms(self, db):
        base = A123 + "c[x] <- [[1]]\nd[x] <- [[2]]\n"
        assert rows(db, base + "?[x] := a[x], c[x] or d[x]") == [[1], [2]]
        assert rows(db, base + "?[x] := c[x] or d[x], a[x]") == [[1], [2]]
        assert rows(db, base + "?[x] := a[x], (c[x] or d[x])") == [[1], [2]]

    def test_or_between_unifications(self, db):
        assert rows(db, "?[a] := a = 1 or a = 2") == [[1], [2]]

    def test_or_mixing_an_atom_and_a_predicate(self, db):
        assert rows(db, A123 + "y[x] <- [[7]]\n?[x] := a[x], x > 2 or y[x]") == [[3]]

    def test_or_across_lines(self, db):
        assert rows(db, A123 + "?[x] := a[x], x == 1 or\n   x == 2") == [[1], [2]]

    def test_each_branch_feeds_the_aggregate(self, db):
        query = ("v[x] <- [[1], [2]]\nc[x] <- [[1]]\nd[x] <- [[1], [2]]\n"
                 "?[count(x)] := v[x], (c[x] or d[x])")
        assert rows(db, query) == [[3]]


class TestNotPrecedence:
    """``not`` negates the whole atom; ``!`` negates one operand."""

    def test_not_covers_the_whole_predicate(self, db):
        assert rows(db, A123 + "?[x] := a[x], not x == 1 && x == 2") == [[1], [2], [3]]
        assert rows(db, A123 + "?[x] := a[x], not x == 1 || x == 1") == [[2], [3]]

    def test_not_stops_at_or(self, db):
        assert rows(db, A123 + "?[x] := a[x], not x > 1 or x == 3") == [[1], [3]]

    def test_bang_binds_tighter(self, db):
        assert rows(db, A123 + "?[x] := a[x], !(x > 1) || x == 3") == [[1], [3]]


HOSTILE = {
    "deep parentheses": "?[a] := a = " + "(" * 50_000 + "1" + ")" * 50_000,
    "deep lists": "?[a] <- [[" + "[" * 50_000 + "]" * 50_000 + "]]",
    "deep list expression": "?[a] := a = " + "[" * 50_000 + "]" * 50_000,
    "bang chain": "?[a] := a = " + "!" * 200_000 + "true",
    "minus chain": "?[a] := a = " + "-" * 200_000 + "1",
    "not chain": A123 + "?[x] := a[x], " + "not " * 100_000 + "a[x]",
    "not group chain": A123 + "?[x] := a[x], " + "not (" * 50_000 + "a[x]" + ")" * 50_000,
    "group chain": A123 + "?[x] := " + "(" * 50_000 + "a[x]" + ")" * 50_000,
    "call chain": "?[a] := a = " + "length(" * 50_000 + "'x'" + ")" * 50_000,
    "plus chain": "?[a] := a = 1" + " + 1" * 200_000,
    "power chain": "?[a] := a = 1" + " ^ 1" * 200_000,
    "comparison chain": "?[a] := a = 1" + " == 1" * 200_000,
    "mixed arity entry rules ordered": "v[a] <- [[1], [2]]\n?[a, b] := v[a], b = 1\n?[a] := v[a]\n:order b",
    "mixed arity entry rules": "v[a] <- [[1], [2]]\n?[a] := v[a]\n?[a, b] := v[a], b = 1",
    "mixed arity aggregate rules": "v[a] <- [[1], [2]]\np[a, count(b)] := v[a], b = 1\np[a] := v[a]\n?[a] := p[a]",
    "aggregate and plain rule": "v[a] <- [[1], [2]]\np[a] := v[a]\np[count(a)] := v[a]\n?[a] := p[a]",
    "inline row arity": "v[a] <- [[1, 2]]\n?[a] := v[a]",
    "integer literal overflow": "?[a] := a = 9223372036854775808",
    "limit overflow": "?[a] <- [[1]] :limit 99999999999999999999",
    "negative limit": "?[a] <- [[1]] :limit -1",
    "unterminated string": "?[a] := a = 'abc",
    "unterminated raw string": '?[a] := a = "abc',
    "lone dollar": "?[a] := a = $",
    "truncated head": "?[",
    "truncated body": "?[a] :=",
    "stray operator": "?[a] := a = 1 +",
    "stray bracket": "?[a] := a = ]",
    "control characters": "?[a] := a = \x00\x01",
    "non-ascii identifier": "?[é] := é = 1",
    "empty": "",
    "only a comment": "# nothing",
    "division by zero in modulo": "?[a] := a = 7 % 0",
    "unknown option": "?[a] <- [[1]] :frobnicate 3",
    "mutation": "?[a] <- [[1]] :put entry_point_name {a}",
    "system command": "::remove entry_point_name",
}


class TestHostileQueries:
    """Nothing in the query text can panic or overflow the stack."""

    @pytest.mark.parametrize("name", sorted(HOSTILE))
    def test_raises_an_ordinary_exception(self, db, name):
        rejected(db, HOSTILE[name])

    def test_ragged_parameter_rows_are_rejected(self, db):
        rejected(db, "?[a, b] <- $rows :order b", params={"rows": [[1, 2], [3]]}, match="column")

    def test_integer_arithmetic_wraps_like_cozo(self, db):
        big = 9223372036854775807
        assert rows(db, f"?[a, b, c] := a = {big} + 1, b = {big} * 2, c = -{big} - 2") == [
            [-big - 1, -2, big],
        ]
        assert rows(db, f"?[a] := a = -(0 - {big} - 1)") == [[-big - 1]]

    def test_dividing_the_minimum_integer_does_not_panic(self, db):
        big = 9223372036854775807
        assert len(rows(db, f"?[a] := a = (0 - {big} - 1) / (0 - 1)")) == 1
        assert rows(db, "?[a] <- [[1]]") == [[1]]

    def test_deeply_nested_parameter_is_rejected(self, db):
        value = []
        for _ in range(100_000):
            value = [value]
        with pytest.raises(Exception, match="nest"):
            db.run("?[a] <- $rows", {"rows": [[value]]})
        assert rows(db, "?[a] <- $rows", {"rows": [[[1, [2, [3]]]]]}) == [[[1, [2, [3]]]]]

    def test_a_long_flat_condition_is_evaluated(self, db):
        condition = " || ".join(f"x == {i}" for i in range(5_000))
        assert rows(db, A123 + f"?[x] := a[x], {condition}") == [[1], [2], [3]]

    def test_a_large_list_is_evaluated(self, db):
        items = ", ".join(str(i) for i in range(50_000))
        assert rows(db, A123 + f"?[x] := a[x], is_in(x, [{items}])") == [[1], [2], [3]]

    def test_many_disjunctive_branches_are_rejected_not_expanded(self, db):
        clause = "(x == 1 or x == 2)"
        rejected(db, A123 + "?[x] := a[x], " + ", ".join([clause] * 40), match="branches")


class TestUnknownRules:
    def test_undefined_rule_is_rejected(self, db):
        message = rejected(db, "?[n] := symbl[n]", match="symbl")
        assert "not found" in message or "not defined" in message

    def test_undefined_rule_named_like_a_stored_relation_hints_at_the_star(self, db):
        assert "*symbol" in rejected(db, "?[n] := symbol[n, _, _, _, _, _, _]", match="symbol")

    def test_undefined_rule_under_negation_is_rejected(self, db):
        rejected(db, A123 + "?[x] := a[x], not nosuch[x]", match="nosuch")

    def test_undefined_rule_is_rejected_without_data(self, db):
        rejected(db, "e[x] <- []\n?[x] := e[x], nosuch[x]", match="nosuch")

    def test_arity_mismatch_is_rejected(self, db):
        rejected(db, "p[a, b] <- [[1, 2]]\n?[x] := p[x]", match="(?i)arity")
        rejected(db, A123 + "p[a, b] := a[a], b = 1\n?[x] := a[x], not p[x]", match="(?i)arity")
        rejected(db, A123 + "?[x] := a[x], a[x, y]", match="(?i)arity")

    def test_conflicting_heads_are_rejected(self, db):
        rejected(db, A123 + "?[x] := a[x]\n?[x, y] := a[x], y = 1", match="conflicting")
        rejected(db, A123 + "p[x] := a[x]\np[count(x)] := a[x]\n?[x] := p[x]", match="conflicting")
        rejected(db, A123 + "p[min(x)] := a[x]\np[max(x)] := a[x]\n?[x] := p[x]", match="conflicting")

    def test_same_head_under_other_variable_names_is_a_union(self, db):
        assert rows(db, A123 + "?[x] := a[x], x < 2\n?[y] := a[z], y = z + 5, z > 2") == [[1], [8]]

    def test_inline_relation_defined_twice_is_rejected(self, db):
        rejected(db, A123 + "a[x] := x = 7\n?[x] := a[x]", match="multiple definitions")
        rejected(db, A123 + "a[x] <- [[9]]\n?[x] := a[x]", match="multiple definitions")

    def test_missing_entry_rule_is_rejected(self, db):
        rejected(db, A123 + "b[x] := a[x]", match=r"\?")

    def test_unknown_stored_relation_and_column_are_rejected_without_data(self, db):
        rejected(db, "e[x] <- []\n?[x] := e[x], *nosuch[x]", match="nosuch")
        rejected(db, "e[x] <- []\n?[x] := e[x], *symbol{nosuchcol: x}", match="nosuchcol")
        rejected(db, "e[x] <- []\n?[x] := e[x], *symbol[x, y]", match="7 columns")

    def test_named_arguments_on_a_rule_are_rejected(self, db):
        rejected(db, A123 + "?[x] := a{x}", match="named")


class TestUnknownFunctions:
    """Rejected when the query is planned, whatever the data holds."""

    EMPTY = "e[x] <- []\n"

    def test_unknown_function(self, db):
        rejected(db, self.EMPTY + "?[x] := e[x], nosuchfn(x)", match="nosuchfn")
        rejected(db, self.EMPTY + "?[x, y] := e[x], y = nosuchfn(x)", match="nosuchfn")
        rejected(db, self.EMPTY + "?[x] := e[x], not nosuchfn(x)", match="nosuchfn")

    def test_wrong_number_of_arguments(self, db):
        rejected(db, self.EMPTY + "?[x] := e[x], starts_with(x)", match="starts_with")
        rejected(db, self.EMPTY + "?[x, y] := e[x], y = max()", match="max")

    def test_unknown_aggregate(self, db):
        rejected(db, self.EMPTY + "?[nosuchagg(x)] := e[x]", match="nosuchagg")
        rejected(db, self.EMPTY + "p[x, nosuchagg(y)] := e[x], y = 1\n?[x] := p[x, _]", match="nosuchagg")

    def test_aggregate_used_as_a_function(self, db):
        rejected(db, self.EMPTY + "?[x, c] := e[x], c = count(x)", match="count")

    def test_missing_parameter(self, db):
        rejected(db, self.EMPTY + "?[x] := e[x], x == $nope", match="nope")
        rejected(db, self.EMPTY + "?[x] := e[x], *entry_point_name[$nope]", match="nope")

    def test_unbound_variables(self, db):
        rejected(db, self.EMPTY + "?[y] := e[x]", match="unbound")
        rejected(db, self.EMPTY + "?[count(y)] := e[x]", match="unbound")
        rejected(db, self.EMPTY + "?[x] := e[x], y > 1", match="unbound")
        rejected(db, self.EMPTY + "?[x] := e[x], z = y + q", match="unbound")
        rejected(db, self.EMPTY + "?[_] := e[_]", match="unbound")

    def test_unification_order_does_not_matter(self, db):
        assert rows(db, A123 + "?[x] := a[x], x = y, y = 1") == [[1]]
        assert rows(db, A123 + "?[x, y] := y > 3, y = x * 2 + 1, a[x]") == [[2, 5], [3, 7]]

    def test_unknown_order_column(self, db):
        rejected(db, A123 + "?[x] := a[x] :order y", match="y")


class TestStratification:
    CYCLE = ["p1[x] := p2[x]", "p2[x] := p3[x]", "p3[x] := n[x], not p1[x]"]

    @pytest.mark.parametrize("order", [[0, 1, 2], [2, 1, 0], [1, 0, 2], [1, 2, 0]])
    def test_negative_cycle_is_rejected_in_any_rule_order(self, db, order):
        rules = "\n".join(self.CYCLE[i] for i in order)
        rejected(db, "n[x] <- [[1], [2], [3]]\n" + rules + "\n?[x] := p3[x]",
                 match="unstratifiable")

    def test_longer_negative_cycle_is_rejected(self, db):
        rules = "\n".join(f"p{i}[x] := p{i + 1}[x]" for i in range(1, 9))
        rejected(db, "n[x] <- [[1]]\n" + rules + "\np9[x] := n[x], not p1[x]\n?[x] := p1[x]",
                 match="unstratifiable")

    def test_self_negation_is_rejected(self, db):
        rejected(db, "n[x] <- [[1]]\np[x] := n[x], not p[x]\n?[x] := p[x]", match="unstratifiable")

    def test_aggregation_cycle_is_rejected(self, db):
        query = ("v[a] <- [[1], [2]]\nn[a] := v[a]\nm[count(a)] := n[a]\n"
                 "n[a] := m[a]\n?[a] := n[a]")
        rejected(db, query, match="unstratifiable")

    def test_negation_below_recursion_is_evaluated(self, db):
        query = ("e[a, b] <- [[1, 2], [2, 3], [3, 4], [4, 1], [5, 6]]\nblocked[a] <- [[3]]\n"
                 "open[a, b] := e[a, b], not blocked[a]\n"
                 "r[a, b] := open[a, b]\nr[a, c] := r[a, b], open[b, c]\n"
                 "?[b] := r[1, b]")
        assert rows(db, query) == [[2], [3]]

    def test_mutual_and_nonlinear_recursion(self, db):
        query = ("e[a, b] <- [[1, 2], [2, 3], [3, 4]]\n"
                 "ev[x] := e[x, _], x == 1\nev[x] := od[y], e[y, x]\nod[x] := ev[y], e[y, x]\n"
                 "?[x] := ev[x]")
        assert rows(db, query) == [[1], [3]]
        query = ("e[a, b] <- [[1, 2], [2, 3], [3, 4], [4, 1], [5, 5]]\n"
                 "r[a, b] := e[a, b]\nr[a, c] := r[a, b], r[b, c]\n?[b] := r[1, b]")
        assert rows(db, query) == [[1], [2], [3], [4]]

    def test_aggregate_over_a_recursive_relation(self, db):
        query = ("v[a] <- [[1], [2]]\nn[a] := v[a]\nn[a] := n[b], a = b + 1, a < 6\n"
                 "?[count(a)] := n[a]")
        assert rows(db, query) == [[5]]

    def test_long_alternating_negation_chain(self, db):
        depth = 3_000
        rules = "\n".join(f"p{i}[x] := n[x], not p{i - 1}[x]" for i in range(1, depth + 1))
        program = "n[x] <- [[1]]\np0[x] := n[x], x > 5\n" + rules
        assert rows(db, program + f"\n?[x] := p{depth}[x]") == []
        assert rows(db, program + f"\n?[x] := p{depth - 1}[x]") == [[1]]


class TestReadOnly:
    WORDS = ["update", "create", "put", "rm", "remove", "replace"]

    @pytest.mark.parametrize("word", WORDS)
    def test_a_variable_may_be_named_like_a_mutation(self, db, word):
        db.put_relations({"symbol": [["m.f", "m.py", "f", "function", 1, 2, ""]]})
        assert rows(db, f"?[{word}] := *symbol{{name: {word}}}") == [["f"]]
        assert rows(db, f"?[{word}] := *symbol{{ name : {word} , kind: 'function' }}") == [["f"]]

    @pytest.mark.parametrize("word", ["put", "rm", "replace", "create", "remove", "update",
                                      "insert", "delete", "ensure", "ensure_not"])
    def test_mutations_are_rejected(self, db, word):
        message = rejected(db, f"?[name] <- [['x']] :{word} entry_point_name {{name}}")
        assert "read-only" in message or "not supported" in message
        assert rows(db, "?[n] := *entry_point_name[n]") == []

    def test_mutation_keyword_inside_a_string_is_text(self, db):
        assert rows(db, "?[a] := a = ':put x {a}'") == [[":put x {a}"]]


class TestStrings:
    """CozoScript: "..." is raw; '...' takes backslash escapes."""

    def test_single_quoted_escapes(self, db):
        body = "a{0}tb{0}nc{0}{0}d{0}'e{0}/f".format(BS)
        assert rows(db, "?[a] := a = '" + body + "'") == [["a\tb\nc" + BS + "d'e/f"]]

    def test_single_quoted_unicode_escape(self, db):
        assert rows(db, "?[a] := a = 'caf" + BS + "u00e9'") == [["café"]]
        assert rows(db, "?[a] := a = 'x" + BS + "u0041y'") == [["xAy"]]

    def test_single_quoted_unknown_escape_is_rejected(self, db):
        rejected(db, "?[a] := a = 'a" + BS + "qb'", match="escape")
        rejected(db, "?[a] := a = '" + BS + "uD800'", match="escape")
        rejected(db, "?[a] := a = '" + BS + "u12'", match="escape")

    def test_double_quoted_is_raw(self, db):
        for body in ["a" + BS + "tb", "caf" + BS + "u00e9", BS + "d+" + BS + ".py$", "a" + BS + BS + "b"]:
            assert rows(db, '?[a] := a = "' + body + '"') == [[body]]
        assert rows(db, "?[a] := a = \"it's\"") == [["it's"]]

    def test_raw_string_with_delimiters(self, db):
        assert rows(db, '?[a] := a = ___"say "hi"' + BS + 'n"___') == [['say "hi"' + BS + "n"]]

    def test_non_ascii_text_is_kept(self, db):
        assert rows(db, "?[a] := a = 'λ → café'") == [["λ → café"]]


class TestArithmetic:
    def test_division_is_floating_point(self, db):
        row, = rows(db, "?[a, b, c] := a = 7 / 2, b = 4 / 2, c = 7.0 / 2")
        assert row == [3.5, 2.0, 3.5]
        assert [type(cell) for cell in row] == [float, float, float]

    def test_mixed_integer_and_float(self, db):
        row, = rows(db, "?[a, b, c, d] := a = 1 + 2.0, b = 3 * 2, c = 2 * 3.5, d = 7 - 2.0")
        assert row == [3.0, 6, 7.0, 5.0]
        assert [type(cell) for cell in row] == [float, int, float, float]

    def test_modulo_and_power(self, db):
        row, = rows(db, "?[a, b, c, d, e] := a = 7 % 3, b = 7 % -3, c = -7 % 3, d = 7.5 % 2, e = 2 ^ 3")
        assert row == [1, 1, -1, 1.5, 8.0]

    def test_precedence(self, db):
        row, = rows(db, "?[a, b, c, d, e, f] := a = 7 % 3 + 1, b = 2 + 3 * 4, c = 2 * 3 ^ 2, "
                        "d = 2 ^ 3 ^ 2, e = 10 - 2 - 3, f = -2 ^ 2")
        assert row == [3, 14, 18.0, 512.0, 5, 4.0]

    def test_minimum_integer_edge_cases(self, db):
        big = 9223372036854775807
        assert rows(db, f"?[a] := a = (0 - {big} - 1) % (0 - 1)") == [[0]]
        assert rows(db, f"?[a] := a = (0 - {big} - 1) / (0 - 1)") == [[float(big + 1)]]

    def test_unary_minus(self, db):
        assert rows(db, "?[a, b, c] := a = - -3, b = 3 - -3, c = 3 -3") == [[3, 6, 0]]

    def test_boolean_operators(self, db):
        row, = rows(db, "?[a, b, c, d] := a = true && false || true, b = true || false && false, "
                        "c = 5 > 3 && 2 > 1, d = !(true || true)")
        assert row == [True, True, True, False]

    def test_concatenation_operator(self, db):
        assert rows(db, "?[a, b] := a = [1] ++ [2], b = 'a' ++ 'b' ++ 'c'") == [[[1, 2], "abc"]]

    @pytest.mark.parametrize("expression", [
        "1 + 'a'", "'a' + 'b'", "'a' ++ 1", "-true", "!1", "1 && true", "'a' * 2",
    ])
    def test_type_errors_are_rejected(self, db, expression):
        rejected(db, f"?[a] := a = {expression}")


class TestComparisons:
    def test_equality_is_numeric_across_integer_and_float(self, db):
        row, = rows(db, "?[a, b, c, d] := a = 1 == 1.0, b = null == null, c = 1 == 'a', d = 1 != 'a'")
        assert row == [True, True, False, True]

    def test_ordering_within_a_type(self, db):
        row, = rows(db, "?[a, b, c, d] := a = 1 < 2.5, b = 'a' < 'b', c = [1, 2] < [1, 3], d = true < false")
        assert row == [True, True, True, False]

    @pytest.mark.parametrize("expression", ["1 < 'z'", "null < 1", "'a' >= 1", "[1] < 1"])
    def test_ordering_across_types_is_rejected(self, db, expression):
        rejected(db, f"?[a] := a = {expression}", match="compar")

    def test_equality_binds_tighter_than_ordering(self, db):
        rejected(db, "?[a] := a = 1 < 2 == true", match="compar")
        assert rows(db, "?[a] := a = 1 + 2 > 2") == [[True]]

    def test_integer_and_float_are_distinct_values(self, db):
        assert rows(db, "?[a] <- [[1], [1.0], ['1'], [null], [true]]") == [
            [None], [True], [1], [1.0], ["1"],
        ]
        assert [type(row[0]) for row in rows(db, "?[a] <- [[2], [1.0], [1]] :order a")] == [
            int, float, int,
        ]
        assert rows(db, "v[a, b] <- [[1, 1.0]]\nw[b] <- [[1]]\n?[a] := v[_, a], w[a]") == []
        assert rows(db, "v[a] <- [[1], [1.0]]\n?[count(a)] := v[a]") == [[2]]
        assert rows(db, "?[a] := a = [1, 2] == [1, 2.0]") == [[False]]

    def test_a_condition_has_to_be_boolean(self, db):
        rejected(db, "?[a] := a = 1, a", match="boolean")
        rejected(db, A123 + "?[x] := a[x], null", match="boolean")
        rejected(db, A123 + "?[x] := a[x], x == 1 && 'x'", match="boolean")
        assert rows(db, A123 + "?[x] := a[x], true") == [[1], [2], [3]]


class TestStringFunctions:
    def test_on_strings(self, db):
        row, = rows(db, "?[a, b, c, d, e, f] := a = starts_with('abc', 'ab'), b = ends_with('abc', 'bc'), "
                        "c = str_includes('abc', 'x'), d = lowercase('AbC'), e = uppercase('AbC'), "
                        "f = length('héllo')")
        assert row == [True, True, False, "abc", "ABC", 5]

    @pytest.mark.parametrize("call", [
        "starts_with(x, 'a')", "ends_with(x, 'a')", "str_includes(x, 'a')",
        "lowercase(x)", "uppercase(x)", "length(x)", "concat('x', x)",
    ])
    def test_on_a_number_is_rejected(self, db, call):
        rejected(db, f"v[x] <- [[1]]\n?[x, b] := v[x], b = {call}")

    def test_filter_on_an_interned_id_is_rejected_not_empty(self, db):
        db.put_relations({"symbol": [["m.f", "m.py", "f", "function", 1, 2, ""]]})
        message = rejected(db, "?[n] := *symbol{name: n, file_path: fp}, ends_with(fp, '.py')")
        assert "interned" in message
        assert rows(db, "?[n] := *symbol{name: n, file_path: fp}, *interned[fp, text], "
                        "ends_with(text, '.py')") == [["f"]]

    def test_concat(self, db):
        assert rows(db, "?[a, b, c] := a = concat('a', 'b', 'c'), b = concat([1], [2, 3]), c = concat('a')") == [
            ["abc", [1, 2, 3], "a"],
        ]

    def test_to_string(self, db):
        query = ("v[x] <- [['a'], [1], [null], [1.5], [true], [1.0]]\n"
                 "?[x, s] := v[x], s = to_string(x)")
        assert rows(db, query) == [
            [None, "null"], [True, "true"], [1, "1"], [1.0, "1.0"], [1.5, "1.5"], ["a", "a"],
        ]
        assert rows(db, "?[s] := s = to_string([1, 'b', null, 1.5, true])") == [['[1,"b",null,1.5,true]']]

    def test_min_and_max_functions(self, db):
        assert rows(db, "?[a, b, c] := a = max(1, 2.5, 2), b = min(1, 2.5, 2), c = min(3)") == [[2.5, 1, 3]]
        rejected(db, "?[a] := a = max(1, 'a')")


class TestAggregates:
    Y = "y[a, b] <- [['k', 'b'], ['k', 'a'], ['j', 'a']]\n"

    def test_collect_keeps_duplicates(self, db):
        assert rows(db, self.Y + "?[collect(b)] := y[a, b]") == [[["a", "a", "b"]]]
        assert rows(db, self.Y + "?[unique(b)] := y[a, b]") == [[["a", "b"]]]

    def test_count_is_a_bag_count(self, db):
        assert rows(db, self.Y + "?[count(b)] := y[a, b]") == [[3]]
        assert rows(db, self.Y + "?[count_unique(b)] := y[a, b]") == [[2]]
        assert rows(db, "v[a] <- [[1], [2]]\n?[count(a)] := v[a]\n?[count(a)] := v[a]") == [[4]]

    def test_numeric_aggregates(self, db):
        row, = rows(db, "v[a] <- [[1], [2], [3]]\n?[sum(a), mean(a), min(a), max(a)] := v[a]")
        assert row == [6.0, 2.0, 1, 3]
        assert [type(cell) for cell in row] == [float, float, int, int]
        assert rows(db, "v[a] <- [[1], [2.5]]\n?[sum(a), mean(a)] := v[a]") == [[3.5, 1.75]]
        assert rows(db, "?[min(a), max(a)] := a in [2, 1.5, 3]") == [[1.5, 3]]

    @pytest.mark.parametrize("func", ["sum", "mean", "min", "max"])
    def test_numeric_aggregate_of_text_is_rejected(self, db, func):
        rejected(db, f"v[a] <- [['b'], ['a']]\n?[{func}(a)] := v[a]", match=func)

    def test_grouping_keys_in_any_position(self, db):
        assert rows(db, self.Y + "?[a, count(b)] := y[a, b]") == [["j", 1], ["k", 2]]
        assert rows(db, self.Y + "?[count(b), a] := y[a, b]") == [[1, "j"], [2, "k"]]
        assert rows(db, "v[a] <- [[1], [2]]\nw[a, count(a)] := v[a]\n?[a, b] := w[a, b]") == [[1, 1], [2, 1]]

    def test_aggregate_without_keys_over_nothing_yields_one_row(self, db):
        empty = "v[a] <- [[1], [2], [3]]\n"
        assert rows(db, "?[count(a)] := a in []") == [[0]]
        assert rows(db, empty + "?[min(a), max(a), collect(a), count(a)] := v[a], a > 5") == [
            [None, None, [], 0],
        ]
        assert rows(db, empty + "?[unique(a), count_unique(a), sum(a)] := v[a], a > 5") == [[[], 0, 0.0]]
        mean, = rows(db, empty + "?[mean(a)] := v[a], a > 5")
        assert mean == [None] or math.isnan(mean[0])

    def test_aggregate_with_keys_over_nothing_yields_no_row(self, db):
        assert rows(db, "v[a] <- [[1]]\n?[k, count(a)] := v[a], a > 5, k = 1") == []

    def test_empty_count_feeds_a_later_rule(self, db):
        query = ("v[a] <- [[1], [2], [3]]\nfound[count(a)] := v[a], a > 5\n"
                 "?[message] := found[n], n == 0, message = 'nothing matched'")
        assert rows(db, query) == [["nothing matched"]]

    def test_order_by_an_aggregate_column(self, db):
        assert rows(db, self.Y + "?[a, count(b)] := y[a, b] :order -count(b)") == [["k", 2], ["j", 1]]

    def test_aggregate_arguments_are_named_in_the_error(self, db):
        rejected(db, "v[a] <- [[1], [2]]\n?[collect(a, 1)] := v[a]", match="collect")

    def test_recursive_aggregate_is_named_in_the_error(self, db):
        query = ("x[a, b] <- [[1, 2], [2, 3]]\nsp[a, min(c)] := x[a, c]\n"
                 "sp[a, min(c)] := sp[a, b], x[b, c]\n?[a, c] := sp[a, c]")
        rejected(db, query, match="sp")


class TestGenerators:
    """``x in list`` binds x to each element when x is not bound yet."""

    def test_binds_each_element(self, db):
        assert rows(db, "?[x] := x in [1, 2, 3]") == [[1], [2], [3]]
        assert rows(db, A123 + "?[x] := x in [1, 5], not a[x]") == [[5]]
        assert rows(db, A123 + "?[x] := not a[x], x in [1, 5]") == [[5]]
        assert rows(db, "?[a] := a in [[1, 2], 3]") == [[3], [[1, 2]]]

    def test_filters_a_bound_variable(self, db):
        assert rows(db, A123 + "?[x] := a[x], x in [1, 5]") == [[1]]
        assert rows(db, A123 + "?[x] := a[x], y = x + 1, y in [3, 4]") == [[2], [3]]
        assert rows(db, "?[x] := x in [5, 5, 3], x in [5]") == [[5]]

    def test_list_may_depend_on_bound_variables(self, db):
        assert rows(db, "v[x] <- [[1], [2]]\n?[x, y] := v[x], y in [x, 9]") == [
            [1, 1], [1, 9], [2, 2], [2, 9],
        ]

    def test_is_a_bag(self, db):
        assert rows(db, "?[count(x)] := x in [5, 5, 3]") == [[3]]

    def test_is_a_test_when_something_written_earlier_binds_the_variable(self, db):
        assert rows(db, A123 + "?[count(x)] := x in [1, 1], a[x]") == [[2]]
        assert rows(db, A123 + "?[count(x)] := a[x], x in [1, 1]") == [[1]]
        assert rows(db, "?[count(x)] := x = 1, x in [1, 1]") == [[1]]
        assert rows(db, "?[count(x)] := x in [1, 1], x in [1, 1]") == [[2]]

    def test_right_side_has_to_be_a_list(self, db):
        rejected(db, A123 + "?[x] := a[x], x in 5")
        rejected(db, "?[a] := a in 'abc'")

    def test_negated_generator_is_rejected(self, db):
        rejected(db, A123 + "?[x] := a[x], not x in [1]", match="unsafe negation")

    def test_or_with_a_generator(self, db):
        assert rows(db, "v[a] <- [[1], [2]]\n?[a] := v[a], a in [1] or a == 2") == [[1], [2]]


class TestFunctions:
    def test_regex_matches(self, db):
        row, = rows(db, "?[a, b, c] := a = regex_matches('abc', 'b'), "
                        "b = regex_matches('abc', '^b'), c = regex_matches('abc', '^a.c$')")
        assert row == [True, False, True]

    def test_regex_matches_as_a_filter(self, db):
        query = 'v[n] <- [["test_one"], ["helper"], ["test_2"]]\n?[n] := v[n], regex_matches(n, "^test_' + BS + 'd+$")'
        assert rows(db, query) == [["test_2"]]

    def test_regex_errors_are_rejected(self, db):
        rejected(db, "?[a] := a = regex_matches('abc', '(')", match="regex|regular")
        rejected(db, "v[a] <- [[1]]\n?[a] := v[a], regex_matches(a, '^p')")

    def test_type_predicates(self, db):
        row, = rows(db, "?[a, b, c, d, e, f] := a = is_null(null), b = is_null(1), c = is_string('a'), "
                        "d = is_int(1), e = is_float(1), f = is_list([1])")
        assert row == [True, False, True, True, False, True]

    def test_coalesce_and_if(self, db):
        assert rows(db, "?[a, b, c] := a = coalesce(null, 1), b = if(true, 1, 2), c = if(1 > 2, 1, 2)") == [[1, 1, 2]]

    def test_is_in(self, db):
        assert rows(db, "?[a, b] := a = is_in(1, [1, 2]), b = is_in(3, [1, 2])") == [[True, False]]
        rejected(db, "?[a] := a = is_in(1, 5)")

    def test_expressions_in_inline_rows(self, db):
        assert rows(db, "?[a] <- [[1 + 1], [lowercase('A')]]") == [[2], ["a"]]


class TestOptions:
    V = "v[a, b] <- [[1, 2], [2, 1], [3, 1]]\n"

    def test_order_limit_offset(self, db):
        assert rows(db, self.V + "?[a, b] := v[a, b] :order -b, a") == [[1, 2], [2, 1], [3, 1]]
        assert rows(db, self.V + "?[a, b] := v[a, b] :sort +b, -a") == [[3, 1], [2, 1], [1, 2]]
        assert rows(db, self.V + "?[a] := v[a, _] :limit 1 :offset 1 :order -a") == [[2]]
        assert rows(db, self.V + "?[a] := v[a, _] :limit 2") == [[1], [2]]

    def test_assert(self, db):
        assert rows(db, self.V + "?[a] := v[a, _] :assert some") == [[1], [2], [3]]
        assert rows(db, self.V + "?[a] := v[a, _], a > 5 :assert none") == []
        rejected(db, self.V + "?[a] := v[a, _] :assert none", match="assert")
        rejected(db, self.V + "?[a] := v[a, _], a > 5 :assert some", match="assert")

    def test_timeout_is_accepted(self, db):
        assert rows(db, self.V + "?[a] := v[a, _] :timeout 5") == [[1], [2], [3]]

    def test_timeout_stops_a_runaway_query(self, db):
        started = time.monotonic()
        rejected(db, "n[x] := x = 0\nn[x] := n[y], x = y + 1\n?[count(x)] := n[x]\n:timeout 0.3",
                 match="tim")
        assert time.monotonic() - started < 20


@pytest.fixture
def facts(db):
    db.put_relations({
        "symbol": [
            ["pkg.a.main", "pkg/a.py", "main", "function", 1, 3, ""],
            ["pkg.a.Service", "pkg/a.py", "Service", "class", 5, 9, ""],
            ["pkg.a.Service.run", "pkg/a.py", "run", "method", 6, 9, "pkg.a.Service"],
            ["pkg.b.helper", "pkg/b.py", "helper", "function", 1, 2, ""],
        ],
        "call": [
            ["pkg.a.main", "pkg.a.Service", "pkg/a.py", 2, 4, "pkg.a.main", 0],
            ["pkg.a.Service.run", "pkg.b.helper", "pkg/a.py", 7, 8, "pkg.a.Service.run", 0],
        ],
    })
    return db


class TestIdLiterals:
    """A string written in an id column stands for its id, for every caller."""

    def test_positional_literal(self, facts):
        assert rows(facts, '?[name] := *symbol[_, "pkg/a.py", name, _, _, _, _]') == [
            ["Service"], ["main"], ["run"],
        ]
        assert rows(facts, "?[callee] := *call['pkg.a.main', callee, _, _, _, _, _]") == [
            ["pkg.a.Service"],
        ]

    def test_named_literal(self, facts):
        assert rows(facts, '?[name] := *symbol{name, file_path: "pkg/b.py"}') == [["helper"]]
        assert rows(facts, '?[name] := *symbol { name , parent : "pkg.a.Service" }') == [["run"]]

    def test_empty_text_is_the_default_id(self, facts):
        assert rows(facts, '?[name] := *symbol{name, parent: ""}') == [
            ["Service"], ["helper"], ["main"],
        ]

    def test_literal_under_negation_and_in_a_group(self, facts):
        query = "?[name] := *symbol{{name, qualified_name: q}}, not {}"
        atom = '*call[_, q, "pkg/a.py", _, _, _, _]'
        assert rows(facts, query.format(atom)) == [["main"], ["run"]]
        assert rows(facts, query.format("(" + atom + ")")) == [["main"], ["run"]]

    def test_unknown_text_matches_nothing(self, facts):
        assert rows(facts, '?[name] := *symbol{name, file_path: "no/such.py"}') == []

    def test_text_columns_are_untouched(self, facts):
        assert rows(facts, '?[q] := *symbol{qualified_name: q, name: "main"}') == [["pkg.a.main"]]
        assert rows(facts, '?[text] := *intern[text, _], text == "pkg/b.py"') == [["pkg/b.py"]]
        assert rows(facts, '?[id] := *intern["pkg/b.py", id]', ) == [["pkg/b.py"]]

    def test_a_comparison_still_sees_the_id(self, facts):
        assert rows(facts, '?[callee] := *call[caller, callee, _, _, _, _, _], caller == "pkg.a.main"') == []
        assert rows(facts, '?[callee] := *intern["pkg.a.main", caller], '
                           '*call[caller, callee, _, _, _, _, _]') == [["pkg.a.Service"]]

    def test_ids_are_returned_undecoded_on_request(self, facts):
        (ident,), = facts.run('?[q] := *symbol{qualified_name: q, name: "main"}', decode=False)["rows"]
        assert ident == facts.intern_ids(["pkg.a.main"])[0]
        assert facts.run(f"?[name] := *symbol[{ident}, _, name, _, _, _, _]")["rows"] == [["main"]]

    def test_fact_graph_run_query_agrees(self, tmp_path):
        from emend.analysis_store import AnalysisStore

        (tmp_path / "app.py").write_text("def helper():\n    return 1\n\n\ndef main():\n    return helper()\n")
        store = AnalysisStore.open(tmp_path)
        try:
            graph = store.query_facts()
            query = '?[callee] := *call["app.main", callee, _, _, _, _, _]'
            assert graph.run_query(query)["rows"] == [["app.helper"]]
            assert graph.client.run(query)["rows"] == [["app.helper"]]
            assert graph.run_query('?[name] := *symbol{name, file_path: "app.py"}')["rows"] == [
                ["helper"], ["main"],
            ]
        finally:
            store.close()

    def test_string_param_in_interned_column_is_rewritten(self, facts):
        assert rows(
            facts,
            "?[callee] := *call[$caller, callee, _, _, _, _, _]",
            {"caller": "pkg.a.main"},
        ) == [["pkg.a.Service"]]

    def test_bind_before_each_does_not_deadlock(self, db):
        assert rows(db, "?[x, y] := x = y + 1, x in [1, 2], y = x - 1") == [
            [1, 0], [2, 1],
        ]

    def test_trailing_comma_before_another_named_rule(self, db):
        script = (
            "a[x] <- [[1], [2]]\n"
            "b[x] := a[x],\n"
            "c[x] := b[x]\n"
            "?[x] := c[x]\n"
        )
        assert rows(db, script) == [[1], [2]]

    def test_reserved_literals_and_wildcards_in_bindings_and_heads(self, db):
        for bad in (
            "?[x] := x = 1, true = false",
            "?[x] := x = 1, true in [false]",
            "?[true] := true = 1",
            "?[_] := _ = 1",
            "?[count(x)] <- [[1]]",
            "::relations extra",
            "?[x] := x = '\\u+041'",
        ):
            with pytest.raises(RuntimeError):
                db.run(bad)
        # `_` on LHS of `=` / `in` acts as a wildcard, not a unified variable.
        assert rows(db, "?[x] := _ = 1, _ = 2, x = 5") == [[5]]
        assert rows(db, "?[x] := _ in [1, 2], _ in [3, 4], x = 5") == [[5]]

    def test_assert_runs_after_limit_and_offset(self, db):
        assert rows(db, "?[a] <- [[1]] :limit 0 :assert none") == []
        with pytest.raises(RuntimeError, match="assertion failed"):
            db.run("?[a] <- [[1]] :offset 5 :assert some")
