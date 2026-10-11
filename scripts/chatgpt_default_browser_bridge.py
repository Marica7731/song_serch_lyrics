from __future__ import annotations

import argparse
import collections
import ipaddress
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18765
MAX_REQUEST_BYTES = 2_000_000
EXTENSION_ORIGIN_RE = re.compile(r"^chrome-extension://[a-p]{32}/?$")
EXTENSION_HEARTBEAT_TTL_SECONDS = 75.0
CHATGPT_PAGE_STATUS_TTL_SECONDS = 10.0
TAB_CREATION_TIMEOUT_SECONDS = 15.0
OFFER_ACK_TIMEOUT_SECONDS = 60.0
ACCEPTED_SUBMIT_TIMEOUT_SECONDS = 180.0
SUBMIT_CONFIRM_TIMEOUT_SECONDS = 20.0
ACTIVE_JOB_STATUSES = {"queued", "creating_tab", "offered", "accepted", "submitting"}
DEFAULT_DIAGNOSTICS_PATH = Path(
    os.environ.get(
        "TIMELINE_SOP_BRIDGE_DIAGNOSTICS_PATH",
        r"G:\codex-work\_timeline_sop_runs\_chatgpt_default_browser_bridge\diagnostics.jsonl",
    )
)
DIAGNOSTIC_EVENTS = {
    "extension_worker_started",
    "content_script_loaded",
    "page_probe",
    "bridge_request_failed",
    "job_offered",
    "background_tab_created",
    "job_accepted",
    "handoff_started",
    "prompt_submit_attempted",
    "prompt_submitted",
    "handoff_failed",
    "runner_job_queued",
    "extension_pending_polled",
    "extension_pending_rejected",
}
DIAGNOSTIC_STAGES = {
    "worker",
    "page",
    "bridge_poll",
    "dispatch",
    "prepare_conversation",
    "submit_prompt",
    "runner",
}
DIAGNOSTIC_OUTCOMES = {
    "started",
    "ready",
    "not_ready",
    "succeeded",
    "failed",
    "completed",
    "failed_before_send",
    "unknown_or_failed",
    "queued",
    "offered",
    "accepted",
    "submitting",
    "submitted",
}
DIAGNOSTIC_ERROR_CODES = {
    "network_error",
    "http_error",
    "invalid_response",
    "runtime_unavailable",
    "composer_missing",
    "composer_has_draft",
    "project_unavailable",
    "new_conversation_failed",
    "send_button_missing",
    "chatgpt_dom_error",
    "chatgpt_submit_unconfirmed",
    "tab_closed_before_send",
    "tab_closed_after_submit_attempt",
    "handoff_timeout",
    "extension_not_polling",
    "tab_creation_unconfirmed",
    "extension_origin_rejected",
    "timeout",
}
DIAGNOSTIC_ORIGIN_SHAPES = {
    "extension",
    "extension_trailing_slash",
    "extension_malformed",
    "missing",
    "other",
}
DIAGNOSTIC_FETCH_MODES = {"cors", "no-cors", "navigate", "same-origin", "websocket", "other"}
DIAGNOSTIC_FETCH_SITES = {"cross-site", "same-origin", "same-site", "none", "other"}
DIAGNOSTIC_FETCH_DESTINATIONS = {"empty", "document", "iframe", "other"}
DIAGNOSTIC_SUBMISSION_PROOFS = {
    "user_message_match",
    "user_message_count",
    "conversation_turn_count",
    "generation_control",
}


class BridgeError(RuntimeError):
    pass


class DiagnosticStore:
    """Persist only allowlisted bridge events; never accept prompt, answer, or URL fields."""

    _allowed_fields = {
        "event",
        "stage",
        "outcome",
        "error_code",
        "timeline_number",
        "job_id",
        "page_host",
        "visible",
        "has_composer",
        "composer_empty",
        "http_status",
        "job_count",
        "extension_version",
        "origin_shape",
        "fetch_mode",
        "fetch_site",
        "fetch_destination",
        "submission_proof",
        "user_message_count_before",
        "user_message_count_after",
        "conversation_turn_count_before",
        "conversation_turn_count_after",
        "message_match",
        "route_changed",
        "stop_control_present",
    }

    def __init__(self, path: Path, *, max_bytes: int = 5_000_000, max_events: int = 200) -> None:
        self.path = Path(path)
        self.max_bytes = max(100_000, int(max_bytes))
        self._lock = threading.RLock()
        self._events: collections.deque[dict[str, Any]] = collections.deque(maxlen=max_events)
        if self.path.exists():
            try:
                with self.path.open("r", encoding="utf-8") as stream:
                    for line in stream:
                        try:
                            event = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(event, dict):
                            self._events.append(event)
            except OSError:
                pass

    def record(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise BridgeError("Diagnostic event must be a JSON object")
        unknown = set(payload) - self._allowed_fields
        if unknown:
            raise BridgeError("Diagnostic event contains unsupported fields")

        event_name = str(payload.get("event") or "")
        stage = str(payload.get("stage") or "")
        if event_name not in DIAGNOSTIC_EVENTS or stage not in DIAGNOSTIC_STAGES:
            raise BridgeError("Diagnostic event or stage is unsupported")

        event: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "event": event_name,
            "stage": stage,
        }
        for field, allowed in (("outcome", DIAGNOSTIC_OUTCOMES), ("error_code", DIAGNOSTIC_ERROR_CODES)):
            value = payload.get(field)
            if value is not None:
                normalized = str(value)
                if normalized not in allowed:
                    raise BridgeError(f"Diagnostic {field} is unsupported")
                event[field] = normalized

        page_host = payload.get("page_host")
        if page_host is not None:
            if not isinstance(page_host, str) or page_host not in {"chatgpt.com", "other"}:
                raise BridgeError("Diagnostic page host is unsupported")
            event["page_host"] = page_host

        for field in (
            "visible",
            "has_composer",
            "composer_empty",
            "message_match",
            "route_changed",
            "stop_control_present",
        ):
            value = payload.get(field)
            if value is not None:
                if not isinstance(value, bool):
                    raise BridgeError(f"Diagnostic {field} must be boolean")
                event[field] = value

        for field in (
            "user_message_count_before",
            "user_message_count_after",
            "conversation_turn_count_before",
            "conversation_turn_count_after",
        ):
            value = payload.get(field)
            if value is not None:
                if not isinstance(value, int) or not 0 <= value <= 5000:
                    raise BridgeError(f"Diagnostic {field} is outside 0–5000")
                event[field] = value

        submission_proof = payload.get("submission_proof")
        if submission_proof is not None:
            if not isinstance(submission_proof, str) or submission_proof not in DIAGNOSTIC_SUBMISSION_PROOFS:
                raise BridgeError("Diagnostic submission proof is unsupported")
            event["submission_proof"] = submission_proof

        timeline_number = payload.get("timeline_number")
        if timeline_number is not None:
            if not isinstance(timeline_number, int) or not 1 <= timeline_number <= 999:
                raise BridgeError("Diagnostic timeline number is outside 1–999")
            event["timeline_number"] = timeline_number

        job_id = payload.get("job_id")
        if job_id is not None:
            job_id = str(job_id)
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", job_id):
                raise BridgeError("Diagnostic job ID is invalid")
            event["job_id"] = job_id

        http_status = payload.get("http_status")
        if http_status is not None:
            if not isinstance(http_status, int) or not 100 <= http_status <= 599:
                raise BridgeError("Diagnostic HTTP status is invalid")
            event["http_status"] = http_status

        job_count = payload.get("job_count")
        if job_count is not None:
            if not isinstance(job_count, int) or not 0 <= job_count <= 100:
                raise BridgeError("Diagnostic job count is outside 0–100")
            event["job_count"] = job_count

        extension_version = payload.get("extension_version")
        if extension_version is not None:
            extension_version = str(extension_version)
            if not re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){1,3}", extension_version):
                raise BridgeError("Diagnostic extension version is invalid")
            event["extension_version"] = extension_version

        origin_shape = payload.get("origin_shape")
        if origin_shape is not None:
            if not isinstance(origin_shape, str) or origin_shape not in DIAGNOSTIC_ORIGIN_SHAPES:
                raise BridgeError("Diagnostic origin shape is unsupported")
            event["origin_shape"] = origin_shape
        for field, allowed in (
            ("fetch_mode", DIAGNOSTIC_FETCH_MODES),
            ("fetch_site", DIAGNOSTIC_FETCH_SITES),
            ("fetch_destination", DIAGNOSTIC_FETCH_DESTINATIONS),
        ):
            value = payload.get(field)
            if value is not None:
                if not isinstance(value, str) or value not in allowed:
                    raise BridgeError(f"Diagnostic {field} is unsupported")
                event[field] = value

        encoded = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if self.path.exists() and self.path.stat().st_size + len(encoded.encode("utf-8")) + 1 > self.max_bytes:
                    rotated = self.path.with_suffix(self.path.suffix + ".1")
                    if rotated.exists():
                        rotated.unlink()
                    os.replace(self.path, rotated)
                with self.path.open("a", encoding="utf-8", newline="\n") as stream:
                    stream.write(encoded + "\n")
            except OSError as exc:
                raise BridgeError("Diagnostic log could not be written") from exc
            self._events.append(event)
        return dict(event)

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        if not 1 <= limit <= 200:
            raise BridgeError("Diagnostic limit must be between 1 and 200")
        with self._lock:
            return [dict(event) for event in list(self._events)[-limit:]]


class JobBroker:
    """In-memory local handoff queue. Prompt bodies are never logged or persisted."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._queue: collections.deque[str] = collections.deque()
        self._extension_seen_at = 0.0
        self._extension_seen_wall_at: float | None = None
        self._pending_poll_count = 0
        self._last_pending_job_count = 0
        self._last_pending_poll_wall_at: float | None = None
        self._extension_version = ""
        self._page_status: dict[str, Any] = {}
        self._page_seen_at = 0.0
        self._page_seen_wall_at: float | None = None

    def _expire_stale_locked(self, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        for job in self._jobs.values():
            status = job.get("status")
            status_at = float(job.get("status_at") or job.get("created_monotonic") or current)
            age = max(0.0, current - status_at)
            if status == "creating_tab" and age >= TAB_CREATION_TIMEOUT_SECONDS:
                job.update(
                    {
                        "status": "failed_before_send",
                        "error_code": "tab_creation_unconfirmed",
                        "error": "The extension received the job but did not confirm creating its background ChatGPT tab; no prompt submission was attempted",
                        "finished_at": time.time(),
                        "status_at": current,
                        "message": "",
                    }
                )
            elif status == "offered" and age >= OFFER_ACK_TIMEOUT_SECONDS:
                job.update(
                    {
                        "status": "failed_before_send",
                        "error": "The extension did not acknowledge the offered job; no prompt submission was confirmed",
                        "finished_at": time.time(),
                        "status_at": current,
                        "message": "",
                    }
                )
            elif status == "accepted" and age >= ACCEPTED_SUBMIT_TIMEOUT_SECONDS:
                job.update(
                    {
                        "status": "failed_before_send",
                        "error": "The extension accepted the job but did not reach prompt submission",
                        "finished_at": time.time(),
                        "status_at": current,
                        "message": "",
                    }
                )
            elif status == "submitting" and age >= SUBMIT_CONFIRM_TIMEOUT_SECONDS:
                job.update(
                    {
                        "status": "unknown_or_failed",
                        "error": "Prompt submission was attempted but no browser confirmation arrived; do not retry automatically",
                        "finished_at": time.time(),
                        "status_at": current,
                        "message": "",
                    }
                )

    def _extension_ready_locked(self) -> bool:
        return time.monotonic() - self._extension_seen_at <= EXTENSION_HEARTBEAT_TTL_SECONDS

    def health(self) -> dict[str, Any]:
        with self._lock:
            self._expire_stale_locked()
            now = time.monotonic()
            extension_connected = self._extension_ready_locked()
            page_fresh = now - self._page_seen_at <= CHATGPT_PAGE_STATUS_TTL_SECONDS
            default_chatgpt_tab_ready = bool(
                extension_connected and page_fresh and self._page_status.get("ready")
            )
            checked_at = datetime.now(timezone.utc).isoformat()
            return {
                "status": "healthy",
                "checked_at": checked_at,
                "extension_connected": extension_connected,
                "extension_last_seen_at": (
                    datetime.fromtimestamp(self._extension_seen_wall_at, timezone.utc).isoformat()
                    if self._extension_seen_wall_at is not None
                    else None
                ),
                "pending_poll_count": self._pending_poll_count,
                "last_pending_job_count": self._last_pending_job_count,
                "last_pending_poll_at": (
                    datetime.fromtimestamp(self._last_pending_poll_wall_at, timezone.utc).isoformat()
                    if self._last_pending_poll_wall_at is not None
                    else None
                ),
                "extension_version": self._extension_version or None,
                "default_chatgpt_tab_ready": default_chatgpt_tab_ready,
                "chatgpt_page_last_seen_at": (
                    datetime.fromtimestamp(self._page_seen_wall_at, timezone.utc).isoformat()
                    if self._page_seen_wall_at is not None
                    else None
                ),
                "composer_empty": bool(default_chatgpt_tab_ready and self._page_status.get("composer_empty")),
                "pending_jobs": sum(job["status"] in ACTIVE_JOB_STATUSES for job in self._jobs.values()),
            }

    def submit(self, *, timeline_number: int, message: str, project_id: str = "") -> dict[str, str]:
        text = str(message or "")
        if not text.strip() or len(text) > 100_000:
            raise BridgeError("ChatGPT handoff message is empty or exceeds 100,000 characters")
        if not isinstance(timeline_number, int) or not 1 <= timeline_number <= 999:
            raise BridgeError("Timeline number is outside 1–999")
        project = str(project_id or "").strip()
        if project and not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", project):
            raise BridgeError("Configured ChatGPT Project ID contains unsupported characters")
        with self._lock:
            job_id = secrets.token_urlsafe(18)
            now = time.monotonic()
            self._jobs[job_id] = {
                "job_id": job_id,
                "timeline_number": int(timeline_number),
                "message": text,
                "project_id": project,
                "status": "queued",
                "created_at": time.time(),
                "created_monotonic": now,
                "status_at": now,
                "answer": "",
                "conversation_url": "",
                "error": "",
            }
            self._queue.append(job_id)
            return {"job_id": job_id, "status": "queued"}

    def pending_for_extension(self, *, extension_version: str = "") -> dict[str, Any]:
        with self._lock:
            self._expire_stale_locked()
            self._extension_seen_at = time.monotonic()
            self._extension_seen_wall_at = time.time()
            self._pending_poll_count += 1
            self._last_pending_poll_wall_at = self._extension_seen_wall_at
            if extension_version:
                self._extension_version = extension_version
            jobs = []
            now = time.monotonic()
            for job in self._jobs.values():
                if job["status"] != "queued":
                    continue
                job.update({"status": "creating_tab", "status_at": now, "tab_creation_started_at": time.time()})
                try:
                    self._queue.remove(job["job_id"])
                except ValueError:
                    pass
                jobs.append({"job_id": job["job_id"], "timeline_number": job["timeline_number"]})
            self._last_pending_job_count = len(jobs)
            return {"jobs": jobs}

    def poll(self, page_status: Any) -> dict[str, Any]:
        with self._lock:
            self._expire_stale_locked()
            self._extension_seen_at = time.monotonic()
            self._extension_seen_wall_at = time.time()
            self._page_seen_at = self._extension_seen_at
            self._page_seen_wall_at = self._extension_seen_wall_at
            if not isinstance(page_status, dict):
                page_status = {}
            origin = str(page_status.get("origin") or "")
            if not origin and page_status.get("url"):
                parsed_url = urlsplit(str(page_status.get("url") or ""))
                origin = f"{parsed_url.scheme}://{parsed_url.hostname or ''}"
            is_chatgpt = origin == "https://chatgpt.com"
            self._page_status = {
                "ready": bool(is_chatgpt and page_status.get("has_composer")),
                "composer_empty": bool(page_status.get("composer_empty")),
                "page_host": "chatgpt.com" if is_chatgpt else "other",
            }
            requested_job_id = str(page_status.get("job_id") or "")
            if not is_chatgpt or not page_status.get("has_composer") or not page_status.get("composer_empty"):
                return {"job": None}
            job = self._jobs.get(requested_job_id)
            if not job or job["status"] != "offered":
                return {"job": None}
            job["content_seen_at"] = time.time()
            return {
                "job": {
                    "job_id": requested_job_id,
                    "timeline_number": job["timeline_number"],
                    "message": job["message"],
                    "project_id": str(job.get("project_id") or ""),
                }
            }

    def progress(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise BridgeError("Browser progress payload must be a JSON object")
        job_id = str(payload.get("job_id") or "")
        event = str(payload.get("event") or "")
        supported_events = {
            "tab_created",
            "handoff_started",
            "prompt_submit_attempted",
            "prompt_submitted",
            "failed_before_send",
            "unknown_or_failed",
        }
        if event not in supported_events:
            raise BridgeError("Browser progress event is unsupported")
        error_code = str(payload.get("error_code") or "")
        if error_code and error_code not in DIAGNOSTIC_ERROR_CODES:
            raise BridgeError("Browser progress error code is unsupported")
        with self._lock:
            self._expire_stale_locked()
            job = self._jobs.get(job_id)
            if not job:
                raise BridgeError("Browser progress does not match a known handoff")
            current = str(job["status"])
            transitions = {
                "tab_created": ("creating_tab", "offered"),
                "handoff_started": ("offered", "accepted"),
                "prompt_submit_attempted": ("accepted", "submitting"),
                "prompt_submitted": ("submitting", "submitted"),
            }
            if event in transitions:
                expected, next_status = transitions[event]
                rank = {"queued": 0, "creating_tab": 1, "offered": 2, "accepted": 3, "submitting": 4, "submitted": 5}
                if current in rank and rank[current] >= rank[next_status]:
                    return {"job_id": job_id, "accepted": True, "status": current}
                if current != expected:
                    return {"job_id": job_id, "accepted": False, "status": current}
            elif event == "failed_before_send":
                if current == "failed_before_send":
                    return {"job_id": job_id, "accepted": True, "status": current}
                if current not in {"creating_tab", "offered", "accepted"}:
                    return {"job_id": job_id, "accepted": False, "status": current}
                next_status = "failed_before_send"
            else:
                if current == "unknown_or_failed":
                    return {"job_id": job_id, "accepted": True, "status": current}
                if current != "submitting":
                    return {"job_id": job_id, "accepted": False, "status": current}
                next_status = "unknown_or_failed"
            if event in {"failed_before_send", "unknown_or_failed"}:
                job["error_code"] = error_code or event
                job["message"] = ""
            if next_status == "submitted":
                job["message"] = ""
                job["submitted_at"] = time.time()
                job["finished_at"] = job["submitted_at"]
            elif next_status in {"failed_before_send", "unknown_or_failed"}:
                job["finished_at"] = time.time()
            elif event == "tab_created":
                job["tab_created_at"] = time.time()
            now = time.monotonic()
            job.update({"status": next_status, "status_at": now, "progress_at": time.time()})
            return {"job_id": job_id, "accepted": True, "status": next_status}

    def fail_closed_tab(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            self._expire_stale_locked()
            job = self._jobs.get(job_id)
            if not job:
                raise BridgeError("Closed tab does not match a known handoff")
            if job["status"] in {"creating_tab", "offered", "accepted"}:
                job.update(
                    {
                        "status": "failed_before_send",
                        "error_code": "tab_closed_before_send",
                        "error": "The extension-owned background tab closed before prompt submission",
                        "message": "",
                        "finished_at": time.time(),
                        "status_at": time.monotonic(),
                    }
                )
            elif job["status"] == "submitting":
                job.update(
                    {
                        "status": "unknown_or_failed",
                        "error_code": "tab_closed_after_submit_attempt",
                        "error": "The background tab closed after submission was attempted; do not retry automatically",
                        "message": "",
                        "finished_at": time.time(),
                        "status_at": time.monotonic(),
                    }
                )
            return {"job_id": job_id, "status": job["status"]}

    def timeout_job(self, job_id: str, *, error_code: str = "handoff_timeout") -> dict[str, Any]:
        with self._lock:
            self._expire_stale_locked()
            job = self._jobs.get(job_id)
            if not job:
                raise BridgeError("Timed-out handoff does not match a known job")
            if error_code == "extension_not_polling" and job["status"] not in {"queued", "creating_tab"}:
                return {"job_id": job_id, "status": job["status"]}
            if job["status"] in {"queued", "creating_tab", "offered", "accepted"}:
                status = "failed_before_send"
                error = (
                    "The browser extension did not poll the queued job; no background ChatGPT tab was created and nothing was sent"
                    if error_code == "extension_not_polling"
                    else "The runner deadline expired before prompt submission was attempted; no submission was confirmed"
                )
            elif job["status"] == "submitting":
                status = "unknown_or_failed"
                error = "The runner deadline expired after submission was attempted; do not retry automatically"
            else:
                return {"job_id": job_id, "status": job["status"]}
            job.update(
                {
                    "status": status,
                    "error_code": error_code,
                    "error": error,
                    "message": "",
                    "finished_at": time.time(),
                    "status_at": time.monotonic(),
                }
            )
            return {"job_id": job_id, "status": status}

    def read_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            self._expire_stale_locked()
            job = self._jobs.get(job_id)
            if not job:
                return None
            return {
                key: job[key]
                for key in (
                    "job_id",
                    "timeline_number",
                    "status",
                    "error",
                    "error_code",
                    "tab_creation_started_at",
                    "tab_created_at",
                    "offered_at",
                    "progress_at",
                    "submitted_at",
                    "finished_at",
                )
                if key in job
            }


BROKER = JobBroker()
DIAGNOSTICS = DiagnosticStore(DEFAULT_DIAGNOSTICS_PATH)


class BridgeRequestHandler(BaseHTTPRequestHandler):
    server_version = "TimelineDefaultBrowserBridge/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        # HTTP logs must not contain prompt contents, private raw URLs, or answers.
        print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {self.client_address[0]} {fmt % args}")

    def _extension_origin(self) -> str:
        origin = self.headers.get("Origin", "")
        if origin and EXTENSION_ORIGIN_RE.fullmatch(origin):
            return origin
        if not origin and self.headers.get("Sec-Fetch-Mode") == "cors" and self.headers.get("Sec-Fetch-Dest") == "empty":
            # Vivaldi can omit Origin on extension service-worker fetches. These
            # browser-controlled fetch metadata headers distinguish an extension
            # request from navigation and no-cors requests. Web-page requests
            # still carry their Origin and are rejected below.
            return ""
        raise BridgeError("Only a browser extension request is allowed on this endpoint")

    def _extension_origin_shape(self) -> str:
        origin = self.headers.get("Origin", "")
        if not origin:
            return "missing"
        if EXTENSION_ORIGIN_RE.fullmatch(origin):
            return "extension_trailing_slash" if origin.endswith("/") else "extension"
        if origin.startswith("chrome-extension://"):
            return "extension_malformed"
        return "other"

    def _fetch_metadata_diagnostics(self) -> dict[str, str]:
        raw_mode = self.headers.get("Sec-Fetch-Mode", "").lower()
        raw_site = self.headers.get("Sec-Fetch-Site", "").lower()
        raw_dest = self.headers.get("Sec-Fetch-Dest", "").lower()
        return {
            "fetch_mode": raw_mode if raw_mode in DIAGNOSTIC_FETCH_MODES else "other",
            "fetch_site": raw_site if raw_site in DIAGNOSTIC_FETCH_SITES else "other",
            "fetch_destination": raw_dest if raw_dest in DIAGNOSTIC_FETCH_DESTINATIONS else "other",
        }

    def _read_json(self, limit: int = MAX_REQUEST_BYTES) -> Any:
        raw_length = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise BridgeError("Request Content-Length is invalid") from exc
        if length < 0 or length > limit:
            raise BridgeError("Request body exceeds the configured size limit")
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BridgeError("Request body is not valid UTF-8 JSON") from exc

    def _write_json(self, status: int, value: dict[str, Any], *, origin: str = "") -> None:
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:
        try:
            origin = self._extension_origin()
        except BridgeError:
            self._write_json(403, {"error": "extension_origin_required"})
            return
        self.send_response(204)
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Vary", "Origin")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/extension/pending":
            try:
                origin = self._extension_origin()
            except BridgeError:
                DIAGNOSTICS.record(
                    {
                        "event": "extension_pending_rejected",
                        "stage": "bridge_poll",
                        "outcome": "failed",
                        "error_code": "extension_origin_rejected",
                        "http_status": 403,
                        "origin_shape": self._extension_origin_shape(),
                        **self._fetch_metadata_diagnostics(),
                    }
                )
                self._write_json(403, {"error": "extension_origin_required"})
                return
            query = urlsplit(self.path).query
            version_match = re.search(r"(?:^|&)extension_version=([^&]+)(?:&|$)", query)
            extension_version = version_match.group(1) if version_match else ""
            if extension_version and not re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){1,3}", extension_version):
                extension_version = ""
            result = BROKER.pending_for_extension(extension_version=extension_version)
            DIAGNOSTICS.record(
                {
                    "event": "extension_pending_polled",
                    "stage": "bridge_poll",
                    "outcome": "offered" if result.get("jobs") else "ready",
                    "job_count": len(result.get("jobs", [])),
                    "origin_shape": self._extension_origin_shape(),
                    **self._fetch_metadata_diagnostics(),
                    **({"extension_version": extension_version} if extension_version else {}),
                }
            )
            self._write_json(200, result, origin=origin)
            return
        if path == "/health":
            self._write_json(200, BROKER.health())
            return
        if path == "/diagnostics":
            query = urlsplit(self.path).query
            limit_match = re.search(r"(?:^|&)limit=(\d+)(?:&|$)", query)
            limit = int(limit_match.group(1)) if limit_match else 100
            try:
                events = DIAGNOSTICS.recent(limit)
            except BridgeError as exc:
                self._write_json(400, {"error": str(exc)})
                return
            self._write_json(200, {"log_path": str(DIAGNOSTICS.path), "events": events})
            return
        if path.startswith("/jobs/"):
            job = BROKER.read_job(path.removeprefix("/jobs/"))
            self._write_json(200 if job else 404, job or {"error": "job_not_found"})
            return
        self._write_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        try:
            if path == "/jobs":
                if self.headers.get("Origin"):
                    raise BridgeError("Job creation is restricted to the local timeline runner")
                payload = self._read_json()
                if not isinstance(payload, dict):
                    raise BridgeError("Job request must be a JSON object")
                result = BROKER.submit(
                    timeline_number=int(payload.get("timeline_number") or 0),
                    message=str(payload.get("message") or ""),
                    project_id=str(payload.get("project_id") or ""),
                )
                DIAGNOSTICS.record(
                    {
                        "event": "runner_job_queued",
                        "stage": "runner",
                        "outcome": "queued",
                        "timeline_number": int(payload.get("timeline_number") or 0),
                        "job_id": result["job_id"],
                    }
                )
                self._write_json(202, result)
                return

            if path.startswith("/jobs/") and path.endswith("/timeout"):
                if self.headers.get("Origin"):
                    raise BridgeError("Job timeout is restricted to the local timeline runner")
                job_id = path.removeprefix("/jobs/").removesuffix("/timeout")
                payload = self._read_json(16_000) if int(self.headers.get("Content-Length", "0") or 0) else {}
                error_code = str(payload.get("error_code") or "handoff_timeout") if isinstance(payload, dict) else "handoff_timeout"
                if error_code not in {"handoff_timeout", "extension_not_polling"}:
                    error_code = "handoff_timeout"
                result = BROKER.timeout_job(job_id, error_code=error_code)
                self._write_json(200, result)
                return

            if path == "/extension/next":
                origin = self._extension_origin()
                payload = self._read_json()
                result = BROKER.poll(payload)
                self._write_json(200, result, origin=origin)
                return

            if path == "/extension/progress":
                origin = self._extension_origin()
                payload = self._read_json(16_000)
                result = BROKER.progress(payload)
                if result.get("accepted"):
                    event_name = str(payload.get("event") or "")
                    diag_event = {
                        "tab_created": ("background_tab_created", "dispatch", "succeeded"),
                        "handoff_started": ("handoff_started", "prepare_conversation", "accepted"),
                        "prompt_submit_attempted": ("prompt_submit_attempted", "submit_prompt", "submitting"),
                        "prompt_submitted": ("prompt_submitted", "submit_prompt", "submitted"),
                        "failed_before_send": ("handoff_failed", "prepare_conversation", "failed_before_send"),
                        "unknown_or_failed": ("handoff_failed", "submit_prompt", "unknown_or_failed"),
                    }.get(event_name)
                    if diag_event:
                        job = BROKER.read_job(result["job_id"]) or {}
                        event, stage, outcome = diag_event
                        diagnostic = {
                            "event": event,
                            "stage": stage,
                            "outcome": outcome,
                            "job_id": result["job_id"],
                        }
                        if job.get("timeline_number") is not None:
                            diagnostic["timeline_number"] = job["timeline_number"]
                        if payload.get("error_code") in DIAGNOSTIC_ERROR_CODES:
                            diagnostic["error_code"] = payload["error_code"]
                        DIAGNOSTICS.record(diagnostic)
                self._write_json(200, result, origin=origin)
                return

            if path == "/extension/tab-closed":
                origin = self._extension_origin()
                payload = self._read_json(16_000)
                if not isinstance(payload, dict):
                    raise BridgeError("Closed-tab payload must be a JSON object")
                result = BROKER.fail_closed_tab(str(payload.get("job_id") or ""))
                job = BROKER.read_job(result["job_id"]) or {}
                diagnostic = {
                    "event": "handoff_failed",
                    "stage": "submit_prompt" if result["status"] == "unknown_or_failed" else "prepare_conversation",
                    "outcome": result["status"],
                    "job_id": result["job_id"],
                    "error_code": job.get("error_code"),
                }
                if job.get("timeline_number") is not None:
                    diagnostic["timeline_number"] = job["timeline_number"]
                DIAGNOSTICS.record(diagnostic)
                self._write_json(200, result, origin=origin)
                return

            if path == "/extension/diagnostic":
                origin = self._extension_origin()
                payload = self._read_json(16_000)
                event = DIAGNOSTICS.record(payload)
                self._write_json(202, {"accepted": True, "timestamp": event["timestamp"]}, origin=origin)
                return

        except OSError:
            origin = self.headers.get("Origin", "") if EXTENSION_ORIGIN_RE.fullmatch(self.headers.get("Origin", "")) else ""
            self._write_json(500, {"error": "diagnostic_log_unavailable"}, origin=origin)
            return
        except (BridgeError, TypeError, ValueError) as exc:
            status = 403 if "extension request" in str(exc) or "extension_origin_required" in str(exc) else 400
            origin = self.headers.get("Origin", "") if EXTENSION_ORIGIN_RE.fullmatch(self.headers.get("Origin", "")) else ""
            self._write_json(status, {"error": str(exc)}, origin=origin)
            return
        self._write_json(404, {"error": "not_found"})


class LoopbackHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> None:
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise BridgeError("The default-browser bridge host must be a loopback IP address") from exc
    if not address.is_loopback:
        raise BridgeError("The default-browser bridge may only bind to loopback")
    server = LoopbackHTTPServer((host, int(port)), BridgeRequestHandler)
    print(f"Default-browser ChatGPT bridge listening on http://{host}:{port}", flush=True)
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Local bridge between the timeline SOP and the default browser")
    subparsers = parser.add_subparsers(dest="command", required=True)
    serve_parser = subparsers.add_parser("serve")
    serve_parser.add_argument("--host", default=DEFAULT_HOST)
    serve_parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()
    serve(args.host, args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
