"""MCPServer app instance and server lifecycle helpers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any

import anyio
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field, StrictInt

from emend.project_config import project_workspace

PageOffset = Annotated[StrictInt, Field(ge=0)]


def source_file(path: str) -> Path:
    from emend.language_registry import is_source_file

    file = Path(path)
    if not file.is_file() or not is_source_file(file):
        raise ToolError(f"Expected one existing supported source file, got {path!r}.")
    return file


def source_files(paths, *, language=None, strict=True):
    """Resolve supported paths consistently across project actions."""
    from emend.cli_base import resolve_files
    from emend.language_registry import is_source_file, matches_language

    if paths is None:
        paths = ["."]
    if not paths or any(not str(path).strip() for path in paths):
        raise ToolError("Empty scope. Give a source path or use '.' for the whole project.")

    # An unmatched glob must not disappear into a nonempty union of scopes.
    selected = {}
    for path in paths:
        files, _ = resolve_files(str(path), language=language)
        if strict and (not files or any(not f.is_file() or not is_source_file(f) for f in files)):
            raise ToolError(f"Expected an existing source file or scope containing source files: {path!r}.")
        for file in files:
            if language is not None and not matches_language(file, language):
                raise ToolError(f"{file} does not match language {language!r}.")
            selected.setdefault(file.resolve(), file)
    return [selected[key] for key in sorted(selected)]


class EmendServer(MCPServer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._action_lock = anyio.Lock()

    def action(self, *, read_only: bool = False, structured_output: bool = False):
        """Register an action with a closed argument schema."""
        def register(fn):
            tool = self._tool_manager.add_tool(
                fn, structured_output=structured_output, annotations=ToolAnnotations(read_only_hint=read_only)
            )
            tool.parameters = _compress_schema(tool.parameters)
            tool.parameters["additionalProperties"] = False
            return fn
        return register

    async def call_tool(self, name, arguments, context=None):
        # The SDK normally drops extra fields. In an agent action that could
        # silently turn a request with an unsupported filter into a broad edit.
        tool = self._tool_manager.get_tool(name)
        if tool and tool.parameters.get("additionalProperties") is False:
            extra = arguments.keys() - tool.parameters["properties"].keys()
            if extra:
                raise ToolError(f"Unsupported arguments for {name}: {', '.join(sorted(extra))}")
        # Clients can send several actions in one turn. The SDK runs sync
        # handlers on worker threads. Keep reads, edits, their checks and
        # proof budgets in request order within this workspace.
        async with self._action_lock:
            # Without a manifest, a nested selector otherwise drops all
            # consumers outside its own directory from references and rename.
            root = arguments.get("project") if arguments else None
            workspace = Path(root) if isinstance(root, str) and root else Path.cwd()
            with project_workspace(workspace):
                return await super().call_tool(name, arguments, context)


mcp_app = EmendServer(
    "emend",
    instructions="Use project-relative paths. Refactorings preview changes unless apply=true.",
)


def _compress_schema(obj: object) -> Any:
    """Recursively compress a JSON-Schema dict."""
    if isinstance(obj, list):
        return [_compress_schema(item) for item in obj]
    if not isinstance(obj, dict):
        return obj

    compressed: dict = {k: _compress_schema(v) for k, v in obj.items() if k != "title"}

    # One schema for live tools and --schema. Keep null legal wherever it
    # is the default, including for optional arrays and mapping objects.
    choices = compressed.get("anyOf")
    if isinstance(choices, list) and len(choices) == 2 and {"type": "null"} in choices:
        real = choices[1 - choices.index({"type": "null"})]
        if isinstance(real, dict) and isinstance(real.get("type"), str) and "enum" not in real:
            del compressed["anyOf"]
            compressed.update(real, type=[real["type"], "null"])
    return compressed


_CORE_TOOLS: set[str] = {
    "search",
    "transform",
    "references",
    "analyze",
    "check",
    "facts_query",
    "grammar_and_cookbook",
}

PROFILES: dict[str, set[str]] = {
    "core": set(_CORE_TOOLS),
    "refactor": set(_CORE_TOOLS),
    "expert": set(_CORE_TOOLS) | {"mappings"},
}

_ALL_TOOLS: dict[str, Any] = {}
_AGENT_TOOLS: dict[str, Any] = {}


def _snapshot_all_tools() -> None:
    """Capture all registered tools after all buckets have been imported."""
    from emend.mcp.agent import project_tools

    _ALL_TOOLS.clear()
    _ALL_TOOLS.update({t.name: t for t in mcp_app._tool_manager.list_tools()})
    _AGENT_TOOLS.clear()
    _AGENT_TOOLS.update({t.name: t for t in project_tools()})
    PROFILES["agent"] = set(_AGENT_TOOLS)
    PROFILES["full"] = set(_ALL_TOOLS)


def _restore_all_tools() -> None:
    configure_profile("full")


def select_profile(profile: str | None, tools: list[str] | None, *, default: str = "core") -> str:
    """Infer a vocabulary for a tool subset. Shared names follow the launcher's default."""
    requested = set(tools or ())
    if tools is not None and (not requested or "" in requested):
        raise ValueError("Empty MCP tool name. Give a comma-separated list of tool names.")
    if profile is None:
        for candidate in (default, *PROFILES):
            if requested <= PROFILES[candidate]:
                return candidate
        raise ValueError(f"No MCP profile contains all requested tools: {', '.join(sorted(requested))}")
    if profile not in PROFILES:
        raise ValueError(f"Unknown profile {profile!r}. Available: {', '.join(PROFILES)}")
    if invalid := requested - PROFILES[profile]:
        raise ValueError(f"Unknown tools for profile {profile!r}: {', '.join(sorted(invalid))}")
    return profile


def _resolve_profile_tools(profile: str | None, tools: list[str] | None) -> dict[str, Any]:
    profile = select_profile(profile, tools)
    registry = _AGENT_TOOLS if profile == "agent" else _ALL_TOOLS
    keep = set(tools) if tools is not None else PROFILES[profile]
    return {name: tool for name, tool in registry.items() if name in keep}


def dump_schema(
    profile: str | None = None,
    tools: list[str] | None = None,
) -> str:
    """Return the MCP tool schema as a JSON string."""
    selected = _resolve_profile_tools(profile=profile, tools=tools)
    result = [
        {
            "name": t.name,
            "description": t.description or "",
            "inputSchema": t.parameters,
        }
        for t in selected.values()
    ]
    return json.dumps({"tools": result}, indent=2)


def configure_profile(
    profile: str | None = None,
    tools: list[str] | None = None,
) -> None:
    """Prune the tool registry to match *profile* or an explicit *tools* list."""
    selected = _resolve_profile_tools(profile=profile, tools=tools)
    mcp_app._tool_manager._tools = selected


def run_server(
    transport: str = "stdio",
    port: int = 8000,
    profile: str | None = None,
    tools: list[str] | None = None,
) -> None:
    """Start the MCP server."""
    if transport not in ("stdio", "sse"):
        raise ValueError(f"Unknown transport: {transport!r}. Use 'stdio' or 'sse'.")

    configure_profile(profile=profile, tools=tools)

    if transport == "sse":
        mcp_app.run(transport="sse", port=port)
    else:
        mcp_app.run(transport="stdio")
