"""Linux compiler sandbox shared by the Pi launcher and its evaluation harness."""

from contextlib import contextmanager
import os
from pathlib import Path
import shlex
import socket
import subprocess
import sys
import tempfile
import threading

from emend.pi import runtime

MAX_TRIAL_BYTES = 100_000


def read_staged(path: Path, original: bytes) -> bytes:
    """Limit growth of a disposable file without rejecting large inputs."""
    if (path.resolve() != path or not path.is_file()
            or path.stat().st_size > len(original) + MAX_TRIAL_BYTES):
        raise ValueError(f"Invalid staged source: {path.name}")
    return path.read_bytes()


def compiler_box(directory: Path, *, writable=False, lean=None, mounts=(), bins=(), emend=True):
    """Mount only the task, interpreter, runtime and compiled dependencies."""
    args = [
        "bwrap", "--unshare-all", "--unshare-user", "--disable-userns", "--cap-drop", "ALL", "--die-with-parent",
        "--new-session", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
        "--clearenv", "--setenv", "HOME", "/tmp", "--setenv", "LANG", "C.UTF-8",
        "--setenv", "RAYON_NUM_THREADS", "2", "--setenv", "LEAN_NUM_THREADS", "2",
        "--setenv", "PYTHONHASHSEED", "0", "--setenv", "TZ", "UTC",
        "--symlink", "usr/lib", "/lib", "--symlink", "usr/bin", "/bin",
        "--bind" if writable else "--ro-bind", str(directory), "/project", "--chdir", "/project",
    ]
    def mount(path, target=None):
        args.extend(["--ro-bind", str(path), str(target or path)])

    for path in ("/usr/bin", "/usr/lib", "/usr/share", "/usr/include", "/etc/ld.so.cache"):
        mount(path)
    if Path("/usr/lib64").is_dir():
        mount("/usr/lib64")
        args.extend(["--symlink", "usr/lib64", "/lib64"])
    path = ["/usr/bin"]
    if emend:
        python, packages = runtime()
        if Path(sys.base_prefix) != Path("/usr"):
            mount(Path(sys.base_prefix).resolve())
        for package in packages:
            mount(package)
        path.insert(0, str(python.parent))
        # Keep the workspace off the trusted worker's import path. The
        # isolated Pi shell can import its own files with python3 -c.
        args.extend(["--setenv", "PYTHONPATH", os.pathsep.join(map(str, packages)),
                     "--setenv", "PYTHONSAFEPATH", "1"])
    else:
        for name in ("rg", "fd"):
            tool = Path.home() / ".pi/agent/bin" / name
            if tool.is_file() and not tool.is_symlink():
                mount(tool, f"/opt/tools/{name}")
        path.insert(0, "/opt/tools")
    for source, target in mounts:
        mount(source, target)
    path[:0] = bins
    if lean:
        executable, search = lean
        prefix = executable.parents[1]
        mount(prefix)
        libs = []
        for part in search:
            if part and Path(part).is_dir():
                lib = Path(part).resolve()
                libs.append(str(lib))
                if not lib.is_relative_to(prefix):
                    mount(lib)
        args.extend(["--setenv", "LEAN_PATH", os.pathsep.join(libs)])
        path.insert(0, str(executable.parent))
    args.extend(["--setenv", "PATH", ":".join(path), "--setenv", "PYTHONDONTWRITEBYTECODE", "1"])
    return args


def python_command():
    return [str(runtime()[0]), "-B", "-s"]


# A proof cannot change after the verifier accepts it or the budget runs
# out. Stop at that turn boundary, before Pi requests a closing message.
# The observer checks the request count against the metered provider turns.
_PROOF_STOP = """
export default function (pi) {
  let requests = 0, done = false
  pi.on("before_provider_request", () => { requests++ })
  pi.on("turn_end", (event, ctx) => {
    for (const r of event.toolResults) {
      if (r.toolName !== "mcp__emend__prove" || r.isError) continue
      const text = r.content.find(c => c.type === "text")?.text
      if (text === "VERIFIED" || text?.startsWith("Rejected. 0 attempts left.")) {
        done = true
        ctx.abort()
        break
      }
    }
  })
  pi.on("agent_settled", () => {
    if (done) console.error("EMEND_PROOF_REQUESTS=" + requests)
  })
}
"""


@contextmanager
def bridge(server):
    """One client, one disposable server, no ports or shared writable mounts."""
    with tempfile.TemporaryDirectory(prefix="emend-ipc-") as folder, socket.socket(socket.AF_UNIX) as sock:
        endpoint = Path(folder) / "socket"
        sock.bind(str(endpoint))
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
                        fd = client.fileno()
                        with subprocess.Popen(server, stdin=fd, stdout=fd, stderr=stderr) as proc:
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
                    errors.append("Pi did not connect to the worker")
            except Exception as exc:
                errors.append(str(exc))

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            yield endpoint
        finally:
            done.set()
            thread.join(5)
        if errors or thread.is_alive():
            raise RuntimeError(f"Pi worker failed: {errors!r}")


@contextmanager
def connection(server, *, proof=False):
    with bridge(server) as endpoint:
        flags = []
        if proof:
            hook = endpoint.with_name("proof-stop.js")
            hook.write_text(_PROOF_STOP)
            flags = ["--extension", str(hook)]
        yield ["pi-sandbox", "--ro", str(endpoint.parent), "--mcp",
               "emend=" + shlex.join(["/usr/bin/nc.openbsd", "-U", str(endpoint)]), "--", *flags]
