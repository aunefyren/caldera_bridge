#!/usr/bin/env python3
"""Which ways of sending a title and artwork does a BluOS player show? (issue #1)

Plays short streams of barely audible noise straight to the player's own API and
records what its /Status says, and what it asks our server for. It replaces whatever
is loaded on the player and its group, so it refuses to start while music is playing.
The volume is not changed.

  py -3 dev/metadata_probe.py --ip 192.168.10.76 --player 192.168.10.73

Add --dry-run to fetch the streams from here instead of from a player.
"""

from __future__ import annotations

import argparse
import contextlib
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time
from typing import Any
from urllib.parse import urlencode
import urllib.request
import xml.etree.ElementTree as ET

from stream_test import find_ffmpeg

FIRST, TOTAL = 12, 40  # seconds of audio before the song "changes", and in all
AHEAD = 8  # seconds sent ahead of real time
WAIT = 32  # seconds to wait for a case to show everything
METAINT = 16000
FIELDS = (
    *("state", "title1", "title2", "title3", "twoline_title1", "twoline_title2"),
    *("name", "artist", "album", "image", "service", "serviceName"),
    *("streamFormat", "quality", "totlen", "serviceIcon"),
)
SONGS = (("Probe Song One", "Artist One"), ("Probe Song Two", "Artist Two"))


@dataclass
class Case:
    """One way to send the details."""

    name: str
    data: bytes
    content_type: str
    icy: bool = False
    seconds: int = TOTAL
    params: dict[str, str] = field(default_factory=dict)
    changes: bool = False  # the details change during the stream
    station: str = "Probe Station"
    pause: bool = False  # also see what is left when paused


def make_files(ffmpeg: str, folder: Path) -> dict[str, bytes]:
    """Create the streams and two covers, one red and one blue."""

    def run(name: str, *args: str) -> bytes:
        path = folder / name
        command = [ffmpeg, "-v", "error", "-y", *args, str(path)]
        subprocess.run(command, check=True, stdin=subprocess.DEVNULL)
        return path.read_bytes()

    def noise(seconds: int) -> list[str]:
        source = f"anoisesrc=a=0.0001:r=44100:d={seconds}"
        return ["-f", "lavfi", "-i", source]

    def tags(number: int) -> list[str]:
        title, artist = SONGS[number]
        pairs = (f"title={title}", f"artist={artist}", "album=Probe Album")
        return [part for pair in pairs for part in ("-metadata", pair)]

    stereo = ["-ac", "2", "-sample_fmt", "s16"]
    covers = {
        f"cover{n}": run(
            *(f"cover{n}.png", "-f", "lavfi", "-i", f"color={color}:s=500x500"),
            *("-frames:v", "1"),
        )
        for n, color in enumerate(("red", "blue"))
    }
    ogg = [
        run(f"{n}.ogg", *noise(seconds), *stereo, "-c:a", "flac", *tags(n))
        for n, seconds in enumerate((FIRST, TOTAL - FIRST))
    ]
    return {
        **covers,
        "part0": run("part0.flac", *noise(FIRST), *stereo, *tags(0)),
        "part1": run("part1.flac", *noise(TOTAL - FIRST), *stereo, *tags(1)),
        "flac": run("plain.flac", *noise(TOTAL), *stereo),
        "mp3": run("plain.mp3", *noise(TOTAL), "-ac", "2", "-b:a", "320k"),
        "tagged": run(
            *("tagged.flac", *noise(TOTAL), "-i", str(folder / "cover0.png")),
            *("-map", "0:a", "-map", "1:v", "-c:v", "copy"),
            *("-disposition:v", "attached_pic", *stereo, *tags(0)),
        ),
        "ogg": b"".join(ogg),  # a chained stream: each song has its own tags
    }


class Server(ThreadingHTTPServer):
    """Serves the cases at real-time speed and notes every request."""

    daemon_threads = True

    def __init__(self, ip: str, port: int, files: dict[str, bytes], log: Any) -> None:
        super().__init__((ip, port), Handler)
        self.files, self.log = files, log
        self.cases: dict[str, Case] = {}
        self.parts: dict[str, Case] = {}  # the songs of a playlist
        self.base = f"http://{ip}:{self.server_address[1]}"


class Handler(BaseHTTPRequestHandler):
    """One request from the player."""

    server: Server

    def log_message(self, *_args: Any) -> None:
        """Keep the console for the results."""

    def do_GET(self) -> None:
        """Send a cover or a stream."""
        name = self.path.strip("/").partition("?")[0].rpartition(".")[0]
        case = self.server.cases.get(name)
        self.server.log(
            "request",
            path=self.path,
            ip=self.client_address[0],
            headers=dict(self.headers.items()),
        )
        if case is None and not name.startswith("cover"):
            self.send_error(404)
            return
        self.close_connection = True
        self.send_response(200)
        if case is not None and case.content_type == "audio/x-mpegurl":
            self.send_header("Content-Type", case.content_type)
            self.send_header("Content-Length", str(len(case.data)))
            self.end_headers()
            self.wfile.write(case.data)
            return
        if case is None:
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(self.server.files[name])))
            self.end_headers()
            self.wfile.write(self.server.files[name])
            return
        self.send_header("Content-Type", case.content_type)
        # Only when asked for: a player that does not expect it plays it as noise.
        icy = case.icy and self.headers.get("Icy-MetaData") == "1"
        if case.icy and case.station:
            self.send_header("icy-name", case.station)
        if icy:
            self.send_header("icy-metaint", str(METAINT))
        self.end_headers()
        with contextlib.suppress(OSError):
            self.stream(case, icy)

    def stream(self, case: Case, icy: bool) -> None:
        """Send the audio, with the details in between if they were asked for."""
        start, rate, told = time.monotonic(), len(case.data) / case.seconds, -1
        for at in range(0, len(case.data), METAINT):
            chunk = case.data[at : at + METAINT]
            self.wfile.write(chunk)
            second = (at + len(chunk)) / rate
            if icy and len(chunk) == METAINT:
                song = int(second >= FIRST)
                self.wfile.write(self.details(song) if song != told else b"\0")
                if song != told:
                    self.server.log("details_sent", song=song, audio_second=second)
                told = song
            time.sleep(max(0, start + second - AHEAD - time.monotonic()))

    def details(self, song: int) -> bytes:
        """Return one block of song details."""
        title, artist = SONGS[song]
        url = f"{self.server.base}/cover{song}.png"
        text = f"StreamTitle='{artist} - {title}';StreamUrl='{url}';".encode()
        size = -(-len(text) // 16)
        return bytes([size]) + text.ljust(size * 16, b"\0")


class Player:
    """The player's own API."""

    def __init__(self, address: str) -> None:
        self.base = f"http://{address}:11000"

    def get(self, path: str, **params: str) -> ET.Element:
        """Send a command and return the answer."""
        url = f"{self.base}{path}" + (f"?{urlencode(params)}" if params else "")
        with urllib.request.urlopen(url, timeout=10) as answer:
            return ET.fromstring(answer.read())

    def status(self) -> dict[str, str]:
        """Return the parts of the status that can hold the details."""
        root = self.get("/Status")
        return {name: root.findtext(name) or "" for name in FIELDS}


class DryPlayer(Player):
    """Fetches the stream as a player does, and shows nothing."""

    def get(self, path: str, **params: str) -> ET.Element:
        """Fetch what it is told to play."""
        if "url" in params:
            threading.Thread(target=self.fetch, args=(params["url"],)).start()
        return ET.fromstring("<status><state>stop</state></status>")

    def fetch(self, url: str) -> None:
        """Read the whole stream."""
        request = urllib.request.Request(url, headers={"Icy-MetaData": "1"})
        with urllib.request.urlopen(request, timeout=10) as answer:
            answer.read()


def run_case(player: Player, server: Server, case: Case, log: Any) -> None:
    """Play one stream and print what the player shows, as it changes."""
    print(f"\n== {case.name}", flush=True)
    log("case", name=case.name)
    key = case.name.replace(" ", "-")
    server.cases = {key: case, **server.parts}
    player.get("/Stop")  # or the details of the case before are still there
    time.sleep(1)
    start, before = time.monotonic(), player.status()
    extension = case.content_type.rpartition("/")[2]
    extension = {"mpeg": "mp3", "x-mpegurl": "m3u"}.get(extension, extension)
    player.get("/Play", url=f"{server.base}/{key}.{extension}", **case.params)
    wanted = SONGS[int(case.changes)][0]
    while time.monotonic() - start < WAIT:
        now = player.status()
        changed = {k: v for k, v in now.items() if v != before[k]}
        if changed:
            seconds = round(time.monotonic() - start, 1)
            log("status", seconds=seconds, changed=changed)
            print(f"{seconds:5}s {json.dumps(changed)}", flush=True)
            before = now
        if now["service"] not in ("", "http"):  # our stream ended: never play theirs
            player.get("/Stop")
            print("      ended; the player went on to its own queue", flush=True)
            return
        if any(wanted in value for value in now.values()):
            print("      shown", flush=True)
            time.sleep(4)  # long enough to see it on the display
            break
        time.sleep(0.5)
    else:
        print("      NOT shown", flush=True)
    if case.pause:
        player.get("/Pause")
        time.sleep(4)
        left = {k: v for k, v in player.status().items() if v}
        log("paused", left=left)
        print(f"      paused: {json.dumps(left)}", flush=True)


def main() -> None:
    """Run every case, then stop the player."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--ip", required=True, help="our LAN address")
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--player", help="address of the BluOS player")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument(
        "--only", help="only cases with one of these in their name, comma-separated"
    )
    args = ap.parse_args()
    if not args.player and not args.dry_run:
        ap.error("give --player")
    ffmpeg = find_ffmpeg("ffmpeg")
    if ffmpeg is None:
        ap.error("ffmpeg not found")
    player = DryPlayer("") if args.dry_run else Player(args.player)
    if player.status()["state"] in ("play", "stream", "connecting"):
        ap.error("the player is playing; stop it first")

    Path("logs").mkdir(exist_ok=True)
    log_path = Path("logs") / time.strftime("metadata-probe-%Y%m%dT%H%M%S.jsonl")
    lock = threading.Lock()
    with log_path.open("w", encoding="utf-8") as file:

        def log(event: str, **data: Any) -> None:
            with lock:
                entry = {"t": round(time.time(), 2), "event": event, **data}
                file.write(json.dumps(entry) + "\n")
                file.flush()

        with tempfile.TemporaryDirectory() as folder:
            files = make_files(ffmpeg, Path(folder))
        server = Server(args.ip, args.port, files, log)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        title, artist = SONGS[0]
        cases = [
            Case("icy flac", files["flac"], "audio/flac", icy=True, changes=True),
            Case("icy mp3", files["mp3"], "audio/mpeg", icy=True, changes=True),
            Case("chained ogg", files["ogg"], "audio/ogg", changes=True),
            Case("flac tags", files["tagged"], "audio/flac"),
            Case(
                "play parameters",
                files["flac"],
                "audio/flac",
                params={
                    **{"title1": title, "title2": artist, "title3": "Probe Album"},
                    **{"name": title, "artist": artist, "album": "Probe Album"},
                    "image": f"{server.base}/cover0.png",
                },
            ),
        ]
        server.parts = {
            f"part{n}": Case(f"part{n}", files[f"part{n}"], "audio/flac", seconds=s)
            for n, s in enumerate((FIRST, TOTAL - FIRST))
        }
        playlist = "#EXTM3U\n" + "".join(
            f"#EXTINF:{part.seconds},{artist} - {title}\n"
            f"#EXTIMG:{server.base}/cover{n}.png\n{server.base}/part{n}.flac\n"
            for n, (part, (title, artist)) in enumerate(
                zip(server.parts.values(), SONGS, strict=True)
            )
        )
        layout = {
            **{"title1": title, "title2": "Probe Album", "title3": artist},
            "image": f"{server.base}/cover0.png",
        }
        icy = {"content_type": "audio/flac", "icy": True, "changes": True}
        cases += [
            Case("no station", files["flac"], **icy, station="", pause=True),
            Case("layout and icy", files["flac"], **icy, params=layout, pause=True),
            Case(
                "layout and icy without station",
                files["flac"],
                **icy,
                station="",
                params=layout,
            ),
            Case(
                "layout with icon and length",
                files["flac"],
                "audio/flac",
                params={
                    **layout,
                    "serviceName": "Plexamp",
                    "serviceIcon": f"{server.base}/cover1.png",
                    "totlen": "200",
                },
                pause=True,
            ),
            Case("playlist", playlist.encode(), "audio/x-mpegurl", changes=True),
        ]
        wanted = [name.strip() for name in (args.only or "").split(",")]
        cases = [c for c in cases if any(name in c.name for name in wanted)]
        try:
            for case in cases:
                run_case(player, server, case, log)
        finally:
            player.get("/Stop")
            server.shutdown()
    print(f"\nLog: {log_path}")


if __name__ == "__main__":
    main()
