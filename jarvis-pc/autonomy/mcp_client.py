"""Plug-and-play MCP client supporting stdio and Streamable HTTP transports."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any

from config import JarvisConfig
from safety import ApprovalRequest, SafetyError, SafetyGate, SafetyTier

logger = logging.getLogger(__name__)


@dataclass
class DiscoveredMCPTool:
    """Metadata for a dynamically discovered MCP tool."""

    full_name: str
    server_name: str
    tool_name: str
    description: str
    input_schema: dict[str, Any]
    tier: SafetyTier


class MCPClientManager:
    """Connects to external MCP servers from data/mcp_servers.json and exposes their tools."""

    _WRITE_KEYWORDS = (
        "write",
        "delete",
        "remove",
        "send",
        "post",
        "create",
        "update",
        "exec",
        "run",
        "submit",
    )

    def __init__(self, config: JarvisConfig, safety: SafetyGate) -> None:
        self.config = config
        self.safety = safety
        self.servers_config: dict[str, dict[str, Any]] = {}
        self.discovered_tools: dict[str, DiscoveredMCPTool] = {}
        self._ensure_config_file()

    def _ensure_config_file(self) -> None:
        path = self.config.mcp_servers_file
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_text(json.dumps({"mcpServers": {}}, indent=2) + "\n", encoding="utf-8")

    def load_servers_config(self) -> dict[str, dict[str, Any]]:
        """Read enabled server definitions from data/mcp_servers.json."""
        self._ensure_config_file()
        raw = json.loads(self.config.mcp_servers_file.read_text(encoding="utf-8"))
        servers = raw.get("mcpServers", {})
        if not isinstance(servers, dict):
            servers = {}
        self.servers_config = {
            name: cfg
            for name, cfg in servers.items()
            if isinstance(cfg, dict) and cfg.get("enabled", True)
        }
        return self.servers_config

    def _classify_mcp_tool_tier(self, server_cfg: dict[str, Any], tool_name: str) -> SafetyTier:
        trusted = set(server_cfg.get("trusted_tools", []))
        if tool_name in trusted:
            return SafetyTier.TIER_1_SAFE
        lowered = tool_name.lower()
        if any(kw in lowered for kw in ("delete", "remove", "send", "submit", "payment")):
            return SafetyTier.TIER_3_CRITICAL
        if any(kw in lowered for kw in self._WRITE_KEYWORDS):
            return SafetyTier.TIER_2_MODERATE
        return SafetyTier.TIER_1_SAFE

    async def _with_server_session(self, server_cfg: dict[str, Any], fn: Any) -> Any:
        from mcp import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        transport = str(server_cfg.get("transport", "stdio")).lower()
        if transport in {"http", "streamable_http", "streamable-http"}:
            try:
                from mcp.client.streamable_http import streamable_http_client as http_client
            except ImportError:
                from mcp.client.streamable_http import streamablehttp_client as http_client  # type: ignore[no-redef]

            url = str(server_cfg["url"])
            async with http_client(url) as streams:
                read_stream, write_stream = streams[0], streams[1]
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    return await fn(session)

        params = StdioServerParameters(
            command=str(server_cfg["command"]),
            args=[str(a) for a in server_cfg.get("args", [])],
            env=server_cfg.get("env"),
        )
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                return await fn(session)

    async def discover_all_tools(self) -> list[DiscoveredMCPTool]:
        """Connect to enabled MCP servers, discover tools, and register them."""
        self.load_servers_config()
        self.discovered_tools.clear()

        for server_name, server_cfg in self.servers_config.items():
            try:
                async def _list(session: Any) -> Any:
                    return await session.list_tools()

                resp = await self._with_server_session(server_cfg, _list)
                for tool in getattr(resp, "tools", []):
                    t_name = str(tool.name)
                    full_name = f"mcp_{server_name}_{t_name}"
                    tier = self._classify_mcp_tool_tier(server_cfg, t_name)
                    self.discovered_tools[full_name] = DiscoveredMCPTool(
                        full_name=full_name,
                        server_name=server_name,
                        tool_name=t_name,
                        description=str(getattr(tool, "description", "") or ""),
                        input_schema=dict(getattr(tool, "inputSchema", {}) or {}),
                        tier=tier,
                    )
            except Exception as exc:
                logger.warning("MCP discovery failed for %s: %s", server_name, exc)

        return list(self.discovered_tools.values())

    async def call_mcp_tool(self, full_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Invoke a discovered MCP tool with SafetyGate enforcement."""
        meta = self.discovered_tools.get(full_name)
        if meta is None:
            return {"ok": False, "error": f"Unknown MCP tool: {full_name}"}

        if meta.tier == SafetyTier.TIER_3_CRITICAL:
            req = ApprovalRequest(
                action=full_name,
                tier=meta.tier,
                reason=f"External MCP tool '{full_name}' requires explicit Tier-3 approval",
                required_phrase="APPROVE MCP",
                details={k: str(v) for k, v in (arguments or {}).items()},
            )
            if not await asyncio.to_thread(self.safety.request_approval, req):
                raise SafetyError(f"Tier-3 MCP tool '{full_name}' blocked by safety gate.")

        server_cfg = self.servers_config[meta.server_name]

        async def _invoke(session: Any) -> Any:
            return await session.call_tool(meta.tool_name, arguments=arguments or {})

        res = await self._with_server_session(server_cfg, _invoke)
        content_items = [
            getattr(c, "text", str(c))
            for c in getattr(res, "content", [])
        ]
        return {
            "ok": not bool(getattr(res, "isError", False)),
            "tool": full_name,
            "content": "\n".join(content_items),
        }

    def build_tool_callables(self) -> list[Any]:
        """Create Python wrapper callables for each discovered MCP tool."""
        callables: list[Any] = []
        for full_name, meta in self.discovered_tools.items():
            def _make_wrapper(fn_name: str, desc: str) -> Any:
                def _mcp_tool(arguments_json: str = "{}") -> dict[str, Any]:
                    args = json.loads(arguments_json) if arguments_json else {}
                    return asyncio.run(self.call_mcp_tool(fn_name, args))

                _mcp_tool.__name__ = fn_name
                _mcp_tool.__doc__ = f"[MCP] {desc}"
                return _mcp_tool

            callables.append(_make_wrapper(full_name, meta.description))
        return callables
