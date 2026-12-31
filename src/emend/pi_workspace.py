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
PLUGIN = EXTENSION.with_name("pi_emend.js")


def extra_tools(condition):
    extra = {"pi": (), "rewrite": ("rewrite",), "refactor": REFACTOR, "lean": REFACTOR + LEAN}
    if condition not in extra:
        raise ValueError(f"Unknown Pi condition: {condition}")
    return extra[condition]


def menu(condition):
    return BUILTINS + extra_tools(condition)


def check_menu(row, condition):
    check_tools(row, menu(condition))


def check_tools(row, expected):
    if sorted(row.get("tools") or ()) != sorted(expected):
        raise ValueError(f"Unexpected Pi tools: {row.get('tools')!r}")
    if any(c["tool"] not in expected and c.get("error") is not True for c in row["calls"]):
        raise ValueError("Pi called a tool outside the requested set")


def extension_args(server, tools, max_calls, max_output, *, plugin=PLUGIN):
    """The extension checks the menu and enforces limits before any edit."""
    if len(set(tools)) != len(tools):
        raise ValueError("Duplicate Pi tool names")
    config = dict(server=server, tools=tools, max_calls=max_calls, max_output=max_output)
    return ["--no-extensions", "--no-mcp", "--extension", str(plugin), "--emend-config", json.dumps(config)]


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


def project_server(box, *, target=None, catalog=None, attempts=40, tools=None):
    cmd = [*box, "--setenv", "EMEND_ANALYSIS_CACHE_DIR", "/tmp/cache"]
    if target:
        if tools is not None:
            raise ValueError("Proof sessions have their own tool set")
        return [*cmd, "--ro-bind", str(catalog), "/catalog", "--", *python_command(),
                "-m", "emend.pi_workspace", target, str(attempts)]
    # Use the ordinary agent profile, including its server-side tool selection.
    selection = ["--tools", ",".join(tools)] if tools is not None else []
    return [*cmd, "--", *python_command(), "-m", "emend.cli", "tool", "mcp",
            "--profile", "agent", *selection]


@contextmanager
def workspace_server(target, catalog, attempts=40):
    """Offer structural tools and, for a fixed Lean target, proof operations."""
    from emend.mcp.agent import project_tools
    from emend.mcp.dispatch import EmendServer
    from emend.mcp.proof import proof_server

    app = EmendServer("emend")
    app._tool_manager._tools.update({t.name: t for t in project_tools()})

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
def workspace(box, server, *, condition, max_calls=40, max_output=12000):
    """The model process sees only sockets. Never enable host-local execution as fallback."""
    with ExitStack() as stack:
        sock = stack.enter_context(bridge(tool_worker(box)))
        extension = sock.with_name(EXTENSION.name)
        shutil.copyfile(EXTENSION, extension)
        plugin = sock.with_name(PLUGIN.name)
        shutil.copyfile(PLUGIN, plugin)
        args = ["pi-sandbox", "--no-guardian", "--ro", str(sock.parent)]
        endpoint = None
        if server:
            endpoint = stack.enter_context(bridge(server))
            args.extend(["--ro", str(endpoint.parent)])
        flags = extension_args(str(endpoint) if endpoint else None, menu(condition),
                               max_calls, max_output, plugin=plugin)
        yield [*args, "--", "--no-builtin-tools", "--extension", str(extension), *flags]


if __name__ == "__main__":
    import sys

    items = [json.loads(line) for line in Path("/catalog").read_text().splitlines()]
    with workspace_server(sys.argv[1], items, int(sys.argv[2])) as app:
        app.run()
