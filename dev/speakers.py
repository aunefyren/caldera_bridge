"""Speakers for the probes: Home Assistant over its REST API, or none at all."""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any
import urllib.request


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
