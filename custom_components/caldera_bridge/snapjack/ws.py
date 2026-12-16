"""Minimal RFC 6455 WebSocket framing over asyncio streams (server and client)."""

import asyncio
import base64
import contextlib
import hashlib
import os
import struct

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OP_CONT, OP_TEXT, OP_BIN, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA
MAX_HEAD = 64 * 1024


# Errors that end a stream read: closed or reset, timed out, or malformed.
STREAM_ERRORS = (
    TimeoutError,
    OSError,
    ValueError,
    asyncio.IncompleteReadError,
    asyncio.LimitOverrunError,
)


def accept_key(key: str) -> str:
    """Return the Sec-WebSocket-Accept value for a key."""
    return base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()


async def read_http_head(reader: asyncio.StreamReader):
    """Return (start_line, headers{lower-name: value}, raw_text)."""
    raw = await reader.readuntil(b"\r\n\r\n")
    if len(raw) > MAX_HEAD:
        raise ValueError("header too large")
    text = raw.decode("latin-1")
    lines = text.split("\r\n")
    headers = {}
    for ln in lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return lines[0], headers, text


def _mask(data: bytes, key: bytes) -> bytes:
    return bytes(b ^ key[i % 4] for i, b in enumerate(data))


class WebSocket:
    """A WebSocket over an open stream; clients mask their frames."""

    def __init__(self, reader, writer, mask: bool):
        self.reader, self.writer, self.mask = reader, writer, mask
        self._lock = asyncio.Lock()
        self.closed = False

    async def send(self, opcode: int, data: bytes):
        n = len(data)
        mbit = 0x80 if self.mask else 0
        hdr = bytearray([0x80 | opcode])
        if n < 126:
            hdr.append(mbit | n)
        elif n < 65536:
            hdr.append(mbit | 126)
            hdr += struct.pack(">H", n)
        else:
            hdr.append(mbit | 127)
            hdr += struct.pack(">Q", n)
        if self.mask:
            key = os.urandom(4)
            hdr += key
            data = _mask(data, key)
        async with self._lock:
            self.writer.write(bytes(hdr) + data)
            await self.writer.drain()

    async def send_text(self, text: str):
        await self.send(OP_TEXT, text.encode("utf-8"))

    async def recv(self):
        """Return (opcode, payload), reassembling fragments; control frames as-is."""
        buf, first_op = b"", None
        while True:
            b1, b2 = await self.reader.readexactly(2)
            fin, op = b1 & 0x80, b1 & 0x0F
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", await self.reader.readexactly(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", await self.reader.readexactly(8))[0]
            key = await self.reader.readexactly(4) if b2 & 0x80 else None
            data = await self.reader.readexactly(n)
            if key:
                data = _mask(data, key)
            if op >= 0x8:
                return op, data
            if op != OP_CONT:
                first_op = op
            buf += data
            if fin:
                return first_op, buf

    async def close(self, code: int = 1000):
        if self.closed:
            return
        self.closed = True
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.send(OP_CLOSE, struct.pack(">H", code)), 1.0)
        with contextlib.suppress(Exception):
            self.writer.close()


async def server_handshake(writer, headers, extra=("uWebSockets: 20",)) -> str:
    """Answer a WebSocket upgrade request; return the response head."""
    key = headers.get("sec-websocket-key", "")
    lines = [
        "HTTP/1.1 101 Switching Protocols",
        "Upgrade: websocket",
        "Connection: Upgrade",
        f"Sec-WebSocket-Accept: {accept_key(key)}",
    ]
    proto = headers.get("sec-websocket-protocol")
    if proto:
        lines.append(f"Sec-WebSocket-Protocol: {proto.split(',')[0].strip()}")
    lines += list(extra)
    resp = "\r\n".join(lines) + "\r\n\r\n"
    writer.write(resp.encode())
    await writer.drain()
    return resp


async def client_connect(host: str, port: int, path: str = "/", timeout: float = 5.0):
    """Open a client WebSocket; return (WebSocket, request, response head)."""
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(host, port), timeout
    )
    key = base64.b64encode(os.urandom(16)).decode()
    req = (
        f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
        f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    )
    writer.write(req.encode())
    await writer.drain()
    start, headers, raw = await asyncio.wait_for(read_http_head(reader), timeout)
    if " 101 " not in start + " ":
        writer.close()
        raise ConnectionError(f"upgrade refused: {start}")
    if headers.get("sec-websocket-accept") != accept_key(key):
        writer.close()
        raise ConnectionError("bad Sec-WebSocket-Accept")
    return WebSocket(reader, writer, mask=True), req, raw
