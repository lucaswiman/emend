"""Build the offline curriculum snapshots from pinned upstream data (maintainers only)."""
from __future__ import annotations

from collections import defaultdict
import hashlib
import json
from pathlib import Path
import subprocess
import textwrap

DATA = Path(__file__).with_name("data")
TBE_REV = "de360b1492ced1ef4763ee28d87023365a06d488"
LEAN_SHA = "577430f83caf094f1d9b99c9a3d18d92130fa21e74939d1b528b39c1927a7b0c"
CODE_SHA = "d0511a717b422766b7e80dbb585dbfff07fe8e9a6a8a57879486e6577b3a74a7"
LEAN_HEADER = """import Mathlib.Data.Real.Basic
import Mathlib.Tactic.Linarith
import Mathlib.Tactic.NormNum
import Mathlib.Tactic.Positivity
import Mathlib.Tactic.Ring

"""


def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def write_rows(path, rows):
    path.write_bytes("".join(canonical(r) + "\n" for r in rows).encode())


def read_rows(name):
    return [json.loads(line) for line in (DATA / (name + ".jsonl")).read_bytes().split(b"\n") if line]


def check(path, digest):
    if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        raise ValueError(f"Unexpected upstream data: {path}")
    return path


def lean_entry(i, row):
    from emend import emend_core

    if not row["proof"] or row["split"] != "lean_workbook" or "algebra" not in row["tags"]:
        return None
    source = row["formal_statement"].strip()
    name = f"lean_workbook_{i}"
    if not source.startswith("theorem " + name + " "):
        return None
    items = emend_core.declaration_ranges(source, "proof", "lean")
    if len(items) != 1 or not items[0]["component"]:
        return None
    left, right = items[0]["component"]
    raw = source.encode()
    if right != len(raw) or raw[left:right] != b"by sorry":
        return None
    statement = raw[:left].decode().rstrip().replace("theorem " + name, "theorem trial", 1)
    proof = row["proof"][0].strip()
    if not statement.endswith(":=") or not proof:
        return None
    return dict(id=name, statement=statement, proof="by\n" + textwrap.indent(proof, "  "),
                level=1 + (len(proof) > 60) + (len(proof) > 120))


def lean_candidates(directory):
    rows = json.loads(check(directory / "lean_workbook.json", LEAN_SHA).read_bytes())
    seen = set()
    for i, row in enumerate(rows):
        if not row["tags"] or {"number_theory", "modular_arithmetic", "trigonometry"}.intersection(row["tags"]):
            continue
        item = lean_entry(i, row)
        if (item and len(item["proof"]) < 420 and len(item["statement"]) < 310
                and item["statement"] not in seen):
            seen.add(item["statement"])
            yield item


def code_rows(directory):
    import duckdb

    path = check(directory / "oellm-train.parquet", CODE_SHA)
    with duckdb.connect() as db:
        rows = db.execute("""
            SELECT id, split, generator_family, difficulty, problem, public_tests,
                   verification_info.test_cases, reference_solution, semantic_group_id
            FROM read_parquet(?) WHERE split = 'train'
            QUALIFY row_number() OVER (
                PARTITION BY generator_family, difficulty ORDER BY id
            ) <= 32
            ORDER BY generator_family, difficulty, id
        """, [str(path)]).fetchall()
    counts = defaultdict(int)
    groups = set()
    for uid, split, family, level, problem, public, hidden, reference, group in rows:
        key = (family, level)
        if group in groups or counts[key] >= 2:
            continue
        if set(r["input"] for r in public) & set(r["input"] for r in hidden):
            continue
        if len(public) != 2 or len(hidden) < 10 or any(
                r["type"] != "stdin_stdout" for r in public + hidden):
            raise ValueError(f"Unexpected verification spec for {uid}")
        groups.add(group)
        counts[key] += 1
        yield dict(id=uid, split=split, family=family, difficulty=level, group=group,
                   problem=problem, reference=reference,
                   public=[[r["input"], r["output"]] for r in public],
                   hidden=[[r["input"], r["output"]] for r in hidden])
    if len(counts) != 60 or set(counts.values()) != {2}:
        raise ValueError("Incomplete Code RLVR sample")


# Exact line spans in the pinned revision. Keep only the variable declarations,
# statement and trusted reference proof. No imports of the target module.
CHECKPOINTS = {
    # module: (last import, context lines, [(statement start, proof start, end)])
    "ClopenExtensions": (9, [25, 29, 30], [(40, 43, 51), (57, 63, 82)]),
    "ClosedBoundedProjections": (9, [25, 29], [(33, 36, 48)]),
    "CompactConnections": (9, [24, 28], [(32, 33, 39)]),
    "CompactNeighbourhoods": (11, [26, 30], [(34, 35, 45), (49, 50, 57), (61, 62, 67)]),
    "ComponentAccumulation": (11, [28, 32], [(35, 36, 41)]),
    "ComponentInclusions": (9, [25, 29, 30], [(33, 35, 57)]),
    "CantorAvoidance": (10, [27, 31], [(35, 37, 68)]),
    "CompactSublevels": (10, [25], [(32, 36, 50)]),
    "CompactTestsR1": (8, [23], [(28, 29, 50)]),
}


def checkpoints(tbe):
    rows = []
    imports = set()
    for module, (last, context, declarations) in CHECKPOINTS.items():
        path = f"lean/TopologyByExample/Theorems/{module}.lean"
        data = subprocess.check_output(["git", "-C", tbe, "show", f"{TBE_REV}:{path}"])
        lines = ["", *data.decode().split("\n")]
        for line in lines[8:last + 1]:
            line = line.removeprefix("public ")
            if not line.startswith("import Mathlib."):
                raise ValueError(f"Unexpected dependency in {path}")
            imports.add(line)
        for start, middle, end in declarations:
            if not lines[start].startswith("theorem ") or not lines[middle].endswith(":= by"):
                raise ValueError(f"Unexpected theorem span in {path}")
            name = lines[start].split()[1]
            statement = "\n".join(lines[start:middle + 1]).removesuffix(" by")
            statement = statement.replace("theorem " + name, "theorem trial", 1)
            proof = "by\n" + "\n".join(lines[middle + 1:end + 1]).rstrip()
            rows.append(dict(id=name, family=module, start=start, statement=statement, proof=proof,
                             context="\n".join(lines[i] for i in context)))
    for row in rows:
        context = row.pop("context")
        yield dict(row, header="\n".join(sorted(imports)) + "\n\n" + context + "\n\n")


def validate_lean(row, index):
    """Require the exact component checker and a fresh Lean axiom audit."""
    import tempfile
    from .isolate import write_sources
    from .run import LONG, worker
    from .tasks import public_lean

    task = public_lean(row, "workbook")
    with tempfile.TemporaryDirectory(prefix="emend-validate-") as tmp:
        path = Path(tmp) / "task"
        write_sources(path, task.files)
        result = subprocess.run(worker(path, task, "emend", "control", index, LONG),
                                input=row["proof"], text=True, capture_output=True, timeout=120)
        if result.returncode:
            raise ValueError(f"Control failed on {row['id']}: {result.stderr[-500:]}")
        return json.loads(result.stdout)["verified"]
