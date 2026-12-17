"""A player for a list of tracks on one speaker, and the speakers it can use.

Skip and seek replace the stream, since the speaker has already buffered the old
one. The position comes from our own clock (first byte sent, plus a measured
latency, minus pauses); what Home Assistant reports is logged to compare with it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import json
import os
import time
from typing import Any
import urllib.request

from gapless import Log, Stream, StreamServer, Track

SETTLE = 4.0  # ignore the speaker's own state for this long after a command
DEBOUNCE = 0.2  # quick repeated skips start only the last one


class HomeAssistant:
    """The few REST calls the probes need. The token is never logged."""

    def __init__(self, url: str, token: str) -> None:
        self.url, self._token = url.rstrip("/"), token

    @classmethod
    def from_env(cls, url: str) -> HomeAssistant:
        token = os.environ.get("HA_TOKEN", "").strip()
        if not token:
            raise SystemExit("Set HA_TOKEN to a Home Assistant long-lived token.")
        return cls(url, token)

    def _request(self, path: str, body: dict | None) -> Any:
        request = urllib.request.Request(
            self.url + path,
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.load(response)

    async def state(self, entity: str) -> dict[str, Any]:
        return await asyncio.to_thread(self._request, f"/api/states/{entity}", None)

    async def call(self, service: str, entity: str, **data: Any) -> None:
        await asyncio.to_thread(
            self._request,
            f"/api/services/media_player/{service}",
            {"entity_id": entity, **data},
        )


class HomeAssistantSpeaker:
    """A media_player entity."""

    def __init__(self, ha: HomeAssistant, entity: str) -> None:
        self.ha, self.entity = ha, entity

    async def play(self, url: str) -> None:
        await self.ha.call(
            "play_media", self.entity, media_content_id=url, media_content_type="music"
        )

    async def pause(self) -> None:
        await self.ha.call("media_pause", self.entity)

    async def resume(self) -> None:
        await self.ha.call("media_play", self.entity)

    async def stop(self) -> None:
        await self.ha.call("media_stop", self.entity)

    async def set_volume(self, volume: int) -> None:
        await self.ha.call("volume_set", self.entity, volume_level=volume / 100)

    async def join(self, members: list[str]) -> None:
        await self.ha.call("join", self.entity, group_members=members)

    async def unjoin(self) -> None:
        await self.ha.call("unjoin", self.entity)

    async def state(self) -> dict[str, Any]:
        state = await self.ha.state(self.entity)
        attributes = state.get("attributes", {})
        return {
            "state": state.get("state"),
            "position": attributes.get("media_position"),
            "volume": attributes.get("volume_level"),
            "group": attributes.get("group_members"),
        }


class SilentSpeaker:
    """Fetch the stream and discard it, for dry runs without a speaker."""

    def __init__(self) -> None:
        self.received = 0
        self._task: asyncio.Task | None = None
        self._running = asyncio.Event()

    async def play(self, url: str) -> None:
        await self.stop()
        self._running.set()
        self._task = asyncio.create_task(self._pull(url))

    async def _pull(self, url: str) -> None:
        host, _, path = url.removeprefix("http://").partition("/")
        ip, _, port = host.partition(":")
        reader, writer = await asyncio.open_connection(ip, int(port))
        try:
            writer.write(f"GET /{path} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
            await reader.readuntil(b"\r\n\r\n")
            while data := await reader.read(16384):
                self.received += len(data)
                await self._running.wait()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass  # the stream was replaced
        finally:
            writer.close()

    async def pause(self) -> None:
        self._running.clear()

    async def resume(self) -> None:
        self._running.set()

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def set_volume(self, volume: int) -> None:
        pass

    async def join(self, members: list[str]) -> None:
        pass

    async def unjoin(self) -> None:
        pass

    async def state(self) -> dict[str, Any]:
        return {}


class Player:
    """Play a list of tracks on one speaker."""

    def __init__(
        self,
        server: StreamServer,
        speaker: HomeAssistantSpeaker | SilentSpeaker,
        log: Log,
        on_change: Callable[[], None] = lambda: None,
        latency: float = 0.0,
        restart_after: float | None = None,
    ) -> None:
        self.server, self.speaker, self.log = server, speaker, log
        self.on_change = on_change
        self.latency = latency  # seconds from first byte sent to sound
        self.restart_after = restart_after  # new stream after a pause this long
        self.tracks: list[Track] = []
        self.mode = "stopped"  # what was asked for: stopped, playing or paused
        self.stream: Stream | None = None
        self._start_at = (0, 0)  # where the next or current stream starts
        self._replaced: list[Stream] = []
        self._pauses: list[list[float]] = []  # [from, to], monotonic
        self._generation = 0
        self._lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        self._last_command = float("-inf")
        self._followed_pause = False  # the speaker paused, nobody asked us to
        self._watcher: asyncio.Task | None = None

    # ------------------------------------------------------------------ state
    @property
    def state(self) -> str:
        if self.mode == "playing" and self._anchor() is None:
            return "buffering"
        return self.mode

    def _anchor(self) -> float | None:
        """Return when the current stream became audible, or None."""
        render = self.stream.render if self.stream else None
        if render is None or render.first_byte_at is None:
            return None
        return render.first_byte_at + self.latency

    def elapsed(self) -> float:
        """Return the seconds of the current stream that have been heard."""
        anchor = self._anchor()
        if anchor is None:
            return 0.0
        now = time.monotonic()
        paused = sum(
            max(0.0, min(end, now) - max(start, anchor)) for start, end in self._pauses
        )
        return max(0.0, now - anchor - paused)

    def position(self) -> tuple[int, int]:
        """Return (track index, ms into the track) being heard."""
        if self.stream is None:
            return self._start_at
        return self.stream.position(self.elapsed())

    @property
    def track(self) -> Track | None:
        index = self.position()[0]
        return self.tracks[index] if index < len(self.tracks) else None

    # ------------------------------------------------------------------ commands
    def load(self, tracks: list[Track], index: int = 0, offset_ms: int = 0) -> None:
        """Replace the queue and play it."""
        old, self.tracks = self.tracks, tracks
        self._start(index, offset_ms)
        for track in old:
            track.discard()

    def skip(self, step: int = 1) -> None:
        self.skip_to(self.position()[0] + step)

    def skip_to(self, index: int) -> None:
        if index >= len(self.tracks):
            self.stop()
        elif self.tracks:
            self._start(max(0, index), 0)

    def seek(self, ms: int) -> None:
        """Seek in the current track; while paused, wait for resume to play.

        Plexamp sends pause, seekTo, play when the progress bar is dragged.
        """
        index = self.position()[0]
        if self.mode == "paused":
            self._drop_stream()
            self._start_at = (index, ms)
            self.on_change()
        elif self.mode == "playing":
            self._start(index, ms)

    def pause(self) -> None:
        if self.mode != "playing":
            return
        self._last_command = time.monotonic()
        self._followed_pause = False
        if self.stream is None:  # not handed to the speaker yet
            self._generation += 1
        self.mode = "paused"
        self._pauses.append([time.monotonic(), float("inf")])
        self._speaker("pause", self.speaker.pause)
        self.on_change()

    def resume(self) -> None:
        if self.mode != "paused":
            return
        paused_for = time.monotonic() - self._pauses[-1][0]
        if self.stream is None or (
            self.restart_after is not None and paused_for > self.restart_after
        ):
            self._start(*self.position())
            return
        self._last_command = time.monotonic()
        self._end_pause()
        self._speaker("resume", self.speaker.resume)
        self.on_change()

    def stop(self) -> None:
        was, self.mode = self.mode, "stopped"
        self._last_command = time.monotonic()
        self._start_at = (self.position()[0], 0)
        self._drop_stream()
        if was != "stopped":
            self._speaker("stop", self.speaker.stop)
        self.on_change()

    async def close(self) -> None:
        self.stop()
        if self._watcher:
            self._watcher.cancel()
            await asyncio.gather(self._watcher, return_exceptions=True)
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for track in self.tracks:
            track.discard()

    # ------------------------------------------------------------------ internals
    def _end_pause(self) -> None:
        self.mode = "playing"
        if self._pauses:
            self._pauses[-1][1] = min(self._pauses[-1][1], time.monotonic())

    def _drop_stream(self) -> None:
        self._generation += 1
        if self.stream is not None:
            self._replaced.append(self.stream)
            self.stream = None

    def _start(self, index: int, offset_ms: int) -> None:
        self._drop_stream()
        self._start_at = (index, offset_ms)
        self._pauses = []
        self.mode = "playing"
        self._last_command = time.monotonic()
        self.tracks[index].prefetch()
        generation = self._generation

        async def run() -> None:
            await asyncio.sleep(DEBOUNCE)
            async with self._lock:
                if generation != self._generation:
                    return
                self.stream = self.server.add(self.tracks, index, offset_ms)
                self.stream.on_reconnect = self._reconnected
                self.log("play", index=index, offset_ms=offset_ms)
                await self.speaker.play(self.stream.url)
                self.log("play_accepted")
                # Only now: the speaker may object to losing a stream mid-play.
                await self._remove_replaced()

        self._spawn(self._guard("play", run()))
        if self._watcher is None:
            self._watcher = asyncio.create_task(self._watch())
        self.on_change()

    def _reconnected(self) -> float:
        """Return the seconds heard, and start the clock again for the new fetch."""
        heard = self.elapsed()
        if self.mode == "paused" and self._followed_pause:
            self.mode = "playing"  # it only looked paused while it reconnected
        self._last_command = time.monotonic()
        self._pauses = []
        if self.mode == "paused":
            self._pauses.append([time.monotonic(), float("inf")])
        return heard

    async def _remove_replaced(self) -> None:
        while self._replaced:
            await self.server.remove(self._replaced.pop())

    def _speaker(self, name: str, action: Callable[[], Any]) -> None:
        async def run() -> None:
            async with self._lock:
                await action()
                self.log(f"{name}_accepted")
                if self.mode == "stopped":
                    await self._remove_replaced()

        self._spawn(self._guard(name, run()))

    async def _guard(self, name: str, coro: Any) -> None:
        try:
            await coro
        except Exception as err:  # report and carry on: this is a probe
            self.log(f"{name}_failed", error=repr(err))
            if name == "play":
                self.mode = "stopped"
                self._drop_stream()
                await self._remove_replaced()
                self.on_change()

    def _spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _watch(self) -> None:
        """Notice track changes, the end, and what the speaker says about itself."""
        seen: tuple[Any, ...] = ()
        reported: str | None = None
        while True:
            await asyncio.sleep(0.5)
            now = (self.state, self.position()[0])
            if now != seen:
                seen = now
                track = self.track
                self.log(
                    "player", state=now[0], index=now[1], title=track and track.title
                )
                self._discard_played(now[1])
                self.on_change()
            if (
                self.mode == "playing"
                and self.stream is not None
                and self.stream.finished(self.elapsed())
            ):
                self.log("queue_finished")
                self.stop()
            if self.mode == "stopped":
                continue
            with contextlib.suppress(OSError, ValueError):
                speaker = await self.speaker.state()
                if speaker.get("state") != reported:
                    reported = speaker.get("state")
                    self.log(
                        "speaker_state",
                        **speaker,
                        our_elapsed=round(self.elapsed(), 1),
                    )
                    self._follow(reported)

    def _discard_played(self, index: int) -> None:
        for track in self.tracks[: max(0, index - 1)]:
            track.discard()

    def _follow(self, reported: str | None) -> None:
        """Follow a pause or play made at the speaker itself."""
        if time.monotonic() - self._last_command < SETTLE:
            return
        if reported == "paused" and self.mode == "playing":
            self.mode = "paused"
            self._followed_pause = True
            self._pauses.append([time.monotonic(), float("inf")])
            self.on_change()
        elif reported == "playing" and self.mode == "paused" and self.stream:
            self._end_pause()
            self.on_change()
