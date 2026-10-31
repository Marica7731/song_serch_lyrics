from __future__ import annotations

import json
import os
import socket
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


MCP_PROTOCOL_VERSION = "2026-07-28"
MCP_BASE_PORT = 8765
MCP_PORT_TRIES = 16
MCP_PATH = "/mcp"


class BiliupMcpError(RuntimeError):
    pass


class BiliupMcpBusyError(BiliupMcpError):
    """The app rejected a tool before dispatch because another MCP call owns its lock."""


class BiliupMcpTransportError(BiliupMcpError):
    """The localhost MCP transport failed or exceeded its bounded deadline."""


class BiliupMcpTimeoutError(BiliupMcpTransportError):
    pass


class BiliupMcpClient:
    """Small localhost-only client for the Biliup app's modern MCP transport."""

    def __init__(self, token: str, *, port: int | None = None, timeout: float = 150.0):
        token = str(token or "").strip()
        if not token:
            raise BiliupMcpError("Biliup MCP token is empty")
        self._token = token
        self._port = port
        self._timeout = timeout

    @classmethod
    def from_default_config(cls, *, timeout: float = 150.0) -> "BiliupMcpClient":
        app_data = os.environ.get("APPDATA")
        if not app_data:
            raise BiliupMcpError("APPDATA is unavailable; cannot locate Biliup MCP configuration")
        token_path = Path(app_data) / "com.biliup.app" / "mcp-token"
        try:
            token = token_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise BiliupMcpError("Cannot read the local Biliup MCP token file") from exc
        if not token:
            raise BiliupMcpError("The local Biliup MCP token file is empty")
        return cls(token, timeout=timeout)

    def _post(self, port: int, method: str, params: dict[str, Any], *, name: str = "", timeout: float | None = None) -> Any:
        url = f"http://127.0.0.1:{port}{MCP_PATH}"
        request_id = "dopus-title-v3"
        request_params = dict(params)
        request_params["_meta"] = {
            "io.modelcontextprotocol/protocolVersion": MCP_PROTOCOL_VERSION,
            "io.modelcontextprotocol/clientCapabilities": {},
        }
        payload = json.dumps(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": request_params},
            ensure_ascii=False,
        ).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
            "Mcp-Method": method,
        }
        if name:
            headers["Mcp-Name"] = name
        request = Request(url, data=payload, headers=headers, method="POST")
        request_timeout = timeout if timeout is not None else self._timeout
        try:
            with urlopen(request, timeout=request_timeout) as response:
                raw = response.read(1_048_577)
        except HTTPError as exc:
            if exc.code == 401:
                raise BiliupMcpError("Biliup MCP rejected its local authentication token") from exc
            raise BiliupMcpError(f"Biliup MCP returned HTTP {exc.code}") from exc
        except (TimeoutError, socket.timeout) as exc:
            raise BiliupMcpTimeoutError(
                f"Biliup MCP request timed out: method={method} tool={name or '-'} "
                f"localhost_port={port} timeout_seconds={request_timeout:g}"
            ) from exc
        except URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                raise BiliupMcpTimeoutError(
                    f"Biliup MCP request timed out: method={method} tool={name or '-'} "
                    f"localhost_port={port} timeout_seconds={request_timeout:g}"
                ) from exc
            cause = type(exc.reason).__name__
            raise BiliupMcpTransportError(
                f"Biliup MCP transport failed: method={method} tool={name or '-'} "
                f"localhost_port={port} cause={cause}"
            ) from exc
        except OSError as exc:
            if isinstance(exc, (TimeoutError, socket.timeout)):
                raise BiliupMcpTimeoutError(
                    f"Biliup MCP request timed out: method={method} tool={name or '-'} "
                    f"localhost_port={port} timeout_seconds={request_timeout:g}"
                ) from exc
            raise BiliupMcpTransportError(
                f"Biliup MCP transport failed: method={method} tool={name or '-'} "
                f"localhost_port={port} cause={type(exc).__name__}"
            ) from exc
        if len(raw) > 1_048_576:
            raise BiliupMcpError("Biliup MCP response exceeded 1 MiB")
        try:
            envelope = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BiliupMcpError("Biliup MCP returned an invalid JSON response") from exc
        if envelope.get("error"):
            error = envelope["error"]
            message = str(error.get("message") or "JSON-RPC request failed") if isinstance(error, dict) else "JSON-RPC request failed"
            raise BiliupMcpError(message)
        return envelope.get("result")

    def _discover_port(self) -> int:
        for port in range(MCP_BASE_PORT, MCP_BASE_PORT + MCP_PORT_TRIES):
            try:
                result = self._post(port, "server/discover", {}, timeout=1.0)
            except BiliupMcpError as exc:
                if "rejected its local authentication token" in str(exc):
                    raise
                continue
            if isinstance(result, dict):
                self._port = port
                return port
        raise BiliupMcpError("No running Biliup MCP server found on localhost ports 8765-8780")

    def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        port = self._port or self._discover_port()
        result = self._post(
            port,
            "tools/call",
            {"name": name, "arguments": arguments},
            name=name,
        )
        if not isinstance(result, dict):
            raise BiliupMcpError("Biliup MCP returned an invalid tool result")
        if result.get("isError"):
            content = result.get("content") or []
            detail = next(
                (str(item.get("text") or "") for item in content if isinstance(item, dict)),
                "MCP tool failed",
            )
            if "请求未派发" in detail and "执行锁" in detail:
                raise BiliupMcpBusyError(detail)
            raise BiliupMcpError(detail or "MCP tool failed")
        if "structuredContent" in result:
            return result["structuredContent"]
        content = result.get("content") or []
        text = next(
            (item.get("text") for item in content if isinstance(item, dict) and item.get("type") == "text"),
            None,
        )
        if isinstance(text, str):
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {"text": text}
        return result
