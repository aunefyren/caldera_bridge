# Testing issue #1: playing without a Caldera node

Run from Windows (WSL is behind NAT), in the repository folder. Both tools need
ffmpeg and write logs, without tokens, to `logs/`. Entity names below are examples.

The speakers fetch audio from this PC on TCP 8099, so Windows Firewall must let
Python accept that. If `play` shows `play_accepted` but never `stream_request`, the
firewall is the first suspect.

Give the tools a Home Assistant long-lived token (Profile > Security):

    $env:HA_TOKEN = "..."

## 0. Capture a real timeline (needs the node, playing something)

    py -3 dev/player_probe.py --capture-timeline 192.168.10.100

Optional: Plexamp accepts our timeline (step 2, 2026-12-17). The node's firewall rule
only lets Home Assistant and the node itself reach port 32500, so this PC is refused.

## 1. One stream on a speaker, no Plex

Neither Plexamp nor the node is involved. Turn the volume down first.

    py -3 dev/stream_test.py --ip 192.168.10.76 --ha http://192.168.10.171:8123 --speaker media_player.pulse_flex_office --tone-seconds 120

| Do | Find out |
|---|---|
| `play`, Enter when you hear it | Start delay. Use "heard" minus "first byte" as `--latency` in step 3 |
| `seek 110`, listen | Tracks 1 and 2 are one steady tone: any click or gap at the join? |
| `skip`, Enter when the tone changes; `seek 60`, Enter | Skip and seek delay |
| `play 1`, then `pause-test 300` | Does it resume, and from where? A new `stream_request` means the speaker reconnected |
| `group media_player.pulse_flex_bathroom`, then `skip` | Do grouped speakers stay in sync, also after a new stream? |

`quit` prints the timings as a table. Repeat with real files from an album that flows
together (add the paths at the end). If the speaker refuses FLAC, try `--codec wav`
or `--codec mp3`.

If a long pause fails, repeat it with `--restart-after 60`.

## 2. Grouping with no Caldera node

Switch the node off. Disable the integration in Home Assistant, so its rooms do not
take part. No speaker plays.

    py -3 dev/player_probe.py --ip 192.168.10.76 --allow 192.168.10.148 --dry-run --room "Probe One" --room "Probe Two"

Restart Plexamp, cast an album to Probe One, then tick Probe Two in the group overlay.

- Pass: `** Probe Two: membership -> <uuid of Probe One>`, and Plexamp keeps it ticked.
- Does the progress bar move, with the right track and artwork?
- Select another player and come back: is there a `sinks_for_source` with empty
  `sinks`, and did the group break up?

## 3. A Plex queue on real speakers

Leave the integration disabled: both would act on group changes.

    py -3 dev/player_probe.py --ip 192.168.10.76 --allow 192.168.10.148 --ha http://192.168.10.171:8123 --latency 2 --room "Probe Office=media_player.pulse_flex_office" --room "Probe Bathroom=media_player.pulse_flex_bathroom"

Check play, pause, skip, dragging the progress bar, volume sliders, grouping while
playing, each room leading a group, and that the track shown is the track heard.

### Queue changes, shuffle, repeat and play history

Add `--report` to the command above: the Plex server is then told what is played, so
this counts in the play history of whoever casts.

| Do | Check |
|---|---|
| "Play next" on another song, well before the current one ends | It plays next, and the current song is not interrupted |
| The same in the last 20 seconds of a song | It plays next; a short gap is expected, as the old next song was already sent |
| Remove and reorder songs in the queue | The queue that plays is the one shown |
| Shuffle on and off | The current song plays on, and the order matches Plexamp |
| Repeat all, then repeat one, near the end of a song | The right song follows |
| Cast a playlist or artist with more than 200 songs | The log has no `queue_partial` line |
| Pause on the phone, then switch to this player | It waits, paused, at the same place |
| Play a song to the end | It is in the play history once, and now playing showed it |

Commands it does not know are logged as `UNKNOWN_COMMAND` or `UNKNOWN_PARAMETERS`.
Not handled yet: levelling and fades.

## 4. Go/no-go

Record the timings and answers in `FINDINGS.md`.
