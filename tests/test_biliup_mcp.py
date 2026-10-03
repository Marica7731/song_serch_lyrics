import json
import unittest
from unittest.mock import patch

from app.biliup_mcp import BiliupMcpClient


class _Response:
    def __init__(self, payload):
        self._payload = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, limit):
        return self._payload[:limit]


class BiliupMcpClientTests(unittest.TestCase):
    def test_call_tool_uses_local_modern_mcp_contract_and_unwraps_content(self):
        captured = {}

        def fake_urlopen(request, timeout):
            captured["url"] = request.full_url
            captured["headers"] = dict(request.header_items())
            captured["timeout"] = timeout
            captured["body"] = json.loads(request.data.decode("utf-8"))
            return _Response(
                {
                    "jsonrpc": "2.0",
                    "id": "dopus-title-v3",
                    "result": {"structuredContent": {"items": [], "naming_prompt": "prompt"}},
                }
            )

        client = BiliupMcpClient("test-token", port=8765, timeout=30)
        with patch("app.biliup_mcp.urlopen", side_effect=fake_urlopen):
            result = client.call_tool("get_batch_title_context", {"items": []})

        self.assertEqual(result["naming_prompt"], "prompt")
        self.assertEqual(captured["url"], "http://127.0.0.1:8765/mcp")
        self.assertEqual(captured["headers"]["Mcp-method"], "tools/call")
        self.assertEqual(captured["headers"]["Mcp-name"], "get_batch_title_context")
        self.assertEqual(
            captured["body"]["params"]["_meta"]["io.modelcontextprotocol/protocolVersion"],
            "2026-07-28",
        )
        self.assertEqual(captured["timeout"], 30)

    def test_discovery_scans_bounded_local_port_range(self):
        visited = []

        def fake_urlopen(request, timeout):
            visited.append(request.full_url)
            if request.full_url.endswith(":8765/mcp"):
                raise OSError("connection refused")
            return _Response({"jsonrpc": "2.0", "id": "dopus-title-v3", "result": {"serverInfo": {}}})

        client = BiliupMcpClient("test-token", timeout=30)
        with patch("app.biliup_mcp.urlopen", side_effect=fake_urlopen):
            self.assertEqual(client._discover_port(), 8766)

        self.assertEqual(visited, ["http://127.0.0.1:8765/mcp", "http://127.0.0.1:8766/mcp"])


if __name__ == "__main__":
    unittest.main()
