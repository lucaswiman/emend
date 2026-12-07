"""A constructor that hands its object to an opaque constructor is opaque.

A constructor whose object reaches a call nothing resolves (``setattr(self,
...)``) may have stored its arguments anywhere in the object, so a tainted
argument taints the whole object.  A call to such a constructor is itself a
call nothing resolves: a second constructor that passes ``self`` to it is
opaque for the same reason, and so on up the chain.  The answer must not
depend on the order the classes are defined in.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from emend.checks.flow import (
    CompiledFlowConfig,
    FlowSink,
    FlowSource,
    evaluate_flow_config,
)

INNER = (
    "class Inner:\n"
    "    def __init__(self, owner, v):\n"
    "        setattr(self, \"v\", v)\n"
    "        self.owner = owner\n"
    "\n"
)
OUTER = (
    "class Outer:\n"
    "    def __init__(self, v):\n"
    "        self.child = Inner(self, v)\n"
    "        self.other = \"fine\"\n"
    "\n"
)
USE = (
    "def f():\n"
    "    o = Outer(source())\n"
    "    sink(o.other)\n"
    "    sink(o.child)\n"
    "    sink(o)\n"
)


def _lines(tmp_path: Path, source: str) -> list[int]:
    path = tmp_path / "app.py"
    path.write_text(source)
    config = CompiledFlowConfig(
        sources=[FlowSource("source()", "value")],
        sinks=[FlowSink("sink($X)", "value", "unsafe")],
    )
    found = evaluate_flow_config(
        config, [str(path)], interprocedural=True, project_path=str(tmp_path),
    )
    return [row.line for row in found]


@pytest.mark.parametrize("classes", [INNER + OUTER, OUTER + INNER],
                         ids=["inner-first", "outer-first"])
def test_passing_self_to_an_opaque_constructor_is_opaque_in_either_order(tmp_path, classes):
    # ``o.other``, ``o.child`` and ``o`` itself: the whole object is tainted.
    assert _lines(tmp_path, classes + USE) == [13, 14, 15]


def _link(name: str, inner: str) -> str:
    return (
        f"class {name}:\n"
        "    def __init__(self, owner, v):\n"
        f"        self.next = {inner}(self, v)\n"
        "        self.other = \"fine\"\n"
        "\n"
    )


LEAF = (
    "class Leaf:\n"
    "    def __init__(self, owner, v):\n"
    "        setattr(self, \"v\", v)\n"
    "\n"
)
CHAIN_USE = (
    "def f():\n"
    "    top = Top(None, source())\n"
    "    sink(top.other)\n"
)


@pytest.mark.parametrize("order", [
    ("Top", "Middle", "Leaf"),
    ("Leaf", "Middle", "Top"),
    ("Middle", "Leaf", "Top"),
], ids="-".join)
def test_opacity_travels_up_a_chain_of_constructors(tmp_path, order):
    classes = {
        "Top": _link("Top", "Middle"),
        "Middle": _link("Middle", "Leaf"),
        "Leaf": LEAF,
    }
    source = "".join(classes[name] for name in order) + CHAIN_USE
    assert _lines(tmp_path, source) == [source.count("\n")]


def test_a_constructor_that_passes_self_to_a_precise_constructor_stays_precise(tmp_path):
    """Nothing here is opaque: only the attribute that was stored is tainted."""
    source = (
        "class Inner:\n"
        "    def __init__(self, owner, v):\n"
        "        self.v = v\n"
        "        self.owner = owner\n"
        "\n"
        "class Outer:\n"
        "    def __init__(self, v):\n"
        "        self.child = Inner(self, v)\n"
        "        self.other = \"fine\"\n"
        "\n"
        "def f():\n"
        "    o = Outer(source())\n"
        "    sink(o.other)\n"
        "    sink(o.child.v)\n"
    )
    assert _lines(tmp_path, source) == [14]
