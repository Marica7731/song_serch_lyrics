import json
import re
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse
from urllib.request import Request

from scripts import send_feishu_notice as notice


class FakeResponse:
    def __init__(self, payload):
        self.payload = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self):
        return self.payload


def test_sends_text_as_timeline_bot(tmp_path, monkeypatch, capsys):
    config = tmp_path / "feishu_timeline.local.json"
    config.write_text(
        json.dumps({
            "app_id": "cli_test",
            "app_secret": "test-secret",
            "recipient_id": "on_test",
            "recipient_id_type": "union_id",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(notice, "FEISHU_TIMELINE_CONFIG", config)
    requests = []

    def fake_urlopen(request: Request, timeout):
        requests.append((request, timeout))
        if len(requests) == 1:
            return FakeResponse({"code": 0, "tenant_access_token": "test-access-token"})
        return FakeResponse({"code": 0, "data": {"message_id": "om_test_message"}})

    monkeypatch.setattr(notice, "urlopen", fake_urlopen)

    assert notice.send_feishu_text("2026-10-12 ASR 开始 08:30:00 耗时 0 秒") is True
    output = capsys.readouterr()
    assert "feishu notice sent via Timeline bot" in output.out
    assert "om_test_message" in output.out
    assert "test-secret" not in output.out + output.err
    assert len(requests) == 2

    token_request, token_timeout = requests[0]
    assert token_request.full_url == notice.TENANT_TOKEN_URL
    assert json.loads(token_request.data) == {
        "app_id": "cli_test",
        "app_secret": "test-secret",
    }
    assert token_timeout == 20

    message_request, _ = requests[1]
    query = parse_qs(urlparse(message_request.full_url).query)
    assert query == {"receive_id_type": ["union_id"]}
    assert message_request.get_header("Authorization") == "Bearer test-access-token"
    message = json.loads(message_request.data)
    assert message["receive_id"] == "on_test"
    assert message["msg_type"] == "text"
    assert json.loads(message["content"]) == {"text": "2026-10-12 ASR 开始 08:30:00 耗时 0 秒"}


def test_sends_to_email_recipient_without_contact_lookup(tmp_path, monkeypatch, capsys):
    config = tmp_path / "feishu_timeline.local.json"
    config.write_text(
        json.dumps({
            "app_id": "cli_test",
            "app_secret": "test-secret",
            "recipient_id": "timeline-user@example.com",
            "recipient_id_type": "email",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(notice, "FEISHU_TIMELINE_CONFIG", config)
    requests = []

    def fake_urlopen(request: Request, timeout):
        requests.append(request)
        if len(requests) == 1:
            return FakeResponse({"code": 0, "tenant_access_token": "test-access-token"})
        return FakeResponse({"code": 0, "data": {"message_id": "om_test_email_message"}})

    monkeypatch.setattr(notice, "urlopen", fake_urlopen)

    assert notice.send_feishu_text("test notice") is True
    message_request = requests[1]
    query = parse_qs(urlparse(message_request.full_url).query)
    assert query == {"receive_id_type": ["email"]}
    assert json.loads(message_request.data)["receive_id"] == "timeline-user@example.com"
    output = capsys.readouterr()
    assert "om_test_email_message" in output.out
    assert "timeline-user@example.com" not in output.out + output.err


def test_api_rejection_is_safe_and_non_blocking(tmp_path, monkeypatch, capsys):
    config = tmp_path / "feishu_timeline.local.json"
    config.write_text(
        json.dumps({
            "app_id": "cli_test",
            "app_secret": "test-secret",
            "recipient_id": "on_test",
            "recipient_id_type": "union_id",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(notice, "FEISHU_TIMELINE_CONFIG", config)
    monkeypatch.setattr(notice, "urlopen", lambda request, timeout: FakeResponse({"code": 999}))

    assert notice.send_feishu_text("test") is False
    output = capsys.readouterr()
    assert "api_code=999" in output.err
    assert "test-secret" not in output.out + output.err


def test_missing_timeline_recipient_does_not_reuse_old_app_open_id(tmp_path, monkeypatch, capsys):
    config = tmp_path / "feishu_timeline.local.json"
    config.write_text(
        json.dumps({"app_id": "cli_test", "app_secret": "test-secret"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(notice, "FEISHU_TIMELINE_CONFIG", config)
    monkeypatch.setenv("MY_FEISHU_OPEN_ID", "ou_from_another_app")
    monkeypatch.setattr(
        notice,
        "urlopen",
        lambda request, timeout: (_ for _ in ()).throw(AssertionError("network must not be called")),
    )

    assert notice.send_feishu_text("test") is False
    output = capsys.readouterr()
    assert "recipient_id" in output.err
    assert "test-secret" not in output.out + output.err


def test_timeline_notice_has_second_precision_event_time_and_start_and_elapsed():
    message = notice.format_timeline_notice(
        "ASR 工作流开始",
        datetime(2026, 10, 12, 3, 4, 5, tzinfo=timezone.utc),
        12.5,
        "来源数=2",
        timeline_number=27,
        event_at=datetime(2026, 10, 12, 3, 4, 17, tzinfo=timezone.utc),
    )

    assert "事件时间：2026-10-12 11:04:17+08:00" in message
    assert "时间线：27" in message
    assert "事件：ASR 工作流开始" in message
    assert "开始时间：11:04:05" in message
    assert "耗时：T+12.5 秒" in message


def test_failure_notice_uses_persisted_workflow_start(tmp_path):
    log_file = tmp_path / "timeline.log"
    log_file.write_text(
        '[production-stage] {"event":"production_stage","stage":"ASR 工作流",'
        '"status":"started","timestamp_utc":"2026-10-12T03:04:05+00:00",'
        '"elapsed_seconds":0.0,"timeline_number":27,"details":"sources=2"}\n'
        "识别异常\n",
        encoding="utf-8",
    )

    message = notice.build_notice(str(log_file), -1, "识别流程失败")

    assert re.search(r"事件时间：\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\+08:00", message)
    assert "时间线：27" in message
    assert "事件：识别流程失败" in message
    assert "开始时间：11:04:05" in message
    assert "耗时：T+" in message
    assert "识别异常" in message
