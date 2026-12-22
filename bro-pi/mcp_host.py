"""Lightweight Claude/AGY-compatible stdio MCP host for B.R.O. Pi Hub.

Reads `/home/tony/bro-pi/mcp_servers.json` using the standard `mcpServers` schema:
{
  "mcpServers": {
    "github": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-github"],
      "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": "..."},
      "enabled": true
    }
  }
}
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "mcp_servers.json"


def _load_config(config_path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    if not config_path.exists():
        config_path.write_text(json.dumps({"mcpServers": {}}, indent=2) + "\n", encoding="utf-8")
        return {"mcpServers": {}}
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("mcpServers"), dict):
            return data
    except Exception:
        pass
    return {"mcpServers": {}}


def _save_config(data: dict[str, Any], config_path: Path = DEFAULT_CONFIG_PATH) -> None:
    config_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def list_servers(config_path: Path = DEFAULT_CONFIG_PATH) -> list[dict[str, Any]]:
    """Return configured MCP servers from mcp_servers.json."""
    servers = _load_config(config_path).get("mcpServers", {})
    out: list[dict[str, Any]] = []
    for name, cfg in servers.items():
        if not isinstance(cfg, dict):
            continue
        out.append({
            "name": name,
            "command": str(cfg.get("command") or ""),
            "args": list(cfg.get("args") or []),
            "enabled": bool(cfg.get("enabled", True)),
        })
    return out


def register_server(
    name: str,
    command: str,
    args: list[str] | None = None,
    env: dict[str, str] | None = None,
    enabled: bool = True,
    config_path: Path = DEFAULT_CONFIG_PATH,
) -> dict[str, Any]:
    """Add or update an MCP server entry in mcp_servers.json."""
    clean_name = name.strip()
    clean_cmd = command.strip()
    if not clean_name or not clean_cmd:
        return {"ok": False, "error": "name and command are required"}
    data = _load_config(config_path)
    entry: dict[str, Any] = {
        "command": clean_cmd,
        "args": [str(a) for a in (args or [])],
        "enabled": bool(enabled),
    }
    if env:
        entry["env"] = {str(k): str(v) for k, v in env.items()}
    data.setdefault("mcpServers", {})[clean_name] = entry
    _save_config(data, config_path)
    return {"ok": True, "server": clean_name, "config_path": str(config_path), "entry": entry}


def _stdio_rpc(server_cfg: dict[str, Any], method: str, params: dict[str, Any] | None = None, timeout: int = 45) -> dict[str, Any]:
    """Spawn a stdio MCP server on-demand, perform initialize handshake, run one RPC, and close."""
    cmd = str(server_cfg.get("command") or "").strip()
    args = [str(a) for a in (server_cfg.get("args") or [])]
    if not cmd:
        return {"ok": False, "error": "Server command is empty"}
    env = os.environ.copy()
    for k, v in (server_cfg.get("env") or {}).items():
        env[str(k)] = str(v)

    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            [cmd, *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert proc.stdin is not None and proc.stdout is not None

        def _send(obj: dict[str, Any]) -> None:
            proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
            proc.stdin.flush()

        def _read_for_id(target_id: int) -> dict[str, Any]:
            import select
            import time as _t
            deadline = _t.monotonic() + timeout
            while _t.monotonic() < deadline:
                if os.name != "nt":
                    rem = max(0.1, deadline - _t.monotonic())
                    ready, _, _ = select.select([proc.stdout], [], [], rem)
                    if not ready:
                        break
                line = proc.stdout.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                if msg.get("id") == target_id:
                    return msg
            err_tail = ""
            try:
                if proc.poll() is not None and proc.stderr:
                    err_tail = proc.stderr.read()[-400:]
            except Exception:
                pass
            return {"error": {"message": f"MCP timeout/EOF waiting for id={target_id}. {err_tail}".strip()}}

        _send({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "bro-pi", "version": "1.0.0"},
            },
        })
        init_resp = _read_for_id(1)
        if "error" in init_resp:
            return {"ok": False, "error": init_resp["error"]}

        _send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        _send({"jsonrpc": "2.0", "id": 2, "method": method, "params": params or {}})
        resp = _read_for_id(2)
        if "error" in resp:
            return {"ok": False, "error": resp["error"]}
        return {"ok": True, "result": resp.get("result")}
    except FileNotFoundError:
        return {"ok": False, "error": f"Executable not found: {cmd}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


def list_tools(server_name: str, config_path: Path = DEFAULT_CONFIG_PATH, timeout: int = 30) -> dict[str, Any]:
    """List tools exposed by a configured MCP server."""
    servers = _load_config(config_path).get("mcpServers", {})
    cfg = servers.get(server_name)
    if not isinstance(cfg, dict):
        return {"ok": False, "error": f"Unknown MCP server: {server_name}", "available": list(servers.keys())}
    if not bool(cfg.get("enabled", True)):
        return {"ok": False, "error": f"MCP server '{server_name}' is disabled"}
    res = _stdio_rpc(cfg, "tools/list", {}, timeout=timeout)
    if not res.get("ok"):
        return res
    raw_tools = (res.get("result") or {}).get("tools") or []
    compact = [
        {
            "name": t.get("name"),
            "description": str(t.get("description") or "")[:240],
            "inputSchema": t.get("inputSchema") or {},
        }
        for t in raw_tools
        if isinstance(t, dict)
    ]
    return {"ok": True, "server": server_name, "tools": compact}


def call_tool(
    server_name: str,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    config_path: Path = DEFAULT_CONFIG_PATH,
    timeout: int = 60,
) -> dict[str, Any]:
    """Invoke a tool on a configured stdio MCP server."""
    servers = _load_config(config_path).get("mcpServers", {})
    cfg = servers.get(server_name)
    if not isinstance(cfg, dict):
        return {"ok": False, "error": f"Unknown MCP server: {server_name}", "available": list(servers.keys())}
    if not bool(cfg.get("enabled", True)):
        return {"ok": False, "error": f"MCP server '{server_name}' is disabled"}
    res = _stdio_rpc(cfg, "tools/call", {"name": tool_name, "arguments": arguments or {}}, timeout=timeout)
    if not res.get("ok"):
        return res
    return {"ok": True, "server": server_name, "tool": tool_name, "result": res.get("result")}
