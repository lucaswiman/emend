"""Run Pi's own four editing tools offline, optionally alongside an emend server."""
from contextlib import contextmanager, ExitStack
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from emend.pi_sandbox import bridge, python_command

BUILTINS = ("read", "bash", "edit", "write")
REFACTOR = ("search", "references", "rewrite", "set_component", "rename", "check")
LEAN = ("lookup", "signatures", "goals", "prove")
EXTENSION = Path(__file__).with_suffix(".js")


def menu(condition):
    extra = {"pi": (), "refactor": REFACTOR, "lean": REFACTOR + LEAN}
    if condition not in extra:
        raise ValueError(f"Unknown Pi condition: {condition}")
    return BUILTINS + extra[condition]


def check_menu(row, condition):
    expected = menu(condition)
    if sorted(row.get("tools") or ()) != sorted(expected):
        raise ValueError(f"Unexpected Pi tools for {condition}: {row.get('tools')!r}")
    if any(call["tool"] not in expected for call in row["calls"]):
        raise ValueError("Pi called a tool outside the requested set")


def tool_worker(box, *, binary=None):
    """A second copy of the same standalone Pi binary, without a provider or credentials."""
    if binary is None:
        binary = shutil.which("pi")
        if not binary:
            raise ValueError("Install the standalone Pi binary on PATH")
    flags = [*box, "--ro-bind", str(Path(binary).resolve()), "/opt/pi/pi",
             "--ro-bind", str(EXTENSION), "/opt/pi/workspace.js",
             "--setenv", "EMEND_PI_WORKER", "1", "--setenv", "SHELL", "/bin/bash"]
    return [*flags, "--", "prlimit", "--fsize=67108864", "--", "/opt/pi/pi",
            "--offline", "--no-session", "--no-context-files", "--no-skills",
            "--no-prompt-templates", "--no-mcp", "--no-extensions",
            "--extension", "/opt/pi/workspace.js", "--mode", "rpc"]


def project_server(box, *, target=None, catalog=None, attempts=40):
    cmd = [*box, "--setenv", "EMEND_ANALYSIS_CACHE_DIR", "/tmp/cache"]
    if target:
        cmd.extend(["--ro-bind", str(catalog), "/catalog"])
    cmd.extend(["--", *python_command(), "-m", "emend.pi_workspace"])
    if target:
        cmd.extend([target, str(attempts)])
    return cmd


@contextmanager
def workspace_server(target=None, catalog=None, attempts=40):
    """Offer structural tools and, for a fixed Lean target, proof operations."""
    from emend.mcp.agent import project_tools
    from emend.mcp.dispatch import EmendServer
    from emend.mcp.proof import proof_server

    app = EmendServer("emend")
    app._tool_manager._tools.update({t.name: t for t in project_tools()})
    if not target:
        yield app
        return

    # Check against a private copy of the original theorem. A half-finished
    # edit in Pi can make the live file impossible to parse.
    from emend.pi_lean import Target
    staged = Target.read(Path.cwd(), target)
    with TemporaryDirectory(prefix="emend-goal-") as tmp:
        root = Path(tmp) / "verify"
        staged.stage(root)
        proof = proof_server(str(root / staged.selector), catalog,
                             inspect=True, attempts=attempts, save_to=staged)
        app._tool_manager._tools.update(proof._tool_manager._tools)
        yield app


@contextmanager
def workspace(box, server=None, *, max_calls=40, max_output=12000):
    """The model process sees only sockets. Never enable host-local execution as fallback."""
    with ExitStack() as stack:
        sock = stack.enter_context(bridge(tool_worker(box)))
        extension = sock.with_name(EXTENSION.name)
        shutil.copyfile(EXTENSION, extension)
        limits = dict(max_calls=max_calls, max_output=max_output)
        sock.with_name("limits.json").write_text(json.dumps(limits))
        args = ["pi-sandbox", "--no-guardian", "--ro", str(sock.parent)]
        flags = ["--no-builtin-tools", "--no-extensions", "--no-mcp", "--extension", str(extension)]
        if server:
            endpoint = stack.enter_context(bridge(server))
            args.extend(["--ro", str(endpoint.parent)])
            plugin = endpoint.with_name("pi_emend.js")
            shutil.copyfile(EXTENSION.with_name(plugin.name), plugin)
            flags.extend(["--extension", str(plugin), "--emend-stdio",
                          json.dumps(["/usr/bin/nc.openbsd", "-U", str(endpoint)])])
        yield [*args, "--", *flags]


if __name__ == "__main__":
    import sys

    args = ()
    if len(sys.argv) > 1:
        items = [json.loads(line) for line in Path("/catalog").read_text().splitlines()]
        args = (sys.argv[1], items, int(sys.argv[2]))
    with workspace_server(*args) as app:
        app.run()
