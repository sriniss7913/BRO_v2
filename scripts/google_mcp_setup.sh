#!/usr/bin/env bash
# One-time OAuth setup for the Google Workspace MCP server (@foreverworks/mcp-google).
# Needs a browser + a Google Cloud OAuth client (Desktop app) - Google does not allow
# a program to create that client, so this must be run by Srini in a terminal.
set -euo pipefail
export PATH="/home/tony/.npm-global/bin:$PATH"
echo "== Google MCP setup =="
echo "State dir: /home/tony/.local/state/mcps/google"
echo "Toolsets configured in mcp_servers.json: gmail,calendar,drive"
echo
exec /home/tony/.npm-global/bin/mcp-google setup
