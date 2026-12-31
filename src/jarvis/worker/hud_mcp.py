# =============================================================================
# src/jarvis/worker/hud_mcp.py - the HUD, as tools for Claude Code
# =============================================================================
#
# A tiny MCP server over stdio (newline-delimited JSON-RPC), started by
# Claude Code for one hud.cc job. It holds four tools and nothing else;
# each is a POST to the Core's /plan-hud doors with this job's token:
#
#   guide   the HUD language and today's views     (call first)
#   peek    one view's numbers                      (summaries only)
#   show    put the scene on the HUD
#   save    keep a scene under a name
#
# Run as:  python -m jarvis.worker.hud_mcp
# with HUD_URL, HUD_JOB, HUD_TOKEN and (optionally) HUD_SHOWN in its env.
# Written by hand rather than with an MCP library: four tools do not
# justify another dependency.
# =============================================================================

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from typing import Any

PROTOCOL = "2025-06-18"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "guide",
        "description": "The HUD language and the views of the owner's records. Call first.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "peek",
        "description": ("One view's numbers, to decide what to show. "
                        'view: {"view": "<name>", ...params}.'),
        "inputSchema": {
            "type": "object",
            "properties": {"view": {"type": "object"},
                           "shape": {"type": "string", "enum": ["stat", "chart", "table"]}},
            "required": ["view"],
        },
    },
    {
        "name": "show",
        "description": "Show a scene on the HUD. If refused, fix what it says and retry.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "blocks": {"type": "array", "items": {"type": "object"}},
                "layout": {"type": "string", "enum": ["stack", "grid"]},
                "replace": {"type": "string"},
            },
            "required": ["title", "blocks"],
        },
    },
    {
        "name": "save",
        "description": "Keep a scene that was shown under a short name, to recall later.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "scene": {"type": "string"}},
            "required": ["name", "scene"],
        },
    },
]
_NAMES = {tool["name"] for tool in TOOLS}


def call_core(tool: str, args: dict[str, Any], env: dict[str, str] | None = None) -> str:
    env = env if env is not None else dict(os.environ)
    body = {"job": env.get("HUD_JOB", ""), "token": env.get("HUD_TOKEN", "")}
    body.update({k: v for k, v in args.items() if v is not None})
    request = urllib.request.Request(
        env.get("HUD_URL", "http://127.0.0.1:8321").rstrip("/") + f"/plan-hud/{tool}",
        data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            text = str(json.loads(response.read()).get("text", ""))
    except urllib.error.HTTPError as exc:
        return f"error: the HUD refused ({exc.code}): {exc.read()[:300].decode(errors='replace')}"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return f"error: the HUD could not be reached: {exc}"
    shown = env.get("HUD_SHOWN")
    if tool == "show" and shown:
        found = re.search(r" as (\S+) \"", text)
        if found:
            with open(shown, "a") as handle:
                handle.write(found.group(1) + "\n")
    return text


def answer(message: dict[str, Any], env: dict[str, str] | None = None) -> dict[str, Any] | None:
    """One JSON-RPC message in, its reply out (None for notifications)."""
    method = message.get("method")
    ident = message.get("id")
    if ident is None:
        return None                       # a notification: nothing to say
    if method == "initialize":
        asked = (message.get("params") or {}).get("protocolVersion") or PROTOCOL
        result: dict[str, Any] = {
            "protocolVersion": asked,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "jarvis-hud", "version": "1"},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = message.get("params") or {}
        name = params.get("name")
        if name not in _NAMES:
            return {"jsonrpc": "2.0", "id": ident,
                    "error": {"code": -32602, "message": f"unknown tool {name}"}}
        text = call_core(str(name), dict(params.get("arguments") or {}), env)
        result = {"content": [{"type": "text", "text": text}],
                  "isError": text.startswith("error:")}
    else:
        return {"jsonrpc": "2.0", "id": ident,
                "error": {"code": -32601, "message": f"no method {method}"}}
    return {"jsonrpc": "2.0", "id": ident, "result": result}


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        reply = answer(message) if isinstance(message, dict) else None
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
