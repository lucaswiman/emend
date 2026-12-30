"""MCPServer app instance and server lifecycle helpers."""

from __future__ import annotations

import json
from typing import Annotated, Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field, StrictInt

PageOffset = Annotated[StrictInt, Field(ge=0)]


def source_files(paths, *, language=None, strict=True):
    """Resolve supported paths consistently across project actions."""
    from emend.cli_base import resolve_file_scopes
    from emend.language_registry import is_source_file

    files, _ = resolve_file_scopes(paths or ["."], language=language)
    if strict and (not files or any(not f.is_file() or not is_source_file(f) for f in files)):
        raise ToolError("Choose an existing source file or a scope containing supported source files.")
    return files


class EmendServer(MCPServer):
    def action(self, *, read_only: bool = False):
        """Register a text-only action with a closed argument schema."""
        def register(fn):
            self.add_tool(fn, structured_output=False, annotations=ToolAnnotations(readOnlyHint=read_only))
            tool = self._tool_manager.get_tool(fn.__name__)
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

    if "anyOf" in compressed:
        entries = compressed["anyOf"]
        if isinstance(entries, list) and len(entries) == 2:
            null_entries = [e for e in entries if isinstance(e, dict) and e.get("type") == "null"]
            real_entries = [e for e in entries if isinstance(e, dict) and e.get("type") != "null"]
            if len(null_entries) == 1 and len(real_entries) == 1:
                real = real_entries[0]
                real_type = real.get("type")
                if real_type in ("string", "integer", "boolean", "number", "array"):
                    del compressed["anyOf"]
                    compressed["type"] = real_type
                    if real_type == "array" and "items" in real:
                        compressed["items"] = real["items"]
                    compressed.setdefault("default", None)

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


def _restore_all_tools() -> None:
    configure_profile("full")


def _resolve_profile_tools(
    profile: str | None = None,
    tools: list[str] | None = None,
) -> dict[str, Any]:
    if profile is None:
        profile = "core"
    if profile != "full" and profile not in PROFILES:
        valid = ", ".join(sorted(PROFILES.keys()) + ["full"])
        raise ValueError(f"Unknown profile {profile!r}. Available: {valid}")
    registry = _AGENT_TOOLS if profile == "agent" else _ALL_TOOLS
    keep = set(tools) if tools is not None else PROFILES.get(profile, set(registry))
    if not keep or not keep <= registry.keys():
        invalid = ", ".join(sorted(keep - registry.keys())) or "(empty)"
        raise ValueError(f"Unknown MCP tool selection {invalid}. Available: {', '.join(registry)}")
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
            "inputSchema": _compress_schema(t.parameters),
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
