"""Protocol constants, as observed on Caldera Music 1.1.0 (see FINDINGS.md)."""

MULTICAST_GROUP = "224.0.0.234"
BEACON_PORT = 44201
GDM_PORT = 32412
# The first room gets these ports, the next ones count up.
MESH_PORT_BASE = 1998
COMPANION_PORT_BASE = 32500

BEACON_INTERVAL = 1.0  # seconds between beacons, per room
PEER_TIMEOUT = 5.0  # a peer without beacon or connection for this long is gone
MESH_UPDATE_INTERVAL = 5.0  # sent by the accepting side of a mesh connection
PING_INTERVAL = 15.0  # sent by the dialing side of a mesh connection
DIAL_INTERVAL = 5.0
SSE_PING_INTERVAL = 3.0
SSE_SNAPSHOT_INTERVAL = 10.0
# After a group change, ignore route snapshots for this long: they may predate it.
RECONCILE_GRACE = 10.0

PRODUCT = "Caldera Music"
CAPS_HTTP = "timeline,playback,playqueues,playqueues-creation,mesh"
CAPS_GDM = "timeline,playback,playqueues,playqueues-creation"
CONTROLLABLE = "playPause,stop,skipPrevious,skipNext,seekTo,volume,shuffle,repeat"
MESH_STREAM = "/:/eventsource/notifications/mesh"
STATE_STREAM = "/:/eventsource/notifications"
EQ_OFF = {"bands": [], "enabled": False, "gain": 0.0}
