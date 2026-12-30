"""Linux trial isolation. Pi sees only a private MCP socket, never the grader."""

from contextlib import contextmanager
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading

from emend.pi import runtime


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
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 100_000:
            raise ValueError(f"Invalid trial file: {name}")
        result[name] = path.read_text(encoding="utf-8")
    return result


def offline(directory, language, *, writable=False):
    """Mount only the task, interpreter, runtime and compiled dependencies."""
    args = [
        "bwrap", "--unshare-all", "--unshare-user", "--disable-userns", "--cap-drop", "ALL", "--die-with-parent",
        "--new-session", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
        "--clearenv", "--setenv", "HOME", "/tmp", "--setenv", "LANG", "C.UTF-8",
        "--setenv", "RAYON_NUM_THREADS", "2", "--setenv", "LEAN_NUM_THREADS", "2",
        "--symlink", "usr/lib", "/lib", "--symlink", "usr/bin", "/bin",
        "--bind" if writable else "--ro-bind", str(directory), "/project", "--chdir", "/project",
    ]
    def mount(path, target=None):
        args.extend(["--ro-bind", str(path), str(target or path)])

    for path in ("/usr/bin", "/usr/lib", "/usr/share", "/usr/include", "/etc/ld.so.cache"):
        mount(path)
    python, packages = runtime()
    if Path(sys.base_prefix) != Path("/usr"):
        mount(Path(sys.base_prefix).resolve())
    for path in packages:
        mount(path)
    path = [str(python.parent), "/usr/bin"]
    if language == "lean":
        lean = Path(shutil.which("lean")).resolve()
        if lean.name != "lean" or not os.getenv("LEAN_PATH"):
            raise ValueError("Use the pinned lake env to resolve lean and LEAN_PATH first")
        mount(lean.parents[1])
        libs = []
        for part in os.environ["LEAN_PATH"].split(os.pathsep):
            if part and Path(part).is_dir():
                lib = Path(part).resolve()
                libs.append(str(lib))
                if not lib.is_relative_to(lean.parents[1]):
                    mount(lib)
        args.extend(["--setenv", "LEAN_PATH", os.pathsep.join(libs)])
        path.insert(0, str(lean.parent))
    elif language == "rust":
        root = subprocess.check_output(["rustc", "--print", "sysroot"], text=True).strip()
        mount(root)
        path.insert(0, str(Path(root) / "bin"))
    elif language == "typescript":
        node = Path(subprocess.check_output(["node", "-p", "process.execPath"], text=True).strip())
        mount(node, "/js/node")
        tsc = Path(shutil.which("tsc")).resolve()
        mount(tsc.parents[1], "/typescript")
        path[:0] = ["/js", "/typescript/bin"]
    args.extend(["--setenv", "PATH", ":".join(path),
                 "--setenv", "PYTHONPATH", os.pathsep.join(map(str, packages)),
                 "--setenv", "PYTHONSAFEPATH", "1", "--setenv", "PYTHONDONTWRITEBYTECODE", "1"])
    return args


def python_command():
    return [str(runtime()[0]), "-B", "-s"]


@contextmanager
def connection(server):
    """One client, one disposable server, no ports or shared writable mounts."""
    with tempfile.TemporaryDirectory(prefix="emend-ipc-") as folder, socket.socket(socket.AF_UNIX) as sock:
        endpoint = str(Path(folder) / "mcp")
        sock.bind(endpoint)
        sock.listen(1)
        sock.settimeout(.25)
        done = threading.Event()
        errors = []

        def serve():
            try:
                while not done.is_set():
                    try:
                        client, _ = sock.accept()
                    except TimeoutError:
                        continue
                    with client, tempfile.TemporaryFile() as stderr:
                        with subprocess.Popen(server, stdin=client, stdout=client, stderr=stderr) as proc:
                            while proc.poll() is None and not done.wait(.2):
                                pass
                            if proc.poll() is None:
                                proc.terminate()
                                try:
                                    proc.wait(timeout=2)
                                except subprocess.TimeoutExpired:
                                    proc.kill()
                            elif proc.returncode:
                                stderr.seek(0)
                                errors.append(stderr.read().decode(errors="replace")[-1000:])
                    break
                else:
                    errors.append("No Pi MCP connection")
            except Exception as exc:
                errors.append(str(exc))

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            yield ["pi-sandbox", "--ro", folder, "--mcp",
                   "emend=" + shlex.join(["/usr/bin/nc.openbsd", "-U", endpoint]), "--"]
        finally:
            done.set()
            thread.join(5)
        if errors or thread.is_alive():
            raise RuntimeError(f"MCP server failed: {errors!r}")
