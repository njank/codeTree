"""Exercise the MCP 2026-07-28 (modern, sessionless) era against codetree.

Claude Code / Claude Desktop still speak the 2025-11-25 handshake era, so
this uses the FastMCP 4 in-process Client — which negotiates the modern era
by default — to prove the server serves 2026-07-28 today.

Run (WSL):
    ~/.venvs/codetree/bin/python scripts/probe_modern_era.py [repo-root]

How to read the result:
- If the stderr probe line "[codetree] client initialize: ..." does NOT
  appear, the connection skipped the handshake entirely -> modern era.
- If it DOES appear, the client fell back to the 2025 era (legacy mode).
- Tool output proves the server answers either way (dual-era serving).
"""

import asyncio
import sys

from fastmcp import Client

from codetree.server import create_server


def _protocol_of(client) -> str:
    """Best-effort: the negotiated protocol version, across SDK spellings."""
    for holder in (client, getattr(client, "session", None)):
        for attr in ("protocol_version", "protocolVersion"):
            value = getattr(holder, attr, None)
            if value:
                return str(value)
    return "unknown (see probe line: absent = modern era)"


async def main() -> None:
    root = sys.argv[1] if len(sys.argv) > 1 else "/mnt/c/git/cust-db"
    print(f"building server for {root} (blocking index build)...")
    mcp = create_server(root, include=["src"], exclude=["*.sql"])

    async with Client(mcp) as client:
        print(f"connected; negotiated protocol: {_protocol_of(client)}")
        tools = await client.list_tools()
        print(f"tools/list -> {len(tools)} tools")
        result = await client.call_tool("index_status", {})
        print(f"index_status -> {result}")


if __name__ == "__main__":
    asyncio.run(main())
