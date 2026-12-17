# Testing how Plexamp uses the equaliser

Confirms what was read from the Caldera program (see [FINDINGS.md](../FINDINGS.md)), and shows
which number in `filters` is which filter type. Our rooms do not apply the equaliser. They only log
what Plexamp sends, so its controls may jump back.

Run from Windows, in the repository folder (WSL is behind NAT). Use your own addresses:
192.168.10.76 is the PC, .148 the phone and .100 the Caldera node.

## A. Silent rooms, no Caldera node needed

Nothing is heard, and no speaker, node or Home Assistant setting is touched.

    py -3 dev/player_probe.py --ip 192.168.10.76 --allow 192.168.10.148 --dry-run --room "Probe One" --room "Probe Two"

1. Restart Plexamp, choose **Probe One** as the player and start an album. Wait for a line with
   `createPlayQueue` or `playMedia` in the window. Without it, the music plays somewhere else, and
   so does the equaliser.
2. Find the equaliser while that album plays, and turn it on. Look for a line with
   `UNKNOWN_COMMAND`. If there is none, stop here: that is the result.
3. Change the type of one band: peaking, then low shelf, then high shelf.
4. Turn the equaliser off and type `quit`.

Other changes are welcome, in any order. Afterwards, check that the phone's own equaliser is as you
want it. **If there is no equaliser for Probe One**, go on with B, to see whether Plexamp has one
for a real node.

## B. With the real node (optional)

Shows the messages between nodes, and whether the node sends audio to UDP 5000. The node plays for
real, so turn it down first. Stop the probe from A before this: it uses the same ports.

1. If the node's port 32500 is firewalled, open it for the test. With the service from the README,
   on the node's host: `sudo systemctl stop caldera-companion-firewall`
2. On the PC:

       py -3 dev/fake_node.py --ip 192.168.10.76 --name "Fake Room" --peer 192.168.10.100 --allow 192.168.10.148 --audio-port 5000 --audio-port 9999

3. Restart Plexamp, cast to the real node and tick Fake Room in its group.
4. Do steps 2 to 4 from A, for the real node and then for Fake Room.
5. Type `quit`. Set the node's equaliser back as it was, and close the port again:
   `sudo systemctl start caldera-companion-firewall`

`UNKNOWN_METHOD` lines are equaliser messages from the node. `AUDIO_FIRST` means audio arrived.

## Afterwards

The logs are in `logs/`, the newest `player-probe-*.jsonl` and `fake-room-*.jsonl`. Plex tokens are
removed from them, but they show what you played, so git ignores them.
