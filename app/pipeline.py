from __future__ import annotations

import traceback
from pathlib import Path

from app.db.song_store import SongStore
from app.fallback.faster_whisper_fallback import FasterWhisperFallback
from app.fallback.funasr_fallback import FunASRFallback
from app.fallback.search_query_builder import build_search_suggestions
from app.fallback.sensevoice_fallback import SenseVoiceFallback
from app.fallback.whisper_transformers_fallback import WhisperTransformersFallback
from app.fusion.aggregator import aggregate_video_results
from app.fusion.reranker import fuse_candidates
from app.lyrics.asr_runner import transcribe_ja
from app.lyrics.ja_normalize import normalize_ja_lyrics
from app.lyrics.lyrics_matcher import search_lyrics
from app.media.extract_audio import extract_audio
from app.media.segment_audio import slice_wav
from app.melody.melody_encoder import encode_melody
from app.melody.melody_matcher import search_melody
from app.melody.rmvpe_runner import extract_pitch_contour
from app.separation.demucs_runner import separate_vocals
from app.utils.cache import CacheStore, fingerprint_file
from app.utils.io import ensure_dir
from app.utils.logger import setup_logger
from app.vad.silero_runner import detect_vocal_segments


def _fallback_factory(engine: str, config: dict):
    if engine == "whisper_transformers":
        paths = config.get("paths", {})
        return WhisperTransformersFallback(
            model_size=config["asr"]["model_size"],
            language=config["asr"]["language"],
            runtime_python=paths.get("whisper_ja_760m_runtime_python"),
            model_path=paths.get("whisper_ja_760m_model_path"),
        )
    if engine == "funasr":
        return FunASRFallback(model_size=config["asr"]["model_size"], language=config["asr"]["language"])
    if engine == "sensevoice":
        return SenseVoiceFallback(model_size=config["asr"]["model_size"], language=config["asr"]["language"])
    return FasterWhisperFallback(model_size=config["asr"]["model_size"], language=config["asr"]["language"])


def run_fallback_lyrics(file_path: str, engine: str = "faster_whisper", config: dict | None = None) -> dict:
    config = config or {"asr": {"model_size": "medium", "language": "ja"}}
    runner = _fallback_factory(engine, config)
    result = runner.transcribe(file_path)
    result["search_suggestion"] = build_search_suggestions(result.get("text", ""), result.get("kana", ""))
    return result


def _resolve_paths(config: dict) -> dict:
    project_root = Path(__file__).resolve().parents[1]
    paths = config.get("paths", {})
    return {
        "project_root": project_root,
        "cache_root": Path(paths.get("cache_root", project_root / "data" / "cache")),
        "output_root": Path(paths.get("output_root", project_root / "data" / "outputs")),
        "index_root": Path(paths.get("index_root", project_root / "data" / "indexes")),
    }


def _segment_audio_files(vocals_path: str, segments: list[dict], cache_dir: Path) -> list[dict]:
    segment_items = []
    for idx, segment in enumerate(segments):
        seg_path = cache_dir / "segments" / f"{Path(vocals_path).stem}_{idx:03d}.wav"
        slice_wav(vocals_path, segment["start"], segment["end"], str(seg_path))
        segment_items.append({"segment_index": idx, "path": str(seg_path.resolve()), **segment})
    return segment_items


def identify_video(file_path: str, config: dict | None = None) -> dict:
    if config is None:
        raise ValueError("config is required")
    paths = _resolve_paths(config)
    ensure_dir(paths["cache_root"])
    ensure_dir(paths["output_root"])
    logger = setup_logger(paths["output_root"] / "music_id_local.log")
    cache = CacheStore(paths["cache_root"] / "results")
    song_store = SongStore(paths["index_root"])
    cache_key = fingerprint_file(file_path)
    cached = cache.load(cache_key)
    if cached:
        logger.info("cache hit: %s", file_path)
        return cached

    working_root = ensure_dir(paths["cache_root"] / cache_key)
    result = {"file_path": str(Path(file_path).resolve()), "segments": [], "final_result": {}, "fallback": {}, "errors": []}
    try:
        wav_path = extract_audio(
            file_path,
            str(working_root / "audio" / f"{Path(file_path).stem}.wav"),
            sr=config["audio"]["sample_rate"],
            mono=config["audio"].get("mono", True),
        )
        vocals_path = separate_vocals(wav_path, str(working_root / "separation"), model=config["separation"]["model"])
        segments = detect_vocal_segments(
            vocals_path,
            vad_min_speech_ms=config["segmentation"]["vad_min_speech_ms"],
            window_sec=config["segmentation"]["window_sec"],
            hop_sec=config["segmentation"]["hop_sec"],
        )
        segment_files = _segment_audio_files(vocals_path, segments, working_root)
        all_candidates = []
        for seg in segment_files:
            asr = transcribe_ja(
                seg["path"],
                engine=config["asr"]["engine"],
                model_size=config["asr"]["model_size"],
                language=config["asr"]["language"],
            )
            norm = normalize_ja_lyrics(asr.get("text", ""))
            lyrics_candidates = search_lyrics(norm, top_k=config["retrieval"]["lyrics_top_k"], song_store=song_store)
            try:
                pitch = extract_pitch_contour(seg["path"])
                melody_vec = encode_melody(pitch)
                melody_candidates = search_melody(melody_vec, top_k=config["retrieval"]["melody_top_k"], song_store=song_store)
            except Exception as exc:
                logger.warning("melody branch degraded for %s: %s", seg["path"], exc)
                melody_candidates = []
            fused = fuse_candidates(
                melody_candidates=melody_candidates,
                lyrics_candidates=lyrics_candidates,
                segment_meta={"confidence": asr.get("confidence", 0.0)},
                weights=config["fusion"],
            )
            result["segments"].append(
                {
                    "segment_index": seg["segment_index"],
                    "start": seg["start"],
                    "end": seg["end"],
                    "asr": asr,
                    "normalized": norm,
                    "melody_candidates": melody_candidates[:5],
                    "lyrics_candidates": lyrics_candidates[:5],
                    "fused_candidates": fused[: config["retrieval"]["final_top_k"]],
                }
            )
            all_candidates.append(fused[: config["retrieval"]["final_top_k"]])
        aggregated = aggregate_video_results(all_candidates)
        top_k = aggregated[: config["retrieval"]["final_top_k"]]
        top1 = top_k[0] if top_k else {}
        top2 = top_k[1] if len(top_k) > 1 else {}
        score_gap = float(top1.get("final_score", 0.0)) - float(top2.get("final_score", 0.0))
        reliable_lyrics = any(seg["asr"].get("confidence", 0.0) >= 0.55 and seg["asr"].get("text") for seg in result["segments"])
        if top1 and float(top1.get("final_score", 0.0)) >= config["identify"]["success_threshold"]:
            status = "identified"
        elif reliable_lyrics:
            status = "lyrics_only"
        else:
            status = "failed"
        ambiguous = bool(top1 and score_gap < config["identify"]["ambiguous_margin"])
        if status != "identified" or ambiguous:
            result["fallback"] = run_fallback_lyrics(vocals_path, engine=config["fallback"]["engine"], config=config)
        result["final_result"] = {
            "file_path": result["file_path"],
            "title": top1.get("title", ""),
            "artist": top1.get("artist", ""),
            "final_score": round(float(top1.get("final_score", 0.0)), 6),
            "melody_score": round(float(top1.get("melody_score", 0.0)), 6),
            "lyrics_score": round(float(top1.get("lyrics_score", 0.0)), 6),
            "matched_segments": sum(1 for item in all_candidates if item and item[0].get("song_id") == top1.get("song_id")),
            "status": status,
            "ambiguous": ambiguous,
            "top_candidates": top_k,
        }
    except Exception as exc:
        logger.error("identify failed: %s", exc)
        result["errors"].append({"message": str(exc), "traceback": traceback.format_exc()})
        result["final_result"] = {
            "file_path": result["file_path"],
            "title": "",
            "artist": "",
            "final_score": 0.0,
            "melody_score": 0.0,
            "lyrics_score": 0.0,
            "matched_segments": 0,
            "status": "failed",
            "ambiguous": False,
            "top_candidates": [],
        }
        try:
            result["fallback"] = run_fallback_lyrics(file_path, engine=config["fallback"]["engine"], config=config)
        except Exception as fallback_exc:
            result["errors"].append({"message": f"fallback failed: {fallback_exc}"})
    cache.save(cache_key, result)
    return result
