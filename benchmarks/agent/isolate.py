"""Expose one episode and its required toolchain to an offline process."""

from functools import lru_cache
from hashlib import sha256
from importlib.metadata import version
import os
from pathlib import Path
import platform
import shutil
import subprocess

from emend.pi_sandbox import MAX_TRIAL_BYTES, compiler_box

from .curriculum import digest


@lru_cache(maxsize=1)
def _implementation():
    import emend
    from emend import emend_core
    repo = Path(__file__).resolve().parents[2]
    directories = (Path(__file__).parent, Path(emend.__file__).parent, repo / "rust/src")
    source = [(i, str(p.relative_to(root)), sha256(p.read_bytes()).hexdigest())
              for i, root in enumerate(directories) for p in sorted(root.rglob("*"))
              if p.name != "_version.py" and p.suffix in {".py", ".rs", ".lean", ".toml"}]
    return digest([source, sha256(Path(emend_core.__file__).read_bytes()).hexdigest()])


@lru_cache
def _runtime(language, project):
    def output(*args):
        return subprocess.check_output(args, text=True, timeout=30).strip()

    values = {"python": platform.python_version(), "machine": platform.machine(),
              "bubblewrap": output("bwrap", "--version"),
              "implementation": _implementation(),
              **{package: version(package) for package in ("mcp", "anyio", "emend", "jsonschema")}}
    if language == "lean":
        values["lean"] = output("lean", "--version")
        for part in os.environ.get("LEAN_PATH", "").split(os.pathsep):
            path = Path(part)
            if not part or tuple(path.parts[-4:]) != (".lake", "build", "lib", "lean"):
                continue
            if (path / "TopologyByExample").exists() and not project:
                continue
            if path.is_dir():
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
    return _runtime(task.language, task.suite in {"topology", "routes", "transfers"}).copy()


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


def offline(directory, language, *, writable=False, mathlib_only=False):
    mounts = []
    bins = []
    lean = None
    if language == "lean":
        binary = shutil.which("lean")
        if not binary or Path(binary).resolve().name != "lean" or not os.getenv("LEAN_PATH"):
            raise ValueError("Use the pinned lake env to resolve lean and LEAN_PATH first")
        libs = os.environ["LEAN_PATH"].split(os.pathsep)
        if mathlib_only:
            libs = [part for part in libs if not (Path(part) / "TopologyByExample").exists()]
        lean = Path(binary).resolve(), libs
    elif language == "rust":
        if Path("/usr/libexec/gcc").is_dir():
            mounts.append(("/usr/libexec/gcc", None))
        root = subprocess.check_output(["rustc", "--print", "sysroot"], text=True).strip()
        mounts.append((root, None))
        bins.append(str(Path(root) / "bin"))
    elif language == "typescript":
        node = Path(subprocess.check_output(["node", "-p", "process.execPath"], text=True).strip())
        tsc = Path(shutil.which("tsc")).resolve()
        mounts.extend([(node, "/js/node"), (tsc.parents[1], "/typescript")])
        bins.extend(["/js", "/typescript/bin"])
    return compiler_box(directory, writable=writable, lean=lean, mounts=mounts, bins=bins)
