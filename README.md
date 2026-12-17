# Caldera Bridge

A Home Assistant integration that shows your Home Assistant speakers in Plexamp, to
play to and to group. It works in one of two ways, which you choose during setup:

- **Directly on the speakers.** You can cast to any speaker, and any speaker can lead a
  group. The bridge fetches the music from your Plex server and plays it on the speakers.
  No other hardware is needed.
- **Through a [Caldera Music](https://github.com/aunefyren/caldera-docker) node.** The
  node plays into one speaker, which shares its audio with the others.

## Playing directly

The bridge joins the songs of the queue into one continuous stream, so there are no gaps
between them, and Home Assistant tells the speaker to play it. The speakers never see your
Plex token. What you play is reported to the Plex server, as from any other player.

The audio is sent as FLAC, in one of three qualities:

| Setting | Sent as | Gaps |
|---|---|---|
| **CD quality** (default) | 44.1 kHz, 16-bit, whatever the song is | Never |
| **High quality** | 96 kHz, 24-bit, whatever the song is | Never |
| **Original quality** | The song's own sample rate, up to 192 kHz, as 24-bit | About 2 seconds when the sample rate changes from one song to the next |

High quality suits playlists that mix CD-quality and high-resolution songs. It does not make
a song better than its file, and uses more of your network than CD quality. With original
quality, lossless stereo songs of up to 24 bits reach the speaker unchanged: 16-bit songs fit
in 24 bits as they are. Most albums have one sample rate throughout, and play without gaps.
Rates above 192 kHz, and DSD, are converted down; unusual ones below it become 44.1 kHz.

**Volume levelling** can be turned on in the settings. It plays all songs about equally loud
(-14 LUFS), using the loudness Plex has measured. Songs next to each other from the same album
keep their differences, so a quiet song on an album stays quiet. A song is only made louder as
far as its peaks allow, and one that Plex has not analysed plays unchanged. While it is on,
original quality no longer sends songs unchanged.

Choose high or original quality only if all your speakers can play those sample rates.

To the speaker it is one long stream, like a web radio station called Plexamp. The artist,
title and cover of each song are sent the way web radio does, for speakers that can show
them. How much they show differs; album and time within the song are not part of it.

Play, seek and skip take 2 to 3 seconds to be heard, because the speaker buffers first.
Grouping uses the speakers' own grouping in Home Assistant, so only speakers that can be
grouped there can be grouped in Plexamp.

This is new. It has been tried with Bluesound/BluOS speakers only.

## Playing through a Caldera node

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

Here the bridge does not carry audio. The anchor shares its audio with the group, so
the anchor's integration must be able to group the speakers and share what it
plays. Bluesound/BluOS speakers can share an input, for example with
[Bluesound Alt](https://github.com/aunefyren/bluesound_alt).

## Requirements

- Caldera Music 1.1.0. The mesh protocol is undocumented; it was observed on
  1.1.0 with Plexamp 4.75 on iOS (see [FINDINGS.md](FINDINGS.md)), and other
  versions may differ.
- Home Assistant on the same LAN as the speakers and any Caldera node, with **host networking**
  (in Docker: `network_mode: host`). Discovery uses multicast and Plex GDM, and
  the Caldera node and Plexamp connect in to each room. Docker bridge networks,
  Docker Desktop and WSL do not work.
- An accurate clock (NTP). The mesh resolves conflicting group changes by time.
- Free ports: UDP 44201 (Caldera discovery) and 32412 (Plex GDM), and for each
  speaker a TCP port from 1998 upwards and one from 32500 upwards. Home Assistant
  cannot run on the Caldera node's own host, which uses the same ports.
- To play directly: speakers that can play audio from a web address, and a free TCP port
  on Home Assistant that they can reach (8099 unless you change it).
- To play through a node: an anchor speaker whose integration supports grouping.

## Installation

With [HACS](https://hacs.xyz/): add this repository as a custom repository
(category *Integration*), install **Caldera Bridge** and restart Home Assistant.

By hand: copy `custom_components/caldera_bridge` into your Home Assistant
`custom_components` folder and restart.

## Setup

1. **Settings → Devices & services → Add integration → Caldera Bridge**, and choose how
   to play.
2. Directly: choose the **speakers to offer in Plexamp**. Through a node: the bridge
   listens for Caldera nodes for a few seconds; then choose the **Caldera node**, the
   **anchor speaker** that plays its audio, and the **speakers to offer in Plexamp**.
3. Restart Plexamp. It only groups players it has seen since it started.

Change the speakers, the quality and levelling later under **Configure**, and the way to play under
**Reconfigure**. Each speaker keeps its
identity and ports, so Plexamp knows it after a restart.

## Hiding the Caldera node's own player

Plexamp also lists the Caldera node itself, and casting to it makes its slider
Caldera's own master volume again. The bridge leaves the node out of its group
lists. To hide it from the cast list too, firewall the Caldera host so that only
the Home Assistant host (and the host itself) can reach its Companion port.
Plexamp then drops it on the next refresh. On the Caldera host, with Home
Assistant at `HA_IP` (and 32500 replaced if you changed Caldera's
`companion.port`):

```
sudo iptables -I INPUT -p tcp --dport 32500 -j REJECT
sudo iptables -I INPUT -p tcp --dport 32500 -s HA_IP -j ACCEPT
sudo iptables -I INPUT -p tcp --dport 32500 -i lo -j ACCEPT
```

Try them first: they are gone after a reboot, so a mistake is easy to undo.
Remove them again with the same commands, `-D` in place of `-I`.

To keep them, add them at boot with a small service rather than saving them
with `iptables-persistent`, which would also save Docker's own rules and can
clash with them at the next boot. Create
`/etc/systemd/system/caldera-companion-firewall.service`, with your Home
Assistant host in place of `HA_IP`:

```ini
[Unit]
Description=Only let Home Assistant reach Caldera's Plex Companion port
After=network-pre.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/iptables -I INPUT -p tcp --dport 32500 -j REJECT
ExecStart=/usr/sbin/iptables -I INPUT -p tcp --dport 32500 -s HA_IP -j ACCEPT
ExecStart=/usr/sbin/iptables -I INPUT -p tcp --dport 32500 -i lo -j ACCEPT
ExecStop=/usr/sbin/iptables -D INPUT -p tcp --dport 32500 -i lo -j ACCEPT
ExecStop=/usr/sbin/iptables -D INPUT -p tcp --dport 32500 -s HA_IP -j ACCEPT
ExecStop=/usr/sbin/iptables -D INPUT -p tcp --dport 32500 -j REJECT

[Install]
WantedBy=multi-user.target
```

The service uses `/usr/sbin/iptables`; check the path with `command -v iptables`.
Remove any rules you added by hand first, or they will be there twice, then:

```
sudo systemctl daemon-reload
sudo systemctl enable --now caldera-companion-firewall
```

`sudo systemctl disable --now caldera-companion-firewall` removes the rules
again. Afterwards, check that the Caldera container still reports `healthy`
(`docker inspect -f '{{.State.Health.Status}}' <container>`): its health check
uses the loopback rule. See FINDINGS.md for how this was tested.

## Limitations

Playing directly:

- Fades between songs are not supported.

Playing through a Caldera node:

- Cast to the anchor. Casting to one of the other speakers directly is not
  supported: it is listed but does nothing.
- The Caldera node itself shows up in Plexamp unless you firewall it (above).
  Casting to it works, but its slider is then Caldera's own volume, which turns
  down every grouped speaker.
- The anchor leads every group: a BluOS player that is playing an input cannot
  hand its group over to another player.
- One Caldera node per Home Assistant.

## Development

The code is in two parts: an emulator of Caldera nodes that works without Home Assistant, in
[`snapjack/`](custom_components/caldera_bridge/snapjack/README.md), and the integration
around it. See [dev/CONVENTIONS.md](dev/CONVENTIONS.md) for how we develop them.
`dev/fake_node.py` runs rooms from the command line, for exploring the protocol; it needs
only Python 3.12.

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
notes as a starting point, and from looking inside the Caldera Music program to see which
messages it understands. No code was copied from it or from other projects.
