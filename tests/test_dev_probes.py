"""Tests for the issue #1 probes in dev/, with a stand-in Plex server and no speaker.

They need ffmpeg and are skipped without it.
"""

from __future__ import annotations

import array
import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
import json
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
from urllib.parse import urlencode
from xml.etree import ElementTree

import pytest

from .test_snapjack import LOOPBACK, free_port, wait_for

sys.path.insert(0, str(Path(__file__).parent.parent / "dev"))

from gapless import Format, StreamServer, Track
from playback import Player, SilentSpeaker
import player_probe
from snapjack import HostConfig, MeshHost
from snapjack.proxy import http_get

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


async def read_stream(url: str) -> bytes:
    """Fetch a whole stream."""
    port, _, path = url.removeprefix(f"http://{LOOPBACK}:").partition("/")
    response = await http_get(LOOPBACK, int(port), "/" + path, {})
    assert response.status == "200 OK"
    return response.body


@pytest.fixture
async def server(socket_enabled) -> AsyncIterator[StreamServer]:
    """Serve streams on a free port."""
    server = StreamServer(LOOPBACK, 0, lambda *_a, **_k: None)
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
    stream = server.add([local_track(path, 2), local_track(path, 2)])
    flac = await read_stream(stream.url)
    pcm = array.array("h", ffmpeg("-i", "-", "-f", "s16le", "-ac", "1", "-", data=flac))
    assert len(pcm) == 4 * RATE
    join = stream.render.marks[1][0]
    steps = [abs(pcm[i + 1] - pcm[i]) for i in range(len(pcm) - 1)]
    steady = max(steps[RATE // 2 : RATE])
    assert max(steps[join - 1000 : join + 1000]) <= steady * 1.5


async def test_aac_is_trimmed_after_a_seek(server, tmp_path) -> None:
    """The end padding is also cut when a track starts part way in."""
    path = tone(tmp_path / "a.m4a", 3, "-c:a", "aac")
    stream = server.add([local_track(path, 3)], 0, 1000)
    await read_stream(stream.url)
    assert stream.render.frames == 2 * RATE


async def test_bad_track_is_skipped(server, tmp_path) -> None:
    """A track that cannot be fetched does not end the stream."""
    path = tone(tmp_path / "a.flac", 1)

    async def broken() -> str:
        raise OSError("gone")

    stream = server.add([Track("broken", 1000, broken), local_track(path, 1)])
    await read_stream(stream.url)
    assert stream.render.frames == RATE
    assert stream.position(0.5) == (1, 500)


async def test_stream_ids(server, tmp_path) -> None:
    """Only a current random id is served, and the format is as configured."""
    stream = server.add([local_track(tone(tmp_path / "a.flac", 1), 1)])
    assert Format().content_type == "audio/flac"
    await server.remove(stream)
    path = stream.url.removeprefix(f"http://{LOOPBACK}:{server.port}")
    response = await http_get(LOOPBACK, server.port, path, {})
    assert response.status.startswith("404")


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


@dataclass
class FakePlex:
    """A Plex server with one play queue of three tracks."""

    file: bytes
    port: int = 0
    requests: list[str] = field(default_factory=list)
    tokens: set[str | None] = field(default_factory=set)

    def queue(self) -> dict:
        return {
            "playQueueID": 77,
            "playQueueSelectedItemID": 502,
            "playQueueSelectedItemOffset": 1,
            "playQueueVersion": 1,
            "Metadata": [
                {
                    "playQueueItemID": 500 + n,
                    "key": f"/library/metadata/{n}",
                    "ratingKey": str(n),
                    "title": f'Track "{n}" & more',
                    "grandparentTitle": "Artist",
                    "duration": 20000,
                    "Media": [{"Part": [{"key": f"/library/parts/{n}/file.flac"}]}],
                }
                for n in (1, 2, 3)
            ],
        }

    async def serve(self, reader, writer) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        self.requests.append(head.split("\r\n")[0])
        headers = dict(
            line.lower().split(": ", 1) for line in head.split("\r\n")[1:] if line
        )
        self.tokens.add(headers.get("x-plex-token"))
        body = self.file
        if "/playQueues" in head.split("\r\n")[0]:
            body = json.dumps({"MediaContainer": self.queue()}).encode()
        writer.write(
            f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n".encode()
            + body
        )
        await writer.drain()
        writer.close()


async def test_cast_plays_the_queue(socket_enabled, tmp_path) -> None:
    """A cast fetches the queue, plays it, reports it, and never shows the token."""
    plex = FakePlex(tone(tmp_path / "a.flac", 20).read_bytes())
    plex_server = await asyncio.start_server(plex.serve, LOOPBACK, 0)
    plex.port = plex_server.sockets[0].getsockname()[1]
    logged: list[dict] = []
    groups = player_probe.SpeakerGroups()
    host = groups.host = MeshHost(
        HostConfig(
            ip=LOOPBACK, enable_beacon=False, enable_gdm=False, allow_sources=True
        ),
        listener=groups,
        log_hook=logged.append,
    )
    server = StreamServer(LOOPBACK, 0, host.log)
    # Each room takes the next port, so find two pairs of free ports.
    args = SimpleNamespace(
        dry_run=True,
        room=["One"],
        state_dir=str(tmp_path / "state"),
        port=free_port(),
        companion_port=free_port(),
        latency=0.0,
        restart_after=None,
    )
    await player_probe.add_rooms(args, host, server, str(tmp_path))
    args.room, args.port, args.companion_port = ["Two"], free_port(), free_port()
    await player_probe.add_rooms(args, host, server, str(tmp_path))
    one, two = host.rooms.values()
    await server.start()
    await host.start()

    async def send(command: str, **query: str) -> None:
        target = f"/player/playback/{command}?{urlencode(query)}"
        response = await http_get(LOOPBACK, one.config.companion_port, target, {})
        assert response.status == "200 OK"

    async def timeline() -> ElementTree.Element:
        target = "/player/timeline/poll?wait=0&includeMetadata=1&commandID=5"
        response = await http_get(LOOPBACK, one.config.companion_port, target, {})
        assert TOKEN.encode() not in response.body
        return ElementTree.fromstring(response.body)[0]

    try:
        assert (await timeline()).get("state") == "stopped"
        await send(
            "createPlayQueue",
            uri="server://abc/com.plexapp.plugins.library/library/metadata/9",
            key="/library/metadata/2",
            shuffle="0",
            token=TOKEN,
            type="audio",
            protocol="http",
            address=LOOPBACK,
            port=str(plex.port),
            machineIdentifier="abc",
        )
        await wait_for(lambda: one.player.state == "playing")
        assert one.player.stream.offset_ms == 0
        playing = await timeline()
        assert playing.get("state") == "playing"
        assert playing.get("playQueueItemID") == "502"
        assert playing.get("duration") == "20000"
        assert playing.get("providerIdentifier") == "com.plexapp.plugins.library"
        assert len(playing) == 0
        entry = host.players_for(one)[0]
        assert (entry["state"], entry["key"]) == ("playing", "/library/metadata/2")
        assert entry["hasNextTrack"] is True

        await send("pause")
        await send("seekTo", offset="12000")
        assert (await timeline()).get("time") == "12000"
        assert (await timeline()).get("state") == "paused"
        await send("play")
        await wait_for(lambda: one.player.state == "playing")
        assert 12000 <= one.player.position()[1] < 15000

        await send("skipNext")
        await wait_for(lambda: one.player.state == "playing")
        assert one.player.position()[0] == 2
        assert host.players_for(one)[0]["hasNextTrack"] is False

        # A room without a Caldera node behind it leads a group, then drops it.
        await send("setSinksForSource", source=one.uuid, sinks=f"{one.uuid},{two.uuid}")
        assert two.membership == one.uuid
        await send("setSinksForSource", source=one.uuid, sinks="")
        assert two.membership is None
        assert one.player.state == "playing"

        await send("stop")
        assert (await timeline()).get("state") == "stopped"
    finally:
        for room in host.rooms.values():
            await room.player.close()
        await host.stop()
        await server.stop()
        plex_server.close()

    assert plex.tokens == {TOKEN.lower()}
    assert plex.requests[0].startswith("POST /playQueues?")
    assert not any("token" in request.lower() for request in plex.requests)
    assert TOKEN not in json.dumps(logged, default=str)
    assert any(record["kind"] == "queue" for record in logged)
