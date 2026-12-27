from __future__ import annotations

import argparse
import collections
import hashlib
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

if __package__:
    from . import timeline_songlist_download as songlists
else:
    import timeline_songlist_download as songlists


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18765
MAX_REQUEST_BYTES = 2_000_000
EXTENSION_ORIGIN_RE = re.compile(r"^chrome-extension://[a-p]{32}/?$")
EXTENSION_HEARTBEAT_TTL_SECONDS = 75.0
CHATGPT_PAGE_STATUS_TTL_SECONDS = 10.0
# The extension checks its local relay on a 30-second alarm. Keep a queued tab
# request alive for one full polling interval plus a small scheduling margin.
TAB_CREATION_TIMEOUT_SECONDS = 45.0
TAB_PAGE_READY_TIMEOUT_SECONDS = 45.0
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
ASR_TIMESTAMP_RUNS_ROOT = Path(
    r"G:\codex-work\song_serch_lyrics\run_artifacts\single_video_timestamps"
).resolve()
DIAGNOSTIC_EVENTS = {
    "extension_worker_started",
    "content_script_loaded",
    "page_probe",
    "bridge_request_failed",
    "job_offered",
    "background_tab_created",
    "background_tab_attached",
    "job_accepted",
    "handoff_started",
    "composer_fill_checked",
    "prompt_submit_attempted",
    "prompt_submitted",
    "chatgpt_api_request_started",
    "chatgpt_api_response",
    "handoff_failed",
    "runner_job_queued",
    "runner_tab_open_requested",
    "background_tab_open_failed",
    "chatgpt_tab_page_ready",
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
    "prepare_tab",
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
    "composer_text_mismatch",
    "composer_has_draft",
    "project_unavailable",
    "new_conversation_failed",
    "send_button_missing",
    "chatgpt_dom_error",
    "chatgpt_submit_unconfirmed",
    "chatgpt_http_error",
    "tab_closed_before_send",
    "tab_closed_after_submit_attempt",
    "handoff_timeout",
    "extension_not_polling",
    "tab_creation_unconfirmed",
    "tab_preparation_missing",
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
    "chatgpt_api_2xx",
    "chatgpt_api_rejection",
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
        "tab_request_id",
        "page_host",
        "visible",
        "has_composer",
        "composer_empty",
        "request_observed",
        "composer_text_match",
        "http_status",
        "job_count",
        "tab_request_count",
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
        "expected_text_length",
        "composer_text_length",
        "message_match",
        "send_button_present",
        "send_button_enabled",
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
            "request_observed",
            "composer_text_match",
            "message_match",
            "route_changed",
            "stop_control_present",
            "send_button_present",
            "send_button_enabled",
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

        for field in ("expected_text_length", "composer_text_length"):
            value = payload.get(field)
            if value is not None:
                if not isinstance(value, int) or not 0 <= value <= 2_000_000:
                    raise BridgeError(f"Diagnostic {field} is outside 0–2000000")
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

        tab_request_id = payload.get("tab_request_id")
        if tab_request_id is not None:
            tab_request_id = str(tab_request_id)
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", tab_request_id):
                raise BridgeError("Diagnostic tab request ID is invalid")
            event["tab_request_id"] = tab_request_id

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

        tab_request_count = payload.get("tab_request_count")
        if tab_request_count is not None:
            if not isinstance(tab_request_count, int) or not 0 <= tab_request_count <= 100:
                raise BridgeError("Diagnostic tab request count is outside 0–100")
            event["tab_request_count"] = tab_request_count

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

    def __init__(self, *, allowed_answer_root: Path = ASR_TIMESTAMP_RUNS_ROOT) -> None:
        self._lock = threading.RLock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._client_requests: dict[str, dict[str, str]] = {}
        self._client_tab_requests: dict[str, dict[str, str]] = {}
        self._allowed_answer_root = Path(allowed_answer_root).resolve()
        self._queue: collections.deque[str] = collections.deque()
        self._tab_requests: dict[str, dict[str, Any]] = {}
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
        for request in self._tab_requests.values():
            if request.get("status") not in {"queued", "creating_tab", "tab_created"}:
                continue
            status_at = float(request.get("status_at") or request.get("created_monotonic") or current)
            age = max(0.0, current - status_at)
            limit = TAB_CREATION_TIMEOUT_SECONDS if request.get("status") in {"queued", "creating_tab"} else TAB_PAGE_READY_TIMEOUT_SECONDS
            if age >= limit:
                request.update(
                    {
                        "status": "failed_before_send",
                        "error_code": "tab_creation_unconfirmed" if request.get("status") != "tab_created" else "composer_missing",
                        "error": "The explicitly requested background ChatGPT tab did not become page-ready; no prompt was sent",
                        "finished_at": time.time(),
                        "status_at": current,
                    }
                )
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
                        "error_code": "offer_ack_timeout",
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
                        "error_code": "accepted_submit_timeout",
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
                "songlist_download": True,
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

    def request_tab(
        self,
        *,
        timeline_number: int,
        client_request_id: str = "",
        allow_composer_draft_replace: bool = False,
    ) -> dict[str, str]:
        if not isinstance(timeline_number, int) or not 1 <= timeline_number <= 999:
            raise BridgeError("Timeline number is outside 1–999")
        client_key = str(client_request_id or "").strip()
        if client_key and not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", client_key):
            raise BridgeError("Client tab request identifier contains unsupported characters")
        with self._lock:
            if client_key:
                previous = self._client_tab_requests.get(client_key)
                if previous:
                    if previous["timeline_number"] != str(timeline_number):
                        raise BridgeError("Client tab request identifier was reused for another timeline")
                    existing = self._tab_requests.get(previous["request_id"])
                    if not existing:
                        raise BridgeError("The prior tab request is no longer available; do not create a replacement")
                    if bool(existing.get("allow_composer_draft_replace")) != bool(allow_composer_draft_replace):
                        raise BridgeError("Client tab request identifier was reused with a different composer policy")
                    return {
                        "request_id": previous["request_id"],
                        "status": str(existing["status"]),
                        "idempotent_replay": "true",
                    }
            request_id = secrets.token_urlsafe(18)
            now = time.monotonic()
            self._tab_requests[request_id] = {
                "request_id": request_id,
                "timeline_number": timeline_number,
                "status": "queued",
                "created_at": time.time(),
                "created_monotonic": now,
                "status_at": now,
                "allow_composer_draft_replace": bool(allow_composer_draft_replace),
            }
            if client_key:
                self._client_tab_requests[client_key] = {
                    "request_id": request_id,
                    "timeline_number": str(timeline_number),
                }
            return {"request_id": request_id, "status": "queued"}

    def pending_tab_requests(self, *, extension_version: str = "") -> list[dict[str, Any]]:
        with self._lock:
            self._expire_stale_locked()
            requests: list[dict[str, Any]] = []
            now = time.monotonic()
            for request in self._tab_requests.values():
                if request.get("status") != "queued":
                    continue
                request.update(
                    {
                        "status": "creating_tab",
                        "status_at": now,
                        "tab_creation_started_at": time.time(),
                        "extension_version": extension_version or None,
                    }
                )
                item = {"request_id": request["request_id"], "timeline_number": request["timeline_number"]}
                if request.get("allow_composer_draft_replace") is True:
                    item["allow_composer_draft_replace"] = True
                if extension_version:
                    item["extension_version"] = extension_version
                requests.append(item)
            return requests

    def tab_progress(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise BridgeError("Tab progress payload must be a JSON object")
        request_id = str(payload.get("request_id") or "")
        event = str(payload.get("event") or "")
        error_code = str(payload.get("error_code") or "")
        extension_version = str(payload.get("extension_version") or "")
        if extension_version and not re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){1,3}", extension_version):
            extension_version = ""
        if event not in {"tab_created", "page_ready", "failed_before_send"}:
            raise BridgeError("Tab progress event is unsupported")
        if error_code and error_code not in DIAGNOSTIC_ERROR_CODES:
            raise BridgeError("Tab progress error code is unsupported")
        with self._lock:
            self._expire_stale_locked()
            request = self._tab_requests.get(request_id)
            if not request:
                raise BridgeError("Tab progress does not match a known request")
            if extension_version:
                request["extension_version"] = extension_version
            status = str(request["status"])
            if event == "tab_created":
                if status != "creating_tab":
                    return {"request_id": request_id, "accepted": False, "status": status}
                request.update({"status": "tab_created", "tab_created_at": time.time(), "status_at": time.monotonic()})
            elif event == "page_ready":
                if status != "tab_created":
                    return {"request_id": request_id, "accepted": False, "status": status}
                if payload.get("has_composer") is not True or (
                    payload.get("composer_empty") is not True
                    and request.get("allow_composer_draft_replace") is not True
                ):
                    return {"request_id": request_id, "accepted": False, "status": status}
                request.update({"status": "ready", "page_ready_at": time.time(), "status_at": time.monotonic()})
            else:
                if status not in {"creating_tab", "tab_created"}:
                    return {"request_id": request_id, "accepted": status == "failed_before_send", "status": status}
                request.update(
                    {
                        "status": "failed_before_send",
                        "error_code": error_code or "runtime_unavailable",
                        "error": (
                            "The prepared ChatGPT composer contains an unsent draft; it was preserved and no prompt was sent"
                            if error_code == "composer_has_draft"
                            else "The explicitly requested background ChatGPT tab could not be prepared; no prompt was sent"
                        ),
                        "finished_at": time.time(),
                        "status_at": time.monotonic(),
                    }
                )
            return {"request_id": request_id, "accepted": True, "status": request["status"]}

    def read_tab_request(self, request_id: str) -> dict[str, Any] | None:
        with self._lock:
            self._expire_stale_locked()
            request = self._tab_requests.get(request_id)
            if not request:
                return None
            return {
                key: request[key]
                for key in (
                    "request_id", "timeline_number", "status", "error", "error_code",
                    "tab_creation_started_at", "tab_created_at", "page_ready_at", "finished_at", "job_id",
                    "extension_version",
                )
                if key in request
            }

    def timeout_tab_request(self, request_id: str) -> dict[str, Any] | None:
        with self._lock:
            request = self._tab_requests.get(request_id)
            if not request:
                return None
            if request.get("status") in {"queued", "creating_tab", "tab_created"}:
                request.update(
                    {
                        "status": "failed_before_send",
                        "error_code": "handoff_timeout",
                        "error": "The requested background ChatGPT tab did not become ready before the deadline; no prompt was sent",
                        "finished_at": time.time(),
                        "status_at": time.monotonic(),
                    }
                )
            return self.read_tab_request(request_id)

    def submit(
        self,
        *,
        timeline_number: int,
        message: str,
        project_id: str = "",
        prepared_tab_request_id: str = "",
        client_request_id: str = "",
        capture_answer: bool = False,
        allow_composer_draft_replace: bool = False,
        answer_output_path: str = "",
    ) -> dict[str, str]:
        text = str(message or "")
        if not text.strip() or len(text) > 100_000:
            raise BridgeError("ChatGPT handoff message is empty or exceeds 100,000 characters")
        if not isinstance(timeline_number, int) or not 1 <= timeline_number <= 999:
            raise BridgeError("Timeline number is outside 1–999")
        project = str(project_id or "").strip()
        if project and not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", project):
            raise BridgeError("Configured ChatGPT Project ID contains unsupported characters")
        client_key = str(client_request_id or "").strip()
        if client_key and not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", client_key):
            raise BridgeError("Client request identifier contains unsupported characters")
        capture_answer = bool(capture_answer)
        resolved_answer_path: Path | None = None
        if capture_answer:
            candidate = Path(str(answer_output_path or "")).resolve()
            try:
                candidate.relative_to(self._allowed_answer_root)
            except ValueError as exc:
                raise BridgeError("Answer capture path must be inside the ASR timestamp run directory") from exc
            if not candidate.parent.is_dir():
                raise BridgeError("Answer capture directory must already exist")
            resolved_answer_path = candidate
        elif answer_output_path:
            raise BridgeError("Answer output path requires capture_answer=true")

        request_fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "timeline_number": timeline_number,
                    "message": text,
                    "project_id": project,
                    "prepared_tab_request_id": prepared_tab_request_id,
                    "capture_answer": capture_answer,
                    "allow_composer_draft_replace": bool(allow_composer_draft_replace),
                    "answer_output_path": str(resolved_answer_path or ""),
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        with self._lock:
            if client_key:
                prior = self._client_requests.get(client_key)
                if prior:
                    if prior["fingerprint"] != request_fingerprint:
                        raise BridgeError("Client request identifier was reused with different handoff content")
                    existing = self._jobs.get(prior["job_id"])
                    if not existing:
                        raise BridgeError("The prior handoff outcome is no longer available; do not create a replacement job")
                    return {
                        "job_id": existing["job_id"],
                        "status": existing["status"],
                        "idempotent_replay": "true",
                    }
            if capture_answer and resolved_answer_path is not None:
                if resolved_answer_path.exists():
                    raise BridgeError("Answer capture destination already exists")
                if any(
                    job.get("answer_output_path") == str(resolved_answer_path)
                    for job in self._jobs.values()
                ):
                    raise BridgeError("Answer capture destination is already assigned to another job")
            if prepared_tab_request_id:
                tab_request = self._tab_requests.get(prepared_tab_request_id)
                if (
                    not tab_request
                    or tab_request.get("status") != "ready"
                    or tab_request.get("timeline_number") != timeline_number
                ):
                    raise BridgeError("Prompt job requires a page-ready background tab request for the same timeline")
                if bool(allow_composer_draft_replace) != bool(tab_request.get("allow_composer_draft_replace")):
                    raise BridgeError("Prompt job composer policy must match its prepared tab")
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
                "capture_answer": capture_answer,
                "answer_output_path": str(resolved_answer_path or ""),
                "answer_capture_status": "pending" if capture_answer else "not_requested",
                "answer_captured_at": None,
                "answer_sha256": None,
                "answer_bytes": None,
                "conversation_url": "",
                "error": "",
                "allow_composer_draft_replace": bool(allow_composer_draft_replace),
                "prepared_tab_request_id": prepared_tab_request_id,
                "extension_version": (
                    str(self._tab_requests[prepared_tab_request_id].get("extension_version") or "")
                    if prepared_tab_request_id
                    else ""
                ),
            }
            if prepared_tab_request_id:
                self._tab_requests[prepared_tab_request_id]["job_id"] = job_id
                self._tab_requests[prepared_tab_request_id]["status"] = "attached_to_job"
            self._queue.append(job_id)
            result = {"job_id": job_id, "status": "queued"}
            if prepared_tab_request_id:
                result["prepared_tab_request_id"] = prepared_tab_request_id
                if self._jobs[job_id]["extension_version"]:
                    result["extension_version"] = self._jobs[job_id]["extension_version"]
            if client_key:
                self._client_requests[client_key] = {
                    "fingerprint": request_fingerprint,
                    "job_id": job_id,
                }
            return result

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
                item = {"job_id": job["job_id"], "timeline_number": job["timeline_number"]}
                if job.get("capture_answer"):
                    item["capture_answer"] = True
                if job.get("allow_composer_draft_replace") is True:
                    item["allow_composer_draft_replace"] = True
                if job.get("prepared_tab_request_id"):
                    item["prepared_tab_request_id"] = job["prepared_tab_request_id"]
                jobs.append(item)
            self._last_pending_job_count = len(jobs)
            tab_requests = self.pending_tab_requests(extension_version=extension_version)
            result: dict[str, Any] = {"jobs": jobs}
            if tab_requests:
                result["tab_requests"] = tab_requests
            return result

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
                "ready": bool(is_chatgpt and page_status.get("has_composer") and page_status.get("composer_empty")),
                "composer_empty": bool(page_status.get("composer_empty")),
                "page_host": "chatgpt.com" if is_chatgpt else "other",
            }
            requested_job_id = str(page_status.get("job_id") or "")
            if not is_chatgpt or not page_status.get("has_composer"):
                return {"job": None}
            job = self._jobs.get(requested_job_id)
            if not job or job["status"] != "offered":
                return {"job": None}
            if (
                not page_status.get("composer_empty")
                and job.get("allow_composer_draft_replace") is not True
            ):
                return {"job": None}
            job["content_seen_at"] = time.time()
            extension_job = {
                "job_id": requested_job_id,
                "timeline_number": job["timeline_number"],
                "message": job["message"],
                "project_id": str(job.get("project_id") or ""),
            }
            if job.get("capture_answer") is True:
                extension_job["capture_answer"] = True
            if job.get("allow_composer_draft_replace") is True:
                extension_job["allow_composer_draft_replace"] = True
            return {"job": extension_job}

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
            "chatgpt_api_response",
            "failed_before_send",
            "unknown_or_failed",
        }
        if event not in supported_events:
            raise BridgeError("Browser progress event is unsupported")
        error_code = str(payload.get("error_code") or "")
        if error_code and error_code not in DIAGNOSTIC_ERROR_CODES:
            raise BridgeError("Browser progress error code is unsupported")
        submission_proof = str(payload.get("submission_proof") or "")
        if submission_proof and submission_proof not in DIAGNOSTIC_SUBMISSION_PROOFS:
            raise BridgeError("Browser progress submission proof is unsupported")
        http_status = payload.get("http_status")
        if http_status is not None and (not isinstance(http_status, int) or not 100 <= http_status <= 599):
            raise BridgeError("Browser progress HTTP status is invalid")
        if event == "chatgpt_api_response":
            if submission_proof == "chatgpt_api_2xx" and not (isinstance(http_status, int) and 200 <= http_status < 300):
                raise BridgeError("Successful ChatGPT response proof requires a 2xx status")
            if submission_proof == "chatgpt_api_rejection" and not (isinstance(http_status, int) and 300 <= http_status < 600):
                raise BridgeError("Rejected ChatGPT response proof requires a 3xx, 4xx, or 5xx status")
            if submission_proof not in {"chatgpt_api_2xx", "chatgpt_api_rejection"}:
                raise BridgeError("ChatGPT response proof is missing")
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
            if event == "chatgpt_api_response":
                if submission_proof == "chatgpt_api_2xx":
                    if current == "submitted":
                        return {"job_id": job_id, "accepted": True, "status": current,
                                "submission_proof": job.get("submission_proof"), "http_status": job.get("http_status")}
                    if current not in {"submitting", "unknown_or_failed"}:
                        return {"job_id": job_id, "accepted": False, "status": current}
                    next_status = "submitted"
                else:
                    if current == "rejected_by_server":
                        return {"job_id": job_id, "accepted": True, "status": current,
                                "submission_proof": job.get("submission_proof"), "http_status": job.get("http_status")}
                    if current not in {"submitting", "unknown_or_failed"}:
                        return {"job_id": job_id, "accepted": False, "status": current}
                    next_status = "rejected_by_server"
            elif event in transitions:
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
                if current in {"unknown_or_failed", "submitted", "rejected_by_server"}:
                    return {"job_id": job_id, "accepted": True, "status": current,
                            "submission_proof": job.get("submission_proof"), "http_status": job.get("http_status")}
                if current != "submitting":
                    return {"job_id": job_id, "accepted": False, "status": current}
                next_status = "unknown_or_failed"
            if event in {"failed_before_send", "unknown_or_failed"}:
                job["error_code"] = error_code or event
                job["message"] = ""
            if submission_proof:
                job["submission_proof"] = submission_proof
            if http_status is not None:
                job["http_status"] = http_status
            if event == "chatgpt_api_response" and next_status == "rejected_by_server":
                job["error_code"] = "chatgpt_http_error"
                job["message"] = ""
            if next_status == "submitted":
                job["message"] = ""
                job["submitted_at"] = time.time()
                job["finished_at"] = job["submitted_at"]
                job.pop("error", None)
                job.pop("error_code", None)
            elif next_status in {"failed_before_send", "unknown_or_failed", "rejected_by_server"}:
                job["finished_at"] = time.time()
            elif event == "tab_created":
                job["tab_created_at"] = time.time()
            now = time.monotonic()
            job.update({"status": next_status, "status_at": now, "progress_at": time.time()})
            return {
                "job_id": job_id,
                "accepted": True,
                "status": next_status,
                "submission_proof": job.get("submission_proof"),
                "http_status": job.get("http_status"),
            }

    def capture_answer(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise BridgeError("Answer capture payload must be a JSON object")
        job_id = str(payload.get("job_id") or "")
        answer = str(payload.get("answer") or "")
        answer_bytes = answer.encode("utf-8")
        if not answer.strip():
            raise BridgeError("Captured ChatGPT answer is empty")
        if len(answer_bytes) > 500_000:
            raise BridgeError("Captured ChatGPT answer exceeds the 500 KB limit")
        answer_sha256 = hashlib.sha256(answer_bytes).hexdigest()
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job.get("status") != "submitted":
                raise BridgeError("Answer capture must match a submitted ChatGPT job")
            if not job.get("capture_answer") or not job.get("answer_output_path"):
                raise BridgeError("This ChatGPT job did not request answer capture")
            if job.get("answer_capture_status") == "captured":
                if job.get("answer_sha256") != answer_sha256:
                    raise BridgeError("A different answer was already captured for this ChatGPT job")
                return {
                    "job_id": job_id,
                    "accepted": True,
                    "status": "captured",
                    "answer_sha256": answer_sha256,
                    "answer_bytes": len(answer_bytes),
                    "idempotent_replay": True,
                }

            path = Path(job["answer_output_path"])
            try:
                path.relative_to(self._allowed_answer_root)
            except ValueError as exc:
                raise BridgeError("Stored answer capture path is outside the allowed run directory") from exc
            if path.exists():
                raise BridgeError("Answer capture destination already exists")
            temporary = path.with_name(f".{path.name}.{job_id}.tmp")
            try:
                with temporary.open("xb") as stream:
                    stream.write(answer_bytes)
                    stream.flush()
                temporary.replace(path)
            except OSError as exc:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
                raise BridgeError("Could not persist the captured answer to its run directory") from exc
            captured_at = time.time()
            job.update(
                {
                    "answer_capture_status": "captured",
                    "answer_captured_at": captured_at,
                    "answer_sha256": answer_sha256,
                    "answer_bytes": len(answer_bytes),
                }
            )
            return {
                "job_id": job_id,
                "accepted": True,
                "status": "captured",
                "answer_sha256": answer_sha256,
                "answer_bytes": len(answer_bytes),
                "answer_captured_at": captured_at,
            }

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
                    "prepared_tab_request_id",
                    "extension_version",
                    "offered_at",
                    "progress_at",
                    "submitted_at",
                    "finished_at",
                    "submission_proof",
                    "http_status",
                    "answer_capture_status",
                    "answer_captured_at",
                    "answer_sha256",
                    "answer_bytes",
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
            tab_request_count = len(result.get("tab_requests", []))
            DIAGNOSTICS.record(
                {
                    "event": "extension_pending_polled",
                    "stage": "bridge_poll",
                    "outcome": "offered" if result.get("jobs") or tab_request_count else "ready",
                    "job_count": len(result.get("jobs", [])),
                    "tab_request_count": tab_request_count,
                    "origin_shape": self._extension_origin_shape(),
                    **self._fetch_metadata_diagnostics(),
                    **({"extension_version": extension_version} if extension_version else {}),
                }
            )
            if extension_version and tuple(map(int, extension_version.split("."))) >= (1, 6, 1):
                try:
                    pending = songlists.pending_downloads()
                    if pending:
                        result["songlists"] = pending
                except OSError:
                    pass  # Attachment collection must not consume a pending send or tab request.
            self._write_json(200, result, origin=origin)
            return
        if path.startswith("/tabs/prepare/"):
            request_id = path.removeprefix("/tabs/prepare/")
            if request_id.endswith("/timeout"):
                self._write_json(404, {"error": "not_found"})
                return
            request = BROKER.read_tab_request(request_id)
            self._write_json(200 if request else 404, request or {"error": "tab_request_not_found"})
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
                prepared_tab_request_id = str(payload.get("prepared_tab_request_id") or "")
                if not prepared_tab_request_id:
                    raise BridgeError("A page-ready background ChatGPT tab must be requested before queuing a prompt")
                result = BROKER.submit(
                    timeline_number=int(payload.get("timeline_number") or 0),
                    message=str(payload.get("message") or ""),
                    project_id=str(payload.get("project_id") or ""),
                    prepared_tab_request_id=prepared_tab_request_id,
                    client_request_id=str(payload.get("client_request_id") or ""),
                    capture_answer=payload.get("capture_answer") is True,
                    allow_composer_draft_replace=payload.get("allow_composer_draft_replace") is True,
                    answer_output_path=str(payload.get("answer_output_path") or ""),
                )
                if result.get("idempotent_replay") != "true":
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

            if path == "/tabs/prepare":
                if self.headers.get("Origin"):
                    raise BridgeError("Background tab preparation is restricted to the local timeline runner")
                payload = self._read_json(16_000)
                if not isinstance(payload, dict):
                    raise BridgeError("Tab preparation request must be a JSON object")
                timeline_number = int(payload.get("timeline_number") or 0)
                result = BROKER.request_tab(
                    timeline_number=timeline_number,
                    client_request_id=str(payload.get("client_request_id") or ""),
                    allow_composer_draft_replace=payload.get("allow_composer_draft_replace") is True,
                )
                DIAGNOSTICS.record(
                    {
                        "event": "runner_tab_open_requested",
                        "stage": "runner",
                        "outcome": "queued",
                        "timeline_number": timeline_number,
                        "tab_request_id": result["request_id"],
                    }
                )
                self._write_json(202, result)
                return

            if path.startswith("/tabs/prepare/") and path.endswith("/timeout"):
                if self.headers.get("Origin"):
                    raise BridgeError("Tab preparation timeout is restricted to the local timeline runner")
                request_id = path.removeprefix("/tabs/prepare/").removesuffix("/timeout")
                result = BROKER.timeout_tab_request(request_id)
                self._write_json(200 if result else 404, result or {"error": "tab_request_not_found"})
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

            if path == "/extension/songlist-progress":
                origin = self._extension_origin()
                payload = self._read_json(2048)
                if not isinstance(payload, dict):
                    raise BridgeError("Invalid songlist progress")
                self._write_json(200, songlists.browser_progress(payload), origin=origin)
                return

            if path == "/extension/answer":
                origin = self._extension_origin()
                payload = self._read_json(600_000)
                result = BROKER.capture_answer(payload)
                self._write_json(200, result, origin=origin)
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
                        "tab_created": ("background_tab_attached", "dispatch", "succeeded"),
                        "handoff_started": ("handoff_started", "prepare_conversation", "accepted"),
                        "prompt_submit_attempted": ("prompt_submit_attempted", "submit_prompt", "submitting"),
                        "prompt_submitted": ("prompt_submitted", "submit_prompt", "submitted"),
                        "chatgpt_api_response": (
                            "chatgpt_api_response",
                            "submit_prompt",
                            "succeeded" if result.get("status") == "submitted" else "failed",
                        ),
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
                        if job.get("extension_version"):
                            diagnostic["extension_version"] = job["extension_version"]
                        if job.get("submission_proof"):
                            diagnostic["submission_proof"] = job["submission_proof"]
                        if job.get("http_status") is not None:
                            diagnostic["http_status"] = job["http_status"]
                        error_code = payload.get("error_code") or job.get("error_code")
                        if error_code in DIAGNOSTIC_ERROR_CODES:
                            diagnostic["error_code"] = error_code
                        DIAGNOSTICS.record(diagnostic)
                self._write_json(200, result, origin=origin)
                return

            if path == "/extension/tab-progress":
                origin = self._extension_origin()
                payload = self._read_json(16_000)
                result = BROKER.tab_progress(payload)
                if result.get("accepted"):
                    event_name = str(payload.get("event") or "")
                    event_map = {
                        "tab_created": ("background_tab_created", "succeeded"),
                        "page_ready": ("chatgpt_tab_page_ready", "ready"),
                        "failed_before_send": ("background_tab_open_failed", "failed"),
                    }
                    event, outcome = event_map[event_name]
                    request = BROKER.read_tab_request(result["request_id"]) or {}
                    diagnostic = {
                        "event": event,
                        "stage": "prepare_tab",
                        "outcome": outcome,
                        "tab_request_id": result["request_id"],
                    }
                    if request.get("timeline_number") is not None:
                        diagnostic["timeline_number"] = request["timeline_number"]
                    if request.get("extension_version"):
                        diagnostic["extension_version"] = request["extension_version"]
                    if payload.get("error_code") in DIAGNOSTIC_ERROR_CODES:
                        diagnostic["error_code"] = payload["error_code"]
                    if isinstance(payload.get("has_composer"), bool):
                        diagnostic["has_composer"] = payload["has_composer"]
                    if isinstance(payload.get("composer_empty"), bool):
                        diagnostic["composer_empty"] = payload["composer_empty"]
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
                if job.get("extension_version"):
                    diagnostic["extension_version"] = job["extension_version"]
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
