"""CamLink binary wire protocol framing matching protocol/src/codec.rs."""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
import json
import socket
import struct
from typing import Any

PROTOCOL_MAGIC = b"CAML"
PROTOCOL_VERSION = 1
DEFAULT_PORT = 19520
DISCOVERY_PORT = 19521
MAX_PAYLOAD_BYTES = 8 * 1024 * 1024
HEADER_SIZE = 24
_HEADER_STRUCT = struct.Struct(">4sBBHIQI")


class MsgType(IntEnum):
    HELLO = 1
    WELCOME = 2
    VIDEO_FRAME = 3
    AUDIO_FRAME = 4
    CONTROL_CMD = 5
    TELEMETRY = 6


class FrameFlags:
    NONE = 0x00
    KEYFRAME = 0x01
    CONFIG_SPS_PPS = 0x02
    END_OF_STREAM = 0x04


@dataclass(frozen=True)
class FrameHeader:
    msg_type: MsgType
    flags: int
    seq: int
    pts_us: int
    payload_len: int
    magic: bytes = PROTOCOL_MAGIC
    version: int = PROTOCOL_VERSION

    def to_bytes(self) -> bytes:
        return _HEADER_STRUCT.pack(
            self.magic,
            self.version,
            int(self.msg_type),
            self.flags & 0xFFFF,
            self.seq & 0xFFFFFFFF,
            self.pts_us & 0xFFFFFFFFFFFFFFFF,
            self.payload_len & 0xFFFFFFFF,
        )

    @classmethod
    def from_bytes(cls, data: bytes) -> "FrameHeader":
        if len(data) < HEADER_SIZE:
            raise ValueError(f"Truncated header: got {len(data)} bytes")
        magic, version, msg_type_val, flags, seq, pts_us, payload_len = _HEADER_STRUCT.unpack_from(data)
        if magic != PROTOCOL_MAGIC:
            raise ValueError(f"Invalid magic: {magic!r}")
        if version != PROTOCOL_VERSION:
            raise ValueError(f"Unsupported version: {version}")
        if payload_len > MAX_PAYLOAD_BYTES:
            raise ValueError(f"Payload too large: {payload_len}")
        return cls(
            msg_type=MsgType(msg_type_val),
            flags=flags,
            seq=seq,
            pts_us=pts_us,
            payload_len=payload_len,
            magic=magic,
            version=version,
        )


def encode_packet(
    msg_type: MsgType,
    flags: int,
    seq: int,
    pts_us: int,
    payload: bytes,
) -> bytes:
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise ValueError(f"Payload too large: {len(payload)}")
    hdr = FrameHeader(
        msg_type=msg_type,
        flags=flags,
        seq=seq,
        pts_us=pts_us,
        payload_len=len(payload),
    )
    return hdr.to_bytes() + payload


def encode_json_packet(
    msg_type: MsgType,
    seq: int,
    pts_us: int,
    obj: Any,
) -> bytes:
    payload = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    return encode_packet(msg_type, FrameFlags.NONE, seq, pts_us, payload)


def recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("Socket closed while reading packet")
        buf.extend(chunk)
    return bytes(buf)


def read_packet(sock: socket.socket) -> tuple[FrameHeader, bytes]:
    hdr_bytes = recv_exact(sock, HEADER_SIZE)
    hdr = FrameHeader.from_bytes(hdr_bytes)
    payload = recv_exact(sock, hdr.payload_len) if hdr.payload_len > 0 else b""
    return hdr, payload
