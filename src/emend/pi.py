"""Run a single ephemeral Pi agent with the emend MCP inside pi-sandbox."""

import argparse
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time


DEFAULT_MODEL = "gpt-6-luna"
REWRITE_GUIDE = """For repeated API changes derive the new arguments once. Check signs, units and grouping.
Use rewrite directly on the original file. For example, pattern="old($A, $B)" and
replacement="new($B, ($A) + 1)". Each capture includes nested calls and commas."""
DEFAULT_PROMPT = f"""Use read, edit, write and bash for ordinary work.
{REWRITE_GUIDE}
Use search to find definitions and pass the returned file.py::name to references or rename.
Preview multi-file changes first. Stay in scope and report what you verified."""
CUSTOM_TOOLS_PROMPT = """Use the available tools. Check scope before editing.
Preview changes and apply only if authorized. Report what you verified."""
FILE_PROMPT = f"""Edit the staged file. Preserve formatting including whether the file has a final newline.
{REWRITE_GUIDE}
With apply=true emend saves the edits itself. Check the result and report what changed."""


def agent_args(model: str, thinking: str, system: str, task: str, *options: str) -> list[str]:
    """Never inherit a previous transcript or project-local agent instructions."""
    return [
        "--provider", "openai-codex", "--model", model, "--thinking", thinking,
        "--no-session", "--no-approve", "--no-context-files", "--no-skills",
        "--no-prompt-templates", "--offline",
        *options,
        "--system-prompt", system, "--mode", "json", "--print", "--", task,
    ]


def runtime() -> tuple[Path, list[Path]]:
    """Resolve uv interpreter symlinks before mounting directories in Pi."""
    return Path(sys.executable).resolve(), list(dict.fromkeys([
        Path(__file__).resolve().parents[1],
        Path(sysconfig.get_path("purelib")).resolve(),
        Path(sysconfig.get_path("platlib")).resolve(),
    ]))


def command(project: Path, tools: list[str] | None, flags: list[str], *, apply: bool,
            profile: str = "agent", max_calls=40, max_output=12000) -> list[str]:
    python, packages = runtime()
    project = project.resolve(strict=True)
    if not project.is_dir():
        raise ValueError("The project must be a directory")
    mounts = [*packages, Path(sys.base_prefix).resolve()]
    args = ["pi-sandbox", "--rw" if apply else "--ro", str(project)]
    for path in mounts:
        if path == Path("/usr") or path.is_relative_to(project):
            continue
        if project.is_relative_to(path):
            raise ValueError(f"Project inside Python runtime directory {path}")
        if not any(path != p and path.is_relative_to(p) for p in mounts):
            args.extend(["--ro", str(path)])
    # Start isolated, then add only known package roots. Editable installations
    # and uv symlinks are both common and aren't resolved by pi-sandbox itself.
    # pi-sandbox gives each run a private /tmp, including on read-only projects.
    bootstrap = (
        "import os, sys, tempfile; sys.path[:0] = " + repr(list(map(str, packages))) +
        "; os.environ['EMEND_ANALYSIS_CACHE_DIR'] = tempfile.mkdtemp(prefix='emend-')" +
        "; from emend.cli import main; main()"
    )
    selection = ["--profile", profile]
    if tools is not None:
        selection.extend(["--tools", ",".join(tools)])
    server = [str(python), "-I", "-B", "-c", bootstrap, "tool", "mcp", *selection]
    from emend.pi_workspace import extension_args
    names = project_menu(profile, tools)
    plugin = extension_args(server, names, max_calls, max_output)
    return [*args, "--", *plugin, "--tools", ",".join(names), *flags]


def project_menu(profile, tools):
    from emend.pi_workspace import BUILTINS, REFACTOR

    if tools is None:
        if profile == "agent":
            tools = REFACTOR
        else:
            from emend.mcp.dispatch import PROFILES
            tools = sorted(PROFILES[profile])
    return (*BUILTINS, *tools)


def _visible(content):
    if isinstance(content, str):
        return content
    return "\n".join(item.get("text", "") for item in content if item.get("type") == "text")


def _proof_cancellation(msg, row):
    """Pi 1.12 emits an empty assistant event when the turn-end hook stops the loop."""
    if msg.get("stopReason") != "aborted" or msg.get("providerThinkingLevel") is not None:
        return False
    usage = msg.get("usage", {})
    if usage.get("totalTokens") != 0 or any(
        usage.get(k, 0) for k in ("input", "cacheRead", "cacheWrite", "output", "reasoning")
    ):
        return False
    return row.get("finish") == "toolUse" and any(
        c["tool"] == "mcp__emend__prove" and c.get("error") is False
        and (c["result"] == "VERIFIED" or c["result"].startswith("Rejected. 0 attempts left."))
        for c in row["calls"]
    )


def run_agent(args: list[str], *, timeout: float, cwd: Path | None = None,
              max_calls: int | None = None, max_output: int | None = None) -> dict:
    """Collect public tool interactions and usage. Discard reasoning and raw events.

    Budgets are checked at response boundaries. The last response may cross the
    output cap. An interrupted episode keeps its last completed tool results.
    """
    started = time.monotonic()
    calls = {}
    row: dict = dict(status="error", text="", session="", input=0, cache_read=0, cache_write=0,
                     output=0, reasoning=0, total_tokens=0, reported_turns=0, provider_levels={},
                     turns=0, calls=[], estimated_usd=0.0)
    stop = ""
    with tempfile.TemporaryFile() as errors, subprocess.Popen(
        args, stdout=subprocess.PIPE, stderr=errors, cwd=cwd, start_new_session=True,
    ) as proc:
        stopped = threading.Lock()

        def halt(reason):
            nonlocal stop
            with stopped:
                if stop:
                    return
                # Events already in the stdout pipe still count after Pi exits.
                stop = reason
            if proc.poll() is not None:
                return
            try:
                # Give the launcher time to clean up private mounts.
                os.killpg(proc.pid, signal.SIGINT)
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        timer = threading.Timer(timeout, halt, args=("timeout",))
        timer.start()
        settled = False
        cancelled = False
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                if stop:
                    break
                event = json.loads(line)
                kind = event.get("type")
                if kind == "session":
                    row["session"] = event["id"]
                elif kind == "message_end" and event["message"].get("role") == "assistant":
                    msg = event["message"]
                    usage = msg.get("usage", {})
                    model = msg.get("model")
                    if model and row.setdefault("model", model) != model:
                        row["error"] = "Pi changed models during the session"
                        halt("error")
                        break
                    if not calls and not cancelled and _proof_cancellation(msg, row):
                        cancelled = True
                        continue
                    # A turn-end extension can continue a voluntary stop. Meter
                    # the prefix once we actually see a further provider turn.
                    if row.get("finish") == "stop":
                        row.setdefault("continuations", []).append(dict(
                            turns=row["turns"], calls=len(row["calls"]), total_tokens=row["total_tokens"]))
                    row["turns"] += 1
                    row["text"] = _visible(msg.get("content", []))
                    row["finish"] = msg.get("stopReason")
                    if msg.get("errorMessage"):
                        row["error"] = msg["errorMessage"][:500]
                    row["input"] += usage.get("input", 0)
                    row["output"] += usage.get("output", 0)
                    row["cache_read"] += usage.get("cacheRead", 0)
                    row["cache_write"] += usage.get("cacheWrite", 0)
                    # Reasoning is already included in output. Count cache hits
                    # even though the provider may bill them at a lower price.
                    row["reasoning"] += usage.get("reasoning", 0)
                    if usage.get("totalTokens") is not None:
                        row["total_tokens"] += usage["totalTokens"]
                        row["reported_turns"] += 1
                    else:
                        row["total_tokens"] += sum(
                            usage.get(key, 0) for key in ("input", "output", "cacheRead", "cacheWrite")
                        )
                    if level := msg.get("providerThinkingLevel"):
                        levels = row["provider_levels"]
                        levels[level] = levels.get(level, 0) + 1
                    row["estimated_usd"] += usage.get("cost", {}).get("total", 0)
                    if row["finish"] == "length" or (max_output and row["output"] > max_output):
                        halt("output_limit")
                        break
                elif kind == "tool_execution_start":
                    if max_calls and len(row["calls"]) >= max_calls:
                        halt("call_limit")
                        break
                    call = {"tool": event["toolName"], "args": event["args"]}
                    calls[event["toolCallId"]] = call
                    row["calls"].append(call)
                elif kind == "tool_execution_end":
                    call = calls.pop(event["toolCallId"])
                    call["error"] = event.get("isError", False)
                    call["result"] = _visible(event["result"].get("content", []))
                    call["ms"] = event.get("durationMs")
                elif kind == "agent_settled":
                    settled = not event["aborted"] and not cancelled
                    # Pi can keep its MCP event loop alive after the final event.
                    try:
                        proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        halt("settled")
                    if event["aborted"] and cancelled and row["finish"] == "toolUse":
                        errors.seek(0)
                        counts = [s.strip() for s in errors if s.startswith(b"EMEND_PROOF_REQUESTS=")]
                        expected = f"EMEND_PROOF_REQUESTS={row['turns']}".encode()
                        if counts == [expected] and row["turns"] == row["reported_turns"]:
                            row.update(proof_stop_requests=row["turns"], finish="proof")
                            settled = True
                        else:
                            row["error"] = "Could not confirm provider usage at proof termination"
                    break
            code = proc.wait()
            errors.seek(0)
            menus = [json.loads(s.split(b"=", 1)[1]) for s in errors if s.startswith(b"EMEND_PI_TOOLS=")]
            if len(menus) == 1:
                row["tools"] = menus[0]
            if stop and stop != "settled":
                row["status"] = stop
            elif (settled and not calls and (not code or stop == "settled") and row["session"]
                  and (row.get("finish") == "stop" or row.get("proof_stop_requests"))):
                row["status"] = "ok"
            else:
                errors.seek(0)
                row.setdefault("error", errors.read().decode(errors="replace")[-750:] or
                               f"Pi exited {code} without a completed response")
        except (KeyError, ValueError, TypeError) as exc:
            row["error"] = f"Invalid Pi event ({exc})"
        finally:
            timer.cancel()
            halt("aborted")
    row["seconds"] = round(time.monotonic() - started, 3)
    return row


def check_model(row, expected):
    """A completed session must identify the requested model."""
    if row["status"] == "ok" and row.get("model") != expected:
        row.update(status="error", error=f"Expected model {expected}, received {row.get('model')!r}")


def _file_session(args, flags, folder):
    from emend.pi_sandbox import compiler_box
    from emend.pi_workspace import check_menu, project_server, workspace

    server = project_server(compiler_box(folder, writable=True))
    native = compiler_box(folder, writable=True, emend=False)
    with workspace(native, server, condition="refactor",
                   max_calls=args.max_calls, max_output=args.max_output) as prefix:
        row = run_agent([*prefix, *flags], timeout=args.timeout,
                        max_calls=args.max_calls, max_output=args.max_output)
    if row["status"] == "ok":
        check_menu(row, "refactor")
    return row


def edit_file(args, task, prompt):
    """Stage a single-file edit. A normal session and a parseable result permit publication."""
    from emend.edit_session import _generate_diff, encode_like, normalize_newlines, publish_verified_source
    from emend.file_context import syntax_issue, with_source
    from emend.language_registry import is_source_file
    from emend.pi_sandbox import read_staged

    project = args.project.resolve(strict=True)
    path = (project / args.file).resolve(strict=True)
    relative = path.relative_to(project)
    if path.name != args.file.name or not path.is_file() or not is_source_file(path):
        raise ValueError("Choose a supported source file in the project")
    original = path.read_bytes()
    system = (prompt or FILE_PROMPT) + (
        "\nEdit the temporary copy with the tools. Checks cover syntax only. Do not claim tests ran.")
    if prompt is None and len(original) <= 4096:
        task = with_source(task, Path(path.name), normalize_newlines(original.decode()), assist=False)
    else:
        task = f"{path.name}\n{task}"
    flags = agent_args(args.model, args.thinking, system, task)
    with tempfile.TemporaryDirectory(prefix="emend-edit-") as folder:
        staged = Path(folder) / path.name
        staged.write_bytes(original)
        result = _file_session(args, flags, Path(folder))
        result["applied"] = False
        check_model(result, args.model)
        if result["status"] != "ok":
            return result
        text = normalize_newlines(read_staged(staged, original).decode())
    edited = encode_like(original, text)
    issue = syntax_issue(relative, text)
    result.update(syntax_ok=issue is None, diff=_generate_diff(str(relative), original.decode(), text))
    if issue:
        result.update(status="error", error=f"Syntax error in the staged source near {issue}.")
    elif args.apply and original != edited:
        publish_verified_source(path, original, edited)
        result["applied"] = True
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", help="Task description, or - for stdin")
    parser.add_argument("--project", type=Path, default=Path.cwd())
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--thinking", default="low", choices=["off", "minimal", "low", "medium", "high"])
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--system-prompt")
    group.add_argument("--system-file", type=Path)
    scope = parser.add_mutually_exclusive_group()
    parser.add_argument("--profile", help="Project MCP profile (default agent). Use core for standard schemas.")
    scope.add_argument("--tools", help="Comma-separated project tools from one profile, e.g. search,rewrite")
    scope.add_argument("--proof", metavar="SELECTOR", help="Focus on file.lean::theorem[proof]")
    scope.add_argument("--file", type=Path, help="Stage a syntax-checked edit to one supported source file")
    parser.add_argument("--attempts", type=int, default=16, help="Proof submissions in --proof mode")
    parser.add_argument("--apply", action="store_true", help="Allow project edits or publish a verified proof")
    parser.add_argument("--timeout", type=int, default=900, help="Pi wall-clock limit in seconds")
    parser.add_argument("--max-calls", type=int, default=40, help="Pi tool call limit")
    parser.add_argument("--max-output", type=int, default=12000, help="Output tokens, checked per message")
    parser.add_argument("--json", action="store_true", help="Include tool calls, timing and usage")
    args = parser.parse_args()
    if importlib.util.find_spec("mcp") is None:
        parser.error("Install emend[mcp] or run make test-mcp and use .venv-mcp/bin/emend-pi")
    from emend.mcp.dispatch import select_profile
    tools = [name.strip() for name in args.tools.split(",")] if args.tools is not None else None
    if min(args.timeout, args.max_calls, args.max_output, args.attempts) <= 0:
        parser.error("Session limits must be positive")
    if args.profile is not None and (args.proof is not None or args.file is not None):
        parser.error("--file and --proof have their own tools. Omit --profile.")
    try:
        prompt = args.system_file.read_text() if args.system_file else args.system_prompt
        task = sys.stdin.read() if args.task == "-" else args.task
        if args.proof is not None:
            from emend.pi_lean import solve
            result = solve(args, task, prompt)
        elif args.file:
            result = edit_file(args, task, prompt)
        else:
            profile = select_profile(args.profile, tools, default="agent")
            default = DEFAULT_PROMPT if profile == "agent" and tools is None else CUSTOM_TOOLS_PROMPT
            system = (prompt or default) + (
                "\nUse apply=true to save emend refactorings. Native edits save directly." if args.apply else
                "\nThe project is read-only. Use dry runs only.")
            flags = agent_args(args.model, args.thinking, system, task)
            from emend.pi_workspace import check_tools
            cmd = command(args.project, tools, flags, apply=args.apply, profile=profile,
                          max_calls=args.max_calls, max_output=args.max_output)
            result = run_agent(cmd, timeout=args.timeout, cwd=args.project,
                               max_calls=args.max_calls, max_output=args.max_output)
            check_model(result, args.model)
            if result["status"] == "ok":
                check_tools(result, project_menu(profile, tools))
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    elif result["status"] == "ok":
        print(result.get("proof") or result.get("diff") or result["text"])
        if result.get("applied"):
            print("Applied verified proof." if args.proof else "Applied edit (syntax checked).", file=sys.stderr)
    else:
        print(result.get("error") or result["status"], file=sys.stderr)
    return int(result["status"] != "ok")


if __name__ == "__main__":
    sys.exit(main())
