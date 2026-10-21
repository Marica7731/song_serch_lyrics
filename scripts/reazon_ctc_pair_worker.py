from __future__ import annotations

import argparse
import gc
import hashlib
import json
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path


def emit(path: Path, row: dict) -> None:
    row["recorded_at_utc"] = datetime.now(timezone.utc).isoformat()
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        stream.flush()


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def split_audio(audio, sample_rate: int, chunk_seconds: float, overlap_seconds: float):
    chunk_samples = max(1, int(chunk_seconds * sample_rate))
    overlap_samples = max(0, min(int(overlap_seconds * sample_rate), chunk_samples // 4))
    step = max(1, chunk_samples - overlap_samples)
    start = 0
    while start < len(audio):
        end = min(len(audio), start + chunk_samples)
        yield start, end, audio[start:end]
        if end == len(audio):
            break
        start += step


def merge_chunk_text(previous: str, current: str, max_chars: int = 120) -> str:
    """Join overlapping CTC windows without dropping unmatched boundary text."""
    if not previous:
        return current
    if not current:
        return previous
    limit = min(len(previous), len(current), max_chars)
    for overlap in range(limit, 1, -1):
        if previous[-overlap:] == current[:overlap]:
            return previous + current[overlap:]
    return previous + current


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--candidate-key", required=True)
    parser.add_argument("--repo-id", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--model", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--device", required=True, choices=("cuda", "mps"))
    parser.add_argument("--expected-count", required=True, type=int)
    parser.add_argument("--weight-sha256", required=True)
    parser.add_argument("--preflight-only", action="store_true")
    parser.add_argument("--skip-audio-hash", action="store_true")
    parser.add_argument("--chunk-seconds", type=float, default=30.0)
    parser.add_argument("--overlap-seconds", type=float, default=1.0)
    args = parser.parse_args()

    args.output.parent.mkdir(parents=True, exist_ok=True)
    if args.output.exists():
        raise SystemExit(f"Refusing to append to existing output: {args.output}")

    try:
        import numpy as np
        import soundfile as sf
        import torch
        from transformers import AutoConfig, AutoModelForCTC, AutoProcessor

        if args.device == "cuda":
            if not torch.cuda.is_available():
                raise RuntimeError("CUDA required but torch.cuda.is_available() is false")
            device = torch.device("cuda:0")
            device_name = torch.cuda.get_device_name(0)
        else:
            if not hasattr(torch.backends, "mps") or not torch.backends.mps.is_available():
                raise RuntimeError("MPS required but torch.backends.mps.is_available() is false")
            device = torch.device("mps")
            device_name = "Apple MPS"
        print(f"DEVICE_READY candidate={args.candidate_key} device={device} name={device_name}", flush=True)

        weights = args.model / "model.safetensors"
        actual_hash = sha256(weights)
        if actual_hash.lower() != args.weight_sha256.lower():
            raise RuntimeError(f"Weight SHA256 mismatch: expected={args.weight_sha256} actual={actual_hash}")

        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        samples = manifest.get("samples")
        if not isinstance(samples, list) or len(samples) != args.expected_count:
            raise RuntimeError(f"Expected {args.expected_count} manifest samples")
        for sample in samples:
            audio_path = Path(sample["audio_path"])
            if not audio_path.is_file():
                raise FileNotFoundError(audio_path)
            expected_audio_hash = sample.get("input_sha256")
            if expected_audio_hash and not args.skip_audio_hash:
                actual_audio_hash = sha256(audio_path)
                if actual_audio_hash.lower() != expected_audio_hash.lower():
                    raise RuntimeError(f"Audio SHA256 mismatch for {audio_path.name}")
        if args.preflight_only:
            AutoConfig.from_pretrained(str(args.model), trust_remote_code=True, local_files_only=True)
            AutoProcessor.from_pretrained(str(args.model), trust_remote_code=True, local_files_only=True)
            print(f"PREFLIGHT_OK candidate={args.candidate_key} device={device} samples={len(samples)} audio_hashes_verified=true model_sha256={actual_hash}", flush=True)
            return 0
        print(f"LOAD_START candidate={args.candidate_key} samples={len(samples)} sha256={actual_hash}", flush=True)
        load_start = time.perf_counter()
        processor = AutoProcessor.from_pretrained(str(args.model), trust_remote_code=True, local_files_only=True)
        model = AutoModelForCTC.from_pretrained(
            str(args.model), trust_remote_code=True, local_files_only=True, torch_dtype=torch.float32
        ).to(device).eval()
        load_seconds = time.perf_counter() - load_start
        print(f"LOAD_DONE candidate={args.candidate_key} seconds={load_seconds:.3f}", flush=True)
    except Exception as exc:
        emit(args.output, {
            "candidate_key": args.candidate_key, "repo_id": args.repo_id, "revision": args.revision,
            "device": args.device, "status": "load_failed", "error_type": type(exc).__name__,
            "error": str(exc)[:1500], "traceback": traceback.format_exc()[-4000:],
        })
        print(f"LOAD_FAILED candidate={args.candidate_key} {type(exc).__name__}: {str(exc)[:240]}", flush=True)
        return 2

    failures = 0
    for index, sample in enumerate(samples, start=1):
        started = time.perf_counter()
        sample_id = sample.get("source_name") or sample.get("sample_id")
        audio_path = Path(sample["audio_path"])
        try:
            if not audio_path.is_file():
                raise FileNotFoundError(audio_path)
            audio, sample_rate = sf.read(audio_path, dtype="float32", always_2d=True)
            if sample_rate != 16000:
                raise ValueError(f"expected 16 kHz input, got {sample_rate}")
            audio = np.mean(audio, axis=1)
            decoded_chunks = []
            chunk_count = 0
            for chunk_count, (chunk_start, chunk_end, chunk_audio) in enumerate(
                split_audio(audio, sample_rate, args.chunk_seconds, args.overlap_seconds), start=1
            ):
                inputs = processor(chunk_audio, return_tensors="pt", sampling_rate=sample_rate)
                input_values = inputs.input_values.to(device=device, dtype=torch.float32)
                with torch.inference_mode():
                    logits = model(input_values).logits
                    token_ids = torch.argmax(logits, dim=-1)[0].cpu()
                text = processor.decode(token_ids, skip_special_tokens=True).removeprefix("▁")
                decoded_chunks.append(text)
                del inputs, input_values, logits, token_ids
                print(
                    f"CHUNK_DONE sample={sample_id} chunk={chunk_count} "
                    f"range={chunk_start / sample_rate:.3f}-{chunk_end / sample_rate:.3f}s",
                    flush=True,
                )
            transcript = ""
            for text in decoded_chunks:
                transcript = merge_chunk_text(transcript, text)
            del decoded_chunks, audio
            gc.collect()
            if args.device == "mps":
                torch.mps.empty_cache()
            elif args.device == "cuda":
                torch.cuda.empty_cache()
            elapsed = time.perf_counter() - started
            audio_seconds = float(sample.get("excerpt_duration_seconds", sample.get("duration_seconds", 0.0)))
            emit(args.output, {
                "candidate_key": args.candidate_key, "repo_id": args.repo_id, "revision": args.revision,
                "sample_id": sample_id, "group_id": sample.get("group_id"), "kind": sample.get("kind"),
                "audio_path": str(audio_path), "audio_seconds": audio_seconds,
                "transcript": transcript, "inference_seconds": elapsed,
                "model_load_seconds": load_seconds, "rtf": elapsed / audio_seconds if audio_seconds else None,
                "device": str(device), "device_name": device_name, "weight_sha256": actual_hash,
                "status": "complete", "native_timestamps": False, "timestamp_method": "none; CTC frame output",
                "chunk_count": chunk_count, "chunk_seconds": args.chunk_seconds,
                "chunk_overlap_seconds": args.overlap_seconds, "chunk_join": "exact_suffix_prefix_overlap",
            })
            print(f"SAMPLE_DONE {index}/{len(samples)} candidate={args.candidate_key} sample={sample_id} elapsed={elapsed:.3f}s audio={audio_seconds:.3f}s", flush=True)
        except Exception as exc:
            failures += 1
            emit(args.output, {
                "candidate_key": args.candidate_key, "repo_id": args.repo_id, "revision": args.revision,
                "sample_id": sample_id, "audio_path": str(audio_path), "device": str(device),
                "status": "inference_failed", "error_type": type(exc).__name__,
                "error": str(exc)[:1200], "traceback": traceback.format_exc()[-3000:],
            })
            print(f"SAMPLE_FAILED {index}/{len(samples)} candidate={args.candidate_key} sample={sample_id} {type(exc).__name__}: {str(exc)[:220]}", flush=True)
    print(f"TERMINAL candidate={args.candidate_key} expected={len(samples)} failures={failures}", flush=True)
    return 0 if failures == 0 else 3


if __name__ == "__main__":
    sys.exit(main())
