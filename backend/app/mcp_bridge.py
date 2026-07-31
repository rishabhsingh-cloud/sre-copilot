"""Bridge external MCP servers into the synchronous agent loop.

We support two upstreams, both READ-ONLY and both surfaced to the agent as
namespaced, client-executed tools:

  - CloudWatch MCP  (cw_)  — LOCAL stdio subprocess, awslabs.cloudwatch-mcp-server,
                             uses our mcp_aws_readonly identity.
  - New Relic MCP   (nr_)  — REMOTE streamable-HTTP (https://mcp.newrelic.com/mcp/),
                             authenticated with a User API key via the `Api-Key`
                             header. Enabled only when NEWRELIC_API_KEY is set.

The MCP Python SDK is async and (for CloudWatch) the server is a subprocess; our
agent loop and FastAPI endpoints are synchronous. So we run ONE asyncio event loop
on a background thread, connect every enabled upstream on it once, and expose:

    tool_specs()      -> Anthropic tool schemas for every upstream's tools
    handles(name)     -> True if a tool name belongs to one of our upstreams
    call(name, args)  -> run the tool on the right upstream, return its text

Any upstream that fails to start degrades silently (its tools just don't appear);
the agent keeps working with whatever is available. A read-only guard refuses any
tool whose name looks mutating, as defence in depth.
"""
from __future__ import annotations

import os
import shutil
import threading
from typing import Any

_MUTATING = ("put", "create", "delete", "update", "reboot", "terminate",
             "modify", "attach", "detach", "start_instances", "stop_instances",
             "remove", "write", "set_", "add_", "mutation")
_CALL_TIMEOUT = 90  # Logs Insights / NRQL queries can be slow


class _Upstream:
    """One MCP server (stdio or http) and the tools it exposes."""

    def __init__(self, name: str, prefix: str, kind: str, tag: str, **cfg: Any) -> None:
        self.name, self.prefix, self.kind, self.tag, self.cfg = name, prefix, kind, tag, cfg
        self.session = None
        self.tools: list[dict] = []
        self.ok = False

    async def connect(self, stack) -> None:
        from mcp import ClientSession

        if self.kind == "stdio":
            from mcp import StdioServerParameters
            from mcp.client.stdio import stdio_client
            env = dict(os.environ)
            env["FASTMCP_LOG_LEVEL"] = "ERROR"
            env.setdefault("AWS_REGION", "ap-south-1")
            conn = await stack.enter_async_context(
                stdio_client(StdioServerParameters(command=self.cfg["command"], args=[], env=env)))
        else:  # http (streamable)
            from mcp.client.streamable_http import streamablehttp_client
            conn = await stack.enter_async_context(
                streamablehttp_client(self.cfg["url"], headers=self.cfg.get("headers")))
        read, write = conn[0], conn[1]

        self.session = await stack.enter_async_context(ClientSession(read, write))
        await self.session.initialize()

        specs: list[dict] = []
        for t in (await self.session.list_tools()).tools:
            if any(m in t.name.lower() for m in _MUTATING):
                continue  # read-only guard
            specs.append({
                "name": self.prefix + t.name,
                "description": (self.tag + " " + (t.description or t.name)).strip(),
                "input_schema": t.inputSchema or {"type": "object", "properties": {}},
            })
        self.tools = specs
        self.ok = True


def _configure() -> list[_Upstream]:
    ups: list[_Upstream] = []
    # CloudWatch (local stdio) — on by default
    if os.getenv("ENABLE_CLOUDWATCH_MCP", "1") != "0":
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # backend/
        cmd = os.path.join(here, ".venv", "bin", "awslabs.cloudwatch-mcp-server")
        cmd = cmd if os.path.exists(cmd) else shutil.which("awslabs.cloudwatch-mcp-server")
        if cmd:
            ups.append(_Upstream("cloudwatch", "cw_", "stdio", "[CloudWatch MCP]", command=cmd))
    # New Relic (remote http) — only when a key is present and not explicitly disabled
    nr_key = os.getenv("NEWRELIC_API_KEY", "").strip()
    if nr_key and os.getenv("ENABLE_NEWRELIC_MCP", "1") != "0":
        url = os.getenv("NEWRELIC_MCP_URL", "https://mcp.newrelic.com/mcp/")
        ups.append(_Upstream("newrelic", "nr_", "http", "[New Relic MCP]",
                             url=url, headers={"Api-Key": nr_key}))
    return ups


class _Bridge:
    def __init__(self) -> None:
        self._loop = None
        self._stack = None
        self._ups: list[_Upstream] = []
        self._lock = threading.Lock()
        self._started = False

    def _ensure_started(self) -> None:
        if self._started:
            return
        with self._lock:
            if self._started:
                return
            self._started = True
            self._ups = _configure()
            if not self._ups:
                return
            import asyncio
            self._loop = asyncio.new_event_loop()
            threading.Thread(target=self._loop.run_forever, daemon=True).start()
            try:
                asyncio.run_coroutine_threadsafe(self._connect_all(), self._loop).result(timeout=75)
            except Exception:
                pass  # partial/failed connects already handled per-upstream

    async def _connect_all(self) -> None:
        from contextlib import AsyncExitStack
        self._stack = AsyncExitStack()
        for up in self._ups:
            try:
                await up.connect(self._stack)
            except Exception:
                up.ok = False  # this upstream degrades; others continue

    # ---- public sync API ----------------------------------------------
    def tool_specs(self) -> list[dict]:
        self._ensure_started()
        out: list[dict] = []
        for up in self._ups:
            if up.ok:
                out += up.tools
        return out

    def handles(self, tool_name: str) -> bool:
        return any(up.ok and tool_name.startswith(up.prefix) for up in self._ups)

    def call(self, tool_name: str, args: dict[str, Any]) -> Any:
        up = next((u for u in self._ups if u.ok and tool_name.startswith(u.prefix)), None)
        if up is None or not self._loop:
            return {"error": f"no MCP upstream for {tool_name}"}
        real = tool_name[len(up.prefix):]
        if any(m in real.lower() for m in _MUTATING):
            return {"error": f"refused mutating tool {real}"}
        try:
            import asyncio
            with self._lock:
                fut = asyncio.run_coroutine_threadsafe(
                    up.session.call_tool(real, args or {}), self._loop)
                res = fut.result(timeout=_CALL_TIMEOUT)
            text = "".join(getattr(b, "text", "") for b in (res.content or []))
            return {"result": text} if text else {"result": "(no content)"}
        except Exception as e:
            return {"error": str(e)}


bridge = _Bridge()
