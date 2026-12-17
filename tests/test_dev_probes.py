"""Tests for the issue #1 probes in dev/, with a stand-in Plex server and no speaker.

They need ffmpeg and are skipped without it.
"""

from __future__ import annotations

import array
import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from itertools import pairwise
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qsl, urlencode, urlsplit
import urllib.request
from xml.etree import ElementTree

import pytest

from .test_snapjack import LOOPBACK, free_port, wait_for

sys.path.insert(0, str(Path(__file__).parent.parent / "dev"))

import player_probe
from snapjack import HostConfig, MeshHost
from snapjack.playback import (
    REPEAT_ALL,
    REPEAT_ONE,
    Format,
    Playback,
    Player,
    PlexServer,
    Stream,
    StreamServer,
    Track,
    player as playback_player,
    room as playback_room,
    stream as playback_stream,
)
from snapjack.playback.levelling import Loudness, read_loudness
from snapjack.playback.stream import sent_rate
from snapjack.proxy import http_get
from speakers import HomeAssistantSpeaker, SilentSpeaker

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg is not installed"
)
TOKEN = "SECRET-PLEX-TOKEN"
RATE = 44100


def ffmpeg(*args: str, data: bytes | None = None) -> bytes:
    """Run ffmpeg and return its output."""
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-y", *args],
        input=data,
        capture_output=True,
        check=True,
    ).stdout


def tone(path: Path, seconds: int, *codec: str) -> Path:
    """Write a 440 Hz tone of whole cycles, so two in a row are one steady tone."""
    source = f"sine=frequency=440:sample_rate={RATE}:duration={seconds}"
    ffmpeg("-f", "lavfi", "-i", source, "-ac", "2", *codec, str(path))
    return path


def local_track(path: Path, seconds: int) -> Track:
    """Return a track for a file that is already here."""

    async def fetch() -> str:
        return str(path)

    return Track(path.name, seconds * 1000, fetch)


def add(server: StreamServer, tracks: list[Track], offset_ms: int = 0) -> Stream:
    """Add a stream of these tracks in order."""
    after = dict(pairwise(tracks))
    return server.add(tracks[0], offset_ms, after.get)


async def read_stream(url: str) -> bytes:
    """Fetch a whole stream."""
    port, _, path = url.removeprefix(f"http://{LOOPBACK}:").partition("/")
    response = await http_get(LOOPBACK, int(port), "/" + path, {})
    assert response.status == "200 OK"
    return response.body


@pytest.fixture
async def server(socket_enabled) -> AsyncIterator[StreamServer]:
    """Serve streams on a free port."""
    server = StreamServer(LOOPBACK, 0, lambda *_a, **_k: None, tail=0)
    await server.start()
    yield server
    await server.stop()


@pytest.mark.parametrize(
    ("suffix", "codec"),
    [
        ("flac", []),
        ("mp3", ["-c:a", "libmp3lame", "-b:a", "320k"]),
        ("m4a", ["-c:a", "aac", "-b:a", "256k"]),
    ],
)
async def test_join_is_gapless(server, tmp_path, suffix, codec) -> None:
    """Two tracks come out as one tone: no samples added, no click at the join."""
    path = tone(tmp_path / f"a.{suffix}", 2, *codec)
    stream = add(server, [local_track(path, 2), local_track(path, 2)])
    flac = await read_stream(stream.url)
    pcm = array.array("h", ffmpeg("-i", "-", "-f", "s16le", "-ac", "1", "-", data=flac))
    assert len(pcm) == 4 * RATE
    join = stream.render.marks[1][0]
    steps = [abs(pcm[i + 1] - pcm[i]) for i in range(len(pcm) - 1)]
    steady = max(steps[RATE // 2 : RATE])
    assert max(steps[join - 1000 : join + 1000]) <= steady * 1.5


def split_details(data: bytes, interval: int) -> tuple[bytes, list[tuple[int, str]]]:
    """Take a stream apart as a speaker does: audio, and (position, details)."""
    audio, found, at = b"", [], 0
    while at < len(data):
        audio += data[at : at + interval]
        at += interval
        if at < len(data):
            size = data[at] * 16
            if size:
                text = data[at + 1 : at + 1 + size].rstrip(b"\0").decode()
                found.append((len(audio), text))
            at += 1 + size
    return audio, found


async def test_song_details(server, tmp_path) -> None:
    """A speaker that asks gets each song's details where the song starts."""
    server.fmt = Format(codec="wav")  # so that a position in bytes is one in time
    path = tone(tmp_path / "a.flac", 3)
    one, two = local_track(path, 3), local_track(path, 3)
    one.title, one.artist = "It's '; quoted\n", "Beyonc\u00e9"
    two.title = "x" * 5000
    fetched = []

    async def cover() -> bytes:
        fetched.append(1)
        return b"jpeg"

    one.fetch_cover = cover
    target = add(server, [one, two]).url.removeprefix(
        f"http://{LOOPBACK}:{server.port}"
    )
    plain = await http_get(LOOPBACK, server.port, target, {})
    assert "icy-metaint" not in plain.headers
    target = add(server, [one, two]).url.removeprefix(
        f"http://{LOOPBACK}:{server.port}"
    )
    response = await http_get(LOOPBACK, server.port, target, {"Icy-MetaData": "1"})
    assert response.headers["icy-name"] == "Plexamp"
    audio, found = split_details(response.body, int(response.headers["icy-metaint"]))
    assert audio == plain.body

    (first, details), (second, long) = found
    base = f"http://{LOOPBACK}:{server.port}"
    assert details == (
        "StreamTitle='Beyonc\u00e9 - It's \u2019; quoted';"
        f"StreamUrl='{base}/cover/{one.cover_id}.jpg';"
    )
    assert long == f"StreamTitle='{'x' * 500}';"
    assert first == 16000
    assert abs(second - 3 * RATE * 4) < RATE * 4  # within a second of the song

    for _ in range(2):  # a group's speakers each ask
        answer = await http_get(LOOPBACK, server.port, f"/cover/{one.cover_id}.jpg", {})
        assert answer.body == b"jpeg"
    assert fetched == [1]
    answer = await http_get(LOOPBACK, server.port, f"/cover/{two.cover_id}.jpg", {})
    assert answer.status.startswith("404")


async def test_aac_is_trimmed_after_a_seek(server, tmp_path) -> None:
    """The end padding is also cut when a track starts part way in."""
    path = tone(tmp_path / "a.m4a", 3, "-c:a", "aac")
    stream = add(server, [local_track(path, 3)], 1000)
    await read_stream(stream.url)
    assert stream.render.frames == 2 * RATE


def test_gain() -> None:
    """Loud tracks are turned down, quiet ones up as far as their peak allows."""
    assert Loudness(-8, peak=1.2).gain(False) == -6
    assert Loudness(-20, peak=0.1).gain(False) == 6
    assert Loudness(-20, peak=0.5).gain(False) == 5.02  # 1 dB below full
    assert Loudness(-20, peak=1.0).gain(False) == 0
    assert Loudness(-20).gain(False) == 0
    album = Loudness(-20, peak=0.1, album=-10, album_peak=1.0)
    assert (album.gain(True), album.gain(False)) == (-4, 6)
    assert Loudness(-10).gain(True) == -4  # nothing known of the album


def test_read_loudness() -> None:
    """Numbers may come as text; without a loudness there is nothing to go by."""
    audio = {"loudness": "-11.56", "gain": "-9.91", "albumGain": "-9.91"}
    audio |= {"peak": "0.965940", "albumPeak": "1.000000"}  # from a real server
    assert read_loudness(audio) == Loudness(-11.56, 0.96594, -8.09, 1.0)
    assert read_loudness({"loudness": -8.5, "peak": 0}) == Loudness(-8.5)
    for missing in ({}, {"gain": -9.5}, {"loudness": "x"}, {"loudness": "nan"}):
        assert read_loudness(missing) is None


@pytest.mark.parametrize("suffix", ["flac", "m4a"])
async def test_level_is_heard(server, tmp_path, suffix) -> None:
    """The gain changes how loud a track is sent, not how long it is."""
    codec = ["-c:a", "aac"] if suffix == "m4a" else []
    path = tone(tmp_path / f"a.{suffix}", 2, *codec)
    same, down = local_track(path, 2), local_track(path, 2)
    same.loudness, down.loudness = Loudness(-14), Loudness(-8)
    server.level = True
    stream = add(server, [same, down], 1000)
    flac = await read_stream(stream.url)
    pcm = array.array("h", ffmpeg("-i", "-", "-f", "s16le", "-ac", "1", "-", data=flac))
    assert len(pcm) == 3 * RATE

    def level(samples: array.array) -> float:
        return math.sqrt(sum(sample**2 for sample in samples) / len(samples))

    before, after = level(pcm[4000 : RATE - 4000]), level(pcm[RATE + 4000 : -4000])
    assert 20 * math.log10(after / before) == pytest.approx(-6, abs=0.1)


async def test_bad_track_is_skipped(server, tmp_path) -> None:
    """A track that cannot be fetched does not end the stream."""
    path = tone(tmp_path / "a.flac", 1)

    async def broken() -> str:
        raise OSError("gone")

    good = local_track(path, 1)
    stream = add(server, [Track("broken", 1000, broken), good])
    await read_stream(stream.url)
    assert stream.render.frames == RATE
    assert stream.position(0.5) == (good, 500)


async def test_stream_ids(server, tmp_path) -> None:
    """Only a current random id is served, and the format is as configured."""
    stream = add(server, [local_track(tone(tmp_path / "a.flac", 1), 1)])
    assert Format().content_type == "audio/flac"
    await server.remove(stream)
    path = stream.url.removeprefix(f"http://{LOOPBACK}:{server.port}")
    response = await http_get(LOOPBACK, server.port, path, {})
    assert response.status.startswith("404")


def noise(path: Path, rate: int, bits: int, *codec: str, seconds: int = 1) -> Path:
    """Write noise that uses every bit of the format and differs between channels."""
    sample = "s16" if bits == 16 else "s32"
    left, right = (f"anoisesrc=r={rate}:d={seconds}:a=0.5:seed={n}" for n in (1, 2))
    source = f"{left}[l];{right}[r];[l][r]amerge,aformat=sample_fmts={sample}"
    depth = ["-bits_per_raw_sample", str(bits)] if path.suffix == ".flac" else []
    ffmpeg("-f", "lavfi", "-i", source, "-ac", "2", *depth, *codec, str(path))
    return path


def decoded(source: str, data: bytes | None = None) -> bytes:
    """Return the samples of a file, or of data if the source is "-"."""
    return ffmpeg("-i", source, "-f", "s32le", "-", data=data)


def stream_format(data: bytes) -> tuple[int, int]:
    """Return the sample rate and bit depth a FLAC stream says it has."""
    assert data[:4] == b"fLaC"
    info = int.from_bytes(data[18:26], "big")  # 20 bits rate, 3 channels, 5 depth
    return info >> 44, (info >> 36 & 31) + 1


@pytest.mark.parametrize("bits", [16, 24])
@pytest.mark.parametrize("rate", [44100, 48000, 96000, 192000])
async def test_original_is_identical(server, tmp_path, rate, bits) -> None:
    """With original quality, lossless audio arrives bit for bit and gapless."""
    server.original = True
    path = noise(tmp_path / "a.flac", rate, bits)
    stream = add(server, [local_track(path, 1), local_track(path, 1)])
    flac = await read_stream(stream.url)
    assert stream_format(flac) == (rate, 24)
    expected = decoded(str(path))
    if bits == 24:  # the test is only worth something if the low bits are used
        assert any(expected[1::4])
    assert decoded("-", flac) == expected * 2


@pytest.mark.parametrize(
    ("name", "rate", "bits", "codec", "sent"),
    [
        ("a.wav", 96000, 24, ["-c:a", "pcm_s24le"], (96000, 24)),
        ("a.m4a", 48000, 24, ["-c:a", "alac", "-sample_fmt", "s32p"], (48000, 24)),
        ("a.m4a", 44100, 16, ["-c:a", "alac"], (44100, 24)),
        ("a.mp3", 48000, 16, ["-c:a", "libmp3lame"], (48000, 24)),
        ("a.m4a", 44100, 16, ["-c:a", "aac"], (44100, 24)),
        ("a.wav", 384000, 24, ["-c:a", "pcm_s24le"], (192000, 24)),
        ("a.wav", 22050, 16, ["-c:a", "pcm_s16le"], (44100, 24)),
    ],
)
async def test_original_format(server, tmp_path, name, rate, bits, codec, sent) -> None:
    """Each kind of file is sent in its own format, within what players support."""
    server.original = True
    path = noise(tmp_path / name, rate, bits, *codec)
    flac = await read_stream(add(server, [local_track(path, 1)]).url)
    assert stream_format(flac) == sent


def test_dsd_format() -> None:
    """DSD, which ffmpeg cannot write, becomes the highest rate of its family."""
    assert (sent_rate(352800), sent_rate(705600)) == (176400, 176400)


async def test_original_joins_bit_depths(server, tmp_path) -> None:
    """16 and 24 bits at one sample rate share a stream, both unchanged."""
    server.original = True
    paths = [noise(tmp_path / f"{bits}.flac", 48000, bits) for bits in (16, 24, 16)]
    stream = add(server, [local_track(path, 1) for path in paths])
    flac = await read_stream(stream.url)
    assert decoded("-", flac) == b"".join(decoded(str(path)) for path in paths)


async def test_high_quality(server, tmp_path) -> None:
    """Every rate becomes 96 kHz in one stream, with no gap or loss of treble."""
    server.fmt = Format(96000, 24)
    path = tone(tmp_path / "a.flac", 2)
    stream = add(server, [local_track(path, 2), local_track(path, 2)])
    flac = await read_stream(stream.url)
    assert stream_format(flac) == (96000, 24)
    pcm = array.array("i", ffmpeg("-i", "-", "-f", "s32le", "-ac", "1", "-", data=flac))
    assert len(pcm) == 4 * 96000
    join = stream.render.marks[1][0]
    steps = [abs(b - a) for a, b in pairwise(pcm)]
    # Each track is converted on its own, which leaves a trace of some 0.1 ms.
    steady, near = max(steps[48000:96000]), slice(join - 20, join + 20)
    assert max(steps[near]) - steady <= max(pcm) * 0.03
    steps[near] = []
    assert max(steps[join - 1000 : join + 1000]) <= steady * 1.01

    def loudness(source: str, data: bytes | None = None) -> float:
        raw = ffmpeg("-i", source, "-f", "f32le", "-ac", "1", "-", data=data)
        samples = array.array("f", raw)[4000:-4000]
        return (sum(sample**2 for sample in samples) / len(samples)) ** 0.5

    for hertz in (1000, 18000):
        treble = tmp_path / f"{hertz}.flac"
        source = f"sine=frequency={hertz}:sample_rate={RATE}:duration=1"
        ffmpeg("-f", "lavfi", "-i", source, "-ac", "2", str(treble))
        flac = await read_stream(add(server, [local_track(treble, 1)]).url)
        assert loudness("-", flac) == pytest.approx(loudness(str(treble)), rel=0.02)

    tracks = [
        local_track(noise(tmp_path / f"{rate}.flac", rate, 24), 1)
        for rate in (44100, 48000, 176400)
    ]
    stream = add(server, tracks)
    await read_stream(stream.url)
    assert stream.render.frames == 3 * 96000


async def test_cd_quality_joins_every_format(server, tmp_path) -> None:
    """Without original quality, one stream carries every format."""
    tracks = [
        local_track(noise(tmp_path / "a.flac", 96000, 24), 1),
        local_track(noise(tmp_path / "b.flac", 48000, 16), 1),
    ]
    stream = add(server, tracks)
    assert stream_format(await read_stream(stream.url)) == (RATE, 16)
    assert stream.render.frames == 2 * RATE


async def test_unreadable_first_track(server, tmp_path) -> None:
    """The format comes from the first track that can be played."""
    server.original = True
    bad = tmp_path / "bad.flac"
    bad.write_bytes(b"not audio")

    async def broken() -> str:
        raise OSError("gone")

    good = local_track(noise(tmp_path / "a.flac", 96000, 24), 1)
    tracks = [Track("broken", 1000, broken), local_track(bad, 1), good]
    stream = add(server, tracks)
    assert stream_format(await read_stream(stream.url)) == (96000, 24)
    assert stream.render.frames == 96000
    assert stream.position(0.5) == (good, 500)


async def test_format_change(server, tmp_path) -> None:
    """A new stream starts when the old one has been heard, not when it was sent."""
    server.original, server.tail = True, math.inf
    cd, high = tmp_path / "cd.flac", tmp_path / "high.flac"
    one, two = keep(noise(cd, 44100, 16, seconds=2), 2, 2)
    three, four = keep(noise(high, 96000, 24, seconds=2), 2, 2)
    speaker, events = SilentSpeaker(), []
    player = Player(server, speaker, lambda kind, **_k: events.append(kind))
    try:
        player.load([one, two, three, four])
        await wait_for(lambda: player.state == "playing")
        first = player.stream
        await wait_for(lambda: first.render.music_end is not None)
        assert first.render.music_end == 4 * 44100
        assert player.track is one  # all of it was sent ahead
        seen = [one]
        heard = 0.0

        def followed() -> bool:
            nonlocal heard
            if player.stream is first:
                heard = player.elapsed()
                # A speaker that sees its stream close may fetch it again.
                assert first.render.closed_at is None
            if player.track is not seen[-1]:
                seen.append(player.track)
            return player.stream not in (None, first) and player.state == "playing"

        await wait_for(followed)
        assert heard >= 3.9
        assert seen == [one, two, three]
        second = player.stream
        assert (second.fmt.rate, second.fmt.bits) == (96000, 24)
        assert "stop_accepted" not in events  # the speaker went straight over
        player.seek(1000)
        await wait_for(lambda: player.stream not in (None, second))
        await wait_for(lambda: player.track is four)
        assert player.stream.fmt == second.fmt
        await wait_for(lambda: player.state == "stopped")
    finally:
        await player.close()


async def test_replacing_a_stalled_stream(server, tmp_path) -> None:
    """A stream whose speaker stopped reading can be replaced at once."""
    server.fmt, server.ahead = Format(codec="wav"), 1000
    track = local_track(tone(tmp_path / "a.flac", 120), 120)
    track.discard = lambda: None
    speaker = SilentSpeaker()
    player = Player(server, speaker, lambda *_a, **_k: None)
    try:
        for _ in range(3):
            player.load([track])
            await wait_for(lambda: player.state == "playing")
            first = player.stream
            await speaker.pause()
            await asyncio.sleep(0.5)  # let every buffer fill up
            player.seek(5000)
            await wait_for(lambda old=first: player.stream not in (None, old))
            await wait_for(lambda: player.state == "playing")
            await wait_for(lambda: len(server.streams) == 1)
    finally:
        await asyncio.wait_for(player.close(), 10)


async def test_reconnect_continues(server, tmp_path) -> None:
    """A speaker that fetches its stream again goes on from what was heard.

    BluOS does this when a speaker joins its group, and reports a pause meanwhile.
    """
    track = local_track(tone(tmp_path / "a.flac", 60), 60)
    track.discard = lambda: None
    speaker = SilentSpeaker()
    player = Player(server, speaker, lambda *_a, **_k: None)
    try:
        player.load([track], 0, 20000)
        await wait_for(lambda: player.position()[1] > 21000)
        stream, before = player.stream, player.position()[1]
        player._last_command = float("-inf")
        player._follow("paused")
        await speaker.play(stream.url)
        await wait_for(lambda: player.state == "playing")
        assert player.stream is stream
        assert before - 50 <= player.position()[1] <= before + 2000
        assert before - 50 <= stream.offset_ms <= before + 2000
        # A pause the user asked for is still a pause after a reconnect.
        player.pause()
        held = player.position()[1]
        await speaker.play(stream.url)
        await wait_for(lambda: stream.render.first_byte_at is not None)
        assert player.state == "paused"
        assert abs(player.position()[1] - held) < 100
    finally:
        await player.close()


async def test_stops_before_the_stream_ends(server, tmp_path) -> None:
    """The speaker is told to stop while it still has silence of ours to play.

    BluOS starts its own queue as soon as a stream ends, and before that fetches a
    closed stream again. All the music is sent at once here, as near a song's end.
    """
    server.tail = math.inf
    (track,) = keep(tone(tmp_path / "a.flac", 2), 2, 1)
    speaker, open_at_stop = SilentSpeaker(), []
    player = Player(server, speaker, lambda *_a, **_k: None)
    real_play, real_stop = speaker.play, speaker.stop

    async def play(url: str) -> None:
        await real_play(url)
        speaker.stop = stop

    async def stop() -> None:
        speaker.stop = real_stop
        open_at_stop.append(not speaker._task.done())
        await real_stop()

    speaker.play = play
    try:
        player.load([track])
        await wait_for(lambda: player.state == "playing")
        render, started = player.stream.render, time.monotonic()
        await wait_for(lambda: player.state == "stopped")
        await player.settle()
        assert open_at_stop == [True]
        assert render.music_end == 2 * RATE
        assert time.monotonic() - started < 4  # not only after the silence
    finally:
        await player.close()


async def test_taken_over(server, tmp_path, monkeypatch) -> None:
    """Another source takes the speaker: we are paused, and play takes it back."""
    monkeypatch.setattr(playback_player, "LOST_AFTER", 1.0)
    (track,) = keep(tone(tmp_path / "a.flac", 60), 60, 1)
    speaker, calls = SilentSpeaker(), []

    async def resume() -> None:
        calls.append("resume")

    player = Player(server, speaker, lambda *_a, **_k: None)
    try:
        player.load([track], 0, 20000)
        await wait_for(lambda: player.position()[1] > 21000)
        first, stop, speaker.resume = player.stream, speaker.stop, resume
        await stop()  # drops the stream, as when it starts to play something else
        dropped = player.position()[1]
        await wait_for(lambda: player.state == "paused")
        assert abs(player.position()[1] - dropped) < 700
        player._last_command = float("-inf")
        player._follow("playing")  # the other source, not ours
        assert player.state == "paused"

        player.resume()
        await wait_for(lambda: player.state == "playing")
        assert player.stream is not first
        assert abs(player.stream.offset_ms - dropped) < 700
        assert calls == []

        # Taken over while paused; then stopping leaves the other music alone.
        player.pause()
        await player.settle()
        await stop()
        await wait_for(lambda: player._dropped_at() is not None)

        async def stop_again() -> None:
            calls.append("stop")

        speaker.stop, player._reported = stop_again, "playing"
        player.stop()
        await player.settle()
        assert (player.state, calls) == ("stopped", [])
        speaker.stop = stop
    finally:
        await player.close()


async def test_player_position(server, tmp_path) -> None:
    """Position follows the clock, pauses included, across track and end."""
    path = tone(tmp_path / "a.flac", 2)
    keep = [local_track(path, 2) for _ in range(2)]
    for track in keep:
        track.discard = lambda: None
    player = Player(server, SilentSpeaker(), lambda *_a, **_k: None)
    try:
        player.load(keep, 0, 1000)
        assert (player.state, player.position()) == ("buffering", (0, 1000))
        await wait_for(lambda: player.state == "playing")
        player.pause()
        held = player.position()
        await asyncio.sleep(0.4)
        assert abs(player.position()[1] - held[1]) < 50
        # Dragging the progress bar: pause, seekTo, play.
        player.seek(1500)
        assert (player.state, player.position()) == ("paused", (0, 1500))
        player.resume()
        await wait_for(lambda: player.position()[0] == 1)
        await wait_for(lambda: player.state == "stopped")
    finally:
        await player.close()


def keep(path: Path, seconds: int, count: int) -> list[Track]:
    """Return tracks that share one file, which must survive them."""
    tracks = [local_track(path, seconds) for _ in range(count)]
    for track in tracks:
        track.discard = lambda: None
    return tracks


async def test_repeat(server, tmp_path) -> None:
    """Repeat goes on in the same stream, and turning it off ends the queue."""
    one, two = keep(tone(tmp_path / "a.flac", 1), 1, 2)
    player = Player(server, SilentSpeaker(), lambda *_a, **_k: None)
    try:
        player.set_repeat(REPEAT_ALL)
        player.load([one, two])
        await wait_for(lambda: player.track is two)
        stream = player.stream
        await wait_for(lambda: player.track is one)
        assert player.stream is stream
        player.set_repeat(REPEAT_ONE)
        assert player.next_after(one) is one
        # What was sent for repeat all is replaced, as it would play next.
        await wait_for(lambda: player.stream not in (None, stream))
        assert player.track is one
        player.set_repeat(0)
        await wait_for(lambda: player.track is two)
        await wait_for(lambda: player.state == "stopped")
    finally:
        await player.close()


async def test_queue_changes(server, tmp_path) -> None:
    """A change only interrupts if the speaker already has the wrong track."""
    server.ahead = 2
    one, two, three, four = keep(tone(tmp_path / "a.flac", 10), 10, 4)
    player = Player(server, SilentSpeaker(), lambda *_a, **_k: None)
    try:
        player.load([one, two, three])
        await wait_for(lambda: player.state == "playing")
        stream = player.stream
        player.update([one, three, two, four])  # nothing after "one" is sent yet
        assert player.stream is stream
        assert player.next_after(one) is three

        player.seek(9000)
        await wait_for(lambda: player.stream not in (None, stream))
        stream = player.stream
        await wait_for(lambda: stream.upcoming(player.elapsed()) == [three])
        player.update([one, two, three, four])  # "three" was sent, "two" is next
        assert player.stream is None
        assert player.position()[0] == 0
        assert player.position()[1] >= 9000
        await wait_for(lambda: player.track is two)

        player.update([one, three, four])  # the one playing is gone
        assert player.track is three
        player.update([one])
        assert player.state == "stopped"
    finally:
        await player.close()


def slow(track: Track) -> asyncio.Event:
    """Make a track's download wait for the returned event."""
    fetch, ready = track.fetch, asyncio.Event()

    async def wait() -> str:
        await ready.wait()
        return await fetch()

    track.fetch = wait
    return ready


async def test_play_next_is_fetched_at_once(server, tmp_path) -> None:
    """A new next track is here before its turn, so the stream never waits for it."""
    server.ahead = 2
    one, two, three = keep(tone(tmp_path / "a.flac", 20), 20, 3)
    player = Player(server, SilentSpeaker(), lambda *_a, **_k: None)
    try:
        player.load([one, two])
        await wait_for(lambda: player.state == "playing")
        stream = player.stream
        player.update([one, three, two])  # nothing after "one" is sent yet
        assert three._task is not None
        await wait_for(three._task.done)
        assert player.stream is stream
    finally:
        await player.close()


async def test_late_play_next(server, tmp_path) -> None:
    """A stream with a wrong track plays on until the right one is here."""
    one, two, three, four = keep(tone(tmp_path / "a.flac", 20), 20, 4)
    ready, never = slow(three), slow(four)
    player = Player(server, SilentSpeaker(), lambda *_a, **_k: None)
    try:
        player.load([one, two])
        await wait_for(lambda: player.state == "playing")
        stream = player.stream
        await wait_for(lambda: stream.upcoming(player.elapsed()) == [two])
        player.update([one, three, two])
        await asyncio.sleep(1.2)  # two rounds of the watcher
        assert player.stream is stream
        before = player.position()[1]
        ready.set()
        await wait_for(lambda: player.stream not in (None, stream))
        assert player.track is one
        assert player.position()[1] >= before

        # A download that takes too long is not waited for: "three" must not play.
        stream = player.stream
        player.seek(14000)
        await wait_for(lambda: player.stream not in (None, stream))
        stream = player.stream
        await wait_for(lambda: stream.upcoming(player.elapsed()) == [three])
        player.update([one, four])
        assert player.stream is stream
        await wait_for(lambda: player.stream not in (None, stream))
        assert player.track is one
    finally:
        never.set()
        await player.close()


@dataclass
class FakePlex:
    """A Plex server with one play queue, answering like the real one."""

    file: bytes
    port: int = 0
    order: list[int] = field(default_factory=lambda: [1, 2, 3])
    shuffled: bool = False
    can_move: bool = True
    put_delay: float = 0.0  # seconds it takes to change the queue
    window: int = 50  # what it sends of a long queue when not asked for more
    caps: list[int] = field(default_factory=list)  # limits for the next answers
    cuts: int = 0  # how many file downloads to break off half way
    requests: list[str] = field(default_factory=list)
    reports: list[dict[str, str]] = field(default_factory=list)
    tokens: set[str | None] = field(default_factory=set)
    albums: dict[int, str] = field(default_factory=dict)
    loudness: dict[int, dict] = field(default_factory=dict)  # tracks Plex analysed

    def item(self, n: int) -> dict:
        """Return a track's own details, which a queue does not have all of."""
        audio = {"streamType": 2, **self.loudness.get(n, {})}
        part = {"key": f"/library/parts/{n}/file.flac", "Stream": [audio]}
        return {"key": f"/library/metadata/{n}", "Media": [{"Part": [part]}]}

    def queue(self, window: int) -> dict:
        return {
            "playQueueID": 77,
            "playQueueSelectedItemID": 502,
            "playQueueSelectedItemOffset": 1,
            "playQueueShuffled": self.shuffled,
            "playQueueTotalCount": len(self.order),
            "playQueueVersion": 1,
            "Metadata": [
                {
                    "playQueueItemID": 500 + n,
                    "key": f"/library/metadata/{n}",
                    "ratingKey": str(n),
                    "title": f'Track "{n}" & more',
                    "grandparentTitle": "Artist",
                    "parentThumb": f"/library/metadata/{n}0/thumb/1",
                    "duration": 20000,
                    "parentRatingKey": self.albums.get(n, f"{n}0"),
                    "Media": [{"Part": [{"key": f"/library/parts/{n}/file.flac"}]}],
                }
                for n in self.order[:window]
            ],
        }

    async def serve(self, reader, writer) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        self.requests.append(head.split("\r\n")[0])
        method, target = head.split(" ")[:2]
        url = urlsplit(target)
        query = dict(parse_qsl(url.query))
        headers = dict(
            line.lower().split(": ", 1) for line in head.split("\r\n")[1:] if line
        )
        self.tokens.add(headers.get("x-plex-token"))
        body, status = b"", "200 OK"
        if method == "PUT":
            await asyncio.sleep(self.put_delay)
        if url.path == "/:/timeline":
            self.reports.append(query)
        elif method == "PUT" and url.path.endswith("/move"):
            if self.can_move:
                item = int(url.path.split("/")[-2]) - 500
                self.order = [item, *(n for n in self.order if n != item)]
            else:
                status = "404 Not Found"
        elif method == "PUT":  # the first one stays when the others are shuffled
            self.shuffled = url.path.endswith("/shuffle")
            first, *others = self.order
            self.order = [first, *others[::-1]] if self.shuffled else [1, 2, 3]
        elif url.path.startswith("/playQueues"):
            cap = self.caps.pop(0) if self.caps else 1000
            queue = self.queue(min(cap, int(query.get("window", self.window))))
            body = json.dumps({"MediaContainer": queue}).encode()
        elif url.path.startswith("/library/metadata/"):
            number = int(url.path.rsplit("/", 1)[-1])
            if number in self.loudness:
                details = {"MediaContainer": {"Metadata": [self.item(number)]}}
                body = json.dumps(details).encode()
            else:
                status = "404 Not Found"
        else:
            start = int(headers.get("range", "bytes=0-")[6:-1])
            body = self.file[start:]
            status = "206 Partial Content" if start else status
        sent = body
        if body and url.path.startswith("/library/parts") and self.cuts:
            self.cuts -= 1
            sent = body[: len(body) // 2]
        writer.write(
            f"HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n".encode()
            + sent
        )
        await writer.drain()
        writer.close()


class Probe:
    """Two dry-run rooms, a stand-in Plex server, and what Plexamp would send."""

    def __init__(self, plex: FakePlex, host: MeshHost, logged: list[dict]) -> None:
        self.plex, self.host, self.logged = plex, host, logged
        self.one, self.two = host.rooms.values()

    async def send(self, command: str, **query: str) -> None:
        target = f"/player/playback/{command}?{urlencode(query)}"
        port = self.one.config.companion_port
        response = await http_get(LOOPBACK, port, target, {})
        assert response.status == "200 OK"

    async def cast(self, command: str = "createPlayQueue", **query: str) -> None:
        await self.send(
            command,
            **{
                "uri": "server://abc/com.plexapp.plugins.library/library/metadata/9",
                "key": "/library/metadata/2",
                "shuffle": "0",
                "token": TOKEN,
                "type": "audio",
                "protocol": "http",
                "address": LOOPBACK,
                "port": str(self.plex.port),
                "machineIdentifier": "abc",
                **query,
            },
        )

    async def timeline(self) -> ElementTree.Element:
        target = "/player/timeline/poll?wait=0&includeMetadata=1&commandID=5"
        port = self.one.config.companion_port
        response = await http_get(LOOPBACK, port, target, {})
        assert TOKEN.encode() not in response.body
        return ElementTree.fromstring(response.body)[0]

    def queue_ids(self) -> list[int]:
        return [track.meta["playQueueItemID"] for track in self.one.player.tracks]


@pytest.fixture
async def probe(socket_enabled, tmp_path) -> AsyncIterator[Probe]:
    """Run the probe, and check afterwards that the token never got out."""
    plex = FakePlex(tone(tmp_path / "a.flac", 20).read_bytes())
    plex_server = await asyncio.start_server(plex.serve, LOOPBACK, 0)
    plex.port = plex_server.sockets[0].getsockname()[1]
    logged: list[dict] = []
    groups = player_probe.SpeakerGroups()
    host = groups.host = MeshHost(
        HostConfig(ip=LOOPBACK, enable_beacon=False, enable_gdm=False),
        listener=groups,
        log_hook=logged.append,
    )
    playback = Playback(host, StreamServer(LOOPBACK, 0, host.log))
    await playback.start()
    for name in ("One", "Two"):
        args = SimpleNamespace(
            dry_run=True,
            room=[name],
            state_dir=str(tmp_path / "state"),
            port=free_port(),
            companion_port=free_port(),
        )
        await player_probe.add_rooms(args, playback)
    await host.start()
    try:
        yield Probe(plex, host, logged)
    finally:
        await playback.stop_playing()
        await host.stop()
        await playback.stop()
        plex_server.close()
    assert not await asyncio.to_thread(Path(playback.folder).exists)
    with pytest.raises(OSError):
        await asyncio.open_connection(LOOPBACK, playback.server.port)
    assert plex.tokens == {TOKEN.lower()}
    assert not any("token" in request.lower() for request in plex.requests)
    assert TOKEN not in json.dumps(logged, default=str)


async def test_cast_plays_the_queue(probe) -> None:
    """A cast fetches the queue, plays it and reports it to Plexamp."""
    one, two, host = probe.one, probe.two, probe.host
    assert (await probe.timeline()).get("state") == "stopped"
    await probe.cast()
    await wait_for(lambda: one.player.state == "playing")
    assert probe.plex.requests[0].startswith("POST /playQueues?")
    assert one.player.stream.offset_ms == 0
    playing = await probe.timeline()
    assert playing.get("state") == "playing"
    assert playing.get("playQueueItemID") == "502"
    assert playing.get("duration") == "20000"
    assert playing.get("providerIdentifier") == "com.plexapp.plugins.library"
    assert len(playing) == 0
    entry = host.players_for(one)[0]
    assert (entry["state"], entry["key"]) == ("playing", "/library/metadata/2")
    assert entry["hasNextTrack"] is True

    await probe.send("pause")
    await probe.send("seekTo", offset="12000")
    assert (await probe.timeline()).get("time") == "12000"
    assert (await probe.timeline()).get("state") == "paused"
    await probe.send("play")
    await wait_for(lambda: one.player.state == "playing")
    assert 12000 <= one.player.position()[1] < 15000

    await probe.send("skipNext")
    await wait_for(lambda: one.player.state == "playing")
    assert one.player.position()[0] == 2
    assert host.players_for(one)[0]["hasNextTrack"] is False

    # A room without a Caldera node behind it leads a group, then drops it.
    both = f"{one.uuid},{two.uuid}"
    await probe.send("setSinksForSource", source=one.uuid, sinks=both)
    assert two.membership == one.uuid
    await probe.send("setSinksForSource", source=one.uuid, sinks="")
    assert two.membership is None
    assert one.player.state == "playing"

    await probe.send("stop")
    assert (await probe.timeline()).get("state") == "stopped"


async def test_equalizer_is_logged(probe) -> None:
    """The log tells what Plexamp sends for functions that we do not have."""
    await probe.cast()
    query = {"bands": "100,3.5,1.41", "filters": "1"}
    await probe.send("setEqualizerBands", **query)
    logged = [rec for rec in probe.logged if rec["kind"] == "UNKNOWN_COMMAND"]
    assert [(rec["command"], rec["query"]) for rec in logged] == [
        ("setEqualizerBands", query)
    ]


async def test_play_pause(probe) -> None:
    """One command pauses, and the same one goes on."""
    await probe.send("playPause")  # nothing to play yet
    assert probe.one.player.mode == "stopped"
    await probe.cast()
    await wait_for(lambda: probe.one.player.state == "playing")
    await probe.send("playPause")
    assert probe.one.player.mode == "paused"
    await probe.send("playPause")
    assert probe.one.player.mode == "playing"
    assert not any(rec["kind"] == "UNKNOWN_COMMAND" for rec in probe.logged)


async def test_levelling(probe) -> None:
    """Songs from one album side by side share a gain; others get their own."""
    player, plex = probe.one.player, probe.plex
    player.server.level = True
    plex.order, plex.albums = [1, 2, 3, 4], {2: "A", 3: "A"}
    # As a real server answers: text, and the album's gain twice.
    loud = {"loudness": "-8", "gain": "-9", "peak": "1", "albumGain": "-9"}
    loud["albumPeak"] = "1"
    plex.loudness = {2: loud, 3: {**loud, "loudness": "-12"}, 4: loud}
    await probe.cast()
    await wait_for(lambda: player.state == "playing")
    one, two, three, four = player.tracks
    for track in player.tracks:
        await track.path()
    gain = player.server.gain_of
    assert (gain(two), gain(three)) == (-5, -5)  # the album is at -9 LUFS
    assert gain(four) == -6
    assert gain(one) == 0  # Plex says nothing about it
    assert [r["title"] for r in probe.logged if r["kind"] == "loudness_failed"] == [
        one.title
    ]

    plex.order = [2, 1, 3, 4]  # no longer side by side
    await probe.send("refreshPlayQueue")
    await wait_for(lambda: probe.queue_ids() == [502, 501, 503, 504])
    assert gain(two) == -5  # it is playing: its volume does not jump
    assert gain(three) == -2


async def test_no_levelling(probe) -> None:
    """Unless asked for, nothing is levelled or looked up."""
    probe.plex.loudness = {2: {"loudness": -8}}
    await probe.cast()
    await wait_for(lambda: probe.one.player.state == "playing")
    track = probe.one.player.track
    assert (track.loudness, probe.one.player.server.gain_of(track)) == (None, 0)
    assert not any("GET /library/metadata" in r for r in probe.plex.requests)


async def test_paused_cast(probe) -> None:
    """Paused music moved to this player waits where it was."""
    await probe.cast(
        "playMedia", containerKey="/playQueues/77?own=1", offset="7000", paused="1"
    )
    await wait_for(lambda: probe.one.player.mode == "paused")
    timeline = await probe.timeline()
    assert (timeline.get("state"), timeline.get("time")) == ("paused", "7000")
    await probe.send("play")
    await wait_for(lambda: probe.one.player.state == "playing")
    assert 7000 <= probe.one.player.position()[1] < 9000


async def test_shuffle_repeat_and_refresh(probe) -> None:
    """The server reorders the queue; the current track plays on."""
    player = probe.one.player
    await probe.cast()
    await wait_for(lambda: player.state == "playing")
    current = player.track
    await probe.send("setParameters", shuffle="1")
    await wait_for(lambda: probe.queue_ids() == [502, 503, 501])
    assert player.track is current
    assert (await probe.timeline()).get("shuffle") == "1"
    (change,) = [r for r in probe.logged if r["kind"] == "queue_changed"]
    places = ("index", "selected", "known", "same_start", "before")
    assert [change[name] for name in places] == [0, 0, 3, 0, 3]
    await probe.send("setParameters", shuffle="0", repeat="2")
    await wait_for(lambda: probe.queue_ids() == [501, 502, 503])
    timeline = await probe.timeline()
    assert (timeline.get("shuffle"), timeline.get("repeat")) == ("0", "2")
    assert player.next_after(player.tracks[-1]) is player.tracks[0]
    probe.plex.order = [1, 2, 4, 3]  # "play next" in Plexamp
    await probe.send("refreshPlayQueue", playQueueID="77")
    await wait_for(lambda: probe.queue_ids() == [501, 502, 504, 503])
    assert player.track is current
    assert not any("failed" in record["kind"] for record in probe.logged)


async def test_shuffle_on_the_last_track(probe) -> None:
    """The others follow the last track, as when shuffling in Plexamp itself."""
    player = probe.one.player
    await probe.cast()
    await wait_for(lambda: player.state == "playing")
    await probe.send("skipTo", playQueueItemID="503")
    await wait_for(lambda: player.state == "playing" and player.position()[0] == 2)
    current, stream = player.track, player.stream
    await probe.send("setParameters", shuffle="1")
    await wait_for(lambda: probe.queue_ids() == [503, 502, 501])
    assert (player.track, player.stream) == (current, stream)  # not interrupted
    assert player.next_after(current) is player.tracks[1]

    await probe.send("setParameters", shuffle="0")
    await wait_for(lambda: probe.queue_ids() == [501, 502, 503])
    probe.plex.can_move = False  # then it shuffles without
    await probe.send("setParameters", shuffle="1")
    await wait_for(lambda: probe.queue_ids() == [501, 503, 502])
    assert any(record["kind"] == "move_failed" for record in probe.logged)


async def test_shuffle_is_answered_when_done(probe, monkeypatch) -> None:
    """Plexamp reads the queue after the answer, so it must be the new one by then."""
    await probe.cast()
    await wait_for(lambda: probe.one.player.state == "playing")
    probe.plex.put_delay = 0.3
    await probe.send("setParameters", shuffle="1")
    assert probe.plex.order == [2, 3, 1]
    assert probe.queue_ids() == [502, 503, 501]
    assert (await probe.timeline()).get("shuffle") == "1"
    await probe.send("setParameters", shuffle="0")
    assert probe.plex.order == [1, 2, 3]
    assert probe.queue_ids() == [501, 502, 503]

    # A server that takes too long does not leave Plexamp without an answer.
    monkeypatch.setattr(playback_room, "SHUFFLE_ANSWER", 0.1)
    await probe.send("setParameters", shuffle="1")
    assert probe.queue_ids() == [501, 502, 503]
    await wait_for(lambda: probe.queue_ids() == [502, 503, 501])


async def test_long_queue(probe) -> None:
    """All of a queue is fetched when Plex first sends only part of it."""
    probe.plex.order = list(range(1, 121))
    await probe.cast()
    await wait_for(lambda: probe.one.player.state == "playing")
    assert len(probe.one.player.tracks) == 120


async def test_queue_that_fills_up_later(probe, monkeypatch) -> None:
    """Plex can send part of a new long queue even when asked for all of it."""
    monkeypatch.setattr(playback_room, "FILL_DELAYS", (0.2, 0.2))
    probe.plex.order, probe.plex.caps = list(range(1, 121)), [50, 80]
    await probe.cast()
    await wait_for(lambda: len(probe.one.player.tracks) == 80)
    await wait_for(lambda: len(probe.one.player.tracks) == 120)


async def test_certificates_are_read_in_a_thread(probe) -> None:
    """Home Assistant warns when its event loop waits for the disk."""
    threads, build = [], urllib.request.build_opener

    def build_opener(*handlers):
        threads.append(threading.get_ident())
        return build(*handlers)

    query = {"address": LOOPBACK, "port": str(probe.plex.port), "token": TOKEN}
    with patch("urllib.request.build_opener", build_opener):
        plex = PlexServer(query, "id", "Room", lambda *_a, **_k: None)
        await plex.read_queue(1, 200)
    assert len(threads) == 1
    assert threads[0] != threading.get_ident()


async def test_stream_behind(server, tmp_path) -> None:
    """It is logged when a speaker's audio is running out, once each time."""
    events = []
    server.log = lambda kind, **fields: events.append((kind, fields))
    stream = add(server, [local_track(tone(tmp_path / "a.flac", 1), 1)])
    render = playback_stream.Render(stream, LOOPBACK)
    encoder = SimpleNamespace(write=lambda _data: None, drain=lambda: asyncio.sleep(0))
    for ahead in (5, 25, 8, 6, 25, 9):  # the first is only the start
        render.frames = ahead * RATE
        await render._write(b"", encoder, time.monotonic())
    assert [fields["ahead"] for _kind, fields in events] == [8.0, 9.0]


async def test_cut_download_is_completed(probe) -> None:
    """A download that breaks off goes on where it stopped."""
    probe.plex.cuts = 2
    await probe.cast()
    await wait_for(lambda: probe.one.player.state == "playing")
    path = Path(await probe.one.player.track.path())
    assert await asyncio.to_thread(path.read_bytes) == probe.plex.file
    kinds = [record["kind"] for record in probe.logged]
    assert kinds.count("download_short") == 2
    assert "track_short" not in kinds


class GroupedSpeaker(SilentSpeaker):
    """A speaker in a Home Assistant group, the leader listed first."""

    def __init__(self, entity: str, group: list[str]) -> None:
        super().__init__()
        self.entity, self.group = entity, group

    async def state(self) -> dict:
        follower = bool(self.group) and self.group[0] != self.entity
        return {"group": self.group, "follower": follower}

    async def unjoin(self) -> None:
        self.group = []

    stand_alone = HomeAssistantSpeaker.stand_alone


async def test_existing_groups(probe) -> None:
    """Groups from before are shown, and casting to a member takes it out."""
    one, two = probe.one, probe.two
    group = ["media_player.two", "media_player.one"]
    one.player.speaker = GroupedSpeaker("media_player.one", group)
    two.player.speaker = GroupedSpeaker("media_player.two", group)
    await player_probe.adopt_groups(probe.host)
    assert (one.membership, two.membership) == (two.uuid, None)
    await probe.cast()
    await wait_for(lambda: one.player.state == "playing")
    assert one.membership is None
    assert one.player.speaker.group == []


async def test_reports_to_plex(probe) -> None:
    """The server hears what was played, and how far it got."""

    def reports() -> list[tuple[str, str]]:
        return [(r["ratingKey"], r["state"]) for r in probe.plex.reports]

    await probe.cast()
    await wait_for(lambda: ("2", "playing") in reports())
    await probe.send("seekTo", offset="18500")
    await wait_for(lambda: ("3", "playing") in reports())
    ended = [r for r in probe.plex.reports if r["state"] == "stopped"]
    assert [r["ratingKey"] for r in ended] == ["2"]
    assert int(ended[0]["time"]) > 18500
    assert ended[0]["duration"] == "20000"
    await probe.send("pause")
    await wait_for(lambda: reports()[-1] == ("3", "paused"))
    await probe.send("stop")
    await wait_for(lambda: reports()[-1] == ("3", "stopped"))
    count = len(reports())
    await asyncio.sleep(1.2)
    assert len(reports()) == count  # nothing more once it has stopped


async def test_cover_from_plex(probe) -> None:
    """The cover comes through us: the speaker never sees Plex or its token."""
    await probe.cast()
    await wait_for(lambda: probe.one.player.state == "playing")
    track, stream = probe.one.player.track, probe.one.player.stream
    details = stream.song_details(track)
    assert f"Artist - {track.title}".encode() in details
    assert TOKEN.encode() not in details
    server = probe.one.player.server
    answer = await http_get(LOOPBACK, server.port, f"/cover/{track.cover_id}.jpg", {})
    assert answer.body == probe.plex.file
    asked = next(r for r in probe.plex.requests if "/photo/" in r)
    assert "thumb%2F1" in asked
    assert TOKEN not in asked
