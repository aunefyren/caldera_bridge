# snapjack

An emulator of Caldera Music nodes, the players that Plexamp can cast to and group. It is
the part of [Caldera Bridge](../../../README.md) that does not need Home Assistant, and can
be copied out and used elsewhere. It is not a published package, and its interface may change.

## What it does

- **Rooms** (`MeshHost`, `Room`): virtual nodes on one IP address. Plexamp and real Caldera
  nodes discover them, and can group them and set their volume. A room can pass playback
  through to a real node (`Upstream`).
- **Playback** (`snapjack.playback`): rooms that play a Plex queue themselves. The songs are
  fetched from the Plex server, joined into one stream with ffmpeg, and served over HTTP for a
  speaker to play.

It does not carry Caldera's own audio between nodes. When Plexamp groups rooms, it tells your
application, which must get the speakers to play together.

## Requirements

Python 3.12 or later and nothing but its standard library. Playback also needs `ffmpeg` and
`ffprobe`. Plexamp and any Caldera node must be able to reach the machine, with multicast.
The protocol is undocumented; [FINDINGS.md](../../../FINDINGS.md) has the versions it was
observed on.

## Example

One room that plays on a speaker of your own. Put the folder that contains `snapjack` on
Python's path, and use your own addresses.

```python
import asyncio
import ipaddress

from snapjack import HostConfig, MeshHost, RoomConfig
from snapjack.identity import new_identities
from snapjack.playback import Playback, StreamServer

IP = "192.168.1.10"  # this machine
NETWORK = "192.168.1.0/24"  # who may talk to it


class MySpeaker:
    """Replace the prints with calls to your speaker."""

    async def play(self, url):
        print("play", url)

    async def pause(self):
        print("pause")

    async def resume(self):
        print("resume")

    async def stop(self):
        print("stop")

    async def stand_alone(self):
        """Leave a group that another speaker leads."""

    async def state(self):
        return {}  # "state" and "follower", if the speaker can tell


class Listener:
    """Hears what Plexamp changes."""

    def on_membership(self, room, source):
        print(room.name, "joined" if source else "left", source or "its group")

    def on_volume(self, room, volume):
        print(room.name, "volume", volume)


async def main():
    # Save the identities and pass them in next time, so Plexamp knows the room again.
    identity = new_identities({}, ["kitchen"])["kitchen"]
    host = MeshHost(
        HostConfig(ip=IP, allowed=[ipaddress.ip_network(NETWORK)]), listener=Listener()
    )
    playback = Playback(host, StreamServer(IP, 8099, host.log))
    try:
        await playback.start()
        playback.add_room(RoomConfig(name="Kitchen", **identity), MySpeaker())
        await host.start()
        await asyncio.Event().wait()
    finally:
        await playback.stop_playing()
        await host.stop()
        await playback.stop()


asyncio.run(main())
```

`dev/player_probe.py` and `dev/fake_node.py` in the repository are fuller examples.

## Licence

GPL-3.0, like the rest of the repository. Software that includes this code must follow it when
it is distributed.
