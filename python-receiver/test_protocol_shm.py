"""Unit tests verifying wire protocol and shared memory layout parity with Rust/C++."""

import ctypes
from pathlib import Path
import struct
import tempfile
import unittest

from audio_output import AudioOutputRouter

from camlink_protocol import (
    HEADER_SIZE,
    FrameFlags,
    FrameHeader,
    MsgType,
    encode_json_packet,
    encode_packet,
)
from camlink_shm import (
    EVENT_NAME_TEST,
    FLAG_ACTIVE_STREAM,
    PIXFMT_BGRA32,
    SHM_HEADER_BYTES,
    SHM_MAGIC,
    SHM_NAME_TEST,
    SHM_VERSION,
    CamLinkShmHeader,
    ShmWriter,
)


class ProtocolAndShmTests(unittest.TestCase):
    def test_packet_round_trip(self) -> None:
        pkt = encode_packet(
            MsgType.VIDEO_FRAME,
            FrameFlags.KEYFRAME | FrameFlags.CONFIG_SPS_PPS,
            42,
            1_234_567_890_123,
            b"\x00\x00\x00\x01\x67",
        )
        self.assertEqual(pkt[:4], b"CAML")
        hdr = FrameHeader.from_bytes(pkt[:HEADER_SIZE])
        self.assertEqual(hdr.msg_type, MsgType.VIDEO_FRAME)
        self.assertEqual(hdr.flags, 0x03)
        self.assertEqual(hdr.seq, 42)
        self.assertEqual(hdr.pts_us, 1_234_567_890_123)
        self.assertEqual(hdr.payload_len, 5)

        json_pkt = encode_json_packet(MsgType.CONTROL_CMD, 1, 0, "switch_camera")
        j_hdr = FrameHeader.from_bytes(json_pkt[:HEADER_SIZE])
        self.assertEqual(j_hdr.msg_type, MsgType.CONTROL_CMD)
        self.assertEqual(json_pkt[HEADER_SIZE:], b'"switch_camera"')

    def test_shm_header_offsets_match_c_header(self) -> None:
        self.assertEqual(ctypes.sizeof(CamLinkShmHeader), 64)
        self.assertEqual(CamLinkShmHeader.magic.offset, 0x00)
        self.assertEqual(CamLinkShmHeader.version.offset, 0x04)
        self.assertEqual(CamLinkShmHeader.seq_write.offset, 0x08)
        self.assertEqual(CamLinkShmHeader.width.offset, 0x10)
        self.assertEqual(CamLinkShmHeader.height.offset, 0x14)
        self.assertEqual(CamLinkShmHeader.stride.offset, 0x18)
        self.assertEqual(CamLinkShmHeader.pixel_format.offset, 0x1C)
        self.assertEqual(CamLinkShmHeader.timestamp_us.offset, 0x20)
        self.assertEqual(CamLinkShmHeader.data_size.offset, 0x28)
        self.assertEqual(CamLinkShmHeader.flags.offset, 0x2C)
        self.assertEqual(CamLinkShmHeader.reserved.offset, 0x30)

    def test_shm_writer_write_and_clear(self) -> None:
        frame = bytes([10, 20, 30, 255]) * (4 * 4)
        with ShmWriter(shm_name=SHM_NAME_TEST, event_name=EVENT_NAME_TEST) as writer:
            seq = writer.write_frame(frame, 4, 4, pixel_format=PIXFMT_BGRA32)
            self.assertGreaterEqual(seq, 1)
            hdr = CamLinkShmHeader.from_address(writer._view_addr)  # type: ignore[arg-type]
            self.assertEqual(hdr.magic, SHM_MAGIC)
            self.assertEqual(hdr.version, SHM_VERSION)
            self.assertEqual(hdr.width, 4)
            self.assertEqual(hdr.height, 4)
            self.assertEqual(hdr.data_size, len(frame))
            self.assertTrue(hdr.flags & FLAG_ACTIVE_STREAM)
            written = (ctypes.c_uint8 * len(frame)).from_address(
                writer._view_addr + SHM_HEADER_BYTES  # type: ignore[operator]
            )
            self.assertEqual(bytes(written), frame)

    def test_audio_router_level_gate_and_settings_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings_file = Path(tmp) / "audio_settings.json"
            router = AudioOutputRouter(settings_path=settings_file)
            router.gain = 1.5
            router.noise_gate = 0.5
            router.muted = True

            # Re-load from persisted settings
            router2 = AudioOutputRouter(settings_path=settings_file)
            self.assertAlmostEqual(router2.gain, 1.5, places=2)
            self.assertAlmostEqual(router2.noise_gate, 0.5, places=2)
            self.assertTrue(router2.muted)

            # Quiet signal (amp=100) should be gated out when noise_gate=0.5 (gate_rms=0.075)
            quiet_pcm = struct.pack("<960h", *([100] * 960))
            router2.push_pcm16(quiet_pcm)
            self.assertEqual(router2.level, 0.0)
            self.assertTrue(router2.is_receiving)

            # Loud signal (amp=12000) should pass the noise gate
            loud_pcm = struct.pack("<960h", *([12000] * 960))
            router2.push_pcm16(loud_pcm)
            self.assertGreater(router2.level, 0.5)
            router2.close()


if __name__ == "__main__":
    unittest.main()
