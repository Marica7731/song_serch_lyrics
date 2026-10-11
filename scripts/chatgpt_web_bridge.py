from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


class ChatGPTWebBridgeError(RuntimeError):
    def __init__(self, message: str, *, job_id: str = "", status: str = "") -> None:
        super().__init__(message)
        self.job_id = job_id
        self.status = status


DEFAULT_BROWSER_BRIDGE_BASE_URL = "http://127.0.0.1:18765"
DEFAULT_BROWSER_BRIDGE_DATA_ROOT = Path(r"G:\codex-work\_timeline_sop_runs\_chatgpt_default_browser_bridge")
DEFAULT_BROWSER_BRIDGE_SERVER = Path(__file__).with_name("chatgpt_default_browser_bridge.py")
DEFAULT_BROWSER_EXTENSION_MANIFEST = Path(__file__).with_name("chatgpt_default_browser_extension") / "manifest.json"
EXTENSION_DISPATCH_TIMEOUT_SECONDS = 40.0


def validate_loopback_base_url(value: str) -> str:
    base_url = str(value or "").strip().rstrip("/")
    parts = urlsplit(base_url)
    if parts.scheme != "http" or parts.hostname not in {"127.0.0.1", "localhost"}:
        raise ChatGPTWebBridgeError(
            "The ChatGPT handoff bridge must use an http://127.0.0.1 or http://localhost URL"
        )
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ChatGPTWebBridgeError("ChatGPT handoff bridge URL contains unsupported credentials or suffixes")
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
        "不要投稿、上传或修改任何外部内容。若当前会话无法访问私有链接，请明确报告无法访问，不要猜测内容。\n\n"
        f"{numbered_links}\n"
    )


def _bridge_health(base_url: str, timeout_seconds: float = 2.0) -> dict[str, Any] | None:
    request = Request(base_url + "/health", headers={"Accept": "application/json"})
    try:
        with urlopen(request, timeout=max(float(timeout_seconds), 0.2)) as response:
            raw = response.read(64_001)
    except HTTPError as exc:
        raise ChatGPTWebBridgeError(
            f"A different local service occupies the default-browser bridge address (HTTP {exc.code})"
        ) from exc
    except (TimeoutError, URLError, OSError):
        return None
    if len(raw) > 64_000:
        raise ChatGPTWebBridgeError("Default-browser bridge health response exceeded 64 KB")
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ChatGPTWebBridgeError("A local service returned invalid default-browser bridge health JSON") from exc
    if (
        not isinstance(value, dict)
        or value.get("status") != "healthy"
        or not isinstance(value.get("extension_connected"), bool)
    ):
        raise ChatGPTWebBridgeError("A different or unsupported service occupies the default-browser bridge address")
    return value


def require_current_default_browser_extension(health: dict[str, Any]) -> str:
    """Fail before queueing when the installed browser worker cannot create the required tab."""
    try:
        manifest = json.loads(DEFAULT_BROWSER_EXTENSION_MANIFEST.read_text(encoding="utf-8"))
        expected_version = str(manifest.get("version") or "")
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ChatGPTWebBridgeError("The default-browser extension manifest could not be read; no GPT job was queued") from exc
    if not expected_version:
        raise ChatGPTWebBridgeError("The default-browser extension manifest has no version; no GPT job was queued")
    observed_version = str(health.get("extension_version") or "")
    if health.get("extension_connected") is not True or observed_version != expected_version:
        shown_version = observed_version or "unknown"
        raise ChatGPTWebBridgeError(
            "The default-browser extension worker is not ready for background-tab handoff "
            f"(loaded version {shown_version}; required {expected_version}); no GPT job was queued"
        )
    return expected_version


def ensure_default_browser_bridge(
    *,
    base_url: str,
    log_path: str | Path,
    timeout_seconds: float = 20.0,
) -> dict[str, Any]:
    """Start only the loopback relay. This function never starts or controls a browser."""
    base = validate_loopback_base_url(base_url)
    deadline = time.monotonic() + max(float(timeout_seconds), 1.0)
    log = Path(log_path).expanduser().resolve()
    lock_path = DEFAULT_BROWSER_BRIDGE_DATA_ROOT / "bridge.start.lock"
    lock_fd: int | None = None
    process: Any | None = None
    started = False
    port = urlsplit(base).port or 80
    try:
        while time.monotonic() < deadline:
            health = _bridge_health(base)
            # This only checks the local relay. Do not require a ChatGPT page here:
            # the worker is checked separately, then creates the inactive page
            # after it receives a queued job.
            if health is not None:
                return {"status": "ready", "health": health, "started_by_this_call": started}
            if process is not None and process.poll() is not None:
                raise ChatGPTWebBridgeError(
                    f"The local default-browser relay exited during startup (exit {process.poll()}); inspect {log}"
                )
            if lock_fd is None:
                try:
                    lock_path.parent.mkdir(parents=True, exist_ok=True)
                    lock_fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    os.write(lock_fd, f"{os.getpid()}\n".encode("ascii"))
                except FileExistsError:
                    try:
                        if time.time() - lock_path.stat().st_mtime > 120:
                            lock_path.unlink()
                    except OSError:
                        pass
                    time.sleep(0.25)
                    continue

                health = _bridge_health(base)
                if health is not None:
                    return {"status": "ready", "health": health, "started_by_this_call": False}
                if not DEFAULT_BROWSER_BRIDGE_SERVER.is_file():
                    raise ChatGPTWebBridgeError(
                        f"The default-browser relay script is missing: {DEFAULT_BROWSER_BRIDGE_SERVER}"
                    )
                log.parent.mkdir(parents=True, exist_ok=True)
                with log.open("ab") as output:
                    output.write(
                        f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] starting loopback relay; browser launch disabled\n".encode("utf-8")
                    )
                    output.flush()
                    process = subprocess.Popen(
                        [
                            sys.executable,
                            str(DEFAULT_BROWSER_BRIDGE_SERVER),
                            "serve",
                            "--host",
                            "127.0.0.1",
                            "--port",
                            str(port),
                        ],
                        cwd=str(DEFAULT_BROWSER_BRIDGE_SERVER.parent.parent),
                        stdin=subprocess.DEVNULL,
                        stdout=output,
                        stderr=subprocess.STDOUT,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                started = True
            time.sleep(0.25)
        raise ChatGPTWebBridgeError(
            f"The local default-browser relay did not become ready within {timeout_seconds:g}s; inspect {log}"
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


def send_to_default_browser_chatgpt(
    *,
    base_url: str,
    timeline_number: int,
    raw_links: list[str],
    project_id: str = "",
    timeout_seconds: float = 90.0,
    status_observer: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    base = validate_loopback_base_url(base_url)
    payload = {
        "timeline_number": int(timeline_number),
        "message": build_gpt_handoff_message(timeline_number, raw_links),
        "project_id": str(project_id or "").strip(),
    }
    request = Request(
        base + "/jobs",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=10.0) as response:
            job_data = json.loads(response.read(64_001).decode("utf-8"))
    except HTTPError as exc:
        try:
            detail = json.loads(exc.read(64_001).decode("utf-8")).get("error")
        except Exception:  # noqa: BLE001 - keep diagnostics bounded and secret-free.
            detail = ""
        raise ChatGPTWebBridgeError(str(detail or f"Default-browser relay returned HTTP {exc.code}")) from exc
    except (TimeoutError, URLError, OSError) as exc:
        raise ChatGPTWebBridgeError(
            "The local relay did not confirm whether the handoff was queued; inspect the run receipt before retrying"
        ) from exc
    job_id = str(job_data.get("job_id") or "") if isinstance(job_data, dict) else ""
    if not job_id:
        raise ChatGPTWebBridgeError("The local relay did not return a handoff identifier")

    observer_error = ""
    last_observed_status = ""

    def observe(status_data: dict[str, Any]) -> None:
        nonlocal observer_error, last_observed_status
        status = str(status_data.get("status") or "")
        if not status or status == last_observed_status:
            return
        last_observed_status = status
        if status_observer is None:
            return
        snapshot: dict[str, Any] = {
            "job_id": job_id,
            "status": status,
            "observed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        for key in ("submitted_at", "finished_at", "error_code"):
            if status_data.get(key) is not None:
                snapshot[key] = status_data[key]
        try:
            status_observer(snapshot)
        except Exception as exc:  # noqa: BLE001 - observation failure must not cancel a queued browser send.
            observer_error = type(exc).__name__

    observe(job_data)

    deadline = time.monotonic() + max(float(timeout_seconds), 1.0)
    queued_at = time.monotonic()

    def expire_job(error_code: str = "handoff_timeout") -> dict[str, Any]:
        timeout_request = Request(
            base + "/jobs/" + job_id + "/timeout",
            data=json.dumps({"error_code": error_code}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        with urlopen(timeout_request, timeout=5.0) as response:
            return json.loads(response.read(64_001).decode("utf-8"))

    while time.monotonic() < deadline:
        status_request = Request(base + "/jobs/" + job_id, headers={"Accept": "application/json"})
        try:
            with urlopen(status_request, timeout=5.0) as response:
                status_data = json.loads(response.read(64_001).decode("utf-8"))
        except (HTTPError, TimeoutError, URLError, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ChatGPTWebBridgeError(
                "The browser handoff status became unavailable after queuing; the result may be unknown and must not be resent automatically",
                job_id=job_id,
            ) from exc
        status = str(status_data.get("status") or "") if isinstance(status_data, dict) else ""
        observe(status_data if isinstance(status_data, dict) else {})
        if (
            status == "queued"
            and time.monotonic() - queued_at >= min(EXTENSION_DISPATCH_TIMEOUT_SECONDS, max(float(timeout_seconds), 1.0))
        ):
            try:
                dispatch_timeout = expire_job("extension_not_polling")
            except Exception as exc:  # noqa: BLE001 - an uncertain timeout response must never invite an automatic resend.
                raise ChatGPTWebBridgeError(
                    "The extension did not claim the queued job before the dispatch deadline, and the bridge could not confirm cancellation; do not resend automatically",
                    job_id=job_id,
                ) from exc
            observe(dispatch_timeout if isinstance(dispatch_timeout, dict) else {})
            if isinstance(dispatch_timeout, dict) and dispatch_timeout.get("status") in {"failed_before_send", "unknown_or_failed"}:
                raise ChatGPTWebBridgeError(
                    str(dispatch_timeout.get("error") or "The browser extension did not poll the queued job before the dispatch deadline"),
                    job_id=job_id,
                    status=str(dispatch_timeout.get("status") or ""),
                )
            # The extension claimed the job between our status read and timeout request. Continue
            # observing that claimed job instead of cancelling a tab that may now be opening.
        if status == "submitted":
            result = {
                "job_id": job_id,
                "status": "submitted",
                "submitted_at": status_data.get("submitted_at"),
                "sent_link_count": len(raw_links),
            }
            if observer_error:
                result["status_observer_error"] = observer_error
            return result
        if status in {"failed_before_send", "unknown_or_failed"}:
            raise ChatGPTWebBridgeError(
                str(status_data.get("error") or "The default-browser handoff failed"),
                job_id=job_id,
                status=status,
            )
        time.sleep(min(0.25, max(0.01, deadline - time.monotonic())))

    try:
        final_data = expire_job()
    except Exception as exc:  # noqa: BLE001 - timeout after queueing is ambiguous.
        raise ChatGPTWebBridgeError(
            "The browser did not confirm prompt submission before timeout; the result may be unknown and must not be resent automatically",
            job_id=job_id,
        ) from exc
    if isinstance(final_data, dict):
        observe(final_data)
    if isinstance(final_data, dict) and final_data.get("status") == "submitted":
        result = {
            "job_id": job_id,
            "status": "submitted",
            "submitted_at": final_data.get("submitted_at"),
            "sent_link_count": len(raw_links),
        }
        if observer_error:
            result["status_observer_error"] = observer_error
        return result
    raise ChatGPTWebBridgeError(
        str(final_data.get("error") or "The browser did not confirm prompt submission before timeout"),
        job_id=job_id,
        status=str(final_data.get("status") or "") if isinstance(final_data, dict) else "",
    )


def load_bridge_settings(repo_root: Path) -> dict[str, str]:
    settings: dict[str, str] = {
        "base_url": os.environ.get("CHATGPT_DEFAULT_BROWSER_BRIDGE_URL", DEFAULT_BROWSER_BRIDGE_BASE_URL),
        "project_id": os.environ.get("CHATGPT_WEB2API_PROJECT_ID", ""),
    }
    local_path = repo_root / "config" / "timeline_sop.local.json"
    if local_path.is_file():
        try:
            loaded = json.loads(local_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ChatGPTWebBridgeError(f"Cannot read local timeline SOP configuration: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ChatGPTWebBridgeError("Local timeline SOP configuration must be a JSON object")
        if loaded.get("chatgpt_default_browser_bridge_url"):
            settings["base_url"] = str(loaded["chatgpt_default_browser_bridge_url"])
        if loaded.get("chatgpt_project_id"):
            settings["project_id"] = str(loaded["chatgpt_project_id"])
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
