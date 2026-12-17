"""The Plex server that a cast request names: its play queues, files and reports."""

from __future__ import annotations

import asyncio
from functools import cached_property
from http.client import HTTPException
import json
import os
import shutil
import tempfile
import time
from typing import Any
from urllib.parse import quote, urlencode
import urllib.request

from .levelling import audio_stream, read_loudness
from .stream import Log, Track

DOWNLOAD_ATTEMPTS = 5
MAX_COVER_BYTES = 5_000_000


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: they would carry the token to another address."""

    def redirect_request(self, *_args: Any) -> None:
        return None


class PlexServer:
    """The Plex server named in a cast request, with the token that came with it.

    The token travels in a header only, so it is in no URL, log or error message.
    """

    def __init__(
        self, query: dict[str, str], client_id: str, name: str, log: Log
    ) -> None:
        self.log = log
        protocol = query.get("protocol", "http")
        address = query.get("address", "")
        if protocol not in ("http", "https") or not address:
            raise ValueError("the cast request names no Plex server")
        self.machine_id = query.get("machineIdentifier", "")
        self.address, self.port = address, query.get("port", "32400")
        self.protocol = protocol
        self._base = f"{protocol}://{address}:{self.port}"
        self._headers = {
            "Accept": "application/json",
            "X-Plex-Token": query.get("token", ""),
            "X-Plex-Client-Identifier": client_id,
            "X-Plex-Product": "Caldera Bridge",
            "X-Plex-Device-Name": quote(name, safe=" "),  # headers are Latin-1
        }

    @cached_property
    def _opener(self) -> urllib.request.OpenerDirector:
        """Made at the first request, in its thread: it reads certificates from disk."""
        return urllib.request.build_opener(_NoRedirects)

    def _open(self, path: str, method: str = "GET", start: int = 0) -> Any:
        if not path.startswith("/"):
            raise ValueError("not a path on the Plex server")
        request = urllib.request.Request(
            self._base + path, headers=self._headers, method=method
        )
        if start:
            request.add_header("Range", f"bytes={start}-")
        return self._opener.open(request, timeout=20)

    async def get(self, path: str, method: str = "GET") -> dict[str, Any]:
        def run() -> dict[str, Any]:
            with self._open(path, method) as response:
                return json.load(response)["MediaContainer"]

        return await asyncio.to_thread(run)

    async def create_queue(self, query: dict[str, str]) -> dict[str, Any]:
        """Create the play queue that a createPlayQueue request describes."""
        params = {"type": "audio", "repeat": "0", "own": "1"}
        for name in ("type", "uri", "key", "shuffle", "repeat", "includeExternalMedia"):
            if name in query:
                params[name] = query[name]
        return await self.get("/playQueues?" + urlencode(params), "POST")

    async def whole_queue(self, queue: dict[str, Any]) -> dict[str, Any]:
        """Return all of a queue; Plex answers with a window of a long one."""
        total = int(queue.get("playQueueTotalCount") or 0)
        if len(queue.get("Metadata") or []) >= total:
            return queue
        return await self.read_queue(queue["playQueueID"], total)

    async def read_queue(self, queue_id: Any, window: int) -> dict[str, Any]:
        params = urlencode({"own": "1", "window": window})
        return await self.get(f"/playQueues/{queue_id}?{params}")

    async def shuffle(self, queue_id: Any, on: bool) -> None:
        """Let the server reorder the queue, so every Plex app sees the same."""
        await self._put(f"/playQueues/{queue_id}/{'shuffle' if on else 'unshuffle'}")

    async def move_first(self, queue_id: Any, item_id: Any) -> None:
        """Move an item to the start of the queue."""
        await self._put(f"/playQueues/{queue_id}/items/{item_id}/move")

    async def _put(self, path: str) -> None:
        def run() -> None:
            with self._open(path, "PUT") as response:
                response.read()

        await asyncio.to_thread(run)

    async def report(self, now: dict[str, Any], state: str, ms: int) -> None:
        """Tell the server what is heard: it only sees files being downloaded."""
        params = {
            "ratingKey": now["ratingKey"],
            "key": now.get("key", ""),
            "state": state,
            "time": ms,
            "duration": now["duration"],
            "playQueueItemID": now["playQueueItemID"],
            "hasMDE": 1,
        }

        def run() -> None:
            with self._open("/:/timeline?" + urlencode(params)) as response:
                response.read()

        await asyncio.to_thread(run)

    async def download(self, key: str, folder: str) -> str:
        """Fetch a file whole: ffmpeg cannot read every format from a pipe.

        Python does not report a connection that closes early, so compare the size
        and fetch what is missing.
        """

        def create() -> str:
            handle, path = tempfile.mkstemp(dir=folder)
            os.close(handle)
            return path

        path = await asyncio.to_thread(create)

        def run() -> tuple[int, int]:
            have = os.path.getsize(path)
            with self._open(key, start=have) as response:
                if response.status != 206:
                    have = 0  # the whole file again
                total = have + int(response.headers.get("Content-Length") or 0)
                with open(path, "r+b") as out:
                    out.truncate(have)
                    out.seek(have)
                    shutil.copyfileobj(response, out)
                    return out.tell(), total

        started = time.monotonic()
        for _ in range(DOWNLOAD_ATTEMPTS):
            size, total = await asyncio.to_thread(run)
            if size >= total:
                seconds = round(time.monotonic() - started, 1)
                self.log("downloaded", key=key, size=size, seconds=seconds)
                return path
            self.log("download_short", key=key, size=size, total=total)
        raise OSError(f"got {size} of {total} bytes")

    async def cover(self, thumb: str) -> bytes:
        """Return a cover as a JPEG of a size that suits a speaker's display."""
        size = {"width": 600, "height": 600, "minSize": 1, "upscale": 0}
        query = urlencode({**size, "format": "jpeg", "url": thumb})

        def run() -> bytes:
            with self._open(f"/photo/:/transcode?{query}") as response:
                return response.read(MAX_COVER_BYTES)

        return await asyncio.to_thread(run)

    async def _details(self, item: dict[str, Any], level: bool) -> dict[str, Any]:
        """Return an item with its files, and its loudness if wanted and known."""
        has_files = bool(item.get("Media"))  # some queue items come without them
        if has_files and (not level or "loudness" in audio_stream(item)):
            return item
        try:
            return (await self.get(item["key"]))["Metadata"][0]
        except (OSError, HTTPException, ValueError, LookupError) as err:
            if not has_files:
                raise
            self.log("loudness_failed", title=item.get("title"), error=repr(err))
            return item  # play it as it is

    def track(self, item: dict[str, Any], folder: str, level: bool = False) -> Track:
        """Return a queue item as a track, with its loudness if it is to be levelled."""

        async def fetch() -> str:
            full = await self._details(item, level)
            if level:
                audio = audio_stream(full)
                track.loudness = read_loudness(audio)
                names = ("loudness", "gain", "peak", "albumGain", "albumPeak")
                self.log(
                    "loudness",
                    title=track.title,
                    **{name: audio.get(name) for name in names},
                )
            return await self.download(full["Media"][0]["Part"][0]["key"], folder)

        thumbs = (item.get(k) for k in ("thumb", "parentThumb", "grandparentThumb"))
        thumb = next((t for t in thumbs if t and t.startswith("/")), None)
        track = Track(
            item.get("title", ""),
            int(item.get("duration") or 0),
            fetch,
            meta=item,
            # The track's own artist, as on a compilation, else the album's.
            artist=item.get("originalTitle") or item.get("grandparentTitle") or "",
            fetch_cover=(lambda: self.cover(thumb)) if thumb else None,
        )
        return track


def selected_index(queue: dict[str, Any], key: str | None = None) -> int:
    """Return where a queue starts: the server's selection, else the given key."""
    items = queue.get("Metadata") or []
    selected = queue.get("playQueueSelectedItemID")
    for i, item in enumerate(items):
        if selected is not None and item.get("playQueueItemID") == selected:
            return i
    for i, item in enumerate(items):
        if key and item.get("key") == key:
            return i
    return 0
