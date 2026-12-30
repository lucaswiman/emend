"""New statements over the public API of Topology by Example. No solutions here."""
from dataclasses import dataclass
from pathlib import Path

import emend.emend_core as core

MODULES = ["TopologyByExample.Theorems." + name for name in (
    "Connectedness", "ConnectednessExtremes", "Separation", "SeparationVariants",
    "CountableChainCondition", "Compactness", "CompactnessVariants", "Paracompactness",
    "UniqueSequentialLimits", "SmallClasses", "ArcConnectedness", "CofiniteTopology")]
ROUTE_MODULES = MODULES + ["TopologyByExample.Theorems." + name for name in (
    "CollectionwiseNormal", "Disconnectedness", "CompactParacompactTransfers", "FullNormality",
    "FullNormalityTransfers", "HasClosedPoint", "Indiscrete", "Metacompactness",
    "NormalParacompactScattered", "ParacompactScattered", "Submetrizable", "UltraconnectedMetacompact",
    "ZeroSetCompactness", "NormalCountablyMetacompact", "SelectionImages", "SigmaDiscreteBase")]


def header(modules):
    return "".join(f"import {m}\n" for m in modules) + """
open Set Topology TopologicalSpace TopologyByExample
set_option autoImplicit false
universe u v

"""


@dataclass(frozen=True)
class Task:
    name: str
    family: str
    split: str
    language: str
    files: dict[str, str]
    prompt: str
    tests: str = ""
    suite: str = "topology"
    level: int = 1

    @property
    def id(self):
        return "/".join((self.language, self.suite, self.name))


def public_lean(row, suite):
    from .public_data import LEAN_HEADER

    source = row.get("header", LEAN_HEADER) + row["statement"] + " by sorry\n"
    family = row.get("family", "algebra")
    return Task(row["id"], family, "test" if suite == "checkpoints" else "train",
                "lean", {"Task.lean": source}, "Prove this theorem in Lean.\n\n" + source,
                suite=suite, level=row.get("level", 5))


def topology(name, statement, argument, *, split="test", family=None, suite="topology"):
    source = header(ROUTE_MODULES if suite == "routes" else MODULES)
    source += "theorem trial " + statement + " := by sorry\n"
    question = "Formalize this argument. " + argument if argument else "Prove this Lean theorem."
    return Task(name, family or name, split, "lean", {"Task.lean": source},
                question + "\n\n" + source, suite=suite)


DEV = [
    topology("kc-t1", "(X : Type) [TopologicalSpace X] [KCSpace X] : T1Space X",
             "Compact sets are closed, so limits of sequences are unique. This implies T1.",
             split="dev"),
    topology("ccc-sigma", "(X : Type) [TopologicalSpace X] [ParacompactSpace X] "
             "[SeparableSpace X] [WeaklyLocallyCompactSpace X] : SigmaCompactSpace X",
             "Separability gives the countable chain condition. A locally finite refinement has only countably many nonempty members. "
             "This makes the space Lindelöf. Cover it using compact neighborhoods.", split="dev"),
    topology("path-local", "(X : Type) [TopologicalSpace X] [PreconnectedSpace X] "
             "[ZeroDimensionalSpace X] [Nonempty X] : PathConnectedSpace X",
             "Every nonempty basic clopen set is the whole space, so the topology is "
             "indiscrete. Its points can be joined by paths.", split="dev"),
]


def workbook(book="Topology"):
    """Expose only the statement and prose between declarations. Fail closed on unexpected input."""
    raw = Path(__file__).with_name(book + ".lean").read_bytes()
    start = raw.index(b"namespace EmendExamples") + len(b"namespace EmendExamples")
    for item in core.declaration_ranges(raw.decode(), "proof", "lean"):
        left, right = item["declaration"]
        name = item["path"][-1]
        comment = raw[start:left].decode().strip()
        if (not comment.startswith("/--") or not comment.endswith("-/") or comment.count("-/") != 1
                or not item["component"] or right != item["component"][1]):
            raise ValueError(f"Unrecognized exercise boundaries: {name}")
        declaration = raw[left:item["component"][0]].decode().rstrip()
        if not declaration.startswith("theorem " + name + " ") or not declaration.endswith(":="):
            raise ValueError(f"Missing exercise signature: {name}")
        yield topology(name, declaration.removeprefix("theorem " + name + " ").removesuffix(":=").strip(),
                       comment[3:-2].strip() if book == "Topology" else "",
                       family=name.split("_")[0], split="dev" if name.startswith("dev_") else "test",
                       suite=book.lower())
        start = right


TASKS = [*DEV, *workbook()]
