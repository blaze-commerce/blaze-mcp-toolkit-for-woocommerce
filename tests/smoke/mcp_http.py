"""A minimal MCP client over Streamable HTTP (JSON or SSE responses), for the preflight and the
OpenRouter fallback bridge. It records every HTTP status it sees, so a 5xx is never hidden."""

from __future__ import annotations

import json

import httpx

PROTOCOL = "2025-06-18"


class McpError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class McpHttp:
    def __init__(self, url: str, token: str, timeout: float = 180):
        self.url = url
        self.token = token
        self.client = httpx.Client(timeout=timeout, headers={"User-Agent": "blzmcp-api-smoke/1.0"})
        self.session_id: str | None = None
        self.statuses: list[int] = []
        self._id = 0

    def close(self) -> None:
        self.client.close()

    def _post(self, payload: dict) -> dict | None:
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOL,
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        r = self.client.post(self.url, headers=headers, json=payload)
        self.statuses.append(r.status_code)
        if r.status_code >= 500:
            raise McpError(f"HTTP {r.status_code} from the MCP route", r.status_code)
        if r.status_code in (401, 403):
            raise McpError(f"HTTP {r.status_code}: not authorised on the MCP route", r.status_code)
        sid = r.headers.get("mcp-session-id")
        if sid:
            self.session_id = sid
        if not r.content.strip():
            return None
        if "text/event-stream" in r.headers.get("content-type", ""):
            data = [line[5:].strip() for line in r.text.splitlines() if line.startswith("data:")]
            msgs = [json.loads(d) for d in data if d]
            want = payload.get("id")
            for m in reversed(msgs):
                if m.get("id") == want:
                    return m
            return msgs[-1] if msgs else None
        return r.json()

    def request(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        msg = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            msg["params"] = params
        resp = self._post(msg) or {}
        if resp.get("error"):
            raise McpError(f"{method}: JSON-RPC {resp['error'].get('code')} {resp['error'].get('message')}")
        return resp.get("result", {})

    def initialize(self) -> dict:
        res = self.request(
            "initialize",
            {"protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": {"name": "blzmcp-api-smoke", "version": "1.0"}},
        )
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return res

    def list_tools(self) -> list[dict]:
        tools: list[dict] = []
        cursor = None
        while True:
            res = self.request("tools/list", {"cursor": cursor} if cursor else {})
            tools.extend(res.get("tools", []))
            cursor = res.get("nextCursor")
            if not cursor:
                return tools

    def call_tool(self, name: str, arguments: dict) -> dict:
        return self.request("tools/call", {"name": name, "arguments": arguments})


def result_text(result: dict) -> str:
    """The text an MCP tool result carries (structured content if present, else the text parts)."""
    if result.get("structuredContent") is not None:
        return json.dumps(result["structuredContent"])
    return "\n".join(p.get("text", "") for p in result.get("content", []) if p.get("type") == "text")
