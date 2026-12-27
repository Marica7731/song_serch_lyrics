import json
import unittest
from unittest.mock import patch

from app.biliup_mcp import (
    BiliupMcpBusyError,
    BiliupMcpClient,
    BiliupMcpTimeoutError,
)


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
    def test_default_tool_timeout_matches_bounded_app_mcp_deadline(self):
        self.assertEqual(BiliupMcpClient("test-token")._timeout, 60.0)
        # Restoring all of os.environ drops empty Git config values on Windows.
        with patch("app.biliup_mcp.os") as mock_os:
            mock_os.environ = {"APPDATA": r"C:\\biliup-test"}
            with patch("app.biliup_mcp.Path.read_text", return_value="test-token"):
                self.assertEqual(BiliupMcpClient.from_default_config()._timeout, 60.0)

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
            body = json.loads(request.data.decode("utf-8"))
            if body["method"] == "server/discover":
                result = {"serverInfo": {}}
            else:
                result = {"structuredContent": {"version": "1.1.8", "loggedInAccounts": 1}}
            return _Response({"jsonrpc": "2.0", "id": "dopus-title-v3", "result": result})

        client = BiliupMcpClient("test-token", timeout=30)
        with patch("app.biliup_mcp.urlopen", side_effect=fake_urlopen):
            self.assertEqual(client._discover_port(), 8766)

        self.assertEqual(
            visited,
            [
                "http://127.0.0.1:8765/mcp",
                "http://127.0.0.1:8766/mcp",
                "http://127.0.0.1:8766/mcp",
            ],
        )

    def test_discovery_skips_server_with_unresponsive_main_window(self):
        visited = []

        def fake_urlopen(request, timeout):
            visited.append(request.full_url)
            body = json.loads(request.data.decode("utf-8"))
            port = int(request.full_url.split(":")[2].split("/")[0])
            if body["method"] == "server/discover":
                return _Response({"jsonrpc": "2.0", "id": "dopus-title-v3", "result": {"serverInfo": {}}})
            if port == 8765:
                raise TimeoutError()
            return _Response(
                {
                    "jsonrpc": "2.0",
                    "id": "dopus-title-v3",
                    "result": {"structuredContent": {"version": "1.1.8", "loggedInAccounts": 1}},
                }
            )

        client = BiliupMcpClient("test-token", timeout=30)
        with patch("app.biliup_mcp.urlopen", side_effect=fake_urlopen):
            self.assertEqual(client._discover_port(), 8766)

        self.assertEqual(
            visited,
            [
                "http://127.0.0.1:8765/mcp",
                "http://127.0.0.1:8765/mcp",
                "http://127.0.0.1:8766/mcp",
                "http://127.0.0.1:8766/mcp",
            ],
        )

    def test_tool_timeout_reports_the_stage_and_deadline(self):
        client = BiliupMcpClient("test-token", port=8765, timeout=12)
        with patch("app.biliup_mcp.urlopen", side_effect=TimeoutError()):
            with self.assertRaisesRegex(
                BiliupMcpTimeoutError,
                r"method=tools/call tool=get_batch_title_context localhost_port=8765 timeout_seconds=12",
            ):
                client.call_tool("get_batch_title_context", {"items": []})
        self.assertIsNone(client._port)

    def test_not_dispatched_busy_response_has_a_retryable_type(self):
        client = BiliupMcpClient("test-token", port=8765, timeout=12)
        with patch(
            "app.biliup_mcp.urlopen",
            return_value=_Response(
                {
                    "jsonrpc": "2.0",
                    "id": "dopus-title-v3",
                    "result": {
                        "isError": True,
                        "content": [{
                            "type": "text",
                            "text": "当前有 MCP 工具正在执行；本次 get_batch_title_context 请求未派发（等待执行锁超过 10 秒），可安全稍后重试",
                        }],
                    },
                }
            ),
        ):
            with self.assertRaises(BiliupMcpBusyError):
                client.call_tool("get_batch_title_context", {"items": []})


if __name__ == "__main__":
    unittest.main()
