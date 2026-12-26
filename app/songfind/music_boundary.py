"""Local speech/music transitions around existing song anchors, never a new track list."""
from __future__ import annotations

import hashlib
import math
import os
import re
import subprocess
import wave
from functools import lru_cache
from pathlib import Path

MODEL = Path(os.environ.get("SONG_BOUNDARY_MODEL", r"G:\codex-work\asr_candidate_bench\models\keras_speech_music_cnn.onnx"))
SHA = "2c583f765a5d8b084baa4df7d499ec14519a541cfca860fabb00de883c306031"
RATE = 16000


@lru_cache(maxsize=1)
def detector():
    import onnx
    import torch
    import torch.nn.functional as F

    data = MODEL.read_bytes()
    if hashlib.sha256(data).hexdigest() != SHA:
        raise ValueError("Unexpected inaSpeechSegmenter model SHA256")
    graph = onnx.load_model_from_string(data).graph
    weights = {i.name: torch.tensor(onnx.numpy_helper.to_array(i), device="cuda") for i in graph.initializer}
    layers = [(n.op_type, [weights[k] for k in n.input[1:]]) for n in graph.node]
    # SIDEKIT frontend: 24 area-normalized HTK triangles, retain the first 21.
    edges = torch.linspace(math.log(800), math.log(8700), 26, dtype=torch.float64).exp() - 700
    a, b, c = edges[:21], edges[1:22], edges[2:23]
    hz = torch.arange(257)[:, None] * RATE / 512
    bank = (torch.minimum((hz-a)/(b-a), (c-hz)/(c-b)).clamp_min(0) * 2/(c-a)).float().cuda()
    window = torch.hann_window(400, periodic=False, device="cuda")

    def predict(x):
        # Fixed, hash-pinned CNN. Pool 2 pads only the rightmost column.
        pools = iter([((2, 2), 0), ((2, 2), 1), ((12, 1), 0)])
        for op, args in layers:
            if op == "Reshape":
                x = x[:, None] if x.ndim == 3 else x.flatten(1)
            elif op == "Conv":
                x = F.conv2d(x, *args)
            elif op == "Relu":
                x = x.relu()
            elif op == "MaxPool":
                size, right = next(pools)
                x = F.max_pool2d(F.pad(x, (0, right), value=-math.inf), size)
            elif op == "MatMul":
                x = x @ args[0]
            elif op == "Add":
                x = x + args[0]
            elif op == "Mul":
                x = x * args[0]
            elif op == "Softmax":
                return x.softmax(1)
            else:
                raise ValueError(op)

    @torch.inference_mode()
    def features(pcm):
        signal = torch.frombuffer(bytearray(pcm), dtype=torch.int16).to("cuda", torch.float32) / 32768
        frames = signal.unfold(0, 400, 160)
        rms = frames.square().mean(1).clamp_min(1e-12).log10() * 10
        emphasized = frames - 0.97 * F.pad(frames[:, :-1], (1, 0), mode="replicate")
        spectrum = torch.fft.rfft(emphasized * window, n=512).abs().square()
        mel = (spectrum @ bank).clamp_min(1e-12).log()
        patches = mel.unfold(0, 68, 2).transpose(1, 2)
        std, mean = torch.std_mean(patches, dim=(1, 2), correction=0, keepdim=True)
        patches = (patches - mean) / std.clamp_min(1e-5)
        prob = torch.cat([predict(batch)[:, 1] for batch in patches.split(256)])
        centers = slice(34, 34 + 2 * len(prob), 2)
        flux = mel.diff(dim=0).clamp_min(0).mean(1)
        return (prob.cpu().numpy(), rms[centers].cpu().numpy(), flux[centers].cpu().numpy())

    return features


def transition(pcm, offset, anchor, is_end, *, inward=2):
    """Search outwards from singing. Reverse the end so music is always on the right."""
    import numpy as np
    from scipy.ndimage import uniform_filter1d

    if len(pcm) < RATE * 2 * 6:
        return None
    prob, db, flux = detector()(pcm)
    times = offset + 0.3525 + np.arange(len(prob)) * 0.02
    if is_end:
        prob, db, flux, times = (v[::-1] for v in (prob, db, flux, times))
    music = uniform_filter1d(prob * (db > max(-78, np.percentile(db, 90) - 47)), 41)
    center = int(np.argmin(abs(times - anchor)))
    if abs(times[center] - anchor) > 0.5:
        return None
    # Require sustained music inside the song and a distinct nonmusic region outside.
    hits = np.flatnonzero((music[:-1] < .55) & (music[1:] >= .55)) + 1
    for i in sorted(hits, key=lambda frame: abs(frame - center)):
        if i < 100 or i > center + inward * 50 or i + 175 > len(music):
            continue
        if music[i-100:i-15].mean() > .25 or music[i+15:i+175].mean() < .8:
            continue
        inside = music[i:max(center, i+175)]
        if inside.mean() < .8 or uniform_filter1d(inside, 65).min() < .3:
            continue
        # Tighten only across a clear energy jump. Avoid chasing beats in steady BGM.
        peak = np.median(db[i+12:i+65])
        floor = np.median(db[i-65:i-12])
        edge = i
        if peak - floor >= 10:
            active = uniform_filter1d(db, 5) > max(floor + 5, peak - 32)
            rises = np.flatnonzero(~active[:-1] & active[1:]) + 1
            choices = [j for j in rises if abs(j-i) <= 40 and active[j:j+20].mean() > .8]
            if choices:
                edge = min(choices, key=lambda j: abs(j-i))
                if not is_end:
                    onset = edge - 3 + int(np.argmax(flux[edge-3:edge+4]))
                    if flux[onset] > 2 * np.median(flux[i-50:i+50]):
                        edge = onset
        return round(float(times[edge]), 3)
    return None


def seconds(stamp):
    h, m, s = map(int, stamp.split(":"))
    return 3600*h + 60*m + s


def clock(value):
    minutes, sec = divmod(value, 60)
    return f"{minutes//60}:{minutes%60:02d}:{sec:02d}"


def speech_cues(srt):
    for block in re.split(r"\n\s*\n", srt):
        match = re.search(r"(\d+:\d+:\d+),\d+ --> (\d+:\d+:\d+),\d+", block)
        if match and re.search(r"リクエスト|スパチャ|でございました|こんばんは|次の曲|谢谢大家|下一首|感谢关注", block):
            yield seconds(match[1]), seconds(match[2])


def refine_songs(wav, songs, srt=""):
    chatter = list(speech_cues(srt))
    rows = [line.split(" ", 1) for line in songs]
    bounds = [[seconds(s) for s in stamp.split("-")] for stamp, _ in rows]
    output, details = [], []
    with wave.open(str(wav), "rb") as audio:
        if (audio.getframerate(), audio.getnchannels(), audio.getsampwidth()) != (RATE, 1, 2):
            raise ValueError("Expected mono PCM16 16 kHz")
        duration = audio.getnframes() / RATE
        for index, (stamp, title) in enumerate(rows):
            old = bounds[index]
            previous = bounds[index-1][-1] if index else 0
            following = bounds[index+1][0] if index+1 < len(rows) else duration
            new = old.copy()
            candidates = []
            for side, anchor in enumerate(old):
                start = max(0, anchor - (8 if side else 45))
                stop = min(duration, anchor + (45 if side else 8))
                candidate = None
                if previous <= old[0] <= old[-1] <= following and anchor <= duration:
                    audio.setpos(start * RATE)
                    candidate = transition(audio.readframes(int((stop-start)*RATE)), start, anchor, side)
                candidates.append(candidate)
                if candidate is None:
                    continue
                rounded = math.ceil(candidate) if side else math.floor(candidate)
                lo, hi = sorted((anchor, rounded))
                if any(min(hi, end) - max(lo, begin) >= 1 for begin, end in chatter):
                    continue
                if (previous < rounded < following and abs(rounded-anchor) <= 42
                        and (side == 0 or rounded > old[0])
                        and (side == 1 or len(old) == 1 or rounded < old[1])):
                    new[side] = rounded
            details.append(dict(original=old, detected=candidates, applied=new))
        for left, right in zip(details, details[1:]):
            if left["applied"][-1] >= right["applied"][0]:
                left["applied"][-1] = left["original"][-1]
                right["applied"][0] = right["original"][0]
        for (_, title), item in zip(rows, details):
            output.append("-".join(map(clock, item["applied"])) + " " + title)
    return output, details


def edl_report(plan, ffmpeg):
    """Read across both sides of each EDL cut without editing the cut or the WAV."""
    detector()
    events = []
    for position, item in enumerate(plan, 1):
        if position == 1 or position % 10 == 0:
            print(f"EDL 音乐边界分析 {position}/{len(plan)}", flush=True)
        row = dict(video_id=item.video_id, event_number=item.event_number)
        for side, anchor in enumerate((item.start_seconds, item.start_seconds + item.duration_seconds)):
            key = "end" if side else "start"
            start = max(0, anchor - 12)
            try:
                pcm = subprocess.run(
                    [str(ffmpeg), "-nostdin", "-v", "error", "-ss", f"{start:.6f}",
                     "-i", str(item.source), "-t", "24", "-map", "0:a:0", "-ac", "1",
                     "-ar", str(RATE), "-f", "s16le", "pipe:1"],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=15,
                ).stdout
                edge = transition(pcm, start, anchor, side, inward=8)
                row[key] = dict(source_seconds=anchor, detected=edge,
                                delta_seconds=None if edge is None else round(edge-anchor, 3))
            except (OSError, subprocess.SubprocessError) as exc:
                row[key] = dict(source_seconds=anchor, error=str(exc))
                if isinstance(exc, subprocess.TimeoutExpired):
                    raise
        events.append(row)
    return events
