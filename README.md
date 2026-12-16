# Caldera Bridge

A Home Assistant integration that lets Plexamp group your Home Assistant speakers
with a [Caldera Music](https://github.com/aunefyren/caldera-docker) node.

Each speaker you choose shows up in Plexamp as a Caldera player, and so does the
*anchor*: the speaker that plays the Caldera node's audio, such as the amplifier
the node is connected to. Cast to the anchor's player: it passes playback through
to the Caldera node, which plays into the anchor. Tick a speaker in its group, and
Home Assistant groups that speaker with the anchor, so it plays what the anchor
plays. Every slider in Plexamp is the volume of a real speaker.

| In Plexamp | In Home Assistant |
|---|---|
| Tick a speaker in the anchor's group | `media_player.join` on the anchor |
| Untick it | `media_player.unjoin` on the speaker |
| Move a speaker's slider | `media_player.volume_set` on that speaker |
| Move the now-playing slider | `media_player.volume_set` on each speaker in the group |

It works the other way too: grouping a speaker with the anchor in Home Assistant
ticks it in Plexamp, its volume follows, and an unavailable speaker disappears
from Plexamp.

The bridge does not carry audio. The anchor shares its audio with the group, so
the anchor's integration must be able to group the speakers and share what it
plays. Bluesound/BluOS speakers can share an input, for example with
[Bluesound Alt](https://github.com/aunefyren/bluesound_alt).

## Requirements

- Caldera Music 1.1.0. The mesh protocol is undocumented; it was observed on
  1.1.0 with Plexamp 4.75 on iOS (see [FINDINGS.md](FINDINGS.md)), and other
  versions may differ.
- Home Assistant on the same LAN as the Caldera node, with **host networking**
  (in Docker: `network_mode: host`). Discovery uses multicast and Plex GDM, and
  the Caldera node and Plexamp connect in to each room. Docker bridge networks,
  Docker Desktop and WSL do not work.
- An accurate clock (NTP). The mesh resolves conflicting group changes by time.
- Free ports: UDP 44201 (Caldera discovery) and 32412 (Plex GDM), and for each
  speaker a TCP port from 1998 upwards and one from 32500 upwards. Home Assistant
  cannot run on the Caldera node's own host, which uses the same ports.
- An anchor speaker whose integration supports grouping.

## Installation

With [HACS](https://hacs.xyz/): add this repository as a custom repository
(category *Integration*), install **Caldera Bridge** and restart Home Assistant.

By hand: copy `custom_components/caldera_bridge` into your Home Assistant
`custom_components` folder and restart.

## Setup

1. **Settings → Devices & services → Add integration → Caldera Bridge.** It
   listens for Caldera nodes for a few seconds.
2. Choose the **Caldera node**, the **anchor speaker** that plays its audio, and
   the **speakers to offer in Plexamp**.
3. Restart Plexamp. It only groups players it has seen since it started.

Change the anchor and speakers later under **Configure**. Each speaker keeps its
identity and ports, so Plexamp knows it after a restart.

## Limitations

- Cast to the anchor. Casting to one of the other speakers directly is not
  supported: it is listed but does nothing.
- The Caldera node itself still shows up in Plexamp. Casting to it works, but its
  slider is then Caldera's own volume, which turns down every grouped speaker.
- The anchor leads every group: a BluOS player that is playing an input cannot
  hand its group over to another player.
- One Caldera node per Home Assistant.

## Development

The protocol code is in `custom_components/caldera_bridge/snapjack/`, and has no
Home Assistant imports. `dev/fake_node.py` runs rooms from the command line,
for exploring the protocol; it needs only Python 3.12.

Tests run in Docker, so you don't need Home Assistant's Python:

```
docker compose -f dev/docker-compose.yml run --rm tests
docker compose -f dev/docker-compose.yml run --rm tests ruff check .
```

`dev/docker-compose.yml` also has a development Home Assistant with host
networking. It reaches the LAN only on a Linux machine.

## Licence

GPL-3.0. The protocol was worked out from traffic between Plexamp and a Caldera
node, using the [caldera-snapjack](https://github.com/anatosun/caldera-snapjack)
notes as a starting point. No code was copied from it or from other projects.
