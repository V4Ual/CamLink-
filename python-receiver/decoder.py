"""Video frame payload decoder (JPEG, H.264 Annex-B via PyAV, or raw BGRA)."""

from __future__ import annotations

import io
from typing import Tuple

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]

try:
    import cv2
except ImportError:  # pragma: no cover
    cv2 = None  # type: ignore[assignment]

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None  # type: ignore[assignment]

try:
    import av  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    av = None


class FrameDecoder:
    """Decodes incoming VideoFrame payloads into (width, height, bgra_bytes)."""

    def __init__(self) -> None:
        self._h264_codec = av.CodecContext.create("h264", "r") if av is not None else None
        self._cached_sps_pps: bytes = b""
        self._seen_keyframe: bool = False
        self._consecutive_errors: int = 0

    @staticmethod
    def _has_vcl_slice(annex_b: bytes) -> bool:
        """Returns True if Annex-B payload contains a coded slice NAL (type 1..5)."""
        i = 0
        n = len(annex_b)
        while i + 3 < n:
            if annex_b[i] == 0 and annex_b[i + 1] == 0:
                if annex_b[i + 2] == 1:
                    nal_idx = i + 3
                elif i + 4 < n and annex_b[i + 2] == 0 and annex_b[i + 3] == 1:
                    nal_idx = i + 4
                else:
                    i += 1
                    continue
                if nal_idx < n:
                    nal_type = annex_b[nal_idx] & 0x1F
                    if 1 <= nal_type <= 5:
                        return True
                i = nal_idx
            else:
                i += 1
        return False

    def decode(
        self,
        payload: bytes,
        expected_w: int = 1280,
        expected_h: int = 720,
    ) -> Tuple[int, int, bytes] | None:
        if not payload:
            return None

        # 1. JPEG frame (starts with 0xFF 0xD8)
        if len(payload) >= 2 and payload[0] == 0xFF and payload[1] == 0xD8:
            return self._decode_jpeg(payload)

        # 2. Raw BGRA32 frame (exact expected byte size)
        if expected_w > 0 and expected_h > 0 and len(payload) == expected_w * expected_h * 4:
            return expected_w, expected_h, payload

        # 3. H.264 Annex-B NAL units (00 00 00 01 or 00 00 01)
        if payload.startswith(b"\x00\x00\x00\x01") or payload.startswith(b"\x00\x00\x01"):
            if self._h264_codec is None:
                raise RuntimeError(
                    "H.264 frame received, but PyAV ('av') is not installed. Run: pip install av"
                )
            if not self._has_vcl_slice(payload):
                self._cached_sps_pps = payload
                return None

            data = payload
            if not self._seen_keyframe and self._cached_sps_pps and not payload.startswith(self._cached_sps_pps):
                data = self._cached_sps_pps + payload

            try:
                packet = av.Packet(data)
                frames = self._h264_codec.decode(packet)
                self._consecutive_errors = 0
                if frames:
                    self._seen_keyframe = True
                    frame = frames[-1]
                    bgra = frame.to_ndarray(format="bgra")
                    h, w, _ = bgra.shape
                    return w, h, bgra.tobytes()
                return None
            except Exception as exc:
                self._consecutive_errors += 1
                if self._consecutive_errors == 1 or self._consecutive_errors % 30 == 0:
                    print(f"[Decoder] Waiting for clean H.264 keyframe ({exc})", flush=True)
                if self._consecutive_errors >= 15:
                    self._h264_codec = av.CodecContext.create("h264", "r")
                    self._seen_keyframe = False
                    self._consecutive_errors = 0
                return None

        raise ValueError(
            "Unsupported video payload format (expected JPEG, raw BGRA32, or H.264 Annex-B)"
        )

    @staticmethod
    def _decode_jpeg(payload: bytes) -> Tuple[int, int, bytes]:
        if cv2 is not None and np is not None:
            arr = np.frombuffer(payload, dtype=np.uint8)
            bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if bgr is None:
                raise ValueError("cv2.imdecode failed")
            bgra = cv2.cvtColor(bgr, cv2.COLOR_BGR2BGRA)
            h, w, _ = bgra.shape
            return w, h, bgra.tobytes()

        if Image is not None:
            with Image.open(io.BytesIO(payload)) as img:
                rgba = img.convert("RGBA")
                w, h = rgba.size
                if np is not None:
                    arr = np.asarray(rgba)
                    bgra = arr[:, :, [2, 1, 0, 3]].tobytes()
                    return w, h, bgra
                # Pure Python fallback RGBA -> BGRA
                raw = bytearray(rgba.tobytes())
                for i in range(0, len(raw), 4):
                    raw[i], raw[i + 2] = raw[i + 2], raw[i]
                return w, h, bytes(raw)

        raise RuntimeError("Install opencv-python or Pillow to decode JPEG frames")
