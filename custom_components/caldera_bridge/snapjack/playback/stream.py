"""Join tracks into one continuous stream and serve it to a speaker.

Each track is decoded to PCM by its own ffmpeg, the PCM is written back to back into
one encoder, and the encoder's output is the HTTP response. ffmpeg trims MP3 padding
while decoding; for AAC it leaves the end padding in (20 ms on a test file), so that
is cut here from the length in the MP4 container. A stream has one format, so when
the original sample rate is kept, it ends where the next track has another. The speaker
only ever sees /stream/<random id>; where the audio came from stays here.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
from dataclasses import dataclass, field, replace
import json
import math
import os
import secrets
import time
from typing import Any

from ..ws import STREAM_ERRORS, read_http_head
from .levelling import Loudness

Log = Callable[..., None]
CHUNK = 16384
METAINT = 16000  # bytes of audio between two places for song details
STATION = "Plexamp"  # the name of every stream, which stays while the songs change
BEHIND = 10.0  # seconds of audio in hand below which a speaker may run out
MAX_FAILURES = 5  # unplayable tracks in a row before giving up
# The sample rates sent as they are; players in general support no others.
RATES = (44100, 48000, 88200, 96000, 176400, 192000)


@dataclass(frozen=True)
class Format:
    """The one format every track in a stream is converted to."""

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
    artist: str = ""
    fetch_cover: Callable[[], Awaitable[bytes]] | None = None  # a JPEG
    cover_id: str = field(default_factory=lambda: secrets.token_urlsafe(16))
    loudness: Loudness | None = None  # known once fetched, if levelling is on
    as_album: bool = False  # level it with its album rather than on its own
    _task: asyncio.Task | None = None
    _cover: asyncio.Task | None = None

    def prefetch(self) -> asyncio.Task:
        if self._task is None or (
            self._task.done() and (self._task.cancelled() or self._task.exception())
        ):
            self._task = asyncio.ensure_future(self.fetch())
        return self._task

    async def path(self) -> str:
        # Shielded: a speaker dropping one connection must not cancel the download.
        return await asyncio.shield(self.prefetch())

    async def cover(self) -> bytes:
        """Return the cover, fetched once: a group's speakers all ask for it."""
        if self.fetch_cover is None:
            raise OSError("no cover")
        if self._cover is None or (
            self._cover.done() and (self._cover.cancelled() or self._cover.exception())
        ):
            self._cover = asyncio.ensure_future(self.fetch_cover())
        return await asyncio.shield(self._cover)

    def discard(self) -> None:
        """Delete the local file; it is fetched again if needed."""
        if self._cover is not None:
            self._cover.cancel()
            self._cover = None
        task, self._task = self._task, None
        if task is None:
            return
        if not task.done():
            task.cancel()
        elif not task.cancelled() and task.exception() is None:
            with contextlib.suppress(OSError):  # Windows: still open elsewhere
                os.unlink(task.result())


class SongDetails:
    """Puts each song's title, artist and cover into the audio, as web radio does.

    Only for a speaker that asks for it. The details sit where the song starts, so
    the speaker shows them when it gets there, however far ahead the audio is sent.
    """

    def __init__(self, render: Render) -> None:
        self.render = render
        self.left = METAINT  # bytes of audio until the next place for details
        self.told: Track | None = None

    def insert(self, data: bytes) -> bytes:
        """Return the audio with details at every METAINT bytes."""
        out = []
        while len(data) >= self.left:
            out += [data[: self.left], self._block()]
            data, self.left = data[self.left :], METAINT
        self.left -= len(data)
        return b"".join([*out, data])

    def _block(self) -> bytes:
        marks = self.render.marks
        track = marks[-1][1] if marks else None
        if track is None or track is self.told:
            return b"\0"
        self.told = track
        return self.render.stream.song_details(track)


class Render:
    """One playthrough of a stream, for one HTTP connection."""

    def __init__(self, stream: Stream, ip: str) -> None:
        self.stream, self.ip = stream, ip
        self.task = asyncio.current_task()
        self.frames = 0  # PCM frames handed to the encoder
        # (first frame, track, offset into that track in ms)
        self.marks: list[tuple[int, Track, int]] = []
        self.first_byte_at: float | None = None  # monotonic
        self.music_end: int | None = None  # frames, once this stream's last track is in
        self.fed = False  # everything has been handed over, the silence too
        self.closed_at: float | None = None  # monotonic
        self._well_ahead = False

    async def feed(self, encoder: asyncio.StreamWriter) -> None:
        """Decode the tracks back to back into the encoder."""
        stream, server, fmt = self.stream, self.stream.server, self.stream.fmt
        started = time.monotonic()
        track: Track | None = stream.track
        offset_ms, failures = stream.offset_ms, 0
        while track is not None and failures < MAX_FAILURES:
            before = self.frames
            try:
                path = await track.path()
                wanted = await server.format_of(track)
            except Exception as err:  # a bad track must not end the queue
                server.log("track_fetch_failed", title=track.title, error=repr(err))
            else:
                if wanted not in (None, fmt):
                    # The player starts a new stream once this one has been heard.
                    server.log("format_change", title=track.title)
                    break
                if (following := stream.next_track(track)) is not None:
                    following.prefetch()
                self.marks.append((self.frames, track, offset_ms))
                server.log("track_join", title=track.title, at_frame=self.frames)
                await self._decode(track, path, offset_ms, encoder, started)
                sent_ms = (self.frames - before) * 1000 // fmt.rate
                missing = track.duration_ms - offset_ms - sent_ms
                if track.duration_ms and missing > 2000:
                    server.log("track_short", title=track.title, missing_ms=missing)
            failures = 0 if self.frames > before else failures + 1
            # Asked again: the queue may have changed while this track was sent.
            track, offset_ms = stream.next_track(track), 0
        self.music_end = self.frames
        # Keep the stream open until the player has seen the end, and replaced or
        # stopped it. When it closes, BluOS fetches it again with some 20 s left to
        # play, which interrupts the song, or goes on to its own queue.
        silence = bytes(fmt.rate // 10 * fmt.frame_bytes)
        silent = 0  # tenths of a second
        while silent < server.tail * 10:
            await self._write(silence, encoder, started)
            silent += 1
        self.fed = True
        encoder.close()

    async def _write(
        self, data: bytes, encoder: asyncio.StreamWriter, started: float
    ) -> None:
        """Hand over whole frames, no further ahead than the server allows."""
        fmt, limit = self.stream.fmt, self.stream.server.ahead
        ahead = self.frames / fmt.rate - (time.monotonic() - started)
        if ahead > 2 * BEHIND:
            self._well_ahead = True
        elif ahead < BEHIND and self._well_ahead:  # also after a pause
            self._well_ahead = False
            self.stream.server.log("stream_behind", ahead=round(ahead, 1))
        if ahead > limit:
            await asyncio.sleep(ahead - limit)
        encoder.write(data)
        await encoder.drain()
        self.frames += len(data) // fmt.frame_bytes

    async def _decode(
        self,
        track: Track,
        path: str,
        offset_ms: int,
        encoder: asyncio.StreamWriter,
        started: float,
    ) -> None:
        server, fmt = self.stream.server, self.stream.fmt
        seek = ["-ss", f"{offset_ms / 1000:.3f}"] if offset_ms else []
        samples = await aac_samples(server.ffmpeg, path, offset_ms)
        filters = [] if samples is None else [f"atrim=end_sample={samples}"]
        if gain := server.gain_of(track):
            filters.append(f"volume={gain}dB")
        changes = ["-af", ",".join(filters)] if filters else []
        proc = await asyncio.create_subprocess_exec(
            *(server.ffmpeg, "-nostdin", "-v", "error", *seek, "-i", path),
            *(
                "-map",
                "0:a:0",
                *changes,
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
                await self._write(data, encoder, started)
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
        self.fmt = server.fmt  # settled before the first render
        self._settled = not server.original
        self.render: Render | None = None
        # Set by the player: called when a speaker fetches the stream again, and
        # returns the seconds heard so far.
        self.on_reconnect: Callable[[], float] = lambda: 0.0
        self.connections: set[asyncio.Task] = set()
        self.covers: dict[str, Track] = {}  # the ones a speaker was told of

    @property
    def url(self) -> str:
        return (
            f"http://{self.server.ip}:{self.server.port}"
            f"/stream/{self.id}.{self.server.fmt.codec}"
        )

    async def settle_format(self) -> None:
        """Take the format of the first track that can be played."""
        track, fmt = self.track, None
        for _ in range(MAX_FAILURES):
            if track is None or self._settled:
                break
            try:
                await track.path()
                fmt = await self.server.format_of(track)
            except Exception as err:  # reported again when it is to be sent
                self.server.log("format_unknown", title=track.title, error=repr(err))
            if fmt is not None:
                break
            track = self.next_track(track)
        if not self._settled:  # another speaker of the group may have been first
            self._settled, self.fmt = True, fmt or self.fmt
            self.server.log("stream_format", rate=self.fmt.rate, bits=self.fmt.bits)

    def song_details(self, track: Track) -> bytes:
        """Return a track's details as a block to put in the audio."""

        def clean(text: str, limit: int) -> str:
            # The text ends at the first quote followed by a semicolon.
            text = " ".join(text.replace("';", "\u2019;").split())
            return text.encode()[:limit].decode("utf-8", "ignore")

        # "Artist - Title" is what web radio sends, and what players take apart.
        names = (clean(track.artist, 500), clean(track.title, 500))
        text = f"StreamTitle='{' - '.join(name for name in names if name)}';"
        if track.fetch_cover is not None:
            self.covers[track.cover_id] = track
            base = f"http://{self.server.ip}:{self.server.port}"
            text += f"StreamUrl='{base}/cover/{track.cover_id}.jpg';"
        self.server.log("details_sent", title=track.title)
        data = text.encode()
        size = -(-len(data) // 16)  # counted in 16 bytes, padded with zeros
        return bytes([size]) + data.ljust(size * 16, b"\0")

    def position(self, elapsed: float) -> tuple[Track, int]:
        """Return (track, ms) for `elapsed` seconds of heard audio."""
        rate = self.fmt.rate
        frame = max(0, int(elapsed * rate))
        found = (self.track, self.offset_ms)
        for first, track, offset_ms in self.render.marks if self.render else []:
            if first > frame:
                break
            found = (track, offset_ms + (frame - first) * 1000 // rate)
        return found

    def upcoming(self, elapsed: float) -> list[Track]:
        """Return the tracks handed to the encoder but not heard yet."""
        return [track for _, track in self.upcoming_starts(elapsed)]

    def upcoming_starts(self, elapsed: float) -> list[tuple[float, Track]]:
        """Return those tracks with the seconds of heard audio at which they start."""
        frame = max(0, int(elapsed * self.fmt.rate))
        marks = self.render.marks if self.render else []
        # The first mark is the starting track, even before anything is heard.
        return [(at / self.fmt.rate, track) for at, track, _ in marks[1:] if at > frame]

    def finished(self, elapsed: float) -> bool:
        """Return whether all the music has been heard after `elapsed` seconds."""
        render = self.render
        return (
            render is not None
            and render.music_end is not None
            and elapsed * self.fmt.rate >= render.music_end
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
        tail: float = math.inf,
        original: bool = False,
        level: bool = False,
    ) -> None:
        self.ip, self.port, self.log = ip, port, log
        self.fmt, self.ffmpeg = fmt or Format(), ffmpeg
        self.original = original  # keep each track's own rate, not fmt's, in 24 bits
        self.level = level  # play every track about equally loud
        self.ahead = ahead  # seconds of audio to send ahead of real time
        self.tail = tail  # seconds of silence after the last track; tests end it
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

    def gain_of(self, track: Track) -> float:
        """Return the gain in dB to play a track with, 0 to leave it as it is."""
        if not self.level:
            return 0.0
        gain = track.loudness.gain(track.as_album) if track.loudness else None
        self.log("level", title=track.title, gain=gain, as_album=track.as_album)
        return gain or 0.0

    async def format_of(self, track: Track) -> Format | None:
        """Return the format to send a track in, None if its file tells nothing.

        Always 24 bits with the original rate: 16 bits fit in them unchanged, and a
        change between the two needs no new stream.
        """
        if not self.original:
            return self.fmt
        info = await probe(self.ffmpeg, await track.path())
        audio = (info.get("streams") or [{}])[0]
        if not (rate := int(audio.get("sample_rate") or 0)):
            return None
        return replace(self.fmt, rate=sent_rate(rate), bits=24)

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
            path = path.partition("?")[0]
            if path.startswith("/cover/") and method == "GET":
                await self._send_cover(path, writer)
                return
            name = path.removeprefix("/stream/").rpartition(".")[0]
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
            details = headers.get("icy-metadata") == "1"
            icy = f"icy-name: {STATION}\r\nicy-metaint: {METAINT}\r\n"
            writer.write(
                (
                    f"HTTP/1.1 200 OK\r\nContent-Type: {self.fmt.content_type}\r\n"
                    "Cache-Control: no-store\r\nAccept-Ranges: none\r\n"
                    f"{icy if details else ''}Connection: close\r\n\r\n"
                ).encode()
            )
            await writer.drain()
            if method == "GET":
                stream.connections.add(task)
                await self._send(stream, writer, ip, details)
        except STREAM_ERRORS as err:
            self.log("stream_dropped", ip=ip, error=repr(err))
        except asyncio.CancelledError:
            pass  # the stream was replaced, or the server is stopping
        finally:
            if stream is not None:
                stream.connections.discard(task)
            writer.close()

    async def _send_cover(self, path: str, writer: asyncio.StreamWriter) -> None:
        """Send a cover from here, so the speaker needs no access to Plex."""
        name = path.removeprefix("/cover/").rpartition(".")[0]
        tracks = (stream.covers.get(name) for stream in self.streams.values())
        track = next((track for track in tracks if track is not None), None)
        status, data = "404 Not Found", b""
        if track is not None:
            try:
                status, data = "200 OK", await track.cover()
            except Exception as err:  # whatever fetching raises; play on without it
                self.log("cover_failed", title=track.title, error=repr(err))
        writer.write(
            (
                f"HTTP/1.1 {status}\r\nContent-Type: image/jpeg\r\n"
                f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n"
            ).encode()
            + data
        )
        await writer.drain()

    async def _send(
        self, stream: Stream, writer: asyncio.StreamWriter, ip: str, details: bool
    ) -> None:
        await stream.settle_format()
        fmt = stream.fmt
        # Grouped speakers may each connect; the first live one sets the clock.
        old, render = stream.render, Render(stream, ip)
        if old is None or old.closed_at or old.ip == ip:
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
                if old.closed_at is None:
                    old.task.cancel()
            stream.render = render
        raw = ("-f", fmt.pcm, "-ar", str(fmt.rate), "-ac", "2")
        encoder = await asyncio.create_subprocess_exec(
            *(self.ffmpeg, "-v", "error", "-probesize", "32", "-analyzeduration", "0"),
            *(*raw, "-i", "-", *fmt.encoder_args(), "-flush_packets", "1", "-"),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        feeder = asyncio.create_task(render.feed(encoder.stdin))
        sent, songs = 0, SongDetails(render)
        try:
            while data := await encoder.stdout.read(CHUNK):
                writer.write(songs.insert(data) if details else data)
                await writer.drain()
                sent += len(data)
                if render.first_byte_at is None:
                    render.first_byte_at = time.monotonic()
                    self.log("stream_first_byte", ip=ip)
            await feeder
        finally:
            render.closed_at = time.monotonic()
            feeder.cancel()
            await asyncio.gather(feeder, return_exceptions=True)
            await _kill(encoder)
            self.log(
                "stream_closed",
                ip=ip,
                bytes=sent,
                seconds=round(render.frames / fmt.rate, 1),
                complete=render.music_end is not None,
            )


def sent_rate(rate: int) -> int:
    """Return a track's own sample rate, or one that players support.

    Halving keeps to the same family: DSD, which ffmpeg decodes at 352.8 kHz or
    more, becomes 176.4 kHz.
    """
    while rate > RATES[-1]:
        rate //= 2
    return rate if rate in RATES else RATES[0]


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

    def is_mp4() -> bool:
        with open(path, "rb") as file:
            return file.read(8)[4:] == b"ftyp"

    if not await asyncio.to_thread(is_mp4):  # save starting a process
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
