"""Model Context Protocol server exposing Meld Sandbox environments as agent tools.

    MELD_SANDBOX_URL=... MELD_SANDBOX_API_KEY=... meld-sandbox-mcp             # stdio
    meld-sandbox-mcp --transport streamable-http --port 8765                   # HTTP

Requires the `mcp` extra (`pip install "meldsandbox[mcp]"`). The server acts with the API key it is
given; scope that key to what the agent should be able to do.
"""
import argparse
import os
from typing import Optional

from .sdk import AsyncClient

MAX_OUTPUT = 64 * 1024


def _clip(text: str, limit: int = MAX_OUTPUT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [{len(text) - limit} more characters truncated]"


def _server_class():
    try:  # mcp 1.x
        from mcp.server.fastmcp import FastMCP
        return FastMCP
    except ImportError:  # mcp 2.x renamed FastMCP to MCPServer
        from mcp.server.mcpserver import MCPServer
        return MCPServer


def build(url: str, api_key: str, default_labels: Optional[dict] = None):
    mcp = _server_class()("meld-sandbox", instructions=(
        "Isolated Linux sandboxes (Firecracker MicroVMs in production). Create a sandbox, run commands "
        "and code in it, read and write files, and delete it when finished. Sandboxes are private to "
        "you; nothing runs on the user's machine."))
    client = AsyncClient(url, api_key)
    labels = {"created_by": "mcp"} | (default_labels or {})

    async def env(sandbox_id):
        return await client.get(sandbox_id)

    @mcp.tool()
    async def create_sandbox(cpu: int = 1, memory_gib: float = 1, disk_gib: float = 4, image: Optional[str] = None,
                             allow_domains: Optional[list[str]] = None, block_network: bool = False,
                             idle_timeout_seconds: int = 1800) -> dict:
        """Create and start a sandbox. `image` names a prebuilt image; `allow_domains` restricts egress
        to those DNS names (e.g. ["pypi.org", "*.pythonhosted.org"]); `block_network` removes networking."""
        e = await client.create(cpu=cpu, memory=memory_gib, disk=disk_gib, image=image, labels=labels,
                                network_allow_domains=allow_domains or [], network_block_all=block_network,
                                idle_timeout=idle_timeout_seconds)
        return {"sandbox_id": e.id, "state": e.state, "image": e.data.get("image")}

    @mcp.tool()
    async def list_sandboxes() -> list[dict]:
        """List sandboxes created through this server."""
        return [{"sandbox_id": e.id, "state": e.state, "name": e.data.get("name"), "created_at": e.data["created_at"]}
                for e in await client.environments(labels=labels)]

    @mcp.tool()
    async def run_command(sandbox_id: str, command: str, cwd: Optional[str] = None, timeout_seconds: float = 300) -> dict:
        """Run a shell command and wait for it. Returns exit code, stdout and stderr (truncated to 64 KiB each)."""
        r = await (await env(sandbox_id)).exec(command, cwd=cwd, timeout=timeout_seconds)
        return {"exit_code": r["exit_code"], "stdout": _clip(r["stdout"]), "stderr": _clip(r["stderr"]),
                "timed_out": r.get("timed_out", False)}

    @mcp.tool()
    async def run_code(sandbox_id: str, code: str, language: str = "python", timeout_seconds: float = 300) -> dict:
        """Run a code snippet (python, javascript, typescript or bash) and return its output."""
        r = await (await env(sandbox_id)).run_code(code, language, timeout=timeout_seconds)
        return {"exit_code": r["exit_code"], "stdout": _clip(r["stdout"]), "stderr": _clip(r["stderr"])}

    @mcp.tool()
    async def start_background_command(sandbox_id: str, command: str, cwd: Optional[str] = None) -> dict:
        """Start a long-running command (e.g. a server). Poll it with get_command_output."""
        return await (await env(sandbox_id)).start_command(command, cwd=cwd)

    @mcp.tool()
    async def get_command_output(sandbox_id: str, command_id: str, offset: int = 0) -> dict:
        """Status and output of a background command, starting at byte `offset`."""
        e = await env(sandbox_id)
        status = await e.command(command_id)
        output = await e.logs(command_id, offset)
        return {"status": status, "output": _clip(output), "next_offset": offset + len(output.encode())}

    @mcp.tool()
    async def write_file(sandbox_id: str, path: str, content: str) -> dict:
        """Write a UTF-8 text file (parent directories are created)."""
        return await (await env(sandbox_id)).write(path, content)

    @mcp.tool()
    async def read_file(sandbox_id: str, path: str) -> str:
        """Read a text file (truncated to 64 KiB)."""
        return _clip((await (await env(sandbox_id)).read(path)).decode(errors="replace"))

    @mcp.tool()
    async def list_files(sandbox_id: str, path: str = "/root") -> list:
        """List a directory."""
        return await (await env(sandbox_id)).ls(path)

    @mcp.tool()
    async def create_preview_link(sandbox_id: str, port: int, expires_in_seconds: int = 3600) -> dict:
        """Create a browser link to an HTTP server listening on `port` inside the sandbox."""
        p = await (await env(sandbox_id)).create_preview(port, expires_in=expires_in_seconds)
        return {"url": p["url"], "expires_at": p["expires_at"]}

    @mcp.tool()
    async def snapshot_sandbox(sandbox_id: str, name: str) -> dict:
        """Save the sandbox filesystem as a named snapshot that new sandboxes can start from."""
        return await (await env(sandbox_id)).snapshot(name)

    @mcp.tool()
    async def fork_sandbox(sandbox_id: str, count: int = 1) -> list[str]:
        """Copy the sandbox filesystem into `count` new independent sandboxes (processes are not copied)."""
        return [f.id for f in await (await env(sandbox_id)).fork(count, labels=labels)]

    @mcp.tool()
    async def delete_sandbox(sandbox_id: str) -> dict:
        """Delete a sandbox and its filesystem."""
        return await (await env(sandbox_id)).delete()

    return mcp


def main():
    ap = argparse.ArgumentParser(prog="meld-sandbox-mcp")
    ap.add_argument("--url", default=os.getenv("MELD_SANDBOX_URL", "http://127.0.0.1:3000"))
    ap.add_argument("--key", default=os.getenv("MELD_SANDBOX_API_KEY", "dev-key"))
    ap.add_argument("--transport", choices=["stdio", "streamable-http", "sse"], default="stdio")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--label", action="append", default=[], help="extra key=value label on created sandboxes")
    a = ap.parse_args()
    server = build(a.url, a.key, dict(x.split("=", 1) for x in a.label))
    if a.transport == "stdio":
        server.run(transport="stdio")
    elif hasattr(server.settings, "port"):  # mcp 1.x keeps the bind address in settings
        server.settings.host, server.settings.port = a.host, a.port
        server.run(transport=a.transport)
    else:
        server.run(transport=a.transport, host=a.host, port=a.port)


if __name__ == "__main__":
    main()
