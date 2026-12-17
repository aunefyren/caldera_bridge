"""Token redaction, and a JSONL event log for the dev probe."""

from __future__ import annotations

import datetime
import json
import os
import re
from typing import Any, ClassVar

_KEY = re.compile(r"token", re.I)
_PATTERNS = [
    (re.compile(r"(?i)([A-Za-z-]*token=)[^&\s\"'<>]+"), r"\1REDACTED"),
    (re.compile(r"(?i)([A-Za-z-]*token=([\"']))[^\"'<>]*"), r"\1REDACTED"),
    (re.compile(r"(?i)(x-plex-token\s*:\s*)\S+"), r"\1REDACTED"),
    (re.compile(r'(?i)("[^"]*token[^"]*"\s*:\s*")[^"]*'), r"\1REDACTED"),
]


def redact_str(text: str) -> str:
    """Replace Plex token values in a string."""
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def redact(obj: Any) -> Any:
    """Return a copy of obj with every Plex token value replaced."""
    if isinstance(obj, dict):
        return {
            k: "REDACTED"
            if _KEY.search(str(k)) and isinstance(v, (str, int, float))
            else redact(v)
            for k, v in obj.items()
        }
    if isinstance(obj, (list, tuple)):
        return [redact(v) for v in obj]
    if isinstance(obj, str):
        return redact_str(obj)
    return obj


class JsonlLog:
    """Write host events to a timestamped JSONL file, echoing the interesting ones."""

    QUIET: ClassVar[set[str]] = {
        "ws_in",
        "ws_out",
        "http_in",
        "gdm_first",
        "peer_event",
        "beacon",
        "ws_upgrade_request",
    }

    def __init__(self, log_dir: str, name: str, echo: bool = True) -> None:
        os.makedirs(log_dir, exist_ok=True)
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
        stamp = datetime.datetime.now().strftime("%Y%m%dT%H%M%S")
        self.path = os.path.join(log_dir, f"{slug}-{stamp}.jsonl")
        self._file = open(self.path, "a", encoding="utf-8")  # noqa: SIM115
        self.echo = echo
        self._rejected: set[tuple[Any, ...]] = set()

    def __call__(self, rec: dict[str, Any]) -> None:
        line = json.dumps(rec, default=str, ensure_ascii=False)
        self._file.write(line + "\n")
        self._file.flush()
        if rec.get("kind") == "rejected":  # others may try every few seconds
            who = (rec.get("room"), rec.get("service"), rec.get("ip"))
            if who in self._rejected:
                return
            self._rejected.add(who)
        if self.echo and rec.get("kind") not in self.QUIET:
            print(line if len(line) < 400 else line[:400] + "…", flush=True)

    def close(self) -> None:
        self._file.close()
