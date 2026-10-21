import io
import json
from types import SimpleNamespace

from app.transcribe import distributed


def test_mac_session_reconciles_missing_task_finished_and_deduplicates_late_event():
    session = distributed._MacWhisperSession.__new__(distributed._MacWhisperSession)
    session.host = "mac"
    session.job_id = "job-123"
    session.process = SimpleNamespace(stdin=io.StringIO())
    session.stderr_lines = distributed.queue.Queue()
    session.stderr_tail = []
    session.ready = True
    session.remote_created = True
    session.current_progress_callback = None
    session.current_batch_number = None
    session.task_batch_numbers = {}
    session.reported_task_finished_ids = set()
    events = []
    payload = {
        "items": [
            {"task_id": "already-reported", "source_name": "a.wav", "status": "complete"},
            {
                "task_id": "missing-event",
                "source_name": "b.wav",
                "status": "complete",
                "audio_seconds": 42.0,
                "inference_seconds": 8.5,
                "retry_count": 0,
                "device": "mps",
            },
        ]
    }
    response = {"id": "job-123-4", "ok": True, "return_code": 0, "payload": payload}

    def read_control(_timeout_seconds):
        session.stderr_lines.put(
            distributed.REMOTE_EVENT_PREFIX
            + json.dumps(
                {
                    "event": "task_finished",
                    "host": "mac",
                    "task_id": "already-reported",
                    "status": "complete",
                }
            )
        )
        session._drain_stderr()
        return response

    session._read_control = read_control
    result = session.submit_batch(
        batch_number=4,
        manifest_path="/tmp/job.json",
        output_dir="/tmp/output",
        timeout_seconds=10,
        progress_callback=events.append,
    )

    assert result["payload"] is payload
    finished = [event for event in events if event.get("event") == "task_finished"]
    assert [event["task_id"] for event in finished] == ["already-reported", "missing-event"]
    assert finished[0]["batch_number"] == 4
    assert finished[1]["batch_number"] == 4
    assert finished[1]["reconciled_from_worker_result"] is True
    assert finished[1]["inference_seconds"] == 8.5

    session.current_progress_callback = events.append
    session.current_batch_number = 5
    session.stderr_lines.put(
        distributed.REMOTE_EVENT_PREFIX
        + json.dumps(
            {
                "event": "task_finished",
                "host": "mac",
                "task_id": "missing-event",
                "status": "complete",
            }
        )
    )
    session._drain_stderr()

    finished = [event for event in events if event.get("event") == "task_finished"]
    assert len(finished) == 2
    assert finished[-1]["batch_number"] == 4
