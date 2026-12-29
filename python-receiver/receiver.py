"""CamLink Python Receiver & Windows Virtual Camera Bridge."""

from __future__ import annotations

import argparse
import json
import math
import socket
import subprocess
import sys
import threading
import time
import uuid

from audio_output import AudioOutputRouter
from camlink_protocol import (
    DEFAULT_PORT,
    PROTOCOL_VERSION,
    MsgType,
    encode_json_packet,
    read_packet,
)
from camlink_shm import (
    FLAG_ACTIVE_STREAM,
    FLAG_MIRROR_H,
    PIXFMT_BGRA32,
    ShmWriter,
)
from decoder import FrameDecoder, cv2, np
from discovery import AdbAutoBridge, DiscoveryService, get_local_ipv4s


def get_local_ips() -> list[str]:
    ips: list[str] = []
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips


def setup_adb_reverse(port: int) -> bool:
    try:
        res = subprocess.run(
            ["adb", "reverse", f"tcp:{port}", f"tcp:{port}"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if res.returncode == 0:
            print(f"[USB/ADB] Forwarded phone 127.0.0.1:{port} -> PC localhost:{port}")
            return True
        print(f"[USB/ADB] adb reverse skipped: {res.stderr.strip() or res.stdout.strip()}")
    except FileNotFoundError:
        print("[USB/ADB] 'adb' not found on PATH (Wi-Fi still works).")
    except Exception as exc:  # pragma: no cover
        print(f"[USB/ADB] adb reverse error: {exc}")
    return False


def generate_test_frame_bgra(width: int, height: int, frame_idx: int) -> bytes:
    """Generates a smooth animated BGRA32 test pattern (works with or without numpy)."""
    if np is not None:
        x = np.linspace(0, 255, width, dtype=np.uint8)
        y = np.linspace(0, 255, height, dtype=np.uint8)[:, None]
        phase = int((frame_idx * 4) % 255)
        img = np.empty((height, width, 4), dtype=np.uint8)
        img[:, :, 0] = (x + phase) & 0xFF
        img[:, :, 1] = (y + phase // 2) & 0xFF
        img[:, :, 2] = 255 - ((x // 2 + y // 2) & 0xFF)
        img[:, :, 3] = 255

        # Moving bright bar
        bar_x = int((frame_idx * 10) % max(1, width - 80))
        img[height // 2 - 20 : height // 2 + 20, bar_x : bar_x + 80, :3] = 255
        return img.tobytes()

    # Pure Python fallback
    row = bytearray(width * 4)
    shift = (frame_idx * 8) % max(1, width)
    for x in range(width):
        c = ((x + shift) * 255) // max(1, width)
        row[x * 4 + 0] = c & 0xFF
        row[x * 4 + 1] = (255 - c) & 0xFF
        row[x * 4 + 2] = 90
        row[x * 4 + 3] = 255
    return bytes(row) * height


def run_test_pattern(width: int, height: int, fps: int) -> None:
    print(f"[TestPattern] Streaming {width}x{height} @ {fps}fps into CamLink Virtual Camera...")
    print("Open Windows Camera, OBS, Chrome, or Zoom and select 'CamLink Virtual Camera'. Press Ctrl+C to stop.")
    interval = 1.0 / max(1, fps)
    idx = 0
    with ShmWriter() as shm:
        try:
            while True:
                t0 = time.perf_counter()
                bgra = generate_test_frame_bgra(width, height, idx)
                shm.write_frame(bgra, width, height, pixel_format=PIXFMT_BGRA32)
                idx += 1
                elapsed = time.perf_counter() - t0
                if elapsed < interval:
                    time.sleep(interval - elapsed)
        except KeyboardInterrupt:
            print("\n[TestPattern] Stopped.")


class ClientSession:
    def __init__(
        self,
        conn: socket.socket,
        addr: tuple[str, int],
        shm: ShmWriter,
        preview: bool,
        target_w: int,
        target_h: int,
        target_fps: int,
        audio: AudioOutputRouter | None = None,
    ) -> None:
        self.conn = conn
        self.addr = addr
        self.shm = shm
        self.audio = audio
        self.preview = preview
        self.target_w = target_w
        self.target_h = target_h
        self.target_fps = target_fps
        self.decoder = FrameDecoder()
        self.send_lock = threading.Lock()
        self.seq = 0
        self.mirror = False
        self.torch = False
        self.zoom = 1.0
        self.rotation = 0
        self.closed = threading.Event()

    def send_control(self, cmd: object) -> None:
        if self.closed.is_set():
            return
        with self.send_lock:
            self.seq += 1
            pkt = encode_json_packet(
                MsgType.CONTROL_CMD,
                self.seq,
                int(time.monotonic() * 1_000_000),
                cmd,
            )
            try:
                self.conn.sendall(pkt)
            except OSError:
                self.closed.set()

    def run(self) -> None:
        print(f"[Server] Client connected from {self.addr[0]}:{self.addr[1]}")
        stream_w = self.target_w
        stream_h = self.target_h
        frames = 0
        fps_t0 = time.monotonic()

        try:
            while not self.closed.is_set():
                hdr, payload = read_packet(self.conn)
                if hdr.msg_type == MsgType.HELLO:
                    hello = json.loads(payload.decode("utf-8"))
                    print(
                        f"[Handshake] Device: {hello.get('device_name', 'Android')} "
                        f"({hello.get('platform', 'unknown')})"
                    )
                    welcome = {
                        "protocol_version": PROTOCOL_VERSION,
                        "accepted": True,
                        "session_id": str(uuid.uuid4())[:8],
                        "width": self.target_w,
                        "height": self.target_h,
                        "fps": self.target_fps,
                        "bitrate_kbps": 8000,
                    }
                    with self.send_lock:
                        self.seq += 1
                        self.conn.sendall(
                            encode_json_packet(MsgType.WELCOME, self.seq, 0, welcome)
                        )
                elif hdr.msg_type == MsgType.VIDEO_FRAME:
                    decoded = self.decoder.decode(payload, stream_w, stream_h)
                    if decoded is None:
                        continue
                    w, h, bgra = decoded
                    stream_w, stream_h = w, h
                    flags = FLAG_ACTIVE_STREAM | (FLAG_MIRROR_H if self.mirror else 0)
                    self.shm.write_frame(
                        bgra,
                        w,
                        h,
                        pixel_format=PIXFMT_BGRA32,
                        flags=flags,
                        timestamp_us=hdr.pts_us or None,
                    )
                    frames += 1
                    now = time.monotonic()
                    if now - fps_t0 >= 2.0:
                        actual_fps = frames / (now - fps_t0)
                        print(f"[Stream] {w}x{h} @ {actual_fps:.1f} fps", end="\r", flush=True)
                        frames = 0
                        fps_t0 = now

                    if self.preview and cv2 is not None and np is not None:
                        arr = np.frombuffer(bgra, dtype=np.uint8).reshape((h, w, 4))
                        cv2.imshow("CamLink Preview", arr[:, :, :3])
                        if cv2.waitKey(1) & 0xFF == ord("q"):
                            break
                elif hdr.msg_type == MsgType.AUDIO_FRAME:
                    if self.audio is not None:
                        self.audio.push_pcm16(payload)
                elif hdr.msg_type == MsgType.TELEMETRY:
                    tel = json.loads(payload.decode("utf-8"))
                    print(
                        f"\n[Telemetry] battery={tel.get('battery_pct')}% "
                        f"fps={tel.get('actual_fps'):.1f} bitrate={tel.get('bitrate_kbps')}kbps"
                    )
        except (EOFError, ConnectionResetError, OSError):
            pass
        finally:
            self.closed.set()
            self.shm.clear_active()
            try:
                self.conn.close()
            except OSError:
                pass
            if self.preview and cv2 is not None:
                cv2.destroyAllWindows()
            print(f"\n[Server] Client {self.addr[0]}:{self.addr[1]} disconnected.")


def command_loop(
    active_holder: dict[str, ClientSession | None],
    stop_event: threading.Event,
    audio: AudioOutputRouter | None = None,
) -> None:
    print(
        "Commands: [s] switch camera | [t] torch | [m] mirror | [r] rotate 90 | "
        "[a] mute/unmute audio | [+] zoom in | [-] zoom out | [q] quit"
    )
    while not stop_event.is_set():
        try:
            line = sys.stdin.readline()
        except Exception:
            break
        if not line:
            break
        cmd = line.strip().lower()
        sess = active_holder.get("session")
        if cmd == "q":
            stop_event.set()
            if sess:
                sess.closed.set()
            break
        if not sess:
            print("[Control] No phone connected yet.")
            continue
        if cmd == "s":
            sess.send_control("switch_camera")
        elif cmd == "t":
            sess.torch = not sess.torch
            sess.send_control({"set_torch": sess.torch})
        elif cmd == "m":
            sess.mirror = not sess.mirror
            sess.send_control({"set_mirror": sess.mirror})
        elif cmd == "r":
            sess.rotation = (sess.rotation + 90) % 360
            sess.send_control({"set_rotation": sess.rotation})
        elif cmd == "+":
            sess.zoom = min(5.0, round(sess.zoom + 0.25, 2))
            sess.send_control({"set_zoom": sess.zoom})
        elif cmd == "-":
            sess.zoom = max(1.0, round(sess.zoom - 0.25, 2))
            sess.send_control({"set_zoom": sess.zoom})
        elif cmd == "a" and audio is not None:
            audio.muted = not audio.muted
            if not audio.muted:
                audio.start()
            print(f"[Audio] {'Muted' if audio.muted else f'Active -> {audio.device_name}'}")


def run_server(args: argparse.Namespace) -> None:
    if args.usb:
        setup_adb_reverse(args.port)

    discovery = DiscoveryService(tcp_port=args.port)
    discovery.start()
    adb_bridge = AdbAutoBridge(port=args.port)
    adb_bridge.start()

    ips = get_local_ipv4s()
    print(f"CamLink Python Receiver listening on 0.0.0.0:{args.port} (auto-discovery on UDP {19521})")
    if ips:
        print(f"Nearby Android phones will auto-detect PC IP: {', '.join(ips)} (port {args.port})")
    print(f"Or via USB cable (auto adb reverse): 127.0.0.1:{args.port}")

    audio: AudioOutputRouter | None = None
    if not getattr(args, "no_audio", False):
        audio = AudioOutputRouter()
        audio.start()

    stop_event = threading.Event()
    active_holder: dict[str, ClientSession | None] = {"session": None}

    if sys.stdin and sys.stdin.isatty():
        threading.Thread(
            target=command_loop, args=(active_holder, stop_event, audio), daemon=True
        ).start()

    with ShmWriter() as shm:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("0.0.0.0", args.port))
        srv.listen(2)
        srv.settimeout(1.0)
        try:
            while not stop_event.is_set():
                try:
                    conn, addr = srv.accept()
                except socket.timeout:
                    continue
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                session = ClientSession(
                    conn,
                    addr,
                    shm,
                    preview=args.preview,
                    target_w=args.width,
                    target_h=args.height,
                    target_fps=args.fps,
                    audio=audio,
                )
                active_holder["session"] = session
                session.run()
                active_holder["session"] = None
        except KeyboardInterrupt:
            print("\n[Server] Shutting down...")
        finally:
            stop_event.set()
            if audio is not None:
                audio.close()
            discovery.stop()
            adb_bridge.stop()
            srv.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="CamLink Python Receiver & Virtual Camera Bridge")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"TCP listen port (default {DEFAULT_PORT})")
    parser.add_argument("--width", type=int, default=1280, help="Requested stream width")
    parser.add_argument("--height", type=int, default=720, help="Requested stream height")
    parser.add_argument("--fps", type=int, default=30, help="Requested FPS")
    parser.add_argument("--usb", action="store_true", help="Run 'adb reverse' for USB cable streaming")
    parser.add_argument("--preview", action="store_true", help="Show local OpenCV preview window")
    parser.add_argument("--test-pattern", action="store_true", help="Stream animated test pattern to Virtual Cam")
    parser.add_argument("--cli", action="store_true", help="Run headless CLI server instead of the GUI window")
    parser.add_argument("--no-audio", action="store_true", help="Disable PC audio routing in CLI mode")
    args = parser.parse_args()

    if args.test_pattern:
        run_test_pattern(args.width, args.height, args.fps)
    elif args.cli:
        run_server(args)
    else:
        from desktop_gui import main as gui_main

        gui_main(port=args.port)


if __name__ == "__main__":
    main()
