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
