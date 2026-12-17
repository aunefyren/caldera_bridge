"""Join tracks into one continuous stream and serve it to a speaker (issue #1).

Each track is decoded to PCM by its own ffmpeg, the PCM is written back to back into
one encoder, and the encoder's output is the HTTP response. ffmpeg trims MP3 padding
while decoding; for AAC it leaves the end padding in (20 ms on a test file), so that
is cut here from the length in the MP4 container. The speaker only ever sees
/stream/<random id>; where the audio came from stays here.

Standard library and an ffmpeg binary only. Used by stream_test.py and
player_probe.py.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import secrets
import shutil
import time
from typing import Any

import fake_node  # noqa: F401  (puts the snapjack library on sys.path)
from snapjack.ws import STREAM_ERRORS, read_http_head

Log = Callable[..., None]
CHUNK = 16384
MAX_FAILURES = 5  # unplayable tracks in a row before giving up


@dataclass(frozen=True)
class Format:
    """The one format every track is converted to."""

    rate: int = 44100
    bits: int = 16
    codec: str = "flac"

    @property
    def pcm(self) -> str:
        return "s16le" if self.bits == 16 else "s32le"

    @property
    def frame_bytes(self) -> int:
        return 4 if self.bits == 16 else 8  # stereo

    @property
    def content_type(self) -> str:
        return {"flac": "audio/flac", "mp3": "audio/mpeg", "wav": "audio/wav"}[
            self.codec
        ]

    def encoder_args(self) -> list[str]:
        if self.codec == "mp3":
            return ["-c:a", "libmp3lame", "-b:a", "320k", "-f", "mp3"]
        if self.codec == "wav":
            return ["-c:a", f"pcm_s{self.bits}le", "-f", "wav"]
        depth = ["-sample_fmt", "s16"]
        if self.bits == 24:
            depth = ["-sample_fmt", "s32", "-bits_per_raw_sample", "24"]
        return ["-c:a", "flac", *depth, "-f", "flac"]


@dataclass(eq=False)  # the same song can be in a queue twice
class Track:
    """A track and a way to get it as a local file, fetched once when needed."""

    title: str
    duration_ms: int
    fetch: Callable[[], Awaitable[str]]
    meta: dict[str, Any] = field(default_factory=dict)
    _task: asyncio.Task | None = None

    def prefetch(self) -> asyncio.Task:
        if self._task is None or (
            self._task.done() and (self._task.cancelled() or self._task.exception())
        ):
            self._task = asyncio.ensure_future(self.fetch())
        return self._task

    async def path(self) -> str:
        # Shielded: a speaker dropping one connection must not cancel the download.
        return await asyncio.shield(self.prefetch())

    def discard(self) -> None:
        """Delete the local file; it is fetched again if needed."""
        task, self._task = self._task, None
        if task is None:
            return
        if not task.done():
            task.cancel()
        elif not task.cancelled() and task.exception() is None:
            with contextlib.suppress(OSError):  # Windows: still open elsewhere
                os.unlink(task.result())


class Render:
    """One playthrough of a stream, for one HTTP connection."""

    def __init__(self, stream: Stream, ip: str) -> None:
        self.stream, self.ip = stream, ip
        self.task = asyncio.current_task()
        self.frames = 0  # PCM frames handed to the encoder
        # (first frame, track, offset into that track in ms)
        self.marks: list[tuple[int, Track, int]] = []
        self.first_byte_at: float | None = None  # monotonic
        self.fed = False  # every track has been handed over
        self.closed = False

    async def feed(self, encoder: asyncio.StreamWriter) -> None:
        """Decode the tracks back to back into the encoder."""
        stream, server = self.stream, self.stream.server
        started = time.monotonic()
        track: Track | None = stream.track
        offset_ms, failures = stream.offset_ms, 0
        while track is not None and failures < MAX_FAILURES:
            before = self.frames
            try:
                path = await track.path()
            except Exception as err:  # a bad track must not end the queue
                server.log("track_fetch_failed", title=track.title, error=repr(err))
            else:
                if (following := stream.next_track(track)) is not None:
                    following.prefetch()
                self.marks.append((self.frames, track, offset_ms))
                server.log("track_join", title=track.title, at_frame=self.frames)
                await self._decode(path, offset_ms, encoder, started)
                sent_ms = (self.frames - before) * 1000 // server.fmt.rate
                missing = track.duration_ms - offset_ms - sent_ms
                if track.duration_ms and missing > 2000:
                    server.log("track_short", title=track.title, missing_ms=missing)
            failures = 0 if self.frames > before else failures + 1
            # Asked again: the queue may have changed while this track was sent.
            track, offset_ms = stream.next_track(track), 0
        self.fed = True
        encoder.close()

    async def _decode(
        self, path: str, offset_ms: int, encoder: asyncio.StreamWriter, started: float
    ) -> None:
        server, fmt = self.stream.server, self.stream.server.fmt
        seek = ["-ss", f"{offset_ms / 1000:.3f}"] if offset_ms else []
        samples = await aac_samples(server.ffmpeg, path, offset_ms)
        trim = [] if samples is None else ["-af", f"atrim=end_sample={samples}"]
        proc = await asyncio.create_subprocess_exec(
            *(server.ffmpeg, "-nostdin", "-v", "error", *seek, "-i", path),
            *(
                "-map",
                "0:a:0",
                *trim,
                "-ac",
                "2",
                "-ar",
                str(fmt.rate),
                "-f",
                fmt.pcm,
                "-",
            ),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        errors = asyncio.create_task(proc.stderr.read())
        carry = b""
        try:
            while data := await proc.stdout.read(CHUNK):
                data = carry + data
                whole = len(data) - len(data) % fmt.frame_bytes
                data, carry = data[:whole], data[whole:]
                ahead = self.frames / fmt.rate - (time.monotonic() - started)
                if ahead > server.ahead:
                    await asyncio.sleep(ahead - server.ahead)
                encoder.write(data)
                await encoder.drain()
                self.frames += len(data) // fmt.frame_bytes
            code = await proc.wait()
            # ffmpeg also exits with 0 after skipping damaged audio.
            if text := (await errors).decode("utf-8", "replace")[:500] or code:
                server.log("decode_failed", code=code, error=text)
        finally:
            errors.cancel()
            await _kill(proc)


class Stream:
    """Tracks from a starting point on, under one random address.

    What follows a track is asked for when it is needed, not fixed at the start.
    """

    def __init__(
        self,
        server: StreamServer,
        track: Track,
        offset_ms: int,
        next_track: Callable[[Track], Track | None],
    ) -> None:
        self.server, self.next_track = server, next_track
        self.track, self.offset_ms = track, offset_ms
        self.id = secrets.token_urlsafe(16)
        self.render: Render | None = None
        # Set by the player: called when a speaker fetches the stream again, and
        # returns the seconds heard so far.
        self.on_reconnect: Callable[[], float] = lambda: 0.0
        self.connections: set[asyncio.Task] = set()

    @property
    def url(self) -> str:
        return (
            f"http://{self.server.ip}:{self.server.port}"
            f"/stream/{self.id}.{self.server.fmt.codec}"
        )

    def position(self, elapsed: float) -> tuple[Track, int]:
        """Return (track, ms) for `elapsed` seconds of heard audio."""
        rate = self.server.fmt.rate
        frame = max(0, int(elapsed * rate))
        found = (self.track, self.offset_ms)
        for first, track, offset_ms in self.render.marks if self.render else []:
            if first > frame:
                break
            found = (track, offset_ms + (frame - first) * 1000 // rate)
        return found

    def upcoming(self, elapsed: float) -> list[Track]:
        """Return the tracks handed to the encoder but not heard yet."""
        frame = max(0, int(elapsed * self.server.fmt.rate))
        marks = self.render.marks if self.render else []
        # The first mark is the starting track, even before anything is heard.
        return [track for first, track, _ in marks[1:] if first > frame]

    def finished(self, elapsed: float) -> bool:
        """Return whether all the audio has been heard after `elapsed` seconds."""
        render = self.render
        return (
            render is not None
            and render.fed
            and elapsed * self.server.fmt.rate >= render.frames
        )


class StreamServer:
    """Serve streams to speakers. The random id is what protects a stream."""

    def __init__(
        self,
        ip: str,
        port: int,
        log: Log,
        fmt: Format | None = None,
        ffmpeg: str = "ffmpeg",
        ahead: float = 30.0,
    ) -> None:
        self.ip, self.port, self.log = ip, port, log
        self.fmt, self.ffmpeg = fmt or Format(), ffmpeg
        self.ahead = ahead  # seconds of audio to send ahead of real time
        self.streams: dict[str, Stream] = {}
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._accept, self.ip, self.port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server:
            self._server.close()
        for stream in list(self.streams.values()):
            await self.remove(stream)

    def add(
        self,
        track: Track,
        offset_ms: int,
        next_track: Callable[[Track], Track | None],
    ) -> Stream:
        stream = Stream(self, track, offset_ms, next_track)
        self.streams[stream.id] = stream
        return stream

    async def remove(self, stream: Stream) -> None:
        self.streams.pop(stream.id, None)
        tasks = list(stream.connections)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        ip = writer.get_extra_info("peername")[0]
        stream = None
        task = asyncio.current_task()
        try:
            start, headers, _raw = await asyncio.wait_for(read_http_head(reader), 10)
            method, path = ([*start.split(" "), "", ""])[:2]
            name = path.partition("?")[0].removeprefix("/stream/").rpartition(".")[0]
            stream = self.streams.get(name)
            # What speakers ask for (Range, HEAD, reconnects) is worth knowing.
            self.log(
                "stream_request",
                ip=ip,
                method=method,
                known=stream is not None,
                range=headers.get("range"),
                agent=headers.get("user-agent"),
            )
            if stream is None or method not in ("GET", "HEAD"):
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
                await writer.drain()
                return
            writer.write(
                (
                    f"HTTP/1.1 200 OK\r\nContent-Type: {self.fmt.content_type}\r\n"
                    "Cache-Control: no-store\r\nAccept-Ranges: none\r\n"
                    "Connection: close\r\n\r\n"
                ).encode()
            )
            await writer.drain()
            if method == "GET":
                stream.connections.add(task)
                await self._send(stream, writer, ip)
        except STREAM_ERRORS as err:
            self.log("stream_dropped", ip=ip, error=repr(err))
        except asyncio.CancelledError:
            pass  # the stream was replaced, or the server is stopping
        finally:
            if stream is not None:
                stream.connections.discard(task)
            writer.close()

    async def _send(
        self, stream: Stream, writer: asyncio.StreamWriter, ip: str
    ) -> None:
        # Grouped speakers may each connect; the first live one sets the clock.
        old, render = stream.render, Render(stream, ip)
        if old is None or old.closed or old.ip == ip:
            if old is not None:
                # The speaker fetched its stream again, as BluOS does when another
                # speaker joins it: go on from what was heard. Its old connection
                # may not have been seen to close yet.
                heard = stream.on_reconnect()
                stream.track, stream.offset_ms = stream.position(heard)
                self.log(
                    "stream_resumed",
                    title=stream.track.title,
                    offset_ms=stream.offset_ms,
                )
                if not old.closed:
                    old.task.cancel()
            stream.render = render
        raw = ("-f", self.fmt.pcm, "-ar", str(self.fmt.rate), "-ac", "2")
        encoder = await asyncio.create_subprocess_exec(
            *(self.ffmpeg, "-v", "error", "-probesize", "32", "-analyzeduration", "0"),
            *(*raw, "-i", "-", *self.fmt.encoder_args(), "-flush_packets", "1", "-"),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        feeder = asyncio.create_task(render.feed(encoder.stdin))
        sent = 0
        try:
            while data := await encoder.stdout.read(CHUNK):
                writer.write(data)
                await writer.drain()
                sent += len(data)
                if render.first_byte_at is None:
                    render.first_byte_at = time.monotonic()
                    self.log("stream_first_byte", ip=ip)
            await feeder
        finally:
            render.closed = True
            feeder.cancel()
            await asyncio.gather(feeder, return_exceptions=True)
            await _kill(encoder)
            self.log(
                "stream_closed",
                ip=ip,
                bytes=sent,
                seconds=round(render.frames / self.fmt.rate, 1),
                complete=render.fed,
            )


def find_ffmpeg(name: str) -> str | None:
    """Return the full path of ffmpeg, or None.

    Chocolatey puts a launcher on the PATH. It starts slowly, and killing it leaves
    the real ffmpeg running with our pipes open, so use the real one.
    """
    found = shutil.which(name)
    if found is None:
        return None
    path = Path(found)
    if path.parent.name == "bin" and path.parent.parent.name.lower() == "chocolatey":
        tools = path.parent.parent / "lib" / "ffmpeg" / "tools"
        return str(next(tools.glob("**/bin/ffmpeg.exe"), path))
    return found


async def probe(ffmpeg: str, path: str) -> dict[str, Any]:
    """Return ffprobe's view of a file; ffprobe ships beside ffmpeg."""
    folder, name = os.path.split(ffmpeg)
    proc = await asyncio.create_subprocess_exec(
        *(os.path.join(folder, name.replace("ffmpeg", "ffprobe")), "-v", "error"),
        *("-select_streams", "a:0", "-show_format", "-show_streams", "-of", "json"),
        path,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        out, _ = await proc.communicate()
    finally:
        await _kill(proc)
    return json.loads(out or b"{}")


async def aac_samples(ffmpeg: str, path: str, offset_ms: int) -> int | None:
    """Return how many samples remain from the offset in an AAC file in MP4.

    None for anything else: ffmpeg trims MP3 itself, lossless has no padding, and
    the length of a bare AAC file is only an estimate.
    """
    with open(path, "rb") as file:
        if file.read(8)[4:] != b"ftyp":  # not MP4: save starting a process
            return None
    info = await probe(ffmpeg, path)
    audio = (info.get("streams") or [{}])[0]
    if audio.get("codec_name") != "aac":
        return None
    rate = int(audio["sample_rate"])
    ticks, scale = (int(part) for part in audio["time_base"].split("/"))
    total = int(audio["duration_ts"]) * ticks * rate // scale
    return max(0, total - offset_ms * rate // 1000)


async def _kill(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
    if proc.stdin is not None:
        proc.stdin.close()

    async def finish() -> None:
        # With output still unread, asyncio never sees the process as finished.
        while proc.stdout is not None and await proc.stdout.read(65536):
            pass
        await proc.wait()

    with contextlib.suppress(TimeoutError):  # never hold up the next stream
        await asyncio.wait_for(finish(), 5)
