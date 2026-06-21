from __future__ import annotations

from pathlib import Path

from app.utils.io import ensure_dir, write_csv, write_json, write_text


IDENTIFIED_FIELDS = [
    "file_path",
    "title",
    "artist",
    "final_score",
    "melody_score",
    "lyrics_score",
    "matched_segments",
    "status",
]

UNIDENTIFIED_FIELDS = [
    "file_path",
    "fallback_engine",
    "transcript_text",
    "transcript_kana",
    "avg_confidence",
    "segments",
    "search_query_suggestion",
    "status",
]


def write_batch_outputs(results: list[dict], output_dir: str) -> dict:
    root = ensure_dir(output_dir)
    identified = []
    unidentified = []
    for item in results:
        final = item.get("final_result", {})
        fallback = item.get("fallback", {})
        if final.get("status") == "identified":
            identified.append(final)
        if fallback:
            _write_single_fallback_txt(root / "lyrics_exports", item)
        if final.get("status") != "identified":
            unidentified.append(
                {
                    "file_path": item.get("file_path", ""),
                    "fallback_engine": fallback.get("engine", ""),
                    "transcript_text": fallback.get("text", ""),
                    "transcript_kana": fallback.get("kana", ""),
                    "avg_confidence": fallback.get("confidence", 0.0),
                    "segments": len(fallback.get("segments", [])),
                    "search_query_suggestion": " | ".join(fallback.get("search_suggestion", [])),
                    "status": final.get("status", "failed"),
                }
            )
    return {
        "identified_results_csv": str(write_csv(root / "identified_results.csv", identified, IDENTIFIED_FIELDS).resolve()),
        "unidentified_lyrics_csv": str(write_csv(root / "unidentified_lyrics.csv", unidentified, UNIDENTIFIED_FIELDS).resolve()),
        "batch_results_json": str(write_json(root / "batch_results.json", results).resolve()),
    }


def _write_single_fallback_txt(root: Path, item: dict) -> None:
    fallback = item.get("fallback", {})
    if not fallback:
        return
    stem = Path(item.get("file_path", "unknown")).stem
    content = [
        f"file_path: {item.get('file_path', '')}",
        f"status: {item.get('final_result', {}).get('status', '')}",
        "",
        "[raw]",
        fallback.get("text", ""),
        "",
        "[kana]",
        fallback.get("kana", ""),
        "",
        "[search_suggestion]",
        *fallback.get("search_suggestion", []),
    ]
    write_text(root / f"{stem}.txt", "\n".join(content).strip() + "\n")
