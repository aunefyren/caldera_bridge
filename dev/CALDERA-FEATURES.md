# Caldera's features, and what we do about them

What a Caldera Music 1.1.0 player can do, compared with playing directly through the bridge. Closer
is better for what Plexamp can see, where every difference is a control that does nothing. For the
sound, it is better only where listeners gain from it.

**Source** says how we know: *traffic* was seen on the network, *program* was read from the program
and is unconfirmed, *website* is Caldera's own description. Details are in
[FINDINGS.md](../FINDINGS.md).

## Recommended next

1. **Volume levelling.** Useful on every speaker. First check that Plex sends a gain for the
   tracks of a queue.
2. **Play/pause in one command.** Small: we announce `playPause`, but ignore it.

The equaliser waits: in a test, Plexamp sent nothing for it to a room of ours.

## Control

| Feature | Source | We do | Seen in Plexamp | Effort | Recommendation |
|---|---|---|---|---|---|
| Discovery (beacon, GDM), `/resources` | traffic | Yes | Yes | - | Done |
| Grouping: `setSinksForSource`, mesh state, event streams | traffic | Yes | Yes | - | Done |
| Volume: `setSinkVolume`, `setParameters` | traffic | Yes | Yes | - | Done |
| `SetSinkVolume` that names another `sink` | program | Ignores the name | If it happens | Small | Build if seen |
| Cast: `createPlayQueue`, `playMedia` | traffic | Yes | Yes | - | Done |
| `play`, `pause`, `stop`, `skipNext`, `skipPrevious`, `skipTo`, `seekTo` | traffic | Yes | Yes | - | Done |
| `playPause` | program | Announced, but ignored | If used | Small | Build |
| Shuffle, repeat, `refreshPlayQueue` | traffic | Yes | Yes | - | Done |
| `timeline/poll` | traffic | Yes | Yes | - | Done |
| `timeline/subscribe`, `unsubscribe` | program | Answered, but nothing is sent | Plexamp polls instead | Medium | Skip unless another app needs it |
| Progress and history reported to Plex | traffic | Yes | Yes | - | Done |
| Equaliser of this player: `setEqualizerEnabled`, `Gain`, `Bands` | program | Answered, but ignored | Nothing sent in a test | Medium | Wait until Plexamp is seen to use it |
| Equaliser of a grouped player: `setSinkEqualizer...` and its mesh messages | program | Ignored | Unknown | Medium | Wait, as above |
| Capabilities: `hasEqualizer`, `sinkOnly` | program | Sends `null` | Unknown | Small | Test |

## Sound

| Feature | Source | We do | Seen in Plexamp | Effort | Recommendation |
|---|---|---|---|---|---|
| Gapless | website | Yes; a gap with original quality when the rate changes | - | - | Done |
| Levelling to -14 LUFS | program | No | No | Medium | Build, as a setting |
| SweetFades | program | No | No | Large | Approximate later, with our own method |
| Short fades on pause, resume and seek | program | No | No | Medium | Skip: the speaker's buffer gets in the way |
| Up to 384 kHz | website | Up to 192 kHz | No | Small | Skip: few speakers play it |
| DSD | program | Converted | No | - | Done |
| 5.1 and 7.1 | website | Stereo | No | Medium | Skip: few such speakers |
| Transcoding to save data | program | No, the server is on the LAN | No | Medium | Skip |
| Downloading the next tracks early | program | Yes | No | - | Done |

Levelling, fades and the equaliser change the audio, so original quality is no longer unchanged
while they are on. Equaliser changes would take 2 to 3 seconds to be heard.

## Audio between nodes (Xita)

| Feature | Source | We do | Effort | Recommendation |
|---|---|---|---|---|
| Receiving a Caldera node's audio | traffic (others'), program | No | Large | Possible experiment, for a machine with its own sound output |
| Sending audio to Caldera nodes | traffic (others'), program | No | Large | Skip until someone needs mixed groups |
| Tight sync on any Home Assistant speaker | - | No | - | Skip: we cannot control when a speaker plays |
| Latency: `SetLatencyCompensation`, `StartCalibration`, `CalibrationPing` | program | Ignored | Medium | Skip: only useful with Xita |

## The device itself

Not parts of being a player that Plexamp needs. Skip them all; Home Assistant covers the settings.

- Settings: `/api/prefs`, `/api/prefs/schema`, `/api/prefs/options`
- Cache and updates: `/api/cache/clear`, `/system/checkForUpdates`, `/system/updateSoftware`
- Visualiser: `/player/visualizer/` with `next`, `previous`, `random`, `setPreset`, `presets`, `state`
- Waveforms: `/library/levels`
- Resuming the last session after a restart

## Tests that need real devices

Ask before each one.

1. Change each equaliser control in Plexamp for the real node, to see whether it sends them there.
   A silent room of ours got none. Steps, part B: [EQUALIZER-TEST.md](EQUALIZER-TEST.md).
2. Announce `hasEqualizer` as true and then false, and see what Plexamp shows. Then `sinkOnly`.
3. Cast with the bridge and read the queue's answer from Plex: which gain and loudness does it give?
4. Capture everything the real node sends to a grouped room's address, to see whether audio comes to
   UDP 5000.
