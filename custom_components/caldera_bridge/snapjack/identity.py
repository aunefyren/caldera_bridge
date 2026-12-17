"""Identities of rooms, which must stay the same between runs."""

from __future__ import annotations

import secrets
from typing import Any
import uuid as uuidlib

from .const import COMPANION_PORT_BASE, MESH_PORT_BASE


def new_identities(
    identities: dict[str, dict[str, Any]], keys: list[str]
) -> dict[str, dict[str, Any]]:
    """Return identities with a stable uuid, Plex id and free ports for new rooms.

    The keys are the application's own. Save the result: Plexamp knows a room by it.
    """
    out = {key: dict(ident) for key, ident in identities.items()}
    used_mesh = {i["mesh_port"] for i in out.values()}
    used_companion = {i["companion_port"] for i in out.values()}
    for key in keys:
        if key in out:
            continue
        n = 0
        while (
            MESH_PORT_BASE + n in used_mesh or COMPANION_PORT_BASE + n in used_companion
        ):
            n += 1
        out[key] = {
            "uuid": str(uuidlib.uuid4()),
            "machine_id": "caldera-" + secrets.token_hex(16),
            "mesh_port": MESH_PORT_BASE + n,
            "companion_port": COMPANION_PORT_BASE + n,
        }
        used_mesh.add(MESH_PORT_BASE + n)
        used_companion.add(COMPANION_PORT_BASE + n)
    return out
