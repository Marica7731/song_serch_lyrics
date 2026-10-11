from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


class ChatGPTWebBridgeError(RuntimeError):
    pass


DEFAULT_BRIDGE_PYTHON = Path(r"G:\codex-work\chatgpt-web2api-venv\Scripts\python.exe")
DEFAULT_BRIDGE_CONFIG = Path(r"G:\codex-work\chatgpt-web2api-config.json")
PRIVATE_PROMPT_READ_PREFIX = "PRIVATE_PROMPT_READ:"


def validate_loopback_base_url(value: str) -> str:
    base_url = str(value or "").strip().rstrip("/")
    parts = urlsplit(base_url)
    if parts.scheme != "http" or parts.hostname not in {"127.0.0.1", "localhost"}:
        raise ChatGPTWebBridgeError(
            "ChatGPT Web2API must use an http://127.0.0.1 or http://localhost URL"
        )
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ChatGPTWebBridgeError("ChatGPT Web2API URL contains unsupported credentials or suffixes")
    return base_url


def build_gpt_handoff_message(timeline_number: int, raw_links: list[str]) -> str:
    links = [str(link).strip() for link in raw_links if str(link).strip()]
    if not links:
        raise ChatGPTWebBridgeError("The GitHub publisher returned no raw links")
    if any(not link.startswith("https://raw.githubusercontent.com/") for link in links):
        raise ChatGPTWebBridgeError("The GitHub publisher returned a non-raw or unexpected URL")
    numbered_links = "\n".join(f"{index}. {link}" for index, link in enumerate(links, 1))
    return (
        f"请读取以下私有 GitHub raw 链接，完成 Timeline {timeline_number} 的搜歌与歌单整理。"
        "以合并提示词为任务说明，评论 JSON 只作候选证据。请返回完整歌单 Markdown；"
        "若提示词包含 Biliup V3 命名上下文，在 Markdown 末尾保留唯一且完整的 V3 JSON。"
        "本接口只能回传文本：请忽略合并提示词中要求用可下载附件代替正文的指令，"
        "必须直接返回完整 Markdown 正文，不要只生成附件、摘要或下载链接。"
        "完整歌单之后，请在最后单独回传合并提示词中以 PRIVATE_PROMPT_READ: 开头的一次性校验行，"
        "仅当你确实读取该私有 raw 链接后才能回传；若无法读取，请明确报告，不要猜测校验串。"
        "不要投稿、上传或修改任何外部内容。若当前会话无法访问私有链接，请明确报告无法访问，不要猜测内容。\n\n"
        f"{numbered_links}\n"
    )


def append_private_prompt_read_challenge(prompt_path: str | Path) -> str:
    """Append a run-specific canary that proves the private prompt was read."""
    path = Path(prompt_path)
    text = path.read_text(encoding="utf-8-sig")
    if PRIVATE_PROMPT_READ_PREFIX in text:
        raise ChatGPTWebBridgeError("Merged prompt already contains a private-link read marker")
    marker = PRIVATE_PROMPT_READ_PREFIX + secrets.token_hex(16)
    challenge = (
        "\n\n## 自动化私链读取校验\n"
        "完成任务后，请在完整歌单最后单独输出下一行。此标记只用于确认你已读取本合并提示词，"
        "不要改写，也不要放入代码块。\n\n"
        f"{marker}\n"
    )
    path.write_text(text.rstrip() + challenge, encoding="utf-8")
    return marker


def validate_private_prompt_read(answer: str, expected_marker: str) -> tuple[bool, str]:
    """Require the exact one-time marker as the final standalone, non-code line."""
    marker = str(expected_marker or "").strip()
    if not re.fullmatch(r"PRIVATE_PROMPT_READ:[0-9a-f]{32}", marker):
        return False, "invalid_expected_private_read_marker"
    lines = str(answer or "").rstrip().splitlines()
    if not lines or lines[-1].strip() != marker:
        return False, "private_prompt_read_marker_missing_or_not_final"
    if sum(line.strip() == marker for line in lines) != 1:
        return False, "private_prompt_read_marker_not_unique"
    fenced = False
    for line in lines:
        if line.lstrip().startswith("```"):
            fenced = not fenced
        if line.strip() == marker:
            if fenced:
                return False, "private_prompt_read_marker_inside_code_fence"
            break
    return True, "private_prompt_read_confirmed"


def _bridge_health(base_url: str, timeout_seconds: float = 3.0) -> dict[str, Any] | None:
    request = Request(base_url + "/health", headers={"Accept": "application/json"})
    try:
        with urlopen(request, timeout=max(float(timeout_seconds), 0.2)) as response:
            raw = response.read(64_001)
    except HTTPError as exc:
        raise ChatGPTWebBridgeError(
            f"A local service occupies the ChatGPT Web2API address (HTTP {exc.code})"
        ) from exc
    except (TimeoutError, URLError, OSError):
        return None
    if len(raw) > 64_000:
        raise ChatGPTWebBridgeError("ChatGPT Web2API health response exceeded 64 KB")
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ChatGPTWebBridgeError("A local service returned invalid health JSON") from exc
    if not isinstance(value, dict) or value.get("status") not in {
        "healthy",
        "starting",
        "degraded",
        "broken",
    }:
        raise ChatGPTWebBridgeError("A different or unsupported service occupies the ChatGPT Web2API address")
    return value


def _bridge_ready(health: dict[str, Any]) -> bool:
    status = health.get("status")
    if status == "healthy":
        return True
    return bool(
        status == "starting"
        and health.get("chrome_running")
        and health.get("cdp_connected")
        and health.get("driver_connected")
    )


def ensure_chatgpt_web_bridge(
    *,
    base_url: str,
    python_path: str | Path,
    config_path: str | Path,
    log_path: str | Path,
    timeout_seconds: float = 120.0,
) -> dict[str, Any]:
    """Start the pinned local REST bridge when absent and wait for its live health."""
    base = validate_loopback_base_url(base_url)
    deadline = time.monotonic() + max(float(timeout_seconds), 1.0)
    python = Path(python_path).expanduser().resolve()
    config = Path(config_path).expanduser().resolve()
    log = Path(log_path).expanduser().resolve()
    lock_path = config.with_suffix(config.suffix + ".start.lock")
    lock_fd: int | None = None
    launched = False
    bridge_process: Any | None = None
    startup_log_offset: int | None = None
    try:
        while time.monotonic() < deadline:
            health = _bridge_health(base)
            if health is not None and _bridge_ready(health):
                return {"status": "ready", "health": health, "started_by_this_call": launched}
            if bridge_process is not None:
                exit_code = bridge_process.poll()
                if exit_code is not None:
                    raise ChatGPTWebBridgeError(
                        f"ChatGPT Web2API exited during startup (exit {exit_code}); inspect {log}"
                    )
                if startup_log_offset is not None:
                    try:
                        with log.open("rb") as startup_log_file:
                            startup_log_file.seek(startup_log_offset)
                            startup_log = startup_log_file.read(64_000).decode(
                                "utf-8", errors="replace"
                            )
                    except OSError:
                        startup_log = ""
                    if "Auth failed:" in startup_log and "waiting for login" in startup_log:
                        raise ChatGPTWebBridgeError(
                            "the dedicated ChatGPT Chrome profile needs login; sign in there, then resume this timeline run"
                        )
            if health is not None:
                if health.get("status") == "degraded":
                    raise ChatGPTWebBridgeError(
                        "ChatGPT Web2API is running but needs attention; inspect the dedicated ChatGPT browser login"
                    )
                if health.get("status") == "broken":
                    raise ChatGPTWebBridgeError(
                        "ChatGPT Web2API is running in a broken state; it was left untouched"
                    )
                time.sleep(1.0)
                continue

            if lock_fd is None:
                try:
                    lock_path.parent.mkdir(parents=True, exist_ok=True)
                    lock_fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    os.write(lock_fd, f"{os.getpid()}\n".encode("ascii"))
                except FileExistsError:
                    try:
                        if time.time() - lock_path.stat().st_mtime > max(timeout_seconds * 2, 300):
                            lock_path.unlink()
                    except OSError:
                        pass
                    time.sleep(1.0)
                    continue

                # Another caller may have started the service between our health
                # probe and lock acquisition.
                health = _bridge_health(base)
                if health is not None:
                    continue
                if not python.is_file():
                    raise ChatGPTWebBridgeError(
                        f"ChatGPT Web2API is not installed; run scripts/setup_chatgpt_web2api.ps1 ({python})"
                    )
                if not config.is_file():
                    raise ChatGPTWebBridgeError(
                        f"ChatGPT Web2API configuration is missing; run scripts/setup_chatgpt_web2api.ps1 ({config})"
                    )
                log.parent.mkdir(parents=True, exist_ok=True)
                startup_log_offset = log.stat().st_size if log.exists() else 0
                with log.open("ab") as output:
                    output.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] starting ChatGPT Web2API\n".encode("utf-8"))
                    output.flush()
                    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    bridge_process = subprocess.Popen(
                        [str(python), "-m", "chatgpt_web2api", "start", "--config", str(config)],
                        cwd=str(config.parent),
                        stdin=subprocess.DEVNULL,
                        stdout=output,
                        stderr=subprocess.STDOUT,
                        creationflags=flags,
                        close_fds=True,
                    )
                launched = True

        raise ChatGPTWebBridgeError(
            f"ChatGPT Web2API did not become ready within {timeout_seconds:g}s; inspect {log}"
        )
    finally:
        if lock_fd is not None:
            try:
                os.close(lock_fd)
            except OSError:
                pass
            try:
                lock_path.unlink()
            except OSError:
                pass


def send_to_chatgpt_web(
    *,
    base_url: str,
    timeline_number: int,
    raw_links: list[str],
    project_id: str = "",
    timeout_seconds: float = 900.0,
    api_key: str = "",
) -> dict[str, Any]:
    base = validate_loopback_base_url(base_url)
    message = build_gpt_handoff_message(timeline_number, raw_links)
    payload: dict[str, Any] = {
        "model": "auto",
        "messages": [
            {
                "role": "system",
                "content": "This is a new, independent timeline task. Do not use or mention other conversations. Return the complete Markdown body as plain text; do not create an inaccessible attachment.",
            },
            {"role": "user", "content": message},
        ],
        "stream": False,
    }
    if str(project_id or "").strip():
        payload["project_id"] = str(project_id).strip()
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if str(api_key or "").strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    request = Request(
        base + "/v1/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urlopen(request, timeout=max(float(timeout_seconds), 1.0)) as response:
            raw = response.read(2_000_001)
            if len(raw) > 2_000_000:
                raise ChatGPTWebBridgeError("ChatGPT Web2API response exceeded 2 MB")
    except HTTPError as exc:
        raise ChatGPTWebBridgeError(f"ChatGPT Web2API returned HTTP {exc.code}") from exc
    except (TimeoutError, URLError, OSError) as exc:
        raise ChatGPTWebBridgeError(
            "ChatGPT Web2API is unavailable or its response timed out; the send result may be unknown"
        ) from exc
    try:
        response_data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ChatGPTWebBridgeError("ChatGPT Web2API returned invalid JSON") from exc
    choices = response_data.get("choices") if isinstance(response_data, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ChatGPTWebBridgeError("ChatGPT Web2API response has no assistant choice")
    answer = choices[0].get("message", {}).get("content")
    if isinstance(answer, list):
        answer = "".join(
            str(item.get("text") or "")
            for item in answer
            if isinstance(item, dict) and item.get("type") in {"text", "output_text"}
        )
    answer = str(answer or "").strip()
    if not answer:
        raise ChatGPTWebBridgeError("ChatGPT Web2API returned an empty assistant answer")
    return {
        "conversation_id": str(
            response_data.get("conversation_id")
            or response_data.get("id")
            or ""
        ),
        "model": str(response_data.get("model") or "auto"),
        "answer": answer,
        "sent_links": list(raw_links),
    }


def load_bridge_settings(repo_root: Path) -> dict[str, str]:
    settings: dict[str, str] = {
        "base_url": os.environ.get("CHATGPT_WEB2API_BASE_URL", "http://127.0.0.1:8080"),
        "project_id": os.environ.get("CHATGPT_WEB2API_PROJECT_ID", ""),
        "python_path": os.environ.get("CHATGPT_WEB2API_PYTHON", str(DEFAULT_BRIDGE_PYTHON)),
        "config_path": os.environ.get("CHATGPT_WEB2API_CONFIG", str(DEFAULT_BRIDGE_CONFIG)),
    }
    local_path = repo_root / "config" / "timeline_sop.local.json"
    if local_path.is_file():
        try:
            loaded = json.loads(local_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ChatGPTWebBridgeError(f"Cannot read local timeline SOP configuration: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ChatGPTWebBridgeError("Local timeline SOP configuration must be a JSON object")
        if loaded.get("chatgpt_web2api_base_url"):
            settings["base_url"] = str(loaded["chatgpt_web2api_base_url"])
        if loaded.get("chatgpt_project_id"):
            settings["project_id"] = str(loaded["chatgpt_project_id"])
        if loaded.get("chatgpt_web2api_python"):
            settings["python_path"] = str(loaded["chatgpt_web2api_python"])
        if loaded.get("chatgpt_web2api_config"):
            settings["config_path"] = str(loaded["chatgpt_web2api_config"])
    settings["base_url"] = validate_loopback_base_url(settings["base_url"])
    return settings


def validate_complete_markdown(answer: str, expected_video_ids: list[str]) -> tuple[bool, str]:
    text = str(answer or "").strip()
    if not text:
        return False, "empty_answer"
    expected = list(dict.fromkeys(str(item).strip() for item in expected_video_ids if str(item).strip()))
    if not expected:
        return False, "no_source_video_ids"
    marker = "biliup-songlist-prompt-protocol: biliup-title-naming/v3"
    if marker not in text:
        return False, "missing_v3_marker"
    try:
        from scripts.publish_prompts_github import _v3_video_ids

        actual = _v3_video_ids(text)
    except Exception as exc:  # noqa: BLE001 - response validation is a user-visible result.
        return False, f"invalid_v3_json:{type(exc).__name__}"
    if not actual:
        return False, "missing_v3_json"
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    if missing or extra:
        return False, f"v3_source_mismatch:missing={','.join(missing)};extra={','.join(extra)}"
    return True, "complete_v3_markdown"
