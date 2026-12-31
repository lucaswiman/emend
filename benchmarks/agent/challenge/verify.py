"""Check challenge controls and optionally regenerate the upstream Lean selection."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path

from . import THEOREMS, theorem_rows
from .clients import off_by_one
from ..controls import validate
from ..curriculum import index_for, release, select
from ..public_data import canonical, read_rows, standalone, validate_lean
from ..run import grade

# Last import, section context lines and theorem line at public_data.TBE_REV.
MODULES = {
    "Banach/Asplund/DerivativeRange": (10, [27, 31, 32], [35]),
    "Banach/Dimension": (11, [26, 30], [34]),
    "Banach/PowerComparison": (10, [26, 30], [33]),
    "Banach/Separate": (12, [30, 31, 35], [39]),
    "Banach/Sequence/Mass": (9, [25, 26, 30], [33]),
    "Banach/Sequence/Separable": (11, [26, 27, 31, 32], [36]),
    "BanachCK/DiscreteBoundary": (9, [25, 29, 30, 31], [34]),
    "BanachCK/SeparableFactor": (11, [27, 31, 32, 33], [36]),
    "BoxNormality/Projection": (9, [21, 23], [27]),
    "CWFixedPoints/Blocks/SingleFiber": (10, [24, 28], [30]),
    "CellLike/LinearExtension": (9, [], [24]),
    "CocountableBijection": (10, [23, 27], [31]),
    "ConnectedCuts/ClopenPieces": (8, [21, 25, 26, 28], [30]),
    "CountableRootsOfUnity": (11, [26], [32]),
    "ExpandingDerivatives": (9, [24], [31]),
    "FibreClosureGraph": (10, [25, 29, 30], [33]),
    "FibreMaximum": (10, [26, 30, 31], [35]),
    "FirstIntervalFixed": (10, [25, 26], [32]),
    "FixedPointArcSplit": (9, [23, 24], [30]),
    "FixedPointCancellation/Pair": (11, [25, 29, 30], [32]),
    "FixedPointPlanarPatch": (8, [22, 26], [30]),
    "GapRecovery": (8, [23, 27], [30]),
    "GeometricLimits": (10, [26], [32]),
    "HereditaryNss/Clopen": (9, [24, 26, 27], [31]),
    "IntervalOscillation": (10, [25, 29], [32]),
    "NoetherianBase/SizeLabels": (8, [21, 22], [27]),
    "PlaneTopology/AsymptoticDirections": (10, [26], [32]),
    "PlaneTopology/EntireCoincidences": (10, [25], [30]),
    "PlaneTopology/FrontierBranch": (9, [29, 33, 34], [38]),
    "PlaneTopology/FrontierImage": (9, [25], [31]),
    "PlaneTopology/HolomorphicSections": (8, [23, 27], [32]),
    "ProperParacompact": (11, [25, 27, 31], [34]),
    "SmallFrontiers": (8, [24, 28], [32]),
    "Subspaces/Core": (10, [23, 27], [30]),
    "Subspaces/OrdinalComparison": (8, [22, 26, 27], [31]),
    "TorusRigidity/Ascoli": (8, [22, 26, 27], [30]),
    "TotallyDisconnectedPatches": (9, [25, 29, 30], [34]),
}


def check_statements(rows):
    """Flag possible duplicates conservatively, ignoring all whitespace."""
    def key(row):
        return "".join(row["statement"].split())

    seen = {key(row): row["id"] for book in ("practice", "workbook", "tbe", "standalone")
            for row in read_rows(book)}
    for row in rows:
        statement = key(row)
        if statement in seen:
            raise ValueError(f"Check overlapping statements in {row['id']} and {seen[statement]}")
        seen[statement] = row["id"]


def check(tbe, jobs):
    release()
    release("challenge")
    if tbe:
        rows = sorted(standalone(tbe, MODULES), key=lambda row: row["family"])
        if "".join(canonical(r) + "\n" for r in rows).encode() != THEOREMS.read_bytes():
            raise ValueError("Challenge statements, context or proofs changed upstream")

    records = theorem_rows()
    check_statements(records)
    references = {r["id"]: r for r in records}

    def verify(task):
        if task.language != "lean":
            validate(task)
            name = json.loads(task.tests)["file"]
            wrong = {**task.files, name: off_by_one(task)}
            result = grade(task, "raw", wrong, None, None)
            if result["verified"] or not result["reason"].startswith("run("):
                raise ValueError(f"Expected a numeric mismatch for {task.id}: {result}")
        elif not validate_lean(references[task.name], index_for(task)):
            raise ValueError(f"Rejected reference for {task.id}")
        return task.id

    with ThreadPoolExecutor(jobs) as pool:
        for task_id in pool.map(verify, select(split="challenge")):
            print(task_id, "ok", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tbe", type=Path, help="Topology by Example repository with the pinned Git object")
    parser.add_argument("--jobs", type=int, default=3)
    args = parser.parse_args()
    check(args.tbe, args.jobs)
