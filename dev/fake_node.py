#!/usr/bin/env python3
"""Fake Caldera node: the feasibility probe, now built on the integration's library.

Runs one virtual room without Home Assistant, discards any audio, and logs every
message to logs/<name>-<time>.jsonl. Use it to re-check the protocol after a
Caldera or Plexamp update (FINDINGS.md lists the experiments).

  py -3 dev/fake_node.py --ip 192.168.10.76 --peer 192.168.10.100 --allow 192.168.10.148

Pass playback through to a real node, with a second room to group with it:
  py -3 dev/fake_node.py --ip 192.168.10.76 --name "Fake Living Room" \
      --upstream 192.168.10.100 --extra-room "Fake Kitchen" --peer 192.168.10.100 ...

Commands, typed or appended to the command file (default state/<name>.cmd):
  status | vol N | join SOURCE_UUID | leave | send JSON | quit
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import os
import re
import secrets
import sys
import threading
import uuid as uuidlib

# Import the library on its own: the integration package needs Home Assistant.
sys.path.insert(
    0,
    os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "..",
        "custom_components",
        "caldera_bridge",
    ),
)

from snapjack import HostConfig, MeshHost, RoomConfig, Upstream
from snapjack.log import JsonlLog


class AudioSink(asyncio.DatagramProtocol):
    """Count and discard audio packets (xita, magic 'znjb')."""

    def __init__(self, host: MeshHost, port: int) -> None:
        self.host, self.port, self.counts = host, port, {}

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        key = f"{addr[0]}:{addr[1]}"
        self.counts[key] = self.counts.get(key, 0) + 1
        if self.counts[key] == 1:
            self.host.log(
                "AUDIO_FIRST",
                src=key,
                local_port=self.port,
                length=len(data),
                magic_ok=data[:4] == b"znjb",
                head_hex=data[:48].hex(),
            )


def load_identity(state_dir: str, name: str, forced: str | None) -> tuple[dict, str]:
    os.makedirs(state_dir, exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    path = os.path.join(state_dir, f"{slug}.json")
    ident = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            ident = json.load(f)
    if forced:
        ident["uuid"] = forced
    ident.setdefault("uuid", str(uuidlib.uuid4()))
    ident.setdefault("machine_id", "caldera-" + secrets.token_hex(16))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(ident, f, indent=2)
    return ident, path


async def run_command(line: str, host: MeshHost, room, stop: asyncio.Event) -> None:
    cmd, _, rest = line.partition(" ")
    host.log("console", line=line)
    try:
        if cmd == "status":
            print(
                json.dumps(host.diagnostics(), indent=2, default=str)[:4000], flush=True
            )
        elif cmd == "vol":
            await room.set_volume(int(rest))
        elif cmd == "join":
            await room.join(rest.strip())
        elif cmd == "leave":
            await room.leave()
        elif cmd == "send":
            for conn in list(room.conns):
                await conn.send(json.loads(rest))
        elif cmd in ("quit", "exit"):
            stop.set()
        else:
            print(
                "commands: status | vol N | join UUID | leave | send JSON | quit",
                flush=True,
            )
    except Exception as err:  # keep the probe running on a bad command
        print("error:", repr(err), flush=True)


async def command_file(path: str, host, room, stop: asyncio.Event) -> None:
    open(path, "w").close()
    while True:
        await asyncio.sleep(0.5)
        try:
            with open(path, "r+", encoding="utf-8") as f:
                lines = f.read().splitlines()
                if lines:
                    f.seek(0)
                    f.truncate()
        except OSError:
            continue
        for line in lines:
            if line.strip():
                await run_command(line.strip(), host, room, stop)


async def console(host, room, stop: asyncio.Event) -> None:
    loop, queue = asyncio.get_running_loop(), asyncio.Queue()

    def reader() -> None:
        for line in sys.stdin:
            loop.call_soon_threadsafe(queue.put_nowait, line.strip())

    threading.Thread(target=reader, daemon=True).start()
    while True:
        line = await queue.get()
        if line:
            await run_command(line, host, room, stop)


class PrintListener:
    def on_membership(self, room, source) -> None:
        print(f"** {room.name}: membership -> {source}", flush=True)

    def on_volume(self, room, volume) -> None:
        print(f"** {room.name}: volume -> {volume}", flush=True)


async def amain(args: argparse.Namespace) -> None:
    ident, state_path = load_identity(args.state_dir, args.name, args.uuid)
    peers = []
    for spec in args.peer:
        ip, mesh_port, companion_port = ([*spec.split(":"), "", ""])[:3]
        peers.append((ip, int(mesh_port or 1998), int(companion_port or 32500)))
    allowed = [ipaddress.ip_network(a, strict=False) for a in args.allow]
    allowed += [ipaddress.ip_network(ip) for ip, _, _ in peers]
    log = JsonlLog(args.log_dir, args.name)
    host = MeshHost(
        HostConfig(
            ip=args.ip, allowed=allowed, static_peers=peers, enable_gdm=not args.no_gdm
        ),
        listener=PrintListener(),
        log_hook=log,
    )
    upstream = None
    if args.upstream:
        up_ip, _, up_port = args.upstream.partition(":")
        upstream = Upstream(up_ip, int(up_port or 32500))
    room = host.add_room(
        RoomConfig(
            name=args.name,
            uuid=ident["uuid"],
            machine_id=ident["machine_id"],
            mesh_port=args.port,
            companion_port=args.companion_port,
            upstream=upstream,
        )
    )
    print(f"{args.name}: uuid={room.uuid}", flush=True)
    for i, name in enumerate(args.extra_room, start=1):
        extra_ident, _ = load_identity(args.state_dir, name, None)
        extra = host.add_room(
            RoomConfig(
                name=name,
                uuid=extra_ident["uuid"],
                machine_id=extra_ident["machine_id"],
                mesh_port=args.port + i,
                companion_port=args.companion_port + i,
            )
        )
        print(f"{name}: uuid={extra.uuid}", flush=True)
    print(f"log: {log.path}", flush=True)
    stop = asyncio.Event()
    tasks, transports = [], []
    try:
        await host.start()
        loop = asyncio.get_running_loop()
        for port in args.audio_port or [9999]:
            try:
                t, _ = await loop.create_datagram_endpoint(
                    lambda p=port: AudioSink(host, p), local_addr=("0.0.0.0", port)
                )
                transports.append(t)
            except OSError as err:
                host.log("audio_bind_failed", port=port, error=repr(err))
        tasks.append(
            asyncio.create_task(
                command_file(
                    args.cmd_file or state_path[:-5] + ".cmd", host, room, stop
                )
            )
        )
        if not args.no_console:
            tasks.append(asyncio.create_task(console(host, room, stop)))
        await stop.wait()
    finally:
        for task in tasks:
            task.cancel()
        for t in transports:
            t.close()
        await host.stop()
        log.close()
        print("stopped.", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--name", default="Fake Room")
    ap.add_argument("--ip", required=True, help="LAN address to bind and advertise")
    ap.add_argument(
        "--uuid", help="force the mesh uuid (otherwise kept in the state dir)"
    )
    ap.add_argument("--port", type=int, default=1998, help="mesh WebSocket port")
    ap.add_argument("--companion-port", type=int, default=32500)
    ap.add_argument(
        "--audio-port", type=int, action="append", help="UDP port(s), default 9999"
    )
    ap.add_argument(
        "--peer",
        action="append",
        default=[],
        help="IP[:MESH_PORT[:COMPANION_PORT]] to dial (default ports 1998, 32500)",
    )
    ap.add_argument(
        "--allow",
        action="append",
        default=[],
        help="IP or CIDR allowed to talk to us (repeatable); peers are added",
    )
    ap.add_argument(
        "--upstream",
        help="IP[:COMPANION_PORT] of a real node to pass this room's playback to",
    )
    ap.add_argument(
        "--extra-room",
        action="append",
        default=[],
        help="another room in the same process, on the next ports (repeatable)",
    )
    ap.add_argument("--no-gdm", action="store_true")
    ap.add_argument("--no-console", action="store_true")
    ap.add_argument("--cmd-file")
    ap.add_argument("--state-dir", default="state")
    ap.add_argument("--log-dir", default="logs")
    try:
        asyncio.run(amain(ap.parse_args()))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
