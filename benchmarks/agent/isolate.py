"""Expose one episode and its required toolchain to an offline process."""

import os
from pathlib import Path
import shutil
import subprocess

from emend.pi_sandbox import MAX_TRIAL_BYTES, compiler_box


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
