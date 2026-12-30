"""No credentials, network, subprocess runner, or model required for the unit tests."""
import json
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def repo(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))


def test_public_lean_converter_rejects_unexpected_declaration_or_suffix():
    from benchmarks.agent.public_data import lean_entry

    row = dict(split="lean_workbook", tags=["algebra"], proof=["rfl"],
               formal_statement="theorem lean_workbook_1 (a : Nat) : a = a := by sorry")
    assert lean_entry(1, row)["statement"] == "theorem trial (a : Nat) : a = a :="
    assert lean_entry(2, row) is None
    assert lean_entry(1, {**row, "formal_statement": row["formal_statement"] + "\n#check Nat"}) is None
    assert lean_entry(1, {**row, "proof": []}) is None


def test_public_program_fixtures_are_balanced_and_have_no_eval_rows():
    from benchmarks.agent.public_data import read_rows
    from collections import Counter

    rows = read_rows("oellm")
    assert len(rows) == len({r["id"] for r in rows}) == 120
    assert {r["split"] for r in rows} == {"train"}
    assert set(Counter((r["family"], r["difficulty"]) for r in rows).values()) == {2}
    for r in rows:
        assert len(r["public"]) == 2 and len(r["hidden"]) >= 10
        assert not ({x for x, y in r["public"]} & {x for x, y in r["hidden"]})
