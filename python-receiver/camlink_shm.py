"""Windows shared-memory frame writer matching protocol/include/camlink_shm.h."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import time

SHM_NAME_SLOT0 = "Local\\CamLink_FrameBuffer_0"
EVENT_NAME_SLOT0 = "Local\\CamLink_NewFrame_0"
SHM_NAME_TEST = "Local\\CamLink_FrameBuffer_Test"
EVENT_NAME_TEST = "Local\\CamLink_NewFrame_Test"

SHM_MAGIC = 0x4C4D4143  # "CAML" little-endian
SHM_VERSION = 1
MAX_FRAME_BYTES = 33_177_600
SHM_HEADER_BYTES = 64
SHM_TOTAL_BYTES = SHM_HEADER_BYTES + MAX_FRAME_BYTES

PIXFMT_BGRA32 = 1
PIXFMT_YUY2 = 2
PIXFMT_NV12 = 3

FLAG_NONE = 0x0
FLAG_MIRROR_H = 0x1
FLAG_FLIP_V = 0x2
FLAG_ACTIVE_STREAM = 0x4


class CamLinkShmHeader(ctypes.Structure):
    _fields_ = [
        ("magic", ctypes.c_uint32),
        ("version", ctypes.c_uint32),
        ("seq_write", ctypes.c_uint64),
        ("width", ctypes.c_uint32),
        ("height", ctypes.c_uint32),
        ("stride", ctypes.c_uint32),
        ("pixel_format", ctypes.c_uint32),
        ("timestamp_us", ctypes.c_uint64),
        ("data_size", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("reserved", ctypes.c_uint8 * 16),
    ]


assert ctypes.sizeof(CamLinkShmHeader) == SHM_HEADER_BYTES


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
PAGE_READWRITE = 0x04
FILE_MAP_ALL_ACCESS = 0xF001F

_kernel32.CreateFileMappingW.argtypes = [
    wintypes.HANDLE,
    wintypes.LPVOID,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.LPCWSTR,
]
_kernel32.CreateFileMappingW.restype = wintypes.HANDLE

_kernel32.MapViewOfFile.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
    ctypes.c_size_t,
]
_kernel32.MapViewOfFile.restype = ctypes.c_void_p

_kernel32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
_kernel32.UnmapViewOfFile.restype = wintypes.BOOL

_kernel32.CreateEventW.argtypes = [
    wintypes.LPVOID,
    wintypes.BOOL,
    wintypes.BOOL,
    wintypes.LPCWSTR,
]
_kernel32.CreateEventW.restype = wintypes.HANDLE

_kernel32.SetEvent.argtypes = [wintypes.HANDLE]
_kernel32.SetEvent.restype = wintypes.BOOL

_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL


class ShmWriter:
    """Writes decoded BGRA32/YUY2/NV12 frames to CamLink shared memory."""

    def __init__(
        self,
        shm_name: str = SHM_NAME_SLOT0,
        event_name: str = EVENT_NAME_SLOT0,
    ) -> None:
        self._shm_name = shm_name
        self._event_name = event_name
        self._h_map: wintypes.HANDLE | None = None
        self._view_addr: int | None = None
        self._h_event: wintypes.HANDLE | None = None
        self._seq: int = 0
        self._open()

    def _open(self) -> None:
        h_map = _kernel32.CreateFileMappingW(
            INVALID_HANDLE_VALUE,
            None,
            PAGE_READWRITE,
            0,
            SHM_TOTAL_BYTES,
            self._shm_name,
        )
        if not h_map:
            raise ctypes.WinError(ctypes.get_last_error())

        view = _kernel32.MapViewOfFile(h_map, FILE_MAP_ALL_ACCESS, 0, 0, SHM_TOTAL_BYTES)
        if not view:
            err = ctypes.get_last_error()
            _kernel32.CloseHandle(h_map)
            raise ctypes.WinError(err)

        h_event = _kernel32.CreateEventW(None, False, False, self._event_name)
        if not h_event:
            err = ctypes.get_last_error()
            _kernel32.UnmapViewOfFile(view)
            _kernel32.CloseHandle(h_map)
            raise ctypes.WinError(err)

        self._h_map = h_map
        self._view_addr = int(view)
        self._h_event = h_event

        # Preserve sequence if reopening existing mapping
        hdr = CamLinkShmHeader.from_address(self._view_addr)
        if hdr.magic == SHM_MAGIC and hdr.version == SHM_VERSION:
            self._seq = int(hdr.seq_write)

    def write_frame(
        self,
        data: bytes | bytearray | memoryview,
        width: int,
        height: int,
        stride: int | None = None,
        pixel_format: int = PIXFMT_BGRA32,
        flags: int = FLAG_ACTIVE_STREAM,
        timestamp_us: int | None = None,
    ) -> int:
        if self._view_addr is None:
            raise RuntimeError("ShmWriter is closed")

        raw = memoryview(data)
        data_size = len(raw)
        if data_size == 0 or data_size > MAX_FRAME_BYTES:
            raise ValueError(f"Invalid frame byte size: {data_size} (max {MAX_FRAME_BYTES})")

        if stride is None:
            if pixel_format == PIXFMT_BGRA32:
                stride = width * 4
            elif pixel_format == PIXFMT_YUY2:
                stride = width * 2
            elif pixel_format == PIXFMT_NV12:
                stride = width
            else:
                raise ValueError(f"Unsupported pixel format: {pixel_format}")

        if timestamp_us is None:
            timestamp_us = int(time.monotonic() * 1_000_000)

        # Copy pixel payload first before advancing seq_write
        payload_dst = self._view_addr + SHM_HEADER_BYTES
        if isinstance(data, (bytes, bytearray)):
            ctypes.memmove(payload_dst, data, data_size)
        else:
            ctypes.memmove(payload_dst, bytes(raw), data_size)

        self._seq += 1
        hdr = CamLinkShmHeader.from_address(self._view_addr)
        hdr.magic = SHM_MAGIC
        hdr.version = SHM_VERSION
        hdr.width = width
        hdr.height = height
        hdr.stride = stride
        hdr.pixel_format = pixel_format
        hdr.timestamp_us = timestamp_us
        hdr.data_size = data_size
        hdr.flags = flags | FLAG_ACTIVE_STREAM
        hdr.seq_write = self._seq

        if self._h_event:
            _kernel32.SetEvent(self._h_event)

        return self._seq

    def clear_active(self) -> None:
        if self._view_addr is not None:
            hdr = CamLinkShmHeader.from_address(self._view_addr)
            if hdr.magic == SHM_MAGIC:
                hdr.flags = FLAG_NONE
                hdr.seq_write = self._seq + 1
                self._seq += 1

    def close(self) -> None:
        try:
            self.clear_active()
        finally:
            if self._view_addr is not None:
                _kernel32.UnmapViewOfFile(ctypes.c_void_p(self._view_addr))
                self._view_addr = None
            if self._h_map is not None:
                _kernel32.CloseHandle(self._h_map)
                self._h_map = None
            if self._h_event is not None:
                _kernel32.CloseHandle(self._h_event)
                self._h_event = None

    def __enter__(self) -> "ShmWriter":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
