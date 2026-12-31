"""Replay the multi-file and Lean project probes against a pinned build, offline."""
import argparse
import asyncio
import json
from pathlib import Path
import subprocess
import tempfile

from benchmarks.agent.curriculum import digest
from benchmarks.agent.isolate import _implementation, offline
from emend import pi_lean
from emend.pi_sandbox import python_command

PROGRAMS = {
    "py": ("python", [["env", "-u", "PYTHONSAFEPATH", "/usr/bin/python3", "-B", "-S", "client.py"]]),
    "rs": ("rust", [["rustc", "--edition=2021", "-Awarnings", "-C", "linker=gcc", "client.rs", "-o", "/out/client"],
                    ["/out/client"]]),
    "ts": ("typescript", [["tsc", "--target", "ES2022", "--strict", "--module", "commonjs",
                           "--outDir", "/out", "client.ts"], ["node", "/out/client.js"]]),
}


def load(archive, *, compare_build=None):
    header, *rows = map(json.loads, archive.read_bytes().splitlines())
    recorded = header["implementation"]
    if compare_build is not None:
        if compare_build != _implementation():
            raise ValueError("The installed implementation does not match the requested comparison build")
    elif recorded != _implementation():
        raise ValueError("Use the recorded runtime for this archive")
    if header["records_hash"] != digest(rows):
        raise ValueError("Changed project archive digest")
    expected = {f"{task}-{ext}" for task in ("rename", "lint") for ext in PROGRAMS} | {"proof-lean"}
    if header["cases"] != len(rows) or len(rows) != len(expected) or {r["case"] for r in rows} != expected:
        raise ValueError("Missing, repeated or unexpected project cases")
    if compare_build is not None:
        print(f"Recorded build {recorded}, comparison build {compare_build}", flush=True)
    return rows


def stage(root, files):
    for name, source in files.items():
        path = Path(name)
        if path.is_absolute() or not path.parts or ".." in path.parts or str(path) != name:
            raise ValueError(f"Invalid fixture path {name!r}")
        target = root / path
        target.parent.mkdir(exist_ok=True, parents=True)
        with target.open("xb") as stream:
            stream.write(source.encode())


def check_files(root, expected):
    files = {}
    for path in root.rglob("*"):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError("Expected only regular files")
        if path.is_file():
            files[str(path.relative_to(root))] = path
    if files.keys() != expected.keys():
        raise ValueError("Changed project files")
    for key, path in files.items():
        data = expected[key].encode()
        if path.stat().st_size != len(data) or path.read_bytes() != data:
            raise ValueError(f"Changed contents of {key}")


async def dispatch(command, actions):
    from mcp import Client, StdioServerParameters

    proposal = None
    server = StdioServerParameters(command=command[0], args=command[1:])
    async with Client(server, read_timeout_seconds=90) as client:
        for i, event in enumerate(actions, 1):
            name = event["tool"]
            result = await client.call_tool(name, event["arguments"])
            if result.is_error != event["error"]:
                raise ValueError(f"Call {i} ({name}) changed error status")
            if name == "prove" and not result.is_error and any(
                    part.type == "text" and part.text == "VERIFIED" for part in result.content):
                proposal = event["arguments"]["proof"]
    return proposal


async def program(root, row):
    language, checks = PROGRAMS[row["case"].split("-")[1]]
    command = [*offline(root, language, writable=True), "--setenv", "EMEND_ANALYSIS_CACHE_DIR", "/tmp/cache",
               "--", *python_command(), "-m", "emend.cli", "tool", "mcp", "--profile", "agent"]
    await dispatch(command, row["actions"])
    check_files(root, row["after"])
    # The compiler can write to a private build directory. The project stays read-only.
    out = root.parent / "build"
    out.mkdir()
    box = [*offline(root, language), "--bind", str(out), "/out",
           "--", "prlimit", "--cpu=30", "--fsize=67108864", "--"]
    for cmd in checks:
        subprocess.run([*box, *cmd], check=True, timeout=45, stdin=subprocess.DEVNULL)


async def proof(root, row):
    selector = row["flags"][row["flags"].index("--proof") + 1]
    target = pi_lean.Target.read(root, selector)
    if target.masked != target.original:
        raise ValueError("Expected a masked project theorem")
    box = offline(root, "lean", mathlib_only=True)
    catalog = root.parent / "catalog"
    tool = Path(pi_lean.__file__).parent / "languages/lean/Premises.lean"
    catalog.write_bytes(pi_lean._checked([*box, "--", "lean", "--run", str(tool), "--stdin"], target.masked))
    worker = [*python_command(), "-m", "emend.pi_lean", target.selector]
    command = [*box, "--ro-bind", str(catalog), "/catalog", "--", *worker, "serve", "16"]
    accepted = await dispatch(command, row["actions"])
    if not accepted:
        raise ValueError("No accepted proof")
    # Verify the first accepted proposal independently against the original statement.
    source = pi_lean._checked([*box, "--", *worker, "verify"], accepted.encode())
    if source != target.splice(accepted):
        raise ValueError("Proof changed the surrounding source")
    target.publish(accepted)
    check_files(root, row["after"])


async def replay(archive, *, compare_build=None):
    for row in load(archive, compare_build=compare_build):
        with tempfile.TemporaryDirectory(prefix="emend-replay-") as folder:
            project = Path(folder) / "project"
            project.mkdir()
            (project / ".emend").mkdir()
            stage(project, row["before"])
            run = proof if row["case"] == "proof-lean" else program
            await run(project, row)
            print(f"{row['case']} passed with {len(row['actions'])} calls", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--compare-build", metavar="SHA256",
                        help="Check recorded actions on another build with this implementation fingerprint")
    args = parser.parse_args()
    asyncio.run(replay(args.archive, compare_build=args.compare_build))
