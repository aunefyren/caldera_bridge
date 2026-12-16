"""Constants for Caldera Bridge."""

DOMAIN = "caldera_bridge"

# Config entry data: the real Caldera node the rooms group with.
CONF_NODE_UUID = "node_uuid"
CONF_NODE_NAME = "node_name"
# Stable identity and ports of each room, by entity id.
CONF_IDENTITIES = "identities"

# Options.
CONF_ANCHOR = "anchor"  # the media player that plays the Caldera node's audio
CONF_ROOMS = "rooms"  # the media players offered as rooms in Plexamp

MESH_PORT_BASE = 1998
COMPANION_PORT_BASE = 32500

# After asking Home Assistant to regroup a speaker, ignore group changes reported
# for it this long: its state may not show the new group yet.
MEMBERSHIP_SETTLE_SECONDS = 5.0
# After a volume change from Plexamp, ignore the speaker's reported volume this long,
# so a slider being dragged does not jump back.
VOLUME_SETTLE_SECONDS = 3.0
DISCOVERY_SECONDS = 3.0
