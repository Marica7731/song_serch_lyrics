from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class SongRecord:
    song_id: str
    title: str
    artist: str = ""
    lyrics_raw: str = ""
    lyrics_kana: str = ""
    lyrics_phoneme: str = ""
    melody_ref: str = ""
    audio_ref: str = ""
    melody_vector: list[float] = field(default_factory=list)
