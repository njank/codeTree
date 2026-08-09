"""Version-tolerant access to registered FastMCP tools, for tests.

FastMCP majors move internals around (2.x -> 3.x changed the component
registry; 4.x rewrites the engine on MCP SDK v2). Tests therefore reach
tools through the public API first and only fall back to known private
layouts, so an SDK upgrade localizes breakage to this file.

Usage:
    from tests.mcp_compat import tool_fn, tool_fns

    fn = tool_fn(mcp, "get_file_skeleton")   # one tool's plain function
    tools = tool_fns(mcp)                     # {name: function} for all
"""

import asyncio
import inspect


def _run(value):
    """Await if needed — tolerates the API flipping between sync/async."""
    if inspect.iscoroutine(value):
        return asyncio.run(value)
    return value


def _fn_of(tool):
    """The plain Python function behind a FastMCP tool object."""
    return getattr(tool, "fn", None)


def _components(mcp):
    """fastmcp 3.x private registry: {'tool:<name>@': FunctionTool, ...}."""
    provider = getattr(mcp, "local_provider", None)
    return getattr(provider, "_components", None) or {}


def tool_fn(mcp, name):
    """Return the plain Python function behind the registered tool `name`."""
    # 1) public API (fastmcp >= 3: `async def get_tool(name) -> Tool | None`)
    try:
        fn = _fn_of(_run(mcp.get_tool(name)))
        if fn is not None:
            return fn
    except Exception:
        pass

    # 2) fastmcp 3.x private component registry
    components = _components(mcp)
    tool = components.get(f"tool:{name}@")
    if tool is None:
        for key, value in components.items():
            if key.startswith(f"tool:{name}@"):
                tool = value
                break
    fn = _fn_of(tool)
    if fn is None:
        raise KeyError(
            f"Tool {name!r} not registered. Component keys: {list(components)}"
        )
    return fn


def tool_fns(mcp):
    """All registered tools as ``{name: plain function}``."""
    # 1) public bulk API, where one exists (name changed across versions)
    for attr in ("get_tools", "list_tools"):
        method = getattr(mcp, attr, None)
        if method is None:
            continue
        try:
            tools = _run(method())
        except Exception:
            continue
        if isinstance(tools, dict):
            fns = {n: _fn_of(t) for n, t in tools.items()}
        else:  # list of tool objects
            fns = {getattr(t, "name", None): _fn_of(t) for t in (tools or [])}
        fns = {n: f for n, f in fns.items() if n and f is not None}
        if fns:
            return fns

    # 2) fastmcp 3.x private component registry
    fns = {
        key.split("@")[0].replace("tool:", ""): _fn_of(value)
        for key, value in _components(mcp).items()
        if key.startswith("tool:")
    }
    fns = {n: f for n, f in fns.items() if f is not None}
    if fns:
        return fns

    # 3) last resort: enumerate names over the real protocol, then resolve
    #    each through tool_fn (public per-name API). Heaviest but relies
    #    only on documented surfaces.
    from fastmcp import Client

    async def _names():
        async with Client(mcp) as client:
            return [t.name for t in await client.list_tools()]

    return {n: tool_fn(mcp, n) for n in asyncio.run(_names())}
