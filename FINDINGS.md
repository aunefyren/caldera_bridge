# Caldera grouping feasibility: findings

Status: **all phases done. Verdict: GO for the bridge, with conditions** (see the end of this file).

| | Experiment | Result |
|---|---|---|
| A | Real node connects to Fake Room, lists it in MeshUpdate | **PASS** |
| B | Plexamp shows Fake Room as a player | **PASS** |
| C | Plexamp offers it for grouping (go/no-go) | **PASS** |
| D | Grouping → SetSinksForSource with both uuids; real node keeps playing (go/no-go) | **PASS** |
| E | Ungrouping → updated list | **PASS** |
| F | Fake Room's slider → SetSinkVolume | **PASS** |
| G | Fake Room changes its own volume → Plexamp updates | **PASS** |
| H | Fake Room leaves the group → Plexamp updates | **PASS** |
| J | Fake Room joins C700's group from its own side (for Home Assistant → Plexamp) | **PASS** (needs a current `sentAt`) |
| I | Second fake room, same IP, different ports | **PASS, with a caveat** (Plexamp needed a restart before it could group a node that appeared mid-session) | No go/no-go yet.

## Versions
| Item | Value | Source |
|---|---|---|
| Real node Caldera Music | **1.1.0** (`version`, `platformVersion`) | Observed: `GET http://192.168.10.100:32500/resources` |
| Protocol notes (caldera-snapjack) | written for 1.0.44, mesh 2.0.0 | README |
| Dev machine | Windows 10 22H2 (10.0.19045.6456), WSL2 kernel 6.18.58.1 | Observed |
| Windows Python | 3.12.0 | Observed |
| Caldera build | 1.1.0 (5729b05), image ghcr.io/aunefyren/caldera-music:latest, built 2026-09-14 | Host startup log |
| Plexamp | 4.75.0 on iPhone (192.168.10.148), User-Agent `TREBLE/2.1` | Phone's GDM reply |
| Caldera host | Debian 12 aarch64 (Raspberry Pi, HiFiBerry), host networking | Host session |
| WSL Python | 3.12.3 | Observed |

## Phase 0: preflight (2026-12-16)

### Observed
- WSL2 runs in **NAT mode**: eth0 = 172.19.28.112/20, default gateway 172.19.16.1 (vEthernet WSL). It is not on 192.168.10.0/24. No `.wslconfig` exists.
- Windows host LAN address: **192.168.10.76** (adapter "Ethernet 4", network profile Private). There is also an OpenVPN DCO adapter.
- Windows 10 19045 **does not support WSL mirrored networking** (that needs Windows 11 22H2+).
- Ports 1998, 32500, 32412, 32414 and 44201: no listeners, in WSL or on Windows.
- TCP 32500 and TCP 1998 on 192.168.10.100: **open** (connect succeeded from WSL, through NAT).
- `/resources` on the real node returned:
  `Player title="C700 Stereo Caldera" protocolCapabilities="timeline,playback,playqueues,playqueues-creation,mesh" machineIdentifier="caldera-f54851a1a082a93e05aa41c582c56d14" product="Caldera Music" version="1.1.0" deviceClass="speaker"`
  Response headers include `uWebSockets: 20`, which matches the notes.
- Beacon listen on 224.0.0.234:44201: **nothing received** in 6 s from WSL (expected, because of NAT) and **nothing received** in 12 s from Windows-native Python bound to 192.168.10.76.
- Windows Firewall is enabled on every profile, with the default inbound action (block unsolicited). I could not list the per-app rules without admin rights.

### Resolution (observed)
- Caldera container network mode: `host` (`docker inspect` on the Caldera host). Bridge networking is ruled out.
- On a retry after the firewall step, Windows-native Python received the beacon every second. Not verified: whether the "Caldera fake node" rules were created; the user's rule listing only matched `*python*`.
  `{"available":true,"data":{"companionPort":32500,"node":{"addresses":[{"address":"192.168.10.100","name":"wlan0"}],"uuid":"7089fde1-aea5-4894-98a5-71210ce866b9","version":1},"port":1998,"proto":"tcp"},"interval":1000,"name":"C700 Stereo Caldera"}`
- Real node identity: name `C700 Stereo Caldera`; mesh uuid `7089fde1-aea5-4894-98a5-71210ce866b9`; Plex machineIdentifier `caldera-f54851a1a082a93e05aa41c582c56d14`; mesh port 1998/tcp; Companion port 32500.
- Existing python.exe rules (pre-existing, details need admin to read): 2 Allow, 2 Block. They're probably the Private-allow/Public-block pair Windows creates from a prompt, but that isn't verified.

### Inferred / open (from before the fix)
- The missing beacon on Windows has two candidate causes, and the evidence doesn't yet separate them:
  (a) Windows Firewall blocks inbound UDP to python.exe.
  (b) The Caldera container uses Docker bridge networking, so the multicast never leaves the host. TCP 1998 and 32500 would still look open through published ports.
  A third possibility: 1.1.0 changed or dropped the beacon.
- The `mesh` capability in `/resources` is new compared with the notes. It may be how Plexamp decides grouping support (Phase 1 will check).
- **Decided:** the fake node runs on Windows-native Python (192.168.10.76), not in WSL (WSL is behind NAT, and mirrored mode isn't available on Windows 10).

## Phase 1: baseline capture (2026-12-16, 07:57–08:06 UTC, captured on the Caldera host)

Raw pcap and docker log stay on the Caldera host in `~/caldera-capture/`. The pcap contains tokens: don't copy it.

### Observed: what Plexamp calls on :32500 (471 requests, all GET)
| Route | Params | Count | Reply |
|---|---|---|---|
| `/player/timeline/poll` | wait=0/1, includeMetadata=1, commandID, type=music | 423 | text/xml MediaContainer with 3 Timelines; wait=1 is held about 5 s or until state changes |
| `/resources` | – | 27 | Player XML (above), advertises `mesh` |
| `/player/playback/setSinkVolume` | **sink**=<mesh uuid>, volume, commandID, type | 8 | 200, empty |
| `/player/playback/pause` / `stop` | commandID, type | 4 / 2 | 200, empty |
| `/player/playback/setSinksForSource` | source=<mesh uuid>, **sinks= (empty)**, commandID, type | 3 | 200, empty |
| `/:/eventsource/notifications/mesh` | includeSinks=upnp,sonos | 2 | SSE stream (below) |
| `/player/playback/playMedia`, `createPlayQueue` | standard Companion, token=REDACTED | 1 / 1 | 200, empty |

- Every reply has CORS headers (`Access-Control-Allow-Origin: *`, `-Methods: POST, GET, OPTIONS, DELETE, PUT, HEAD`, `-Headers: *`, `-Allow-Private-Network: true`, `-Max-Age: 1209600`) and `uWebSockets: 20`.
- Request headers: `X-Plex-Client-Identifier` (gets a `-wait` suffix on wait=1 polls), `X-Plex-Target-Client-Identifier` (the node's `caldera-…` id, or `*`), `X-Plex-Device-Name` (the *target's* name). No `X-Plex-Token` header; tokens appear only as `token=` in playMedia and createPlayQueue.
- **The grouping UI is driven by the mesh event stream.** `GET /:/eventsource/notifications/mesh?includeSinks=upnp,sonos` streams:
  - `event: players` → array of nodes: `address, alive, companionPort, host, uuid, playerIdentifier, playerName, meshVersion "2.0.0", version "1.1.0", volume, state, time, duration, key/title/parent*/grandparent*, playQueueID, playQueueItemID, playQueueSource, source, hasNextTrack, updateAvailable`
  - `event: routes` → array of `{equalizer{bands,enabled,gain}, playerUuid, sourceUuid, volume}`
  - `event: ping`, `data: {}` about every 3 s. players and routes are resent periodically and on every change.
  - With one node: players = [self], routes = [{playerUuid = sourceUuid = self}].
- Plexamp UI (user's description): a "home with music note" icon opens an overlay listing a group named "C700 Stereo Caldera" containing "C700 Stereo Caldera", with a **volume slider and a checkbox** per player. The slider sent `setSinkVolume`.
- Opening the player picker sent `setSinksForSource?source=<self>&sinks=` (empty) three times, each followed by `pause`. Node log: "SnapjackBridge: Stop sending audio".
- Switching Plexamp back to the phone sent nothing to the node.

### Observed: mesh and UDP
- The phone never connected to 1998 or 2000. Port 2000 had no traffic. The node is a WebSocket *client* on 1998 to 172.17.0.1, 172.18.0.1, 172.19.0.1 and 172.24.0.1 (its own docker bridge addresses), opened before the capture. Each sends a 21-byte frame every 15 s.
- The node tried 192.168.10.61:1998 (RST) and 10.203.44.226:1998 (no answer).
- GDM: the node answers M-SEARCH on 32412 with `Content-Type: plex/media-player, Port: 32500, Protocol: plex, Resource-Identifier: caldera-…, Name, Version: 1.1.0, Product: Caldera Music, Protocol-Version: 1, Protocol-Capabilities: timeline,playback,playqueues,playqueues-creation, Device-Class: speaker`. **No `mesh` in GDM**, unlike /resources. The node also broadcasts M-SEARCH to 255.255.255.255:32412 every 60 s. It doesn't listen on 32414.
- The node listens on UDP 9999 (Xita), but its log says `device IP: 172.17.0.1`: it picked the docker0 address.
- No traffic on 45290, 9999 or 5000–5010. No Xita activity with a single node.
- 192.168.10.76 (this PC) sends M-SEARCH to 32412 and 32414 about every 5.4 s, from some Plex app on this PC. 192.168.10.171 also sends GDM M-SEARCH.

### Inferred
- The 21-byte frames are almost certainly client-masked WebSocket text frames carrying `{"data":"ping"}`: 2-byte header + 4-byte mask + 15-byte payload, and that JSON is exactly 15 bytes. This matches the notes' bare ping. Not yet decoded.
- For **C (grouping offered)**, the real node probably has to list Fake Room in its own `players` event. That means the real node must accept Fake Room as a mesh peer (beacon + WS 1998 + peer state). That makes experiment A the gate for C.
- The checkbox probably maps to `setSinksForSource` sent to the source node, with the full sink list.
- 192.168.10.61 and 10.203.44.226 are probably remembered peers (an old node, or a VPN address). Unconfirmed.
- The node connecting to its own bridge addresses suggests it enumerates local interfaces or self-discovers. The Xita docker0 address choice may break audio to real peers. That risk is outside this test.

## Phase 2: fake node
- `snapjack/` (stdlib only, no Home Assistant): `ws.py` (RFC 6455 framing), `mesh.py` (WS 1998 both directions), `companion.py` (HTTP 32500, mesh and state event streams, peer event subscription), `discovery.py` (beacon, GDM, audio sink), `node.py` (identity, routes, volume), `log.py` (JSONL with token redaction).
- `fake_node.py`: `--name --ip --uuid --port --companion-port --audio-port --peer --allow`. Commands come from the console or a command file (`state/<name>.cmd`): `status, vol N, leave, group, send, quit`.
- Stable identity in `state/fake-room.json` (git-ignored). Fake Room: mesh uuid `44bd2596-0235-4ecb-9200-b4fad4b4dfe8`, machineIdentifier `caldera-bc3c39114a3e7c3d168de3950f950cc1`.
- **Allow-list:** the node only answers, and only dials, addresses given by `--ip`, `--peer` or `--allow`. Everything else is logged and refused, so it stays within the "only .100, the phone and this PC" rule.
- Runs on **Windows-native Python** at 192.168.10.76. Smoke-tested in WSL with two instances peered with each other: discovery, WS both ways, group propagation, sink-volume forwarding, GDM, audio counting, 404 logging, token redaction, clean SIGINT shutdown.
- Licence note: no code was copied from caldera-snapjack (it has no licence) or from Music Assistant. Replies were modelled on our own captures.

## Phase 3: experiments

### A. Does the real node connect to Fake Room or list it in MeshUpdate? **PASS**
Evidence: `logs/fake-room-20261216T091822.jsonl` (75 s run, 09:18:22–09:19:38 local).
- 09:18:22.572: our dial to 192.168.10.100:1998 got `101 Switching Protocols` (`uWebSockets: 20`).
- 09:18:22.578, about 6 ms after our first beacon: **the real node dialed us** (`GET / HTTP/1.1`, standard WS headers, no subprotocol) and sent `Hello {capabilities:null, version:"1.0.0"}` then `SetNodeState {…, version:"1.0.0", volume:100}`.
- On our outbound connection the real node (as server) sent `SetState` + `MeshUpdate []`, then MeshUpdate every 5.0 s.
- **09:18:27.079: the real node's MeshUpdate lists Fake Room:** `[{"addresses":[{"address":"192.168.10.76","name":"ws"}],"name":"Fake Room","uuid":"44bd2596-…"}]`.
- The real node subscribed to our `GET /:/eventsource/notifications` (state stream) twice. It dropped the first after 6 s and kept the second for the whole run.
- Our subscription to its `/:/eventsource/notifications` delivered `event: state` with `version "1.1.0", meshVersion "2.0.0"`. It sends about every 12 s, not immediately on connect.
- It pinged us with `{"data":"ping"}` every 15 s on the connection it dialed. This confirms the 21-byte frames seen in Phase 1.

Evidence for B–D: `logs/fake-room-20261216T092115.jsonl` (run started 09:21:15) plus the user's screenshots (09:22 and 09:24).

### B. Does Plexamp show Fake Room as a player? **PASS**
- Screenshot 09:22, cast list: "Fake Room — Caldera Music" with the same Caldera icon as "C700 Stereo Caldera". Plexamp found us through GDM: its M-SEARCH reached us at 09:22:06 and we replied.

### C. Does Plexamp offer it for grouping with the real node? **PASS (go/no-go #1)**
- Screenshot 09:22, home-icon "Players" overlay: two separate groups, "C700 Stereo Caldera" and "Fake Room", each with a volume slider.
- Screenshot 09:24, opening C700 Stereo Caldera: C700 is ticked and **Fake Room is offered as an unticked option** with a gear icon.
- 09:23:47: the phone also opened **Fake Room's own** `/:/eventsource/notifications/mesh?includeSinks=upnp,sonos` stream.
- The user noted that casting (choosing the playback target) and grouping (the home-icon overlay) are separate UIs.

### D. On grouping, do we get SetSinksForSource with both uuids? **PASS**. Does the real node keep playing? **PASS**
- Screenshot 09:24: both ticked under a group slider. The overlay now shows one group, "C700 Stereo Caldera…".
- **09:24:13.000, WS from the real node:** `{"method":"SetSinksForSource","data":{"sinks":["7089fde1-…(C700)","44bd2596-…(Fake Room)"],"source":"7089fde1-…"}}`.
- The phone sent no HTTP grouping request to Fake Room. Inferred: it sent `setSinksForSource` to the source node (C700), which passed it on over WS, as the notes describe.
- The real node sent the same message **on both WS connections** (the one it dialed and the one we dialed).
- 09:57:54: with the group in place, the user played a track on C700 ("plays fine" through the NAD). The real node's state stream showed playback (playQueueID 86940). Fake Room's group membership was unchanged.
- **No audio packets reached Fake Room** on UDP 9999 during playback. We only bind 9999, so packets sent to another port, or to another address (the node's Xita log said `device IP: 172.17.0.1`), would be invisible to us. This doesn't matter for the bridge (audio is out of scope), but it's still an open question.

### E. When ungrouped, do we receive the updated list? **PASS**
- The user unticked Fake Room at 09:59. The overlay split back into two groups, and C700 kept playing.
- **09:59:39.658, WS from the real node** (on both connections): `SetSinksForSource {"sinks":["7089fde1-…(C700)"],"source":"7089fde1-…"}`. On 1.1.0, ungrouping is the same message with the remaining sinks; the source stays in its own list.

### F. Does Fake Room's volume slider reach us as SetSinkVolume? **PASS**
- Evidence: `logs/fake-room-20261216T092115.jsonl`. The user dragged Fake Room's slider in the group view at about 09:58:35.
- WS from the real node, on the connection **it dialed** (in:…:45448): `SetSinkVolume {"volume":92}`, then 67, 55, 47, 43, 39, about 200 ms apart (09:58:35.657 → 36.667). There's no `sink` field: the target is implied by the connection, as the notes say.
- The phone sent no HTTP to Fake Room for this. Inferred: Plexamp sent `setSinkVolume?sink=<Fake Room>` to C700, which forwarded it.
- Fake Room answered each change with SetNodeState (volume N) on both connections.

### G. When Fake Room changes its own volume, does Plexamp update? **PASS**
- The group was re-formed at 10:00:19 (WS `SetSinksForSource [C700, Fake Room]`, as in D).
- 10:00:32.861: Fake Room set its volume to 80 (command file), then to 20 at 10:00:38.862. Each time it sent `SetNodeState {…, "source":"7089fde1-…(C700)", "version":"1.0.0", "volume":N}` to the real node and updated its own mesh stream.
- The user watching the group screen: **"it moved"**.
- Because the phone also has Fake Room's own mesh stream open, the slider could have moved from either source. To separate them, I read the **real node's** `/:/eventsource/notifications/mesh` (10:01, 20 s): `players` and `routes` both show **Fake Room volume 20**, `route 44bd2596 → source 7089fde1`. **The real node accepted our SetNodeState as Fake Room's volume.**
- C700 changed from playing to paused during that read (presumably a user action).

### H. If Fake Room removes itself from the group, does Plexamp update? **PASS**
- 10:01:35.868: Fake Room sent `SetSinksForSource {"sinks":["7089fde1-…"],"source":"7089fde1-…"}`, with Fake Room as the envelope `source`, on the connection we dialed.
- The real node's mesh stream, read before and after: `route 44bd2596 → source 7089fde1` (twice), then **`route 44bd2596 → source 44bd2596`** (Fake Room on its own). The real node accepted a group change from a sink and published it to controllers.
- The real node didn't echo a SetSinksForSource back to Fake Room.
- The user, without touching anything: "It is now two groups, casting to C700 still plays fine."

### I. Can a second fake room run on the same IP with different ports? **PASS, with a caveat**
- "Fake Room 2" (uuid `11062f95-…`): mesh 2000/tcp, Companion 32501/tcp, audio 5000/udp, same IP 192.168.10.76. Both instances share UDP 32412 (GDM) and 44201 (beacon) with SO_REUSEADDR on Windows, and both received broadcasts. Log: `logs/fake-room-2-20261216T113829.jsonl`.
- 11:38:29: the real node connected to Fake Room 2 on port **2000** (taken from its beacon) within 30 ms, and its MeshUpdate listed both fakes. The two fakes also meshed with each other.
- User: both appear in the cast list and as separate groups in the overlay, and all three could be grouped. But **"had to restart app"**.
- Log evidence for the caveat: 11:39:25–11:39:43, the real node sent `SetSinksForSource` **14 times, always `[C700, Fake Room]`, never Fake Room 2**. At 11:39:48 the phone opened Fake Room 2's own `/:/eventsource/notifications/mesh` for the first time (after the app restart). At 11:39:56 came `[C700, Fake Room, Fake Room 2]`.
- Inferred: Plexamp opens per-node mesh streams when the app starts, and a node that appears mid-session can't join a group until it has done so. It's unconfirmed whether Plexamp or the real node dropped Fake Room 2 from the list; the phone→C700 request wasn't captured.

### J. Can Fake Room join a group from its own side? **PASS** (added after the Home Assistant design discussion)
Needed for Home Assistant → Plexamp: a speaker grouped with the NAD in Home Assistant should appear in C700's group in Plexamp.
- Attempt 1, 11:51:32: a hand-written `SetSinksForSource {source: C700, sinks: [C700, Fake Room]}` with **`sentAt: 0`**. The real node's routes didn't change over 50 s (5 snapshots).
- Attempt 2, 11:52:50: the same message through the new `join` command, with **`sentAt` = now**. The real node's routes changed to `Fake Room → C700` in the next snapshot. `leave` at 11:53:15 changed them back to `Fake Room → Fake Room`.
- Inferred: the real node resolves group changes by `sentAt` (last write wins) and ignores changes older than its current state. **The bridge host's clock must be accurate (NTP).** A slow clock could make Home Assistant-side changes silently ineffective.

### Other observations during Phase 3
- **Reconnection works.** 11:37:13–18: every connection to Fake Room dropped with Windows network errors (probably PC sleep or an adapter reset). Fake Room redialed the real node, and the real node redialed Fake Room, without help.
- **The real node expires dead peers.** When a fake stops: `players[].alive` changes to `false` for a few seconds, then the node is removed from players and routes.
- **Bug found and fixed in our fake node:** it kept dead peers in its MeshUpdate forever, and the real node then re-added a dead Fake Room 2 (11:41) on our word. Peers now expire 5 s after their last beacon unless connected. Verified against the real node at 11:43:50: Fake Room 2 disappeared and stayed gone. **A bridge must expire peers too, or it will resurrect nodes in the real mesh.**
- **Bug found and fixed:** on Windows, shutdown printed `RuntimeError: Event loop is closed` because connections were tidied up after the loop closed. Connections are now aborted before the loop closes. Verified on Windows and Linux: no errors on stderr, `shutdown` logged. (Stopped through `quit`/command file and SIGINT on Linux. **Ctrl-C in a Windows console is not yet tested.**)
- **Unexplained group dissolution.** After 11:39:56 (three-way group), the real node's routes at 11:41:08 showed every node on its own source, and C700 was `stopped`. **No `SetSinksForSource` reached either fake**, so both still believed they were grouped. Whether the user ungrouped or stopped playback in between is pending confirmation. Either way, our view and the real node's disagreed.

## Corrections to protocol notes
- Beacon **source port is 44201**, not an ephemeral port as the notes say.
- The beacon format otherwise matches the notes exactly on 1.1.0 (same fields; interval 1000).
- The mesh uuid (beacon) and the Plex machineIdentifier (`caldera-<32 hex>`) are separate identifiers. A fake node needs both.
- **Hello and SetNodeState/SetState `version` is "1.0.0" on 1.1.0.** Only the event-stream `version` says "1.1.0".
- **Roles are asymmetric:** the dialing side sends Hello + SetNodeState and then a bare ping every 15 s. The accepting side sends SetState + MeshUpdate and then MeshUpdate every 5 s. Hello is *not* sent by both ends.
- **MeshUpdate lists the sender's known peers, excluding itself** (`[]` when alone). A peer learned over WS is listed with address name `"ws"` and the beacon's name.
- **Peers do subscribe to each other's `/:/eventsource/notifications`** (state stream), as the notes say.
- **On 1.1.0 the source does include itself in `sinks`** when grouping (`[C700, Fake Room]`). The empty list seen in Phase 1 is a detach or reset.
- **`setSinksForSource` with an empty `sinks=`** is sent (a detach or reset). The notes claim "a source always includes itself as a sink", which isn't the case here.
- **`setSinkVolume` is also a Companion HTTP route** (`sink=<uuid>&volume=N`), sent to the source node. The notes only list it as a WS message.
- **The mesh event stream path is `/:/eventsource/notifications/mesh?includeSinks=upnp,sonos`**, with `players` and `routes` events (not `state`). The notes' `/:/eventsource/notifications` `state` stream may be the peer-to-peer one. Not yet seen on 1.1.0.
- GDM reply format and capabilities are now documented (no `mesh` in GDM).
- The real node runs 1.1.0, not 1.0.44. Every claim in the notes is still unverified on 1.1.0.
- `/resources` payload (not documented in the notes) is recorded above.

## Open questions
- **Why did the three-way group dissolve without a SetSinksForSource to the sinks (11:39:56 → 11:41:08)?** Did playback stop dissolve it, did Plexamp change routes another way, or was it a user action? A host capture during a repeat would show it.
- Can Plexamp group a node that appeared mid-session without an app restart? Is the cause Plexamp or the real node?
- Where does the real node send audio for a sink? Nothing reached UDP 9999 or 5000. Check with a host capture filtered on 192.168.10.76, and note the docker0 `device IP` in the Xita log. This only matters if audio comes back into scope.
- Is Ctrl-C clean in a Windows console?
- Are 192.168.10.61 and 10.203.44.226 old Caldera nodes? Does the node keep a stored peer list?
- Who sends Hello first on a new WS connection, and what does 1.1.0 send? (The node's existing connections were opened before the capture.)
- The real node uses **Wi-Fi (wlan0)**. Multicast over Wi-Fi can be lossy, which may matter for discovery reliability later.

## Verdict: **GO** for the bridge

Plexamp groups a self-run fake node with a real Caldera 1.1.0 node. Every control path the bridge needs works both ways, using only the mesh protocol (beacon, WS 1998, Companion and event streams), without touching the real node:
- Group and ungroup reach the fake node as `SetSinksForSource` (D, E).
- Volume reaches the fake node as `SetSinkVolume` (F).
- The fake node can push its own volume (G) and leave a group (H), and the real node and Plexamp follow.
- Several fake rooms can share one IP (I), so one bridge process can represent many Home Assistant players.
- The real node kept playing normally throughout.

**Conditions and risks for the bridge design:**
0. **Accurate clock on the bridge host.** Group changes carry `sentAt`, and a stale one was ignored (J).
1. **Use the source node's mesh `routes` stream as the source of truth** for membership, not just incoming `SetSinksForSource`: we saw a group dissolve without any message to the sinks. Subscribe to `/:/eventsource/notifications/mesh` on each real node and reconcile.
2. **Long-lived, stable identities.** Keep the uuid and machineIdentifier stable, and keep the process running. Plexamp may need an app restart to group a node that appeared mid-session.
3. **Expire peers correctly** (beacon interval 1 s), or the bridge will re-advertise dead nodes into the real mesh.
4. **Run it with LAN-level networking** (host networking on Linux, e.g. the Home Assistant host). WSL2 NAT doesn't work, and Docker bridge networking won't carry the beacon or GDM.
5. **Protocol risk:** this is closed and reverse-engineered, and verified only against 1.1.0 (5729b05) with Plexamp 4.75.0 on iOS. Pin versions and keep this fake node as a regression check after updates.
6. The real node sent no audio to the fake sinks, and nothing broke. If a future version insists on an audio handshake, the fake may need to acknowledge it.

**Suggested next step:** confirm the open question about group dissolution with one host capture. Then design the bridge: one process, N fake nodes (one per Home Assistant `media_player`), with group, volume and leave events mapped to `media_player.join`, `unjoin` and `volume_set`.

## Build (2026-12-16)
The bridge is built as the Home Assistant integration `custom_components/caldera_bridge`.
Its protocol code (`snapjack/`) has no Home Assistant imports and is shared with the
probe `dev/fake_node.py`.

- Tested offline only: 24 tests pass in Docker (Python 3.14, current
  pytest-homeassistant-custom-component), five runs in a row; ruff is clean. The
  library tests run two hosts over loopback, one standing in for the real node; the
  Home Assistant tests use a fake mesh host.
- **Not yet tested against the real node, Plexamp or Bluesound speakers.** That needs
  a Linux Home Assistant on the LAN with host networking (see README). Re-run B–J
  there before relying on it.
- One bug found by the tests and fixed: a dragged volume slider could stop reaching
  the speaker after the first step, because Home Assistant starts tasks eagerly.
- Design choices that follow from the conditions above: the anchor (the speaker
  playing the Caldera node) always leads; rooms never lead (condition 1 and the BluOS
  "Cannot move input source" limit); identities and ports are stored per speaker
  (condition 2); peers expire after 5 s without a beacon (condition 3); group changes
  settle for 5 s and volume for 3 s before Home Assistant's state is trusted again, so
  changes are not echoed back.

## Live test on a development Home Assistant (2026-12-16, from 13:20 UTC)
Dev Home Assistant 2026.12.2 on .171 (`network_mode: host`, port 8124, its own config,
NET_RAW and NET_ADMIN dropped so it stays off the host's Bluetooth adapter), with
Bluesound Alt 1.7.0. Rooms: Pulse Flex Office (1998/32500), Pulse Flex Bathroom
(1999/32501), Pulse Soundbar (2000/32502); anchor: the NAD C700.

- **Setup worked:** discovery found the node; C700 listed all three rooms as alive;
  Plexamp (after an app restart) showed them, with Office and Bathroom already in
  C700's group because Home Assistant had them grouped with the NAD.
- **Bug found and fixed: volume reached the wrong room.** Observed: C700 first dialled
  each room on its own port, then within milliseconds dropped those and dialled port
  1998 three times. Bathroom's slider then arrived as SetSinkVolume on one of those
  connections to Office's port, so the bridge set Office's volume. Cause (inferred,
  then confirmed by the fix): each room's MeshUpdate listed its sibling rooms, and
  itself, with an address but no port, and C700 dials such peers on 1998. MeshUpdate
  now lists only real peers. After the fix C700 holds one connection per room on the
  right port, and each slider arrived at its own room (13:28–13:29).
- **Correction to experiment I:** a second room on the same IP only works if
  MeshUpdate does not advertise it. The probe used then did advertise it, so C700
  probably reached Fake Room 2 on 1998 as well; that test did not check routing.
- **Grouping from Plexamp works with real speakers (D and E):** ticking Pulse Soundbar
  (13:30:43) grouped it with the NAD in Home Assistant and it played the C700's audio;
  unticking Office (13:31:53) stopped it at once.
- **Bug found and fixed: a room unticked itself ~10 s after a change.** Observed: C700's
  `routes` list shows, for each room, the source that room last reported in
  SetNodeState (checked against our log at 13:33–13:36). Our rooms did not report
  when C700 regrouped them, so C700's routes went stale; after the 10 s grace the
  bridge trusted them and removed Office (13:32:27, `origin: reconcile`). Rooms now
  send SetNodeState whenever the mesh regroups them; after the fix C700's routes and
  the bridge agreed.
- **Unexplained:** at 13:32:16–17 C700 re-added Office and removed Soundbar, with no
  message from the bridge just before. Possibly Plexamp acting on the stale routes;
  not confirmed.
- **Retest after the fix (13:37–13:39):** ticking Soundbar and unticking Office both held
  for over 20 s; no `reconcile` corrections; C700's routes matched the bridge.
- **Home Assistant → Plexamp works (13:40–13:41):** `media_player.unjoin` on Bathroom
  unticked it in Plexamp; `volume_set` 0.2 on Soundbar moved its Plexamp slider to 20;
  `media_player.join` on the NAD ticked Bathroom again and it played. The bridge log
  shows each as a local change (13:40:43, 13:41:11, 13:41:25).

### Live test verdict
Every path the bridge needs worked with real speakers: grouping, ungrouping and
volume from Plexamp, and the same three from Home Assistant. Two bugs were found
live and fixed (wrong-room volume; stale routes). Not yet tested live: a speaker
going unavailable, Home Assistant restarting mid-group, adding a speaker in the
options, and running for days.

## Pass-through experiment (2026-12-16, 14:49–14:59 local time)
Question: can Plexamp cast to one of our virtual players, with the real node doing the
playing, so every Plexamp player is a Home Assistant speaker whose slider is that
speaker's own volume? Probe: `dev/fake_node.py --upstream 192.168.10.100` with rooms
"Fake Living Room" (passes playback to C700) and "Fake Kitchen", in one process.

| Step | Result | Evidence |
|---|---|---|
| Plexamp lists and casts to Fake Living Room | PASS | user; createPlayQueue at 14:51:20 forwarded |
| Playback through C700 to the NAD, correct track and progress | PASS | user; 212 timeline polls forwarded, all 200 |
| Pause, play, skip, seek | PASS, "low delay" | forwarded, answered in 0–16 ms |
| Fake Living Room leads a group with Fake Kitchen | PASS | setSinksForSource sent to our room at 14:53:30; C700's routes then showed Kitchen under Fake Living Room |
| Volume stays ours | PASS | sliders reached the probe; C700 stayed at 100 |
| Tokens | redacted | no unredacted token in the log |

Volume, observed:
- The **now-playing slider** is a group volume: Plexamp sends `setSinkVolume` for each
  group member to the room it is casting to (both stepped 95 → 0 together).
- Each **group-overlay slider** sends `setSinkVolume` for that room only.
- No `setParameters?volume=` was seen; the pass-through handles it anyway.
- Plexamp sent no empty `setSinksForSource` when the player was selected (it did in
  the baseline, on the real node).

Verdict: **GO** for pass-through. The real node stays visible in Plexamp ("C700 Stereo
Caldera"); using it directly brings back the master-volume behaviour.

## Pass-through built into the integration (live, 2026-12-16, 14:01–14:07 UTC)
The anchor (the NAD) now has its own room, "C700 Amplifier", which passes playback to
the Caldera node (found by its mesh uuid) and leads the groups; grouping in Home
Assistant joins rooms to it.

- Casting to C700 Amplifier: play, pause, skip, seek, track and progress all worked
  (user); 249 forwarded requests, all `200 OK`.
- Every slider set the real speaker: the anchor's slider the NAD, each Pulse its own,
  the now-playing slider all of the group (user). C700's own volume stayed at 100.
- Unticking Soundbar in C700 Amplifier's group removed it (14:06:25) and it stayed out.
- C700's routes listed the Pulses under C700 Amplifier, matching the bridge.
- Not re-tested live in this build: ticking a speaker into C700 Amplifier's group from
  Plexamp (tested on the probe, and under C700 before).

## Hiding the native Caldera player (2026-12-16, ~15:20–15:45 local time)
Goal: Plexamp should list only the bridge's players, not "C700 Stereo Caldera" too.
Caldera 1.1.0 has no option for it (`--help`, `--prefs`; `audio.masterVolume` confirms
its slider is a software master volume). Tests with the probe passing through to C700:

| Change | Result |
|---|---|
| Bridge leaves the node it plays through out of its `players`/`routes` | Gone from the group overlay |
| Caldera host drops outgoing UDP from 32412 (GDM replies) | Still in the cast list; verified no GDM reply reaches this PC |
| ...and drops outgoing UDP to 44201 (beacons) | Still listed on Wi-Fi; gone on cellular |
| ...and rejects TCP 32500 from the phone | **Gone** after a refresh; casting to Fake Living Room still played |

Inferred: Plexamp remembers players and, on refresh, checks each remembered address
directly on its Companion port; plex.tv is not the source (cellular dropped it). The
beacon block was not needed and was removed.

Final test, GDM and phone rules removed: an allow-list on TCP 32500 (loopback, the
Home Assistant host .171, this PC .76; reject the rest) alone keeps C700 out of the
cast list, and casting to Fake Living Room still plays. One rule is enough; the GDM
block is not needed. (The README documents this allow-list.)

## Playing without a Caldera node, step 2: grouping (2026-12-17, issue #1)
Question: does Plexamp group our rooms when no real Caldera node is on the network?
Probe: `dev/player_probe.py --dry-run` on Windows with "Probe One" and "Probe Two",
the Caldera container stopped and the integration disabled. Audio was discarded.

| Step | Result | Evidence |
|---|---|---|
| Plexamp lists both rooms with no node running | PASS | user; all real peers lost by 09:42:33, cast at 09:43:02 |
| Group, keep the group, ungroup | PASS | user; `setSinksForSource` to Probe One at 09:43:55, 09:44:26, 09:44:38 |
| Switch to the phone and back | Group kept | user; only `stop` was sent, no empty `setSinksForSource` |
| Cast, track, artwork, progress bar | PASS on the second try | user; see below |
| Pause, play, seek, quick skips, skip to a track, a second cast | PASS | user; log 09:48-09:49, no failures |

- **The timeline format matters.** With our first format (`itemType`, and a `<Track>`
  nested in the `<Timeline>`) Plexamp showed buffering while we reported `playing`. It
  works with a flat `<Timeline>` modelled on Caldera Sonos Bridge, which also has
  `mute`, `playQueueItemCount`, `providerIdentifier`, and `location` and
  `machineIdentifier` on the container. Which of these differences mattered was not tested.
- Dragging the progress bar sends either `seekTo` alone or pause, `seekTo`, play.
- `skipNext` while paused was taken as "play the next track"; not compared with a
  real node.
- `playQueueSelectedItemOffset` is the selected track's place in the queue, not a time.
- Windows: asyncio never sees a killed ffmpeg as finished while its output is unread,
  so closing a stream hung and blocked later casts. Reproduced and fixed
  (`dev/gapless.py`, `_kill`).

Verdict for step 2: **GO**.

## Playing without a Caldera node, step 1: one stream (2026-12-17, issue #1)
Question: does one joined FLAC stream play gaplessly on BluOS speakers? Probe:
`dev/stream_test.py` on Windows through Home Assistant, with generated tones (tracks 1
and 2 are halves of one steady tone). C700, Bathroom and Office were grouped, except in
the repeat of the join test, which used one speaker alone.

| Test | Result | Evidence |
|---|---|---|
| Join between two tracks, one speaker | **Gapless** | user, in a repeat listening past the join; the same stream rebuilt on the PC has no extra samples or jump |
| `play` to sound | 3.2 s | user's key press, so reaction time is included |
| `seek` to sound | 2.4 s, with a 0.1-1 s gap | same |
| `skip` to sound | 1.9 s, with a short gap | same |
| 60 s pause | Resumes by itself on the same connection | log: no new request |
| Grouped speakers | In sync, also after a skip ("think so") | user, by ear, with tones |

- One speaker fetches the stream for the whole group. It sends no `Range` or `HEAD`.
- The first byte leaves about 0.3 s after a seek or skip; the rest is the speaker.
- Home Assistant reported position 14 s when our clock said 15.8 s, so the speaker is
  about 1.8 s behind the first byte (used as `--latency` in step 3).
- Not tested: the join on grouped speakers, a 5-minute pause, and sync with real music.

Verdict for step 1: **GO**.

## Playing without a Caldera node, step 3: a Plex queue (2026-12-17, issue #1)
Probe: `dev/player_probe.py` on Windows, "Probe Office" and "Probe Bathroom" playing on
the two Pulse Flex speakers through Home Assistant; no Caldera node, integration off.

| Test | Result | Evidence |
|---|---|---|
| Cast from Plexamp; track, artwork, progress | PASS | user; `playMedia` and `createPlayQueue` both work |
| Song change on an album that flows together ("Best Friends" to "Is There Someone Else?") | PASS, "as expected" | user |
| The same while both speakers are grouped | PASS | user |
| Pause, play, skip, seek, volume | PASS, "snappier" than through Caldera | user; no failed calls in the log |
| Add a speaker while playing | In sync, own volume slider, but **the song restarted** | user; log 11:43:24 |
| Remove it again | PASS, the other plays on | user; log 11:44:50 |
| 67 s pause | Continues where it was, same connection | user; log 11:45:07-11:46:14 |

- **Adding a speaker makes BluOS fetch the stream again.** The leader reported `paused`,
  dropped its connection and requested the same address 27 ms later; our server then sent
  the stream from its beginning. A repeated fetch from the same speaker now goes on from
  what was heard. **Retested on the speakers: PASS** (user; log 11:49:58 and 11:50:15,
  resumed at 0.6 s and 142.8 s).
- With `--latency 1.8` our clock and Home Assistant's position agreed within 1 s at each
  pause (32.0/31.4, 56.0/56.0, 69.0/69.6 s).

### Go/no-go
**GO** for building this into the integration. Grouping, gapless playback and control all
work without a Caldera node. Conditions:

1. The integration needs ffmpeg and must serve the stream on an address the speakers can
   reach. The probe ran on a PC; CPU use and behaviour on the Home Assistant host are unknown.
2. Handle queue changes while playing, shuffle and repeat, and queues larger than the part
   Plex sends first. **Done in the probe**, see below.
3. Report playback to the Plex server (`/:/timeline`, on every change and about every 10 s,
   as Caldera Sonos Bridge does). The server only sees whole files being downloaded, the
   next one early, so it cannot tell what was heard; without reports there is no now
   playing and no play history. **Done in the probe**, see below.
4. Keep playing through a Caldera node as an option (decided by the user, 2026-12-17).

Not tested: pauses longer than about a minute, hours of continuous playback, speakers other
than BluOS, more than two speakers with real music, and a speaker that disappears.

## Closing the playback gaps (2026-12-17, issue #1)
Live with `dev/player_probe.py --report`, two sessions (12:03-12:11 and 12:16-12:23),
Office and Bathroom, no Caldera node.

| Test | Result | Evidence |
|---|---|---|
| Queue changed while playing | PASS, song not interrupted | user; three `refreshPlayQueue`, 12:04:57-12:05:02 |
| Shuffle and repeat | PASS | user; `setParameters` with `shuffle` or `repeat` (1 is one, 2 is all) |
| 250-song playlist | PASS | see below |
| Two rooms playing different music | PASS | user; Tautulli shows both, with the right account, player and song |
| Repeat one, to the end of the song | PASS | user; reported once as stopped at 177.6 of 177.8 s |
| Move playback between phone and rooms | PASS | user; `playMedia` with `offset` and `paused` |
| Play history | In Tautulli | user; Plex's own history was not checked |

- **Plex's file downloads often break off early** (6 in the second session, at 11-51 % of
  the file). Python and ffmpeg report no error, so the song just ended early. Why is
  unknown. Comparing the size and fetching the rest with `Range` completed all of them.
- **Speakers can already be grouped** when the bridge starts. Casting to a member of a
  group then plays on its leader. Existing groups are now shown in Plexamp, and casting to
  a member takes it out of its group first.
- **A new long queue can arrive in part:** 200 of 250 songs when created, all 250 when read
  28 s later, whatever `window` asks for. It is now read again until it is complete.
- A member of a group reports its leader's playback as its own, so its state must not be
  followed.

## Song details on a BluOS display (2026-12-17, issue #1)
`dev/metadata_probe.py` against a NAD C700 (BluOS 4.18.26), read back from `/Status`. The
user saw the second song and its cover on the display.

| Sent as | Result |
|---|---|
| Web radio details (ICY) in FLAC | **Shown**: `StreamTitle` as line 2, `StreamUrl` as the cover, both changing with the song |
| ICY in MP3 | Not conclusive: the title was left over from the test before |
| `title1` and `image` as `/Play` parameters (undocumented) | Shown, but fixed for the whole stream |
| A chained Ogg FLAC stream | Not shown; BluOS took it for Ogg Vorbis |
| Tags and cover in the FLAC header | Not shown |

- BluOS asks for ICY with `Icy-MetaData: 1`. Line 1 is `icy-name`, fixed for the stream.
- Details sent 12 s into the audio were on display about 16 s after `/Play`, though they were
  sent 8 s ahead: BluOS shows them when playback gets there.
- Every speaker in the group fetches the cover itself.

### Closer to a music service's display
The same probe, second round (13:18), to get title, album, artist, time and icon as for
Apple Music or AirPlay:

| Tried | Result |
|---|---|
| ICY without `icy-name` | `StreamTitle` moves up to line 1. Used in beta.3 and beta.4 |
| `title1` to `title3` and `image` in `/Play`, with ICY | `title1` acts as the station name; `title2` and `title3` are ignored |
| `serviceName`, `serviceIcon` and `totlen` in `/Play` | Ignored |
| An M3U playlist of one file per song | Title and length of the first song; then BluOS left the playlist and played its own queue |
| Paused | ICY details are cleared. `title1` and `image` from `/Play` stay, but are those of the stream's first song |

- A known length in the FLAC header gives a time display, but for the stream, not the song.
- So one gapless stream cannot give the full display on BluOS. AirPlay can, as a photo from
  the user shows; sending AirPlay from the bridge has not been looked into.

### Connection while paused
BluOS keeps the stream's connection open when paused and closes it after 120 s (seen twice
in the probe logs). It also leaves the stream when something else is played on the speaker;
`/Play` then resumes that instead. The player now starts a new stream if its own was closed.

### Third beta on the C700 (2026-12-17)
- PASS (user): Plexamp shows as paused after a takeover, play takes the speaker back, also when
  it was paused first; stop leaves the other music alone; a pause of over two minutes resumes.
- **When the queue ended, BluOS played its own Apple Music queue for 1-2 s**, until our stop
  arrived. The stream now ends with 10 s of silence, so the stop comes first.
- Line 1 of the display has room for two short rows: "Johann Johannsson - ..." hid the song. The
  song now comes first.

### What is sent, for all speakers
Fitting the text to the C700 (no station name, song first) was undone after beta.4: it departs
from what other players expect. The stream follows web radio: `icy-name` "Plexamp",
`StreamTitle` "Artist - Title", `StreamUrl` the cover. `play_media` gets `extra.title`
"Plexamp", for integrations that read it. In Home Assistant 2026.10.4 DLNA and Cast use it
for any stream, Sonos only for share links. Fitting one brand's display is for its own
integration: aunefyren/bluesound_alt#26.

## Original quality (2026-12-17, issue #2)
What was decided, and what was measured without a speaker:

- A stream has one format. When the next song has another, the stream ends with its usual
  10 s of silence, and the player starts a new one when the old song has been heard.
- Everything is sent as 24-bit at its own sample rate (since beta.8), so only a change of
  sample rate needs a new stream. 16-bit songs fit in 24 bits unchanged, and FLAC takes hardly
  more room for them (1.40 against 1.37 Mbit/s). Lossy songs have no bit depth of their own.
- The limit is 192 kHz and 24-bit. Higher rates are halved until they fit (DSD becomes
  176.4 kHz); rates that players may not know become 44.1 kHz.
- Nothing is adapted to the speaker: Home Assistant does not tell what one can play. For
  speakers that cannot play high sample rates there is the CD quality setting, the default.

Lossless 16 and 24-bit files at 44.1, 48, 96 and 192 kHz came out bit for bit identical,
across a join too (`test_original_is_identical`).

Cost of one stream, as an upper bound: 60 s of loud noise, different in each channel, sent
as fast as possible in Docker on a 16-core PC. A Home Assistant host will need more CPU.

| Source | CD: one core | CD: Mbit/s | Original: one core | Original: Mbit/s |
|---|---|---|---|---|
| 44.1 kHz / 16-bit | 1.0% | 1.4 | 1.2% | 1.4 |
| 44.1 kHz / 24-bit | 1.1% | 1.4 | 1.4% | 2.1 |
| 48 kHz / 24-bit | 1.1% | 1.4 | 1.4% | 2.3 |
| 96 kHz / 24-bit | 1.3% | 1.3 | 2.1% | 4.5 |
| 192 kHz / 24-bit | 1.9% | 1.3 | 4.9% | 9.0 |

### Fifth beta on the user's speakers (2026-12-17)
- Works (user), with a definite gap when the format changes. Its length was not measured.
- A speaker buffered once, about 10 s before a song change. See the sixth beta.
- Home Assistant warned that certificates were read in its event loop when something was cast.
  They are now read in the thread of the first request.

### Sixth beta: buffering after "Play next" (2026-12-17)
- The user could repeat it: after "Play next", the speaker buffered 10 s before the end of the
  song, at 4:27 of 4:37, whether a 176.4 or a 44.1 kHz song came next.
- Reproduced on loopback: the bridge only fetched ahead what was next when a song was joined.
  A song put there later was downloaded once the current one had been sent, 30 s before its
  end, and the stream stood still meanwhile.
- "Play next" in the last 30 s, when the old next song may have been sent, replaced the stream
  at once. The new one then ran dry if the download took longer than what was left of the song.
- Now the next song is fetched when the queue changes, and the stream is replaced when it is
  here, or 5 s before the wrong song would start. The short interruption of a new stream
  remains in that case.

### Seventh beta: the stream must not close (2026-12-17)
- Still buffering at 4:27 of 4:37, with the next song fetched in time. The diagnostics show why:
  the stream closed at 14:46:21.1, with all of the song and 10 s of silence sent. At 14:46:33.8,
  with 19 s of that still to play, **BluOS fetched the same stream again**, and buffered.
- So the 10 s of silence (third beta) kept BluOS from its own queue, but not from this. It must
  affect every change of format, and the end of a queue, not only "Play next".
- The silence now goes on until the player has replaced or stopped the stream. PASS in the
  eighth beta (user): the buffering is gone.

### Shuffle on the last song (2026-12-17)
- User: shuffle while the last song of a playlist plays mostly leaves Up Next empty. Turning it
  off can fill it again, and "Play next" then cleared it.
- The server does the shuffling. In the one recorded case, on the first of 123 songs, the song
  stayed first, and the next one had an item ID that was not in the queue before. What the
  server does on the last song is not known; `queue_changed` in the log now tells.
- In Plexamp itself, shuffle on the last song fills the queue with the rest of the playlist (user).
  So the bridge now moves the current song to the start of the queue before it asks for a shuffle:
  `PUT /playQueues/<queue>/items/<item>/move`, as python-plexapi does it.
- Ninth beta (user, screenshots): on the second to last of the playlist, shuffle on left the old Up
  Next, and shuffle off then showed a long list. So **Plexamp shows the queue one step late**. The
  bridge answered `setParameters` at once and shuffled after that (160 ms in the probe log), so
  Plexamp probably read the queue too early. It is now answered when the server is done.
- That may explain "Play next" too: it makes Plexamp read the queue again, and after shuffle off
  on the last song nothing follows it.
- PASS in the tenth beta (user): Up Next is right after shuffle on and off, and "Play next".

### High quality: one format for all (2026-12-17)
Asked for by the user, as their playlists mix sample rates: everything as 96 kHz, 24-bit, in one
stream. 96 and not 192 kHz, since more speakers can play it and it takes half the data.

Measured by sending tones through the stream, and with the noise used for the table above:

- No samples are added or lost. Treble is unchanged up to 19 kHz, and 0.5 dB down at 20 kHz.
- Each song is converted on its own, which leaves a trace at a join: 0.1 ms, 2% of the level of
  a 440 Hz tone. CD quality does the same to 48 kHz songs, at 0.3%. Songs that already have the
  stream's sample rate have none. Whether it can be heard in music has not been tested.
- 1.7-2.3% of one core and 3.7-4.5 Mbit/s at most, whatever the source.

Open: whether the 1.8 s from first byte to sound also holds at high sample rates. If it is
longer there, the switch cuts off the end of the song before it.

## What the Caldera program itself says (2026-12-17)
Version 1.1.0 (5729b05), x86-64, from the Docker image. Looked at offline and without a token:
its `--help` and `--prefs`, its readable text, and the functions behind a few open questions
(Ghidra 12.2, through [rea](https://github.com/morluto/rea) 7.2.0). It has no licence file and no
licence terms in its text. It does not start without a Plex token, so it was never run as a player.

Everything here was **read from the program** unless marked otherwise. None of it has been seen in
our own traffic yet. [dev/CALDERA-FEATURES.md](dev/CALDERA-FEATURES.md) compares it with the bridge.

### Mesh messages we did not know
| Method | `data` | Meaning |
|---|---|---|
| `SetSinkEqualizerEnabled` | `sink`, `enabled` | Turn a player's equaliser on or off |
| `SetSinkEqualizerGain` | `sink`, `gain` | Its preamp, in dB |
| `SetSinkEqualizerBands` | `sink`, `bands` | Its bands |
| `SetLatencyCompensation` | `excessLatencyMs` | How much later than others this speaker sounds |
| `StartCalibration` | `chirpCount`, `intervalMs` | Play chirps, to measure that |
| `CalibrationPing` | `t1` | Answered with `CalibrationPingResponse`: `t1`, `t2`, `t3`, from the monotonic clock in microseconds. Inferred: compares two clocks, as NTP does |

- `SetSinkVolume` may also name its `sink`. The bridge takes it to be the connection's own room.
- **Capabilities** are two booleans, `sinkOnly` and `hasEqualizer`. We have only seen `null`.
  What Plexamp does with them is not known.

### Equaliser
- Companion routes: `setEqualizerEnabled?enabled=0|1`, `setEqualizerGain?gain=` (dB) and
  `setEqualizerBands?bands=&filters=`, under `/player/playback/`. The same three exist as
  `setSinkEqualizer...` with `sink=` for another player in the group.
- `bands` is a flat list of frequency, gain and Q for each band. `filters` has one whole number for
  each band: peaking, low shelf or high shelf. Which number is which was not determined.
- Limits: 1 to 10 bands, 20 Hz to 20 kHz, -12 to +12 dB in steps of 0.5, Q up to 6.
- In JSON a band has `frequency`, `gain`, `q` and `filter` (`peaking`, `lowshelf`, `highshelf`).

### Xita, the audio between nodes
- **The port is not negotiated.** Grouped nodes send to and listen on UDP 5000, a constant in the
  program. 9999 is the default of the separate `--xita-port` receiver. Not explained: Fake Room 2
  listened on 5000 and got nothing.
- **The 8-byte clock field is an NTP timestamp**: seconds since 1900, then a 32-bit fraction, from
  the system's clock. Confirmed with the packet in the caldera-snapjack notes, which gives
  2026-06-12 11:20:47 UTC, the day those notes were last changed. So nodes need synchronised clocks.
- A group always gets 44.1 kHz, stereo, 32-bit float, in periods of 1024 frames. The packet with the
  clock is sent with every tenth period.
- The receiver buffers 150 ms by default. No encryption was found in the packets' layout.

### Sound, on by default
- Levelling: each track gets its own gain, to -14 LUFS.
- SweetFades: an overlap of up to 15 s for each pair of tracks, based on Plex's loudness ramps.
- Short fades on pause (100 ms), resume (150 ms) and seek (75 ms).

### Other routes on the Companion port
`/api/prefs` (read and change settings), `/api/prefs/schema`, `/api/prefs/options`,
`/api/cache/clear`, `/library/levels`, `/system/checkForUpdates`, `/system/updateSoftware`, and
`/player/visualizer/` with `next`, `previous`, `random`, `setPreset`, `presets` and `state`.

### Equaliser test with silent rooms (2026-12-17, 20:15)
Plexamp 4.75 on the phone, an album cast to a silent room and played for 55 s (seen in traffic).

- **No equaliser command arrived**, only `createPlayQueue`, `setParameters?volume=` and polls. The
  user was asked to turn the equaliser on, but where they found it in Plexamp is not recorded.
- An earlier try at 20:07 says nothing about the equaliser, as no music was cast to the room.
- Not tested: a real node, or a room that announces `hasEqualizer`. Which number in `filters` is
  which type is still unknown.

### Loudness from the Plex server (2026-12-17, 20:31)
Seen in traffic: eight tracks from one server, on the audio stream of each.

- `loudness` is the track's own, in LUFS. `peak` and `albumPeak` are linear, with 1.0 as full scale.
  All of them come as text.
- **`gain` was the same as `albumGain` for all eight**, so it is no use for one track. In one public
  example from another server it was the track's own.
- **`albumGain` aims for -18 LUFS** (inferred): an album's loudness is -18 - `albumGain`. In public
  examples, `loudness` + `albumGain` is -18.00 for an album with a single track.
- They seem to come with the play queue (inferred: we had them 1 ms after it). If they do not, we
  ask for the track's details.
