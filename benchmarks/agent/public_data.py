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
EXERCISM = {
    "armstrong-numbers": "e8567a19cfaa0cf711fa2a1b2d4ec92b9fcdfddf42d89b969ce32f99fcc7a1fe",
    "collatz-conjecture": "eeeb1924bd07e698cf43912ae468e243aa3aed41b47bf05f4aa8357def138661",
    "difference-of-squares": "d097c48a4783565372af2a6c67c84ef86f5494d13393e6fd7f42f569f099f40a",
    "eliuds-eggs": "77272d0886522931b5aa3481ff256d6d50671c9e861ec63ca92bab30920a56cd",
    "leap": "d25d9a02f7492d73eaa5d66eaa32a357529967f459dc17d4adb576c15395cb52",
    "nth-prime": "edbd4dad3b50cd5bb54cd2f9eb6301c15e746f495b129766e756ee2c2d1c46ce",
    "sum-of-multiples": "937d208704d20a6caee9c6151ce14d8f7b7e0d10b594f863fcb72adbdbb61347",
    "triangle": "9e8dd36e5a72e35011757e4cf9d279aeac0d840d88a9dcb49051eeac9768bdfd",
}
LEAN_HEADER = """import Mathlib.Basic.Real.Basic
import Mathlib.Algebra.Ring.Basic
import Mathlib.Algebra.Order.Ring.Basic
import Mathlib.Algebra.Order.Field.Basic
import Mathlib.Tactic.Linarith
import Mathlib.Tactic.NormNum
import Mathlib.Tactic.Positivity
import Mathlib.Tactic.Ring

"""


def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def read_rows(name):
    return [json.loads(line) for line in (DATA / (name + ".jsonl")).read_bytes().split(b"\n") if line]


def issue_rows():
    import yaml
    return yaml.safe_load((DATA / "multiswe.yaml").read_bytes())


def verify_issues(directory):
    """Check every adapted task against its exact upstream training record."""
    sources = defaultdict(dict)
    for key, row in issue_rows().items():
        repo, _ = key.rsplit("-", 1)
        lang = {"rust": "rust", "typescript": "ts"}[row["language"]]
        sources[lang, repo][key] = row["sha256"]
    for (lang, repo), expected in sorted(sources.items()):
        file = directory / lang / f"{repo}_dataset.jsonl"
        actual = {json.loads(line)["instance_id"]: hashlib.sha256(line).hexdigest()
                  for line in file.read_bytes().split(b"\n") if line}
        if not expected.items() <= actual.items():
            raise ValueError(f"Changed Multi-SWE-RL issues for {repo}")
        print(repo, len(expected), "issues checked", flush=True)


def check(path, digest):
    if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        raise ValueError(f"Unexpected upstream data: {path}")
    return path


def exercism_rows(directory):
    """Keep the canonical UUID for each supported exact-integer example."""
    def leaves(group):
        for case in group["cases"]:
            if "cases" in case:
                yield from leaves(case)
            else:
                yield case

    for family, digest in EXERCISM.items():
        path = check(directory / "exercism" / (family + ".json"), digest)
        data = json.loads(path.read_bytes())
        if data["exercise"] != family:
            raise ValueError(f"Unexpected exercise in {path}")
        groups = defaultdict(list)
        for case in leaves(data):
            x = case["input"]
            if "factors" in x:
                inputs = [x["limit"], *x["factors"]]
            elif "sides" in x:
                inputs = x["sides"]
            else:
                inputs = list(x.values())
            if (type(case["expected"]) not in (int, bool)
                    or any(type(n) is not int or not 0 <= n < 2**31 for n in inputs)):
                continue
            groups[case["property"]].append((case["uuid"], inputs, int(case["expected"])))
        for prop, group in sorted(groups.items()):
            yield dict(id=prop, family=family, cases=[[x, y] for _, x, y in group],
                       uuids=[uid for uid, _, _ in group])


def workbook_rows(directory):
    """Use the exact indices that passed screening, regardless of local compiler behavior."""
    source = json.loads(check(directory / "lean_workbook.json", LEAN_SHA).read_bytes())
    ids = (DATA / "workbook.ids").read_text().splitlines()
    for i in map(int, ids):
        row = lean_entry(i, source[i])
        if not row:
            raise ValueError(f"Invalid workbook selection at {i}")
        yield row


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


def code_rows(directory):
    import duckdb

    path = check(directory / "oellm-train.parquet", CODE_SHA)
    with duckdb.connect() as db:
        rows = db.execute("""
            SELECT id, split, generator_family, difficulty, problem, public_tests,
                   verification_info.test_cases, reference_solution, semantic_group_id, parameters_json
            FROM read_parquet(?) WHERE split = 'train'
            QUALIFY row_number() OVER (
                PARTITION BY generator_family, difficulty ORDER BY id
            ) <= 32
            ORDER BY generator_family, difficulty, id
        """, [str(path)]).fetchall()
    counts = defaultdict(int)
    groups = set()
    for uid, split, family, level, problem, public, hidden, reference, group, params in rows:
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
                   problem=problem, reference=reference, parameters=json.loads(params),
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


# For independent practice use map fibres and embedding lemmas. Reserve the
# first theorem from each of a separate set of modules for evaluation.
# Entries give the last import, section context and theorem line numbers.
PRACTICE = {
    "DerivedImages": (10, [27, 31], [35]),
    "ProperChoices": (10, [25, 29, 30], [34]),
    "MapFibres": (9, [33, 37], [40, 50, 54, 59, 64, 69, 74]),
    "SubspaceMaps": (11, [29, 33, 34],
                     [37, 42, 48, 56, 63, 70, 76, 81, 88, 94, 100, 123, 136, 141, 149]),
}
STANDALONE = {
    "AnnularExtension/Annulus": (11, [25], [30]),
    "AvoidingTranslations": (9, [24], [30]),
    "Banach/Operators/ClosedRangeEstimate": (10, [25, 26, 30, 31], [34]),
    "Banach/Shrinking/CompactMin": (9, [23], [28]),
    "CellLike/ShrinkExtension": (9, [22, 26, 30], [32]),
    "FiniteComponentMaps": (9, [25, 29], [33]),
    "FiniteNets": (9, [25, 29], [33]),
    "FixedPointChart": (10, [25, 26, 30, 31, 32], [35]),
    "FixedPointCrossing/Width": (11, [26, 30, 32], [35]),
    "IncreasingIteration": (9, [25, 29], [33]),
    "InfiniteCompositionTails": (9, [23, 27], [31]),
    "LocalHomeomorphTransfers": (10, [24, 28], [31]),
    "OpenClosedPatches": (10, [26, 30, 31], [34]),
    "OpenSections": (9, [25, 29, 30], [33]),
    "OrderTopologyNotMeagre": (10, [33, 37, 39], [42]),
    "PlaneTopology/FrontierIntervals": (11, [27, 31], [34]),
    "SigmaStabilityProper": (9, [20, 24, 25], [29]),
    "SpectralSubspaces": (9, [24, 28], [32]),
    "TotallyDisconnectedInterior": (9, [24, 28], [32]),
    "QuotientCharts": (8, [23, 27], [30]),
}


def standalone(tbe, selection):
    """Use emend's theorem spans. Never send the file prefix or previous proofs to the learner."""
    from emend import emend_core
    common = read_rows("tbe")[0]["header"].partition("\n\n")[0].splitlines()
    for module, (last, context, starts) in selection.items():
        path = f"lean/TopologyByExample/Theorems/{module}.lean"
        raw = subprocess.check_output(["git", "-C", tbe, "show", f"{TBE_REV}:{path}"])
        lines = ["", *raw.decode().split("\n")]
        imports = {line.removeprefix("public ") for line in lines[8:last + 1] if line}
        if not all(line.startswith("import Mathlib.") for line in imports):
            raise ValueError(f"Unexpected dependency in {path}")
        header = "\n".join(sorted(imports.union(common))) + "\n\n"
        sites = {raw[:d["declaration"][0]].count(b"\n") + 1: d
                 for d in emend_core.declaration_ranges(raw.decode(), "proof", "lean")
                 if d["declaration"] and d["component"] and d["kind"] == "theorem"}
        for start in starts:
            site = sites[start]
            name = site["path"][-1]
            left, right = site["component"]
            statement = raw[site["declaration"][0]:left].decode().rstrip()
            proof = raw[left:right].decode()
            prefix = "theorem " + name
            if not statement.startswith((prefix + " ", prefix + "\n")) or not statement.endswith(":="):
                raise ValueError(f"Unexpected declaration in {path} at line {start}")
            level = 1 + sum(len(proof) > limit for limit in (50, 85, 120, 160))
            yield dict(id=name, family=module, start=start, proof=proof, level=level,
                       statement="theorem trial" + statement.removeprefix(prefix),
                       header=header + "\n".join(lines[i] for i in context) + "\n\n")


def validate_lean(row, index):
    """Require the exact component checker and a fresh Lean axiom audit."""
    import tempfile
    from .isolate import write_sources
    from .run import LONG, worker
    from .tasks import public_lean

    task = public_lean(row, index.stem)
    with tempfile.TemporaryDirectory(prefix="emend-validate-") as tmp:
        path = Path(tmp) / "task"
        write_sources(path, task.files)
        result = subprocess.run(worker(path, task, "emend", "control", index, LONG),
                                input=row["proof"], text=True, capture_output=True, timeout=120)
        if result.returncode:
            raise ValueError(f"Control failed on {row['id']}: {result.stderr[-500:]}")
        return json.loads(result.stdout)["verified"]


def compare_snapshot(name, rows, output):
    """Materialize into a separate directory only after a byte-for-byte comparison."""
    expected = DATA / (name + ".jsonl")
    data = "".join(canonical(r) + "\n" for r in rows).encode()
    if data != expected.read_bytes():
        raise ValueError(f"Snapshot drift for {name}")
    if output is not None:
        path = output / (name + ".jsonl")
        path.parent.mkdir(exist_ok=True, parents=True)
        with path.open("xb") as dest:
            dest.write(data)
    print(name, hashlib.sha256(data).hexdigest(), flush=True)


def project_modules():
    """Direct project imports for Lake. Mathlib-only suites need none of these."""
    from emend import emend_core
    from .tasks import header

    resolver = emend_core.PyScopeResolver(".", "lean")
    return sorted({
        name for book in ("Topology", "Routes", "Transfers")
        for row in resolver.collect_structured_imports_from_source(header(book), "lean")
        for name, _ in row["names"] if name.startswith("TopologyByExample.")
    })


def build_indices(output):
    from emend.languages.lean import premises
    from .tasks import header

    tool = Path(premises.__file__).with_name("Premises.lean")
    headers = {s: header(s.capitalize()) for s in ("topology", "routes", "transfers", "bridges")}
    headers.update(workbook=LEAN_HEADER, checkpoints=read_rows("tbe")[0]["header"])
    for name, source in headers.items():
        data = subprocess.check_output(["lean", "--run", str(tool), "--stdin"],
                                       input=source.encode(), timeout=180)
        rows = [json.loads(line) for line in data.split(b"\n") if line]
        if name not in {"transfers", "bridges"}:
            # These catalogs were frozen before directional metadata.
            for row in rows:
                row.pop("transfer", None)
                if name == "topology":
                    # The initial guided runs also predated single-space chains.
                    row.pop("unary", None)
        compare_snapshot("signatures/" + name, rows, output)


def main():
    import argparse
    from concurrent.futures import ThreadPoolExecutor

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", choices=("oellm", "exercism", "multiswe", "workbook", "tbe",
                                             "modules", "indices", "verify"))
    parser.add_argument("directory", type=Path, nargs="?", default=Path.cwd())
    parser.add_argument("--out", type=Path, help="Also write byte-identical copies to a fresh destination")
    parser.add_argument("--jobs", type=int, default=2)
    args = parser.parse_args()
    if args.dataset == "modules":
        print(*project_modules(), sep="\n")
    elif args.dataset == "indices":
        build_indices(args.out)
    elif args.dataset == "multiswe":
        verify_issues(args.directory)
    elif args.dataset == "verify":
        rows = [row for name in ("workbook", "tbe", "practice", "standalone") for row in read_rows(name)]
        with ThreadPoolExecutor(args.jobs) as pool:
            def verify(row):
                index = "checkpoints" if "header" in row else "workbook"
                if not validate_lean(row, DATA / "signatures" / (index + ".jsonl")):
                    raise ValueError(f"Invalid Lean reference for {row['id']}")
                return row["id"]
            for uid in pool.map(verify, rows):
                print(uid, "ok", flush=True)
    else:
        sources = {"oellm": code_rows, "exercism": exercism_rows, "workbook": workbook_rows,
                   "tbe": checkpoints}
        compare_snapshot(args.dataset, sources[args.dataset](args.directory), args.out)
        if args.dataset == "tbe":
            compare_snapshot("practice", standalone(args.directory, PRACTICE), args.out)
            compare_snapshot("standalone", standalone(args.directory, STANDALONE), args.out)


if __name__ == "__main__":
    main()
