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
# Plex's values for repeat; 0 is off.
REPEAT_ONE, REPEAT_ALL = 1, 2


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
            "group": (group := attributes.get("group_members")),
            # Home Assistant lists the leader of a group first.
            "follower": bool(group) and group[0] != self.entity,
        }

    async def stand_alone(self) -> None:
        """Leave a group led by another speaker: it would play what that plays."""
        if not (await self.state())["follower"]:
            return
        await self.unjoin()
        for _ in range(20):  # the state follows a moment later
            if not (await self.state())["follower"]:
                return
            await asyncio.sleep(0.25)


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

    async def stand_alone(self) -> None:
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
        self.repeat = 0
        self.mode = "stopped"  # what was asked for: stopped, playing or paused
        self.stream: Stream | None = None
        # Where the next or current stream starts.
        self._start_at: tuple[Track | None, int] = (None, 0)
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

    def _heard(self) -> tuple[Track | None, int]:
        """Return (track, ms into the track) being heard."""
        if self.stream is None:
            return self._start_at
        return self.stream.position(self.elapsed())

    def _index(self, track: Track | None) -> int:
        return self.tracks.index(track) if track in self.tracks else 0

    def position(self) -> tuple[int, int]:
        """Return (place in the queue, ms into the track) being heard."""
        track, ms = self._heard()
        return self._index(track), ms

    @property
    def track(self) -> Track | None:
        return self._heard()[0]

    def next_after(self, track: Track) -> Track | None:
        """Return what plays after a track when nobody skips."""
        if self.repeat == REPEAT_ONE:
            return track
        if track not in self.tracks:
            return None
        index = self.tracks.index(track) + 1
        if index < len(self.tracks):
            return self.tracks[index]
        return self.tracks[0] if self.repeat == REPEAT_ALL else None

    # ------------------------------------------------------------------ commands
    def load(
        self,
        tracks: list[Track],
        index: int = 0,
        offset_ms: int = 0,
        paused: bool = False,
    ) -> None:
        """Replace the queue and play it, or wait at its starting point."""
        old, self.tracks = self.tracks, tracks
        if paused:
            if self.mode == "playing":
                self._speaker("pause", self.speaker.pause)
            self.mode = "paused"
            self._last_command = time.monotonic()
            self._followed_pause = False
            self._pauses = [[time.monotonic(), float("inf")]]
            self._go(tracks[index], offset_ms)
        else:
            self._start(tracks[index], offset_ms)
        for track in old:
            track.discard()

    def update(self, tracks: list[Track]) -> None:
        """Take over a changed queue without interrupting the current track.

        Tracks that are in both queues must be the same objects.
        """
        old, self.tracks = self.tracks, tracks
        track, _ = self._heard()
        if track is None or self.mode == "stopped":
            return
        if track not in tracks:  # the one playing was removed: go to what followed
            rest = old[old.index(track) + 1 :] if track in old else []
            following = next((t for t in rest if t in tracks), None)
            if following is None:
                self.stop()
            else:
                self._go(following, 0)
            return
        self._recheck()

    def set_repeat(self, repeat: int) -> None:
        self.repeat = repeat
        self._recheck()
        self.on_change()

    def _recheck(self) -> None:
        """Replace the stream if what was already sent is no longer what follows."""
        if self.stream is None:
            return
        track, ms = self._heard()
        previous = track
        for sent in self.stream.upcoming(self.elapsed()):
            if self.next_after(previous) is not sent:
                self.log("queue_changed_after_sending", title=sent.title)
                self._go(track, ms)
                return
            previous = sent

    def skip(self, step: int = 1) -> None:
        index = self.position()[0] + step
        if index >= len(self.tracks) and self.repeat == REPEAT_ALL:
            index = 0
        self.skip_to(index)

    def skip_to(self, index: int) -> None:
        if index >= len(self.tracks):
            self.stop()
        elif self.tracks:
            self._start(self.tracks[max(0, index)], 0)

    def seek(self, ms: int) -> None:
        """Seek in the current track; while paused, wait for resume to play.

        Plexamp sends pause, seekTo, play when the progress bar is dragged.
        """
        track = self.track
        if track is not None and self.mode != "stopped":
            self._go(track, ms)

    def _go(self, track: Track, ms: int) -> None:
        """Move to a point in a track; while paused, only be ready to play it."""
        if self.mode == "paused":
            self._drop_stream()
            self._start_at = (track, ms)
            self.on_change()
        else:
            self._start(track, ms)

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
            track, ms = self._heard()
            if track is not None:
                self._start(track, ms)
            return
        self._last_command = time.monotonic()
        self._end_pause()
        self._speaker("resume", self.speaker.resume)
        self.on_change()

    def stop(self) -> None:
        was, self.mode = self.mode, "stopped"
        self._last_command = time.monotonic()
        self._start_at = (self.track, 0)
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

    def _start(self, track: Track, offset_ms: int) -> None:
        self._drop_stream()
        self._start_at = (track, offset_ms)
        self._pauses = []
        self.mode = "playing"
        self._last_command = time.monotonic()
        track.prefetch()
        generation = self._generation

        async def run() -> None:
            await asyncio.sleep(DEBOUNCE)
            async with self._lock:
                if generation != self._generation:
                    return
                self.stream = self.server.add(track, offset_ms, self.next_after)
                self.stream.on_reconnect = self._reconnected
                self.log("play", title=track.title, offset_ms=offset_ms)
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
            now = (self.state, self.track)
            if now != seen:
                seen = now
                self.log(
                    "player",
                    state=now[0],
                    index=self.position()[0],
                    title=now[1] and now[1].title,
                )
                self._discard_unneeded()
                self.on_change()
            if (
                self.mode == "playing"
                and self.stream is not None
                and self.stream.finished(self.elapsed())
            ):
                following = self.next_after(self.track)
                if following is not None:  # added after the stream was complete
                    self._start(following, 0)
                else:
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
                    if not speaker.get("follower"):  # else it tells of its leader
                        self._follow(reported)

    def _discard_unneeded(self) -> None:
        """Keep the files around the current track and those being sent."""
        index = self.position()[0]
        needed = self.tracks[max(0, index - 1) : index + 2]
        if self.stream is not None and self.track is not None:
            sent = [self.track, *self.stream.upcoming(self.elapsed())]
            needed += [*sent, self.next_after(sent[-1])]
        for track in self.tracks:
            if track not in needed:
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
