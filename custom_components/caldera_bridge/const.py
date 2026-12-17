"""Constants for Caldera Bridge."""

DOMAIN = "caldera_bridge"

# Config entry data: how the rooms play. Entries from before there was a choice
# have no mode, and play through a node.
CONF_MODE = "mode"
MODE_DIRECT = "direct"  # the bridge plays the Plex queue on the speakers itself
MODE_NODE = "node"  # a Caldera node plays into the anchor
# Config entry data: the real Caldera node the rooms group with.
CONF_NODE_UUID = "node_uuid"
CONF_NODE_NAME = "node_name"
# Stable identity and ports of each room, by entity id.
CONF_IDENTITIES = "identities"

# Options.
CONF_ANCHOR = "anchor"  # the media player that plays the Caldera node's audio
CONF_ROOMS = "rooms"  # the media players offered as rooms in Plexamp
CONF_STREAM_PORT = "stream_port"  # where speakers fetch the audio, playing directly
DEFAULT_STREAM_PORT = 8099
CONF_QUALITY = "quality"  # the format of the audio, playing directly
QUALITY_CD = "cd"  # everything as 44.1 kHz, 16-bit
QUALITY_HIGH = "high"  # everything as 96 kHz, 24-bit
QUALITY_ORIGINAL = "original"  # each song's own sample rate, as 24-bit
CONF_LEVELLING = "levelling"  # play every song about equally loud, directly

# After asking Home Assistant to regroup a speaker, ignore group changes reported
# for it this long: its state may not show the new group yet.
MEMBERSHIP_SETTLE_SECONDS = 5.0
# After a volume change from Plexamp, ignore the speaker's reported volume this long,
# so a slider being dragged does not jump back.
VOLUME_SETTLE_SECONDS = 3.0
DISCOVERY_SECONDS = 3.0
# From the first byte sent to sound, measured on BluOS speakers (FINDINGS.md).
STREAM_LATENCY_SECONDS = 1.8
