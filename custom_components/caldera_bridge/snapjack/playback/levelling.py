"""Volume levelling: one gain for each track, from the loudness Plex has measured."""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

TARGET = -14.0  # LUFS, the same as Caldera's
PLEX_TARGET = -18.0  # LUFS, what the gains from Plex aim for
HEADROOM = 1.0  # dB kept free above the peak of a track that is made louder
AUDIO = 2  # Plex's streamType


@dataclass(frozen=True)
class Loudness:
    """How loud a track and its album are, in LUFS, and their peaks (1.0 is full)."""

    track: float
    peak: float | None = None
    album: float | None = None
    album_peak: float | None = None

    def gain(self, as_album: bool) -> float:
        """Return the gain in dB, the same for a whole album if played as one.

        A track is only made louder as far as its peak allows, and not at all
        when the peak is unknown.
        """
        loudness, peak = self.track, self.peak
        if as_album and self.album is not None:
            loudness, peak = self.album, self.album_peak
        gain = TARGET - loudness
        if gain > 0:
            room = -20 * math.log10(peak) - HEADROOM if peak else 0.0
            gain = min(gain, max(0.0, room))
        return round(gain, 2)


def audio_stream(item: dict[str, Any]) -> dict[str, Any]:
    """Return what Plex says about the audio in the file that is played."""
    try:
        streams = item["Media"][0]["Part"][0]["Stream"]
    except (KeyError, IndexError, TypeError):
        return {}
    return next((s for s in streams if s.get("streamType") == AUDIO), {})


def read_loudness(audio: dict[str, Any]) -> Loudness | None:
    """Return the loudness in Plex's audio stream, None if it was not analysed."""

    def number(name: str) -> float | None:
        try:
            value = float(audio[name])
        except (KeyError, TypeError, ValueError):
            return None
        return value if math.isfinite(value) else None

    def peak(name: str) -> float | None:
        value = number(name)
        return value if value is not None and value > 0 else None

    track = number("loudness")
    if track is None:
        return None
    # Not "gain": Plex gives the album's there too.
    album_gain = number("albumGain")
    album = None if album_gain is None else round(PLEX_TARGET - album_gain, 2)
    return Loudness(track, peak("peak"), album, peak("albumPeak"))


def same_album(one: dict[str, Any], other: dict[str, Any]) -> bool:
    """Return whether two queue items are from one album."""
    album = one.get("parentRatingKey")
    return album is not None and album == other.get("parentRatingKey")
