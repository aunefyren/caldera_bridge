#!/usr/bin/env python3
"""Step 1 of issue #1: one continuous stream on a real speaker, without Plex.

  set HA_TOKEN=<long-lived token>
  py -3 dev/stream_test.py --ip 192.168.10.76 --ha http://192.168.10.171:8124 \
      --speaker media_player.pulse_flex_office

Without files it plays generated tones: "tracks" 1 and 2 are halves of one steady
tone, so any gap or click at the join is audible; track 3 is higher. Give files to
hear real music instead. --dry-run needs neither Home Assistant nor a speaker.

Commands:
  play [N] | skip | prev | seek SECONDS | pause | resume | stop
  pause-test SECONDS        pause, wait, resume
  group ENTITY [ENTITY...]  group speakers with this one | ungroup
  status | quit
  (empty line)              "I hear it now": the time since the last command

On quit it prints a table of the timings, ready for FINDINGS.md. It never changes
the volume.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
from typing import Any

import fake_node  # noqa: F401  (puts the snapjack library on sys.path)
from snapjack.log import JsonlLog, redact
from snapjack.playback import Format, Player, StreamServer, Track
from snapjack.playback.stream import probe
from speakers import HomeAssistant, HomeAssistantSpeaker, SilentSpeaker


def find_ffmpeg(name: str) -> str | None:
    """Return the full path of ffmpeg, or None.

    Chocolatey puts a launcher on the PATH. It starts slowly, and killing it leaves
    the real ffmpeg running with our pipes open, so use the real one.
    """
    found = shutil.which(name)
    if found is None:
        return None
    path = Path(found)
    if path.parent.name == "bin" and path.parent.parent.name.lower() == "chocolatey":
        tools = path.parent.parent / "lib" / "ffmpeg" / "tools"
        return str(next(tools.glob("**/bin/ffmpeg.exe"), path))
    return found


def add_stream_arguments(ap: argparse.ArgumentParser) -> None:
    """Add the options both probes share."""
    ap.add_argument("--ip", help="LAN address the speaker can reach")
    ap.add_argument("--stream-port", type=int, default=8099)
    ap.add_argument("--ha", help="Home Assistant URL; the token is read from HA_TOKEN")
    ap.add_argument(
        "--dry-run", action="store_true", help="discard the audio, use no speaker"
    )
    ap.add_argument("--codec", choices=["flac", "wav", "mp3"], default="flac")
    ap.add_argument("--rate", type=int, default=44100)
    ap.add_argument("--bits", type=int, choices=[16, 24], default=16)
    ap.add_argument(
        "--original",
        action="store_true",
        help="keep each file's own rate, in 24 bits, instead of --rate and --bits",
    )
    ap.add_argument(
        "--ahead", type=float, default=30.0, help="seconds sent ahead of real time"
    )
    ap.add_argument(
        "--latency",
        type=float,
        default=0.0,
        help="seconds from first byte sent to sound, as measured by stream_test.py",
    )
    ap.add_argument(
        "--restart-after",
        type=float,
        help="use a new stream when resuming after a pause longer than this (seconds)",
    )
    ap.add_argument("--ffmpeg", default="ffmpeg")
    ap.add_argument("--log-dir", default="logs")


def check_stream_arguments(ap: argparse.ArgumentParser, args: Any) -> None:
    if not args.ip:
        ap.error("give --ip")
    ffmpeg = find_ffmpeg(args.ffmpeg)
    if ffmpeg is None:
        ap.error(f"{args.ffmpeg} not found; install ffmpeg or give --ffmpeg")
    args.ffmpeg = ffmpeg
    if not args.dry_run and not args.ha:
        ap.error("give --ha, or --dry-run")


def make_server(args: argparse.Namespace, log: Any) -> StreamServer:
    return StreamServer(
        args.ip,
        args.stream_port,
        log,
        fmt=Format(args.rate, args.bits, args.codec),
        ffmpeg=args.ffmpeg,
        ahead=args.ahead,
        original=args.original,
        level=getattr(args, "level", False),
    )


async def make_tone(ffmpeg: str, path: str, hertz: int, seconds: int) -> None:
    """Write a quiet sine; whole seconds of it start and end on a zero crossing."""
    proc = await asyncio.create_subprocess_exec(
        *(ffmpeg, "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i"),
        f"sine=frequency={hertz}:sample_rate=44100:duration={seconds}",
        *("-ac", "2", path),
    )
    if await proc.wait():
        raise SystemExit("ffmpeg could not generate the test tones")


async def duration_ms(ffmpeg: str, path: str) -> int:
    """Return a file's duration."""
    try:
        return round(float((await probe(ffmpeg, path))["format"]["duration"]) * 1000)
    except (KeyError, ValueError):
        raise SystemExit(f"{path}: not a playable audio file") from None


def file_track(path: str, title: str, ms: int) -> Track:
    async def fetch() -> str:
        return path

    return Track(title, ms, fetch)


class KeepFiles(Player):
    """A player whose tracks are local files that must not be deleted."""

    def _discard_unneeded(self) -> None:
        pass


class Timings:
    """Print and log events with the time since the last command."""

    def __init__(self, log: JsonlLog) -> None:
        self._log = log
        self._command, self._at = "start", time.monotonic()
        self.rows: list[tuple[str, dict[str, int]]] = []

    def command(self, name: str) -> None:
        self._command, self._at = name, time.monotonic()
        self.rows.append((name, {}))

    def __call__(self, kind: str, *_level: Any, **fields: Any) -> None:
        ms = round((time.monotonic() - self._at) * 1000)
        record = redact(
            {"kind": kind, "command": self._command, "ms": ms, "time": time.time()}
            | fields
        )
        self._log(record)
        print(f"  +{ms:>6} ms  {kind}  {json.dumps(redact(fields))}", flush=True)
        if self.rows:
            self.rows[-1][1].setdefault(kind, ms)

    def table(self) -> str:
        columns = {
            "stream_request": "speaker connects",
            "stream_first_byte": "first byte",
            "play_accepted": "play_media returns",
            "heard": "heard",
        }
        lines = [
            "| Command | " + " | ".join(columns.values()) + " |",
            "|---" * (len(columns) + 1) + "|",
        ]
        for name, events in self.rows:
            cells = [f"{events[c]} ms" if c in events else "-" for c in columns]
            lines.append(f"| {name} | " + " | ".join(cells) + " |")
        return "\n".join(lines)


async def stdin_lines() -> asyncio.Queue:
    """Return a queue of typed lines; None means end of input."""
    loop, queue = asyncio.get_running_loop(), asyncio.Queue()

    def reader() -> None:
        for line in sys.stdin:
            loop.call_soon_threadsafe(queue.put_nowait, line.strip())
        loop.call_soon_threadsafe(queue.put_nowait, None)

    threading.Thread(target=reader, daemon=True).start()
    return queue


async def run_command(
    line: str, player: Player, tracks: list[Track], timings: Timings
) -> None:
    cmd, _, rest = line.partition(" ")
    if cmd != "status":
        timings.command(line)
    if cmd == "play":
        index = int(rest or 1) - 1
        if not 0 <= index < len(tracks):
            print(f"there are {len(tracks)} tracks")
            return
        player.tracks = tracks
        player.skip_to(index)
    elif cmd == "skip":
        player.skip()
    elif cmd == "prev":
        player.skip(-1)
    elif cmd == "seek":
        player.seek(round(float(rest) * 1000))
    elif cmd == "pause":
        player.pause()
    elif cmd == "resume":
        player.resume()
    elif cmd == "stop":
        player.stop()
    elif cmd == "pause-test":
        seconds = float(rest or 300)
        player.pause()
        print(f"  paused for {seconds:.0f} s", flush=True)
        await asyncio.sleep(seconds)
        timings.command(f"resume after {seconds:.0f} s")
        player.resume()
    elif cmd == "group":
        await player.speaker.join(rest.split())
        timings("grouped", members=rest.split())
    elif cmd == "ungroup":
        await player.speaker.unjoin()
        timings("ungrouped")
    elif cmd == "status":
        index, ms = player.position()
        print(f"  {player.state}, track {index + 1} at {ms / 1000:.1f} s")
        print("  speaker:", json.dumps(await player.speaker.state()), flush=True)
    else:
        print(__doc__.partition("Commands:")[2])


async def amain(args: argparse.Namespace) -> None:
    speaker = (
        SilentSpeaker()
        if args.dry_run
        else HomeAssistantSpeaker(HomeAssistant.from_env(args.ha), args.speaker)
    )
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        tracks = []
        for path in args.files:
            ms = await duration_ms(args.ffmpeg, path)
            tracks.append(file_track(path, os.path.basename(path), ms))
        if not tracks:
            for i, hertz in enumerate((440, 440, 660), start=1):
                path = os.path.join(folder, f"tone{i}.flac")
                await make_tone(args.ffmpeg, path, hertz, args.tone_seconds)
                tracks.append(file_track(path, f"{hertz} Hz", args.tone_seconds * 1000))
        jsonl = JsonlLog(args.log_dir, "stream-test", echo=False)
        timings = Timings(jsonl)
        server = make_server(args, timings)
        await server.start()
        player = KeepFiles(
            server,
            speaker,
            timings,
            latency=args.latency,
            restart_after=args.restart_after,
        )
        for i, track in enumerate(tracks, start=1):
            print(f"{i}. {track.title} ({track.duration_ms / 1000:.0f} s)")
        print(f"log: {jsonl.path}\nType play to start, help for the commands.")
        lines = await stdin_lines()
        try:
            while (line := await lines.get()) not in (None, "quit", "exit"):
                if not line:
                    timings("heard")
                    continue
                try:
                    await run_command(line, player, tracks, timings)
                except Exception as err:  # keep going after a bad command
                    print("error:", repr(err), flush=True)
        finally:
            player.tracks = []  # the files are not ours to delete
            await player.close()
            await server.stop()
            jsonl.close()
            print("\n" + timings.table())


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    add_stream_arguments(ap)
    ap.add_argument("--speaker", help="media_player entity to play on")
    ap.add_argument("--tone-seconds", type=int, default=30)
    ap.add_argument("files", nargs="*", help="audio files to play instead of tones")
    args = ap.parse_args()
    check_stream_arguments(ap, args)
    if not args.dry_run and not args.speaker:
        ap.error("give --speaker")
    try:
        asyncio.run(amain(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
