"""Caldera Music mesh ("Snapjack") protocol: virtual rooms in a Caldera mesh.

Standard library only, with no Home Assistant imports, so it can be tested and
probed on its own (see dev/fake_node.py). The protocol is closed and was
reverse-engineered against Caldera Music 1.1.0; see FINDINGS.md.
"""

from .host import HostConfig, Listener, MeshHost, Peer, discover, parse_beacon
from .proxy import Upstream
from .room import Room, RoomConfig

__all__ = [
    "HostConfig",
    "Listener",
    "MeshHost",
    "Peer",
    "Room",
    "RoomConfig",
    "Upstream",
    "discover",
    "parse_beacon",
]
