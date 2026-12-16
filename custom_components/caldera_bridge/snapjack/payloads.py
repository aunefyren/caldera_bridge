"""JSON, XML and GDM payloads, modelled on a captured Caldera Music 1.1.0 node."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any
from xml.sax.saxutils import quoteattr

from .const import CAPS_GDM, CAPS_HTTP, CONTROLLABLE, EQ_OFF, PRODUCT
from .proxy import playback_fields

if TYPE_CHECKING:
    from .host import HostConfig
    from .room import Room


def envelope(source: str, method: str, data: Any) -> dict[str, Any]:
    """Wrap a mesh message; sentAt orders group changes, so it must be now."""
    return {
        "data": data,
        "method": method,
        "sentAt": time.time() * 1000.0,
        "source": source,
    }


def addresses(cfg: HostConfig) -> list[dict[str, str]]:
    """Return the addresses advertised for every room of this host."""
    return [{"address": cfg.ip, "name": cfg.iface_name}]


def beacon(room: Room, cfg: HostConfig) -> dict[str, Any]:
    """Return the discovery beacon of a room."""
    return {
        "available": True,
        "data": {
            "companionPort": room.config.companion_port,
            "node": {"addresses": addresses(cfg), "uuid": room.uuid, "version": 1},
            "port": room.config.mesh_port,
            "proto": "tcp",
        },
        "interval": 1000,
        "name": room.name,
    }


def hello(cfg: HostConfig) -> dict[str, Any]:
    """Return the Hello sent by the dialing side."""
    return {"capabilities": None, "version": cfg.hello_version}


def node_state(room: Room, cfg: HostConfig) -> dict[str, Any]:
    """Return SetNodeState / SetState data."""
    return {
        "capabilities": None,
        "equalizer": dict(EQ_OFF),
        "source": room.route_source,
        "version": cfg.node_state_version,
        "volume": room.volume,
    }


def state_event(room: Room, cfg: HostConfig) -> dict[str, Any]:
    """Return the peer-to-peer state event (/:/eventsource/notifications)."""
    return {
        "buffered": 100,
        "duration": 0,
        "grandparentTitle": "",
        "hasNextTrack": False,
        "key": "",
        "meshVersion": cfg.mesh_version,
        "parentKey": "",
        "parentThumb": "",
        "parentTitle": "",
        "playQueueID": "",
        "playerIdentifier": room.machine_id,
        "playerName": room.name,
        "state": "stopped",
        "time": 0,
        "title": "",
        "type": "track",
        "updateAvailable": False,
        "version": cfg.version,
        "volume": room.volume,
        # A room that plays through a real node reports that node's playback.
        **proxy_playback(room),
    }


def proxy_playback(room: Room) -> dict[str, Any]:
    """Return the upstream's playback fields for a pass-through room."""
    return playback_fields(room.upstream_player())


def player_entry(room: Room, cfg: HostConfig) -> dict[str, Any]:
    """Return the room's entry in a mesh stream `players` event."""
    entry = state_event(room, cfg)
    entry.update(
        {
            "address": cfg.ip,
            "alive": True,
            "companionPort": room.config.companion_port,
            "host": room.name,
            "uuid": room.uuid,
        }
    )
    entry.setdefault("source", "")
    entry.setdefault("playQueueSource", "")
    return entry


def route_entry(room: Room) -> dict[str, Any]:
    """Return the room's entry in a mesh stream `routes` event."""
    return {
        "equalizer": dict(EQ_OFF),
        "playerUuid": room.uuid,
        "sourceUuid": room.route_source,
        "volume": room.volume,
    }


def gdm_reply(room: Room, cfg: HostConfig) -> bytes:
    """Return the Plex GDM answer for a room."""
    lines = [
        "HTTP/1.0 200 OK",
        "Content-Type: plex/media-player",
        f"Port: {room.config.companion_port}",
        "Protocol: plex",
        f"Resource-Identifier: {room.machine_id}",
        f"Name: {room.name}",
        f"Version: {cfg.version}",
        f"Product: {PRODUCT}",
        "Protocol-Version: 1",
        f"Protocol-Capabilities: {CAPS_GDM}",
        "Device-Class: speaker",
    ]
    return ("\r\n".join(lines) + "\r\n").encode()


def resources_xml(room: Room, cfg: HostConfig) -> str:
    """Return the Companion /resources answer."""
    return (
        "<MediaContainer>\n"
        f'  <Player title={quoteattr(room.name)} protocol="plex" protocolVersion="1" '
        f'protocolCapabilities="{CAPS_HTTP}" machineIdentifier="{room.machine_id}" '
        f'product="{PRODUCT}" platform="Linux" platformVersion="{cfg.version}" '
        f'version="{cfg.version}" deviceClass="speaker"/>\n</MediaContainer>\n'
    )


def timeline_xml(room: Room, command_id: str) -> str:
    """Return a stopped music timeline, as a real idle node answers."""
    return (
        f"<MediaContainer commandID={quoteattr(str(command_id))}>\n"
        f'  <Timeline type="music" itemType="music" state="stopped" '
        f'controllable="{CONTROLLABLE}" volume="{room.volume}" shuffle="0" '
        f'repeat="0" time="0"/>\n'
        '  <Timeline type="video" state="stopped"/>\n'
        '  <Timeline type="photo" state="stopped"/>\n</MediaContainer>\n'
    )
