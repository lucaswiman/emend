"""Expose one episode and its required toolchain to an offline process."""

from functools import lru_cache
from hashlib import sha256
from importlib.metadata import version
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys

from emend.pi_sandbox import MAX_TRIAL_BYTES, compiler_box

from .curriculum import digest


def _lean_paths(project):
    """Use Lake's compiled outputs, never the checkout, the exercise bank or a target module."""
    result = []
    exercises = Path(__file__).resolve().parent
    for part in os.environ.get("LEAN_PATH", "").split(os.pathsep):
        if not part:
            continue
        path = Path(part).resolve()
        if not path.is_dir():
            continue
        if (exercises.is_relative_to(path) or path.is_relative_to(exercises)
                or path.parts[-2:] != ("lib", "lean")):
            raise ValueError("Use lake env LEAN_PATH with compiled lib/lean directories only")
        if not project and ((path / "TopologyByExample").exists() or (path / "TopologyByExample.olean").exists()):
            continue
        result.append(path)
    if not any((p / "Mathlib").is_dir() for p in result):
        raise ValueError("Missing compiled Mathlib. Check the pinned lake env LEAN_PATH")
    if project and not any((p / "TopologyByExample").is_dir() for p in result):
        raise ValueError("Build the required Topology by Example modules in the pinned lake env")
    return result


@lru_cache(maxsize=1)
def _implementation():
    import emend
    from emend import emend_core
    repo = Path(__file__).resolve().parents[2]
    directories = (Path(__file__).parent, Path(emend.__file__).parent, repo / "rust/src")
    source = [(i, str(p.relative_to(root)), sha256(p.read_bytes()).hexdigest())
              for i, root in enumerate(directories) for p in sorted(root.rglob("*"))
              if p.name != "_version.py" and p.suffix in {".py", ".rs", ".lean", ".toml", ".js"}]
    return digest([source, sha256(Path(emend_core.__file__).read_bytes()).hexdigest()])


@lru_cache
def _runtime(language, project):
    def output(*args):
        return subprocess.check_output(args, text=True, timeout=30).strip()

    values = {"python": platform.python_version(), "abi": sys.abiflags, "machine": platform.machine(),
              "bubblewrap": output("bwrap", "--version"),
              "implementation": _implementation(),
              **{package: version(package) for package in ("mcp", "anyio", "emend", "jsonschema",
                                                          "msgspec", "pydantic", "pyyaml")}}
    if language == "lean":
        values["lean"] = output("lean", "--version")
        for path in _lean_paths(project):
            if path.parts[-4:] != (".lake", "build", "lib", "lean"):
                continue
            # Record the actual dependency revisions, never absolute checkout paths.
            root = path.parents[3]
            if (root / ".git").exists() or (root.parent / ".git").exists():
                name = "topology-by-example" if (path / "TopologyByExample").exists() else root.name
                values[name] = output("git", "-C", str(root), "rev-parse", "HEAD")
    elif language == "typescript":
        values.update(node=output("node", "--version"), tsc=output("tsc", "--version"))
    elif language == "rust":
        values.update(rustc=output("rustc", "--version"), gcc=output("gcc", "-dumpfullversion"))
    else:
        values["candidate"] = output("/usr/bin/python3", "--version")
    return values


def runtime(task):
    return _runtime(task.language, not task.mathlib_only).copy()


def write_sources(directory, files):
    directory.mkdir(mode=0o700)
    for name, source in files.items():
        if Path(name).name != name or name in {"", ".", ".."}:
            raise ValueError(f"Not a flat fixture path: {name}")
        (directory / name).write_text(source, encoding="utf-8")


def read_sources(directory, names):
    result = {}
    for name in names:
        path = directory / name
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_TRIAL_BYTES:
            raise ValueError(f"Invalid trial file: {name}")
        result[name] = path.read_text(encoding="utf-8")
    return result


def offline(directory, language, *, writable=False, mathlib_only=False, emend=True):
    mounts = []
    bins = []
    lean = None
    if language == "lean":
        binary = shutil.which("lean")
        if not binary or Path(binary).resolve().name != "lean" or not os.getenv("LEAN_PATH"):
            raise ValueError("Use the pinned lake env to resolve lean and LEAN_PATH first")
        lean = Path(binary).resolve(), _lean_paths(not mathlib_only)
    elif language == "rust":
        if Path("/usr/libexec/gcc").is_dir():
            mounts.append(("/usr/libexec/gcc", None))
        root = subprocess.check_output(["rustc", "--print", "sysroot"], text=True).strip()
        mounts.append((root, None))
        bins.append(str(Path(root) / "bin"))
    elif language == "typescript":
        compiler = shutil.which("tsc")
        if not compiler or not shutil.which("node"):
            raise ValueError("TypeScript tasks require node and tsc on PATH")
        node = Path(subprocess.check_output(["node", "-p", "process.execPath"], text=True).strip())
        tsc = Path(compiler).resolve()
        mounts.extend([(node, "/js/node"), (tsc.parents[1], "/typescript")])
        bins.extend(["/js", "/typescript/bin"])
    box = compiler_box(directory, writable=writable, lean=lean, mounts=mounts, bins=bins, emend=emend)
    if language == "rust" and not emend:
        # rustc uses cc, often a link through the unmounted /etc/alternatives.
        # Keep GCC in its original location so it can find its linker plugins.
        box.extend(["--symlink", "/usr/bin/gcc", "/opt/tools/cc"])
    return box
