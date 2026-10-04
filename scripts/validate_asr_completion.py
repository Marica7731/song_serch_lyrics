"""Validate a completed audio-first run before normalizing a CUDA teardown exit.

The Windows faster-whisper worker can finish all files and still leave the
parent Python process with 0xC0000409 during CUDA interpreter teardown.  This
validator is deliberately fail-closed: a non-zero wrapper exit is normalized
only when the persisted run JSON, materialization manifest, SRT files, prompt
files, and synchronized precheck all describe the same complete batch.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any


CUDA_TEARDOWN_EXIT_CODES = {-1073740791, 3221226505}
PLACEHOLDER_MARKERS = ("正在生成中", "placeholder", "ASR 未完成", "转写失败", "转写超时")
TEXT_RE = re.compile(r"[A-Za-z\u3040-\u30ff\u3400-\u9fff]")


class CompletionValidationError(ValueError):
    """Raised when a persisted run cannot be proven complete."""


def _load_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CompletionValidationError(f"cannot read JSON {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise CompletionValidationError(f"JSON root is not an object: {path}")
    return payload


def _find_final_run_json(text: str) -> dict[str, Any]:
    decoder = json.JSONDecoder()
    candidates: list[dict[str, Any]] = []
    for match in re.finditer(r"\{\s*\"root_dir\"\s*:", text):
        try:
            payload, _end = decoder.raw_decode(text[match.start() :])
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and {
            "results",
            "precheck_snapshot",
            "precheck",
        }.issubset(payload):
            candidates.append(payload)
    if not candidates:
        raise CompletionValidationError("persistent log has no complete workflow JSON")
    return candidates[-1]


def _read_exit_code(text: str) -> int:
    matches = re.findall(r"\[wrapper\] exit_code=(-?\d+)", text)
    if not matches:
        raise CompletionValidationError("persistent log has no wrapper exit code")
    try:
        return int(matches[-1])
    except ValueError as exc:  # pragma: no cover - regex already constrains this.
        raise CompletionValidationError("invalid wrapper exit code") from exc


def _is_nonempty_file(path_value: str | Path) -> bool:
    path = Path(path_value)
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _usable_srt(path: Path) -> bool:
    if not _is_nonempty_file(path):
        return False
    try:
        lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return False
    for line in lines:
        value = line.strip()
        if not value or value.isdigit() or "-->" in value:
            continue
        if TEXT_RE.search(value):
            return True
    return False


def _under(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def _manifest_for_run(precheck_snapshot: Path, final_json: dict[str, Any]) -> Path:
    candidates: list[Path] = []
    for result in final_json.get("results", []):
        if isinstance(result, dict):
            for key in ("output_root", "root_dir"):
                value = str(result.get(key) or "").strip()
                if value:
                    path = Path(value)
                    candidates.extend(
                        [path / "materialized_audio_slices.json", path.parent / "materialized_audio_slices.json"]
                    )
    candidates.extend(
        [
            precheck_snapshot.parent / "materialized_audio_slices.json",
            precheck_snapshot.parent.parent / "materialized_audio_slices.json",
            precheck_snapshot.parent.parent.parent / "materialized_audio_slices.json",
        ]
    )
    seen: set[Path] = set()
    for candidate in candidates:
        candidate = candidate.resolve()
        if candidate in seen or not candidate.is_file():
            continue
        seen.add(candidate)
        try:
            payload = _load_json(candidate)
        except CompletionValidationError:
            continue
        if payload.get("status") == "complete" and isinstance(payload.get("results"), list):
            return candidate
    raise CompletionValidationError("complete materialization manifest not found")


def _validate_manifest(manifest_path: Path) -> tuple[dict[str, Any], set[str]]:
    manifest = _load_json(manifest_path)
    results = manifest.get("results")
    planned = int(manifest.get("planned") or 0)
    completed = int(manifest.get("completed") or 0)
    if manifest.get("status") != "complete":
        raise CompletionValidationError(f"materialization status is not complete: {manifest.get('status')!r}")
    if planned <= 0 or planned != completed or planned != len(results or []):
        raise CompletionValidationError(
            f"materialization counts are inconsistent: planned={planned} completed={completed} results={len(results or [])}"
        )
    outputs: set[str] = set()
    work_root = manifest_path.parent.resolve()
    for index, row in enumerate(results, 1):
        if not isinstance(row, dict):
            raise CompletionValidationError(f"manifest result {index} is not an object")
        output = Path(str(row.get("output") or "")).resolve()
        if not _under(output, work_root):
            raise CompletionValidationError(f"manifest output escapes external ASR work root: {output}")
        if output.as_posix().casefold() in outputs:
            raise CompletionValidationError(f"duplicate manifest output: {output}")
        outputs.add(output.as_posix().casefold())
        if row.get("status") not in {"created", "existing"} or not _is_nonempty_file(output):
            raise CompletionValidationError(f"manifest output {index} is not a non-empty usable WAV: {output}")
        if int(row.get("bytes") or 0) <= 0:
            raise CompletionValidationError(f"manifest output {index} has no recorded bytes: {output}")
    return manifest, outputs


def _validate_transcripts(
    manifest: dict[str, Any],
    final_json: dict[str, Any],
) -> int:
    prompt_roots: list[Path] = []
    for value in final_json.get("results", []):
        if not isinstance(value, dict):
            continue
        root = Path(str(value.get("output_root") or ""))
        if root.is_dir():
            prompt_roots.append(root)
    checked = 0
    for row in manifest["results"]:
        wav = Path(str(row["output"])).resolve()
        candidates: list[Path] = []
        for root in prompt_roots:
            if _under(wav, root.parent):
                candidates.extend((root / "srt").glob(f"{wav.stem}.*.srt"))
        if not candidates:
            candidates = list(wav.parent.joinpath("_lyrics_compare", "srt").glob(f"{wav.stem}.*.srt"))
        if len(candidates) != 1 or not _usable_srt(candidates[0]):
            raise CompletionValidationError(f"missing or unusable SRT for {wav}: {candidates}")
        checked += 1
    return checked


def _validate_prompts(final_json: dict[str, Any]) -> int:
    paths: list[Path] = []
    for result in final_json.get("results", []):
        if not isinstance(result, dict):
            continue
        values = result.get("web_search_prompt_files") or []
        if not isinstance(values, list):
            raise CompletionValidationError(
                f"ASR result prompt files are not a list: {result.get('root_dir')}"
            )
        if not values and int(result.get("files") or 0) <= 0:
            # Audio-first runs keep a zero-file placeholder for the rendered
            # video folder; its ASR artifacts and prompts live under the WAV
            # work root and appear as a separate non-empty result.
            continue
        if not values:
            raise CompletionValidationError(f"ASR result has no prompt files: {result.get('root_dir')}")
        paths.extend(Path(str(value)) for value in values if str(value).strip())
    if not paths:
        raise CompletionValidationError("no ASR prompt files recorded")
    for path in paths:
        if not _is_nonempty_file(path):
            raise CompletionValidationError(f"missing or empty ASR prompt: {path}")
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        if any(marker in text for marker in PLACEHOLDER_MARKERS):
            raise CompletionValidationError(f"ASR prompt is still incomplete: {path}")
    return len(paths)


def _validate_precheck(
    final_json: dict[str, Any],
    manifest: dict[str, Any],
    manifest_outputs: set[str],
) -> dict[str, Any]:
    precheck = final_json.get("precheck")
    if not isinstance(precheck, dict):
        raise CompletionValidationError("workflow JSON has no precheck object")
    snapshot = Path(str(final_json.get("precheck_snapshot") or ""))
    if not snapshot.is_file():
        raise CompletionValidationError(f"precheck snapshot is missing: {snapshot}")
    items = precheck.get("items")
    if not isinstance(items, list) or int(precheck.get("video_count") or 0) != len(items):
        raise CompletionValidationError("precheck video count is inconsistent")
    active_events: set[tuple[str, int]] = set()
    needs_asr_events: set[tuple[str, int]] = set()
    active_outputs: set[str] = set()
    needs_asr_outputs: set[str] = set()
    manifest_events: set[tuple[str, int]] = set()
    manifest_rows = manifest.get("results")
    if not isinstance(manifest_rows, list):
        raise CompletionValidationError("materialization manifest has no results list")
    for index, row in enumerate(manifest_rows, 1):
        if not isinstance(row, dict):
            raise CompletionValidationError(f"materialization result {index} is not an object")
        video_id = str(row.get("video_id") or "").strip()
        try:
            event_number = int(row.get("event_number") or 0)
        except (TypeError, ValueError):
            event_number = 0
        if not video_id or event_number <= 0:
            raise CompletionValidationError(f"materialization result {index} has no video/event identity")
        key = (video_id, event_number)
        if key in manifest_events:
            raise CompletionValidationError(f"duplicate materialized video/event: {video_id} event {event_number}")
        manifest_events.add(key)
    for item in items:
        if not isinstance(item, dict):
            raise CompletionValidationError("precheck item is not an object")
        video_id = str(item.get("video_id") or "").strip()
        if not video_id:
            raise CompletionValidationError("precheck item has no video ID")
        decisions = item.get("slice_decisions", []) or []
        if not isinstance(decisions, list):
            raise CompletionValidationError(f"precheck decisions are not a list for {video_id}")
        for row in decisions:
            if not isinstance(row, dict):
                raise CompletionValidationError(f"precheck decision is not an object for {video_id}")
            decision = str(row.get("decision") or "")
            if decision == "ignored_small_slice":
                continue
            try:
                event_number = int(row.get("event_number") or 0)
            except (TypeError, ValueError):
                event_number = 0
            if event_number <= 0:
                raise CompletionValidationError(f"precheck decision has no event number for {video_id}")
            key = (video_id, event_number)
            if key in active_events:
                raise CompletionValidationError(f"duplicate precheck video/event: {video_id} event {event_number}")
            active_events.add(key)
            value = str(row.get("local_file_path") or "").strip()
            if value:
                active_outputs.add(Path(value).resolve().as_posix().casefold())
            if decision == "needs_asr":
                needs_asr_events.add(key)
                if value:
                    needs_asr_outputs.add(Path(value).resolve().as_posix().casefold())

    if manifest_events == needs_asr_events:
        asr_mode = "needs_asr"
        expected_outputs = needs_asr_outputs
    elif manifest_events == active_events:
        asr_mode = "all"
        expected_outputs = active_outputs
    else:
        raise CompletionValidationError(
            "materialized video/event identities match neither the needs_asr subset nor all active EDL events"
        )
    if expected_outputs != manifest_outputs:
        raise CompletionValidationError(
            f"precheck {asr_mode} audio paths differ from materialization manifest"
        )
    for value in precheck.get("outputs", []) or []:
        if not _is_nonempty_file(value):
            raise CompletionValidationError(f"precheck prompt is missing or empty: {value}")
    return {
        "asr_mode": asr_mode,
        "videos": len(items),
        "needs_asr_videos": int(precheck.get("needs_asr_count") or 0),
        "needs_asr_slices": len(needs_asr_events),
        "needs_title_review_count": int(precheck.get("needs_title_review_count") or 0),
        "materialized_events": len(manifest_events),
    }


def validate_completion_log(log_path: Path) -> dict[str, Any]:
    text = log_path.read_text(encoding="utf-8-sig", errors="replace")
    python_exit_code = _read_exit_code(text)
    if python_exit_code not in CUDA_TEARDOWN_EXIT_CODES:
        raise CompletionValidationError(f"not a recognized CUDA teardown exit code: {python_exit_code}")
    final_json = _find_final_run_json(text)
    precheck_snapshot = Path(str(final_json["precheck_snapshot"])).resolve()
    manifest_path = _manifest_for_run(precheck_snapshot, final_json)
    manifest, outputs = _validate_manifest(manifest_path)
    srt_count = _validate_transcripts(manifest, final_json)
    prompt_count = _validate_prompts(final_json)
    precheck_counts = _validate_precheck(final_json, manifest, outputs)
    return {
        "status": "ok",
        "normalizable": True,
        "python_exit_code": python_exit_code,
        "manifest": str(manifest_path),
        "planned": int(manifest["planned"]),
        "wav_count": len(outputs),
        "srt_count": srt_count,
        "prompt_count": prompt_count,
        "precheck": precheck_counts,
    }


def normalize_completion_log(log_path: Path, normalized_log_path: Path) -> dict[str, Any]:
    """Write a separate log whose wrapper exit code is normalized to zero.

    Validation always runs against the original log first.  Keeping the
    normalized copy separate preserves the original teardown failure as
    evidence and makes it impossible for an incomplete run to be converted
    into a successful wrapper result.
    """

    source_path = log_path.resolve()
    target_path = normalized_log_path.resolve()
    if source_path == target_path:
        raise CompletionValidationError(
            "normalized log must be different from the original persistent log"
        )
    report = validate_completion_log(source_path)
    text = source_path.read_text(encoding="utf-8-sig", errors="replace")
    matches = list(re.finditer(r"(\[wrapper\] exit_code=)(-?\d+)", text))
    if not matches:
        raise CompletionValidationError("persistent log has no wrapper exit code")
    match = matches[-1]
    normalized_text = text[: match.start(2)] + "0" + text[match.end(2) :]
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(normalized_text, encoding="utf-8")
    if _read_exit_code(target_path.read_text(encoding="utf-8", errors="replace")) != 0:
        raise CompletionValidationError("normalized log does not contain wrapper exit code 0")
    return {**report, "normalized_log": str(target_path)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--log-file", type=Path, required=True)
    parser.add_argument(
        "--normalize-log",
        type=Path,
        help="write a separate exit_code=0 copy after strict completion validation",
    )
    args = parser.parse_args(argv)
    try:
        if args.normalize_log:
            report = normalize_completion_log(args.log_file, args.normalize_log)
        else:
            report = validate_completion_log(args.log_file.resolve())
    except (CompletionValidationError, OSError) as exc:
        print(json.dumps({"status": "failed", "normalizable": False, "error": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
