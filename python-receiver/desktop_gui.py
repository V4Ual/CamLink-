"""iVCam-style Windows Desktop GUI for CamLink with multi-phone live grid & virtual cam routing."""

from __future__ import annotations

import ctypes
from dataclasses import dataclass, field
from datetime import datetime
import json
import math
import os
from pathlib import Path
import shutil
import socket
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
import uuid
import webbrowser
import winreg

try:
    import numpy as np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]

try:
    from PIL import Image, ImageDraw, ImageTk
except ImportError:  # pragma: no cover
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageTk = None  # type: ignore[assignment]

try:
    import pystray  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    pystray = None

from audio_output import AudioOutputRouter, install_vbcable_driver
from camlink_protocol import (
    DEFAULT_PORT,
    DISCOVERY_PORT,
    PROTOCOL_VERSION,
    MsgType,
    encode_json_packet,
    read_packet,
)
from camlink_shm import (
    FLAG_ACTIVE_STREAM,
    FLAG_FLIP_V,
    FLAG_MIRROR_H,
    PIXFMT_BGRA32,
    ShmWriter,
)
from decoder import FrameDecoder, av
from discovery import AdbAutoBridge, DiscoveryService, get_local_ipv4s
from receiver import generate_test_frame_bgra

MAX_SLOTS = 4
VCAM_CLSID = r"CLSID\{8E6D19A4-7C3B-4A9E-9F12-5B7C8D9E0101}"


def find_vcam_dll() -> Path | None:
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "camlink_vcam.dll")
    candidates.append(Path(sys.executable).resolve().parent / "camlink_vcam.dll")
    candidates.append(
        Path(__file__).resolve().parent.parent / "virtual-cam" / "build" / "camlink_vcam.dll"
    )
    for c in candidates:
        if c.exists():
            return c
    return None


def find_app_asset(filename: str) -> Path | None:
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / filename)
    candidates.append(Path(sys.executable).resolve().parent / filename)
    candidates.append(Path(__file__).resolve().parent.parent / "assets" / filename)
    for c in candidates:
        if c.exists():
            return c
    return None


def is_vcam_registered() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, VCAM_CLSID):
            return True
    except OSError:
        return False


def install_or_uninstall_vcam(unregister: bool = False) -> tuple[bool, str]:
    """Copies camlink_vcam.dll to a permanent AppData path and runs regsvr32 with UAC."""
    src_dll = find_vcam_dll()
    local_dir = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "CamLink"
    perm_dll = local_dir / "camlink_vcam.dll"

    if not unregister:
        if src_dll is None:
            return False, "camlink_vcam.dll was not found."
        local_dir.mkdir(parents=True, exist_ok=True)
        if src_dll.resolve() != perm_dll.resolve():
            shutil.copy2(src_dll, perm_dll)
        target = perm_dll
        args = f'/s "{target}"'
    else:
        target = perm_dll if perm_dll.exists() else (src_dll or perm_dll)
        if not target.exists():
            return False, "camlink_vcam.dll is not present."
        args = f'/s /u "{target}"'

    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", "regsvr32.exe", args, None, 1)
    if rc <= 32:
        return False, f"Failed to launch regsvr32 (code {rc})."
    return True, (
        "Requested Virtual Camera removal." if unregister else f"Registered Virtual Camera from {target}"
    )


@dataclass
class PhoneSlot:
    slot_id: int
    conn: socket.socket
    addr: tuple[str, int]
    device_name: str
    send_lock: threading.Lock = field(default_factory=threading.Lock)
    seq: int = 0
    width: int = 1280
    height: int = 720
    fps: float = 0.0
    mirror: bool = False
    flip_v: bool = False
    rotation_deg: int = 0
    torch: bool = False
    audio_enabled: bool = True
    mic_muted: bool = False
    phone_gain: float = 1.0
    audio_source: str = "auto"
    noise_suppression: bool = True
    echo_cancellation: bool = True
    auto_gain: bool = False
    latest_bgra: bytes | None = None
    photo: ImageTk.PhotoImage | None = None


def transform_bgra(
    bgra: bytes,
    w: int,
    h: int,
    rotation_deg: int,
    mirror_h: bool,
    flip_v: bool,
) -> tuple[int, int, bytes]:
    """Applies rotation (0/90/180/270) and optional H/V flips to a BGRA32 buffer."""
    if rotation_deg == 0 and not mirror_h and not flip_v:
        return w, h, bgra

    if np is not None:
        arr = np.frombuffer(bgra, dtype=np.uint8).reshape((h, w, 4))
        if rotation_deg == 90:
            arr = np.rot90(arr, k=3)
        elif rotation_deg == 180:
            arr = np.rot90(arr, k=2)
        elif rotation_deg == 270:
            arr = np.rot90(arr, k=1)
        if mirror_h:
            arr = arr[:, ::-1, :]
        if flip_v:
            arr = arr[::-1, :, :]
        nh, nw, _ = arr.shape
        return nw, nh, np.ascontiguousarray(arr).tobytes()

    if Image is not None:
        img = Image.frombytes("RGBA", (w, h), bgra, "raw", "BGRA")
        if rotation_deg == 90:
            img = img.transpose(Image.Transpose.ROTATE_270)
        elif rotation_deg == 180:
            img = img.transpose(Image.Transpose.ROTATE_180)
        elif rotation_deg == 270:
            img = img.transpose(Image.Transpose.ROTATE_90)
        if mirror_h:
            img = img.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        if flip_v:
            img = img.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
        nw, nh = img.size
        return nw, nh, img.tobytes("raw", "BGRA")

    return w, h, bgra


class ToolTip:
    """Lightweight hover tooltip for icon-only Tkinter buttons."""

    def __init__(self, widget: tk.Widget, text: str) -> None:
        self.widget = widget
        self.text = text
        self.tip: tk.Toplevel | None = None
        widget.bind("<Enter>", self._show, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _show(self, _: tk.Event) -> None:
        if self.tip is not None or not self.text:
            return
        x = self.widget.winfo_rootx() + self.widget.winfo_width() // 2
        y = self.widget.winfo_rooty() - 28
        tip = tk.Toplevel(self.widget)
        tip.wm_overrideredirect(True)
        tip.wm_geometry(f"+{x}+{max(0, y)}")
        lbl = tk.Label(
            tip,
            text=self.text,
            bg="#1E293B",
            fg="#F8FAFC",
            padx=8,
            pady=3,
            font=("Segoe UI", 8),
        )
        lbl.pack()
        self.tip = tip

    def _hide(self, _: object = None) -> None:
        if self.tip is not None:
            self.tip.destroy()
            self.tip = None


def _render_icon(kind: str, color: str = "#334155") -> ImageTk.PhotoImage | None:
    """Draws crisp 20x20 anti-aliased toolbar icons using Pillow (2x supersampled)."""
    if Image is None or ImageDraw is None or ImageTk is None:
        return None
    s = 40
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    w = 3

    if kind == "switch_cam":
        d.rounded_rectangle([6, 12, 34, 32], radius=5, outline=color, width=w)
        d.polygon([(14, 12), (17, 7), (23, 7), (26, 12)], outline=color, width=w)
        d.arc([13, 15, 27, 29], start=20, end=170, fill=color, width=w)
        d.arc([13, 15, 27, 29], start=200, end=350, fill=color, width=w)
    elif kind == "torch":
        d.polygon([(22, 4), (10, 22), (19, 22), (16, 36), (30, 18), (21, 18)], fill=color)
    elif kind == "photo":
        d.rounded_rectangle([5, 11, 35, 33], radius=5, outline=color, width=w)
        d.polygon([(13, 11), (16, 6), (24, 6), (27, 11)], fill=color)
        d.ellipse([14, 16, 26, 28], outline=color, width=w)
    elif kind in ("rec_off", "rec_on"):
        d.ellipse([6, 6, 34, 34], outline=color, width=w)
        if kind == "rec_on":
            d.rounded_rectangle([14, 14, 26, 26], radius=2, fill="#EF4444")
        else:
            d.ellipse([13, 13, 27, 27], fill="#EF4444")
    elif kind == "rotate":
        d.arc([8, 8, 32, 32], start=35, end=325, fill=color, width=w)
        d.polygon([(31, 16), (35, 8), (25, 10)], fill=color)
    elif kind == "flip_v":
        d.line([(6, 20), (34, 20)], fill=color, width=2)
        d.polygon([(20, 5), (10, 16), (30, 16)], fill=color)
        d.polygon([(20, 35), (10, 24), (30, 24)], outline=color, width=w)
    elif kind == "mirror_h":
        d.line([(20, 6), (20, 34)], fill=color, width=2)
        d.polygon([(5, 20), (16, 10), (16, 30)], fill=color)
        d.polygon([(35, 20), (24, 10), (24, 30)], outline=color, width=w)
    elif kind in ("mic_on", "mic_off"):
        d.rounded_rectangle([14, 5, 26, 23], radius=6, outline=color, width=w)
        d.arc([10, 13, 30, 29], start=0, end=180, fill=color, width=w)
        d.line([(20, 29), (20, 35)], fill=color, width=w)
        d.line([(13, 35), (27, 35)], fill=color, width=w)
        if kind == "mic_off":
            d.line([(7, 33), (33, 7)], fill="#EF4444", width=4)
    elif kind == "voice":
        d.polygon([(7, 15), (14, 15), (22, 8), (22, 32), (14, 25), (7, 25)], fill=color)
        d.arc([23, 13, 31, 27], start=300, end=60, fill=color, width=w)
        d.arc([25, 8, 36, 32], start=300, end=60, fill=color, width=w)
    elif kind == "grid":
        d.rounded_rectangle([7, 7, 18, 18], radius=2, outline=color, width=w)
        d.rounded_rectangle([22, 7, 33, 18], radius=2, outline=color, width=w)
        d.rounded_rectangle([7, 22, 18, 33], radius=2, outline=color, width=w)
        d.rounded_rectangle([22, 22, 33, 33], radius=2, outline=color, width=w)
    elif kind == "test":
        d.rounded_rectangle([6, 8, 34, 28], radius=4, outline=color, width=w)
        d.polygon([(17, 13), (17, 23), (26, 18)], fill=color)
        d.line([(13, 33), (27, 33)], fill=color, width=w)
    elif kind == "info":
        d.ellipse([6, 6, 34, 34], outline=color, width=w)
        d.ellipse([18, 11, 22, 15], fill=color)
        d.line([(20, 18), (20, 28)], fill=color, width=3)

    small = img.resize((20, 20), Image.Resampling.LANCZOS)
    return ImageTk.PhotoImage(small)


class CamLinkDesktopApp:
    def __init__(self, root: tk.Tk, port: int = DEFAULT_PORT) -> None:
        self.root = root
        self.port = port
        self.root.title("CamLink — Multi-Cam Receiver")
        self.root.geometry("1040x660")
        self.root.minsize(760, 500)
        self.root.configure(bg="#FFFFFF")
        self._app_icon_photo: ImageTk.PhotoImage | None = None
        self._apply_window_icon()

        self.shm = ShmWriter()
        self.audio = AudioOutputRouter()
        self.discovery = DiscoveryService(tcp_port=self.port)
        self.adb_bridge = AdbAutoBridge(port=self.port)

        self._stop = threading.Event()
        self._slots_lock = threading.Lock()
        self._slots: dict[int, PhoneSlot] = {}
        self._next_slot_id = 1
        self._active_vcam_slot_id: int | None = None
        self._audio_slot_id: int | None = None  # None = follow active VCam slot
        self._grid_mode = True  # Grid when >= 2 phones; click tile or toggle Focus

        self._test_mode = False
        self._test_bgra: bytes | None = None
        self._test_photo: ImageTk.PhotoImage | None = None
        self._last_error = ""
        self._toast_text = ""
        self._toast_until = 0.0
        self._pulse_phase = 0.0
        self._tile_rects: list[tuple[int, int, int, int, int]] = []
        self._captures_dir = Path(__file__).resolve().parent.parent / "captures"
        self._icons: dict[str, ImageTk.PhotoImage | None] = {}
        self._tray_icon = None
        self._hidden_to_tray = False

        self._rec_lock = threading.Lock()
        self._recording = False
        self._rec_container = None
        self._rec_video_stream = None
        self._rec_audio_stream = None
        self._rec_path: Path | None = None
        self._rec_start_ts = 0.0
        self._rec_last_v_pts = -1
        self._rec_audio_pts = 0

        self._build_ui()
        self._start_services()
        self._start_tray()
        self.root.protocol("WM_DELETE_WINDOW", self._on_window_close)
        self.root.after(600, self._check_vcam_driver_once)
        self.root.after(1200, self._check_vmic_driver_once)
        self._ui_tick()

    def _build_ui(self) -> None:
        self.canvas = tk.Canvas(
            self.root, bg="#FFFFFF", highlightthickness=0, bd=0
        )
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self.canvas.bind("<Button-1>", self._on_canvas_click)

        tk.Frame(self.root, height=1, bg="#E5E7EB").pack(fill=tk.X)

        bar = tk.Frame(self.root, height=44, bg="#F8FAFC")
        bar.pack(fill=tk.X)
        bar.pack_propagate(False)

        self.status_dot = tk.Label(
            bar, text="●", fg="#94A3B8", bg="#F8FAFC", font=("Segoe UI", 11)
        )
        self.status_dot.pack(side=tk.LEFT, padx=(14, 4))

        self.status_label = tk.Label(
            bar,
            text="Not connected",
            fg="#334155",
            bg="#F8FAFC",
            font=("Segoe UI", 9),
        )
        self.status_label.pack(side=tk.LEFT)

        btn_style = {
            "bg": "#F8FAFC",
            "activebackground": "#E2E8F0",
            "fg": "#334155",
            "bd": 0,
            "padx": 8,
            "pady": 6,
            "cursor": "hand2",
        }

        def add_icon_btn(
            icon_key: str,
            fallback: str,
            tooltip: str,
            command: object,
            color: str = "#334155",
            padx_right: int = 2,
        ) -> tk.Button:
            ico = _render_icon(icon_key, color)
            self._icons[icon_key] = ico
            if ico is not None:
                btn = tk.Button(bar, image=ico, command=command, **btn_style)
            else:
                btn = tk.Button(bar, text=fallback, command=command, font=("Segoe UI", 11), **btn_style)
            btn.pack(side=tk.RIGHT, padx=(2, padx_right))
            ToolTip(btn, tooltip)
            return btn

        self._icons["mic_on"] = _render_icon("mic_on", "#16A34A")
        self._icons["mic_off"] = _render_icon("mic_off", "#64748B")
        self._icons["rec_off"] = _render_icon("rec_off", "#334155")
        self._icons["rec_on"] = _render_icon("rec_on", "#EF4444")
        self._icons["test_on"] = _render_icon("test", "#0284C7")
        self._icons["test_off"] = _render_icon("test", "#334155")

        add_icon_btn("info", "?", "Connection Info & Driver Setup", self._show_info, padx_right=10)
        self.btn_test = add_icon_btn("test", "▶", "Test Pattern Cam", self._toggle_test_pattern)
        self.btn_layout = add_icon_btn("grid", "⊞", "Toggle Grid / Focus View", self._toggle_layout)
        add_icon_btn("voice", "🔊", "Voice / Microphone Routing", self._open_voice_dialog)

        mic_key = "mic_off" if self.audio.muted else "mic_on"
        mic_ico = self._icons.get(mic_key)
        if mic_ico is not None:
            self.btn_mic = tk.Button(bar, image=mic_ico, command=self._toggle_mic_mute, **btn_style)
        else:
            self.btn_mic = tk.Button(
                bar,
                text="🔇" if self.audio.muted else "🎤",
                command=self._toggle_mic_mute,
                font=("Segoe UI", 11),
                **btn_style,
            )
        self.btn_mic.pack(side=tk.RIGHT, padx=2)
        ToolTip(self.btn_mic, "Mute / Unmute Microphone")

        self.btn_rec = add_icon_btn("rec_off", "⏺", "Record Video + Phone Mic (.mp4)", self._toggle_recording)
        add_icon_btn("photo", "📷", "Take Photo (save to captures/)", self._take_photo)
        add_icon_btn("mirror_h", "⇆", "Mirror Horizontally", self._toggle_mirror)
        add_icon_btn("flip_v", "⇅", "Flip Vertically", self._toggle_flip_v)
        add_icon_btn("rotate", "↻", "Rotate 90°", self._rotate_90)
        add_icon_btn("torch", "⚡", "Toggle Phone Torch", self._toggle_torch)
        add_icon_btn("switch_cam", "⇄", "Switch Front / Back Camera", self._switch_camera)

    def _start_services(self) -> None:
        self.audio.start()
        self.discovery.start()
        self.adb_bridge.start()
        threading.Thread(target=self._tcp_accept_loop, daemon=True).start()
        threading.Thread(target=self._test_pattern_loop, daemon=True).start()

    def _tcp_accept_loop(self) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("0.0.0.0", self.port))
        srv.listen(8)
        srv.settimeout(1.0)
        try:
            while not self._stop.is_set():
                try:
                    conn, addr = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                threading.Thread(
                    target=self._handle_client,
                    args=(conn, addr),
                    daemon=True,
                ).start()
        finally:
            srv.close()

    def _register_slot(self, conn: socket.socket, addr: tuple[str, int], device_name: str) -> PhoneSlot | None:
        with self._slots_lock:
            if len(self._slots) >= MAX_SLOTS:
                return None
            slot_id = self._next_slot_id
            self._next_slot_id += 1
            slot = PhoneSlot(slot_id=slot_id, conn=conn, addr=addr, device_name=device_name)
            self._slots[slot_id] = slot
            if self._active_vcam_slot_id is None or self._active_vcam_slot_id not in self._slots:
                self._active_vcam_slot_id = slot_id
            self._test_mode = False
            return slot

    def _unregister_slot(self, slot_id: int) -> None:
        with self._slots_lock:
            self._slots.pop(slot_id, None)
            if self._active_vcam_slot_id == slot_id:
                self._active_vcam_slot_id = next(iter(self._slots.keys()), None)
            if self._audio_slot_id == slot_id:
                self._audio_slot_id = None
            no_slots = len(self._slots) == 0
        if no_slots and not self._test_mode:
            self.shm.clear_active()

    def _handle_client(self, conn: socket.socket, addr: tuple[str, int]) -> None:
        decoder = FrameDecoder()
        slot: PhoneSlot | None = None
        stream_w, stream_h = 1280, 720
        frames = 0
        t0 = time.monotonic()

        try:
            while not self._stop.is_set():
                hdr, payload = read_packet(conn)
                if hdr.msg_type == MsgType.HELLO:
                    hello = json.loads(payload.decode("utf-8"))
                    dev_name = hello.get("device_name") or addr[0]
                    if slot is None:
                        slot = self._register_slot(conn, addr, dev_name)
                        if slot is None:
                            rej = {
                                "protocol_version": PROTOCOL_VERSION,
                                "accepted": False,
                                "session_id": "",
                                "reason": f"Max {MAX_SLOTS} phones already connected",
                                "width": 1280,
                                "height": 720,
                                "fps": 30,
                                "bitrate_kbps": 8000,
                            }
                            conn.sendall(encode_json_packet(MsgType.WELCOME, 1, 0, rej))
                            break
                    self._last_error = ""
                    welcome = {
                        "protocol_version": PROTOCOL_VERSION,
                        "accepted": True,
                        "session_id": str(uuid.uuid4())[:8],
                        "width": 1280,
                        "height": 720,
                        "fps": 30,
                        "bitrate_kbps": 8000,
                        "preferred_codec": "h264" if av is not None else "jpeg",
                    }
                    with slot.send_lock:
                        slot.seq += 1
                        conn.sendall(
                            encode_json_packet(MsgType.WELCOME, slot.seq, 0, welcome)
                        )
                elif hdr.msg_type == MsgType.VIDEO_FRAME:
                    if slot is None:
                        slot = self._register_slot(conn, addr, addr[0])
                        if slot is None:
                            break
                    decoded = decoder.decode(payload, stream_w, stream_h)
                    if decoded is None:
                        continue
                    w, h, bgra = decoded
                    stream_w, stream_h = w, h

                    with self._slots_lock:
                        rot = slot.rotation_deg
                        mir = slot.mirror
                        fv = slot.flip_v
                        is_active_vcam = (self._active_vcam_slot_id == slot.slot_id)

                    tw, th, t_bgra = transform_bgra(bgra, w, h, rot, mir, fv)

                    with self._slots_lock:
                        slot.width = tw
                        slot.height = th
                        slot.latest_bgra = t_bgra

                    if is_active_vcam:
                        self.shm.write_frame(
                            t_bgra,
                            tw,
                            th,
                            pixel_format=PIXFMT_BGRA32,
                            flags=FLAG_ACTIVE_STREAM,
                            timestamp_us=hdr.pts_us or None,
                        )
                        self._record_video_frame(t_bgra, tw, th)

                    frames += 1
                    now = time.monotonic()
                    if now - t0 >= 1.0:
                        slot.fps = frames / (now - t0)
                        frames = 0
                        t0 = now
                elif hdr.msg_type == MsgType.AUDIO_FRAME:
                    if slot is not None:
                        with self._slots_lock:
                            target_audio_id = self._audio_slot_id if self._audio_slot_id is not None else self._active_vcam_slot_id
                            is_active_audio = (target_audio_id == slot.slot_id)
                        if is_active_audio:
                            self.audio.push_pcm16(payload)
                            self._record_audio_chunk(payload)
                elif hdr.msg_type == MsgType.TELEMETRY:
                    try:
                        msg = json.loads(payload.decode("utf-8"))
                        if isinstance(msg, dict):
                            ev = msg.get("event")
                            if ev == "take_photo":
                                self.root.after(0, self._take_photo)
                            elif ev == "rotate_90" and slot is not None:
                                with self._slots_lock:
                                    slot.rotation_deg = (slot.rotation_deg + 90) % 360
                            elif ev == "flip_v" and slot is not None:
                                with self._slots_lock:
                                    slot.flip_v = not slot.flip_v
                            elif ev == "audio_state" and slot is not None:
                                with self._slots_lock:
                                    if "enabled" in msg:
                                        slot.audio_enabled = bool(msg["enabled"])
                                    if "muted" in msg:
                                        slot.mic_muted = bool(msg["muted"])
                                    if "gain" in msg:
                                        try:
                                            slot.phone_gain = float(msg["gain"])
                                        except (TypeError, ValueError):
                                            pass
                                    if isinstance(msg.get("source"), str):
                                        slot.audio_source = msg["source"]
                                    if "noise_suppression" in msg:
                                        slot.noise_suppression = bool(msg["noise_suppression"])
                                    if "echo_cancellation" in msg:
                                        slot.echo_cancellation = bool(msg["echo_cancellation"])
                                    if "auto_gain" in msg:
                                        slot.auto_gain = bool(msg["auto_gain"])
                            elif slot is not None:
                                with self._slots_lock:
                                    if "audio_enabled" in msg:
                                        slot.audio_enabled = bool(msg["audio_enabled"])
                                    if "mic_muted" in msg:
                                        slot.mic_muted = bool(msg["mic_muted"])
                    except Exception:
                        pass
        except (EOFError, ConnectionResetError, OSError):
            pass
        except Exception as exc:
            self._last_error = str(exc)
            print(f"[DesktopGUI] Stream error ({addr[0]}): {exc}", flush=True)
        finally:
            if slot is not None:
                self._unregister_slot(slot.slot_id)
            try:
                conn.close()
            except OSError:
                pass

    def _test_pattern_loop(self) -> None:
        idx = 0
        while not self._stop.is_set():
            with self._slots_lock:
                has_clients = len(self._slots) > 0
            if self._test_mode and not has_clients:
                w, h = 1280, 720
                bgra = generate_test_frame_bgra(w, h, idx)
                self.shm.write_frame(bgra, w, h, pixel_format=PIXFMT_BGRA32)
                self._test_bgra = bgra
                idx += 1
                time.sleep(1.0 / 30.0)
            else:
                time.sleep(0.1)

    def _get_active_slot(self) -> PhoneSlot | None:
        with self._slots_lock:
            if self._active_vcam_slot_id is not None:
                return self._slots.get(self._active_vcam_slot_id)
            return None

    def _get_audio_slot(self) -> PhoneSlot | None:
        with self._slots_lock:
            sid = self._audio_slot_id if self._audio_slot_id is not None else self._active_vcam_slot_id
            if sid is not None:
                return self._slots.get(sid)
            return None

    def _send_control_to_slot(self, slot: PhoneSlot | None, cmd: object) -> None:
        if slot is None:
            return
        with slot.send_lock:
            slot.seq += 1
            pkt = encode_json_packet(
                MsgType.CONTROL_CMD,
                slot.seq,
                int(time.monotonic() * 1_000_000),
                cmd,
            )
            try:
                slot.conn.sendall(pkt)
            except OSError:
                pass

    def _send_control_to_active(self, cmd: object) -> None:
        self._send_control_to_slot(self._get_active_slot(), cmd)

    def _on_canvas_click(self, event: tk.Event) -> None:
        for x0, y0, x1, y1, slot_id in self._tile_rects:
            if x0 <= event.x <= x1 and y0 <= event.y <= y1:
                with self._slots_lock:
                    if slot_id in self._slots:
                        self._active_vcam_slot_id = slot_id
                break

    def _toggle_layout(self) -> None:
        self._grid_mode = not self._grid_mode

    def _switch_camera(self) -> None:
        self._send_control_to_active("switch_camera")

    def _toggle_torch(self) -> None:
        slot = self._get_active_slot()
        if slot is None:
            return
        slot.torch = not slot.torch
        self._send_control_to_active({"set_torch": slot.torch})

    def _toggle_mirror(self) -> None:
        slot = self._get_active_slot()
        if slot is None:
            return
        slot.mirror = not slot.mirror
        self._set_toast(f"Mirror H: {'On' if slot.mirror else 'Off'}", 1.8)

    def _toggle_flip_v(self) -> None:
        slot = self._get_active_slot()
        if slot is None:
            return
        slot.flip_v = not slot.flip_v
        self._set_toast(f"Flip V: {'On' if slot.flip_v else 'Off'}", 1.8)

    def _rotate_90(self) -> None:
        slot = self._get_active_slot()
        if slot is None:
            return
        slot.rotation_deg = (slot.rotation_deg + 90) % 360
        self._set_toast(f"Rotation: {slot.rotation_deg}°", 1.8)

    def _set_toast(self, msg: str, seconds: float = 3.0) -> None:
        self._toast_text = msg
        self._toast_until = time.monotonic() + seconds

    def _take_photo(self) -> None:
        bgra: bytes | None = None
        w, h = 1280, 720

        slot = self._get_active_slot()
        if slot is not None and slot.latest_bgra is not None:
            bgra = slot.latest_bgra
            w, h = slot.width, slot.height
        elif self._test_mode and self._test_bgra is not None:
            bgra = self._test_bgra

        if bgra is None or Image is None:
            self._set_toast("No active camera frame to capture")
            return

        self._captures_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:19]
        out_path = self._captures_dir / f"camlink_{stamp}.png"
        img = Image.frombytes("RGBA", (w, h), bgra, "raw", "BGRA")
        img.convert("RGB").save(out_path)
        self._set_toast(f"Saved photo: captures/{out_path.name}")

    def _toggle_recording(self) -> None:
        if self._recording:
            self._stop_recording()
            return
        if av is None:
            self._set_toast("Install PyAV ('av') to record MP4 video + mic", 3.5)
            return
        slot = self._get_active_slot()
        if slot is None:
            self._set_toast("Connect a phone before starting recording", 3.0)
            return

        self._captures_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_path = self._captures_dir / f"camlink_rec_{stamp}.mp4"
        with self._rec_lock:
            try:
                container = av.open(str(out_path), mode="w")
                v_stream = container.add_stream("libx264", rate=30)
                v_stream.width = slot.width
                v_stream.height = slot.height
                v_stream.pix_fmt = "yuv420p"
                a_stream = container.add_stream("aac", rate=48000)
                a_stream.layout = "mono"
                self._rec_container = container
                self._rec_video_stream = v_stream
                self._rec_audio_stream = a_stream
                self._rec_path = out_path
                self._rec_start_ts = time.monotonic()
                self._rec_last_v_pts = -1
                self._rec_audio_pts = 0
                self._recording = True
                ico = self._icons.get("rec_on")
                if ico is not None:
                    self.btn_rec.configure(image=ico)
                self._set_toast(f"Recording Video + Mic: captures/{out_path.name}", 2.5)
            except Exception as exc:
                self._recording = False
                self._set_toast(f"Record failed: {exc}", 3.5)

    def _stop_recording(self) -> None:
        saved: Path | None = None
        with self._rec_lock:
            if not self._recording:
                return
            self._recording = False
            container = self._rec_container
            v_stream = self._rec_video_stream
            a_stream = self._rec_audio_stream
            saved = self._rec_path
            self._rec_container = None
            self._rec_video_stream = None
            self._rec_audio_stream = None
            self._rec_path = None
            if container is not None:
                try:
                    if v_stream is not None:
                        for pkt in v_stream.encode(None):
                            container.mux(pkt)
                    if a_stream is not None:
                        for pkt in a_stream.encode(None):
                            container.mux(pkt)
                    container.close()
                except Exception:
                    pass
        ico = self._icons.get("rec_off")
        if ico is not None:
            self.btn_rec.configure(image=ico)
        if saved is not None:
            self._set_toast(f"Saved recording: captures/{saved.name}", 3.5)

    def _record_video_frame(self, bgra: bytes, w: int, h: int) -> None:
        with self._rec_lock:
            if not self._recording or self._rec_container is None or self._rec_video_stream is None:
                return
            try:
                if (w, h) != (self._rec_video_stream.width, self._rec_video_stream.height):
                    if Image is not None:
                        im = Image.frombytes("RGBA", (w, h), bgra, "raw", "BGRA").resize(
                            (self._rec_video_stream.width, self._rec_video_stream.height),
                            Image.Resampling.BILINEAR,
                        )
                        bgra = im.tobytes("raw", "BGRA")
                if np is not None:
                    arr = np.frombuffer(bgra, dtype=np.uint8).reshape(
                        (self._rec_video_stream.height, self._rec_video_stream.width, 4)
                    )
                    frame = av.VideoFrame.from_ndarray(arr, format="bgra")
                else:
                    return
                pts = int((time.monotonic() - self._rec_start_ts) * 30)
                if pts <= self._rec_last_v_pts:
                    pts = self._rec_last_v_pts + 1
                self._rec_last_v_pts = pts
                frame.pts = pts
                for pkt in self._rec_video_stream.encode(frame):
                    self._rec_container.mux(pkt)
            except Exception:
                pass

    def _record_audio_chunk(self, pcm16: bytes) -> None:
        if not pcm16 or np is None:
            return
        with self._rec_lock:
            if not self._recording or self._rec_container is None or self._rec_audio_stream is None:
                return
            try:
                samples = np.frombuffer(pcm16, dtype=np.int16).reshape(1, -1)
                frame = av.AudioFrame.from_ndarray(samples, format="s16", layout="mono")
                frame.sample_rate = 48000
                frame.pts = self._rec_audio_pts
                self._rec_audio_pts += samples.shape[1]
                for pkt in self._rec_audio_stream.encode(frame):
                    self._rec_container.mux(pkt)
            except Exception:
                pass

    def _sync_mic_button(self) -> None:
        ico = self._icons.get("mic_off" if self.audio.muted else "mic_on")
        if ico is not None:
            self.btn_mic.configure(image=ico)
        else:
            self.btn_mic.configure(
                text="🔇" if self.audio.muted else "🎤",
                fg="#94A3B8" if self.audio.muted else "#16A34A",
            )

    def _toggle_mic_mute(self) -> None:
        self.audio.muted = not self.audio.muted
        if not self.audio.muted:
            self.audio.start()
        self._sync_mic_button()
        self._set_toast(
            "PC Audio Output Muted (MP4 recording still captures mic)"
            if self.audio.muted
            else f"Phone Mic Active → {self.audio.device_name[:28]}",
            2.4,
        )

    def _open_voice_dialog(self) -> None:
        win = tk.Toplevel(self.root)
        win.title("Voice / Audio Manager")
        win.geometry("540x610")
        win.resizable(False, False)
        win.transient(self.root)

        if not self.audio.available:
            tk.Label(
                win,
                text="Audio routing requires 'sounddevice'.\nRun: py -m pip install sounddevice",
                font=("Segoe UI", 10),
                pady=20,
            ).pack()
            return

        rx_lbl = tk.Label(win, text="", font=("Segoe UI", 9, "bold"))
        rx_lbl.pack(anchor=tk.W, padx=16, pady=(12, 4))

        _, v_cable_txt = self.audio.virtual_cable_status()
        tk.Label(
            win,
            text=v_cable_txt,
            justify=tk.LEFT,
            wraplength=500,
            font=("Segoe UI", 8),
            fg="#334155",
        ).pack(anchor=tk.W, padx=16, pady=(0, 8))

        # Live Input Level (VU Meter)
        vu_row = tk.Frame(win)
        vu_row.pack(fill=tk.X, padx=16, pady=(0, 8))
        tk.Label(vu_row, text="Mic Level:", font=("Segoe UI", 8, "bold"), fg="#475569").pack(side=tk.LEFT)
        vu_canvas = tk.Canvas(vu_row, height=12, bg="#E2E8F0", highlightthickness=0)
        vu_canvas.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 8))
        vu_pct_lbl = tk.Label(vu_row, text="0%", width=6, anchor=tk.E, font=("Segoe UI", 8), fg="#475569")
        vu_pct_lbl.pack(side=tk.RIGHT)

        # Multi-phone audio source selector
        with self._slots_lock:
            slots_snapshot = list(self._slots.values())
        slot_options = ["Follow Active Virtual Cam"] + [
            f"#{s.slot_id} {s.device_name}" for s in slots_snapshot
        ]
        slot_var = tk.StringVar(value=slot_options[0])
        if self._audio_slot_id is not None:
            for s in slots_snapshot:
                if s.slot_id == self._audio_slot_id:
                    slot_var.set(f"#{s.slot_id} {s.device_name}")
                    break

        src_phone_row = tk.Frame(win)
        src_phone_row.pack(fill=tk.X, padx=16, pady=(2, 6))
        tk.Label(src_phone_row, text="Phone Audio Input:", font=("Segoe UI", 9, "bold")).pack(side=tk.LEFT)
        phone_combo = ttk.Combobox(src_phone_row, textvariable=slot_var, values=slot_options, state="readonly", width=36)
        phone_combo.pack(side=tk.RIGHT)

        def on_phone_source_change(_: object = None) -> None:
            val = slot_var.get()
            with self._slots_lock:
                if val.startswith("#"):
                    try:
                        self._audio_slot_id = int(val.split(" ", 1)[0][1:])
                    except ValueError:
                        self._audio_slot_id = None
                else:
                    self._audio_slot_id = None

        phone_combo.bind("<<ComboboxSelected>>", on_phone_source_change)

        devices = self.audio.list_output_devices()
        names = [f"[{idx}] {name}" for idx, name in devices]

        selected_var = tk.StringVar()
        for idx, name in devices:
            if name == self.audio.device_name:
                selected_var.set(f"[{idx}] {name}")
                break
        if not selected_var.get() and names:
            selected_var.set(names[0])

        tk.Label(win, text="PC Output Device:", font=("Segoe UI", 9, "bold")).pack(anchor=tk.W, padx=16)
        combo = ttk.Combobox(win, textvariable=selected_var, values=names, state="readonly", width=66)
        combo.pack(padx=16, pady=(2, 6))

        pc_mute_var = tk.BooleanVar(value=self.audio.muted)

        def on_pc_mute() -> None:
            self.audio.muted = pc_mute_var.get()
            if not self.audio.muted:
                self.audio.start()
            self._sync_mic_button()

        tk.Checkbutton(
            win,
            text="Mute PC Audio Output (MP4 recording still captures phone mic)",
            variable=pc_mute_var,
            command=on_pc_mute,
            font=("Segoe UI", 9),
        ).pack(anchor=tk.W, padx=14)

        gain_var = tk.DoubleVar(value=round(self.audio.gain * 100))
        gain_label = tk.Label(win, text=f"PC Output Gain: {int(gain_var.get())}%", font=("Segoe UI", 9))
        gain_label.pack(anchor=tk.W, padx=16, pady=(4, 0))

        def on_gain(val: str) -> None:
            pct = float(val)
            self.audio.gain = pct / 100.0
            gain_label.configure(text=f"PC Output Gain: {int(pct)}%")

        tk.Scale(win, from_=0, to=250, orient=tk.HORIZONTAL, variable=gain_var, command=on_gain, length=500).pack(
            padx=16
        )

        gate_var = tk.DoubleVar(value=round(self.audio.noise_gate * 100))
        gate_label = tk.Label(win, text=f"PC Noise Gate: {int(gate_var.get())}%", font=("Segoe UI", 9))
        gate_label.pack(anchor=tk.W, padx=16, pady=(2, 0))

        def on_gate(val: str) -> None:
            pct = float(val)
            self.audio.noise_gate = pct / 100.0
            gate_label.configure(text=f"PC Noise Gate: {int(pct)}%")

        tk.Scale(win, from_=0, to=100, orient=tk.HORIZONTAL, variable=gate_var, command=on_gate, length=500).pack(
            padx=16
        )

        # Remote Phone Audio Controls
        phone_box = tk.LabelFrame(win, text="Phone Microphone Controls (Remote Sync)", padx=10, pady=6)
        phone_box.pack(fill=tk.X, padx=16, pady=(6, 4))

        audio_slot = self._get_audio_slot()
        ph_enabled_var = tk.BooleanVar(value=audio_slot.audio_enabled if audio_slot else True)
        ph_muted_var = tk.BooleanVar(value=audio_slot.mic_muted if audio_slot else False)
        ph_ns_var = tk.BooleanVar(value=audio_slot.noise_suppression if audio_slot else True)
        ph_aec_var = tk.BooleanVar(value=audio_slot.echo_cancellation if audio_slot else True)
        ph_gain_var = tk.DoubleVar(value=round((audio_slot.phone_gain if audio_slot else 1.0) * 100))
        src_labels = {
            "auto": "Default Mic",
            "voice_communication": "Clear Voice (Call)",
            "camcorder": "Camcorder Mic",
            "unprocessed": "Raw / Unprocessed",
        }
        rev_src_labels = {v: k for k, v in src_labels.items()}
        ph_src_var = tk.StringVar(value=src_labels.get(audio_slot.audio_source if audio_slot else "auto", "Default Mic"))

        def push_phone_audio_cfg(_: object = None) -> None:
            target = self._get_audio_slot()
            if target is None:
                return
            src_key = rev_src_labels.get(ph_src_var.get(), "auto")
            gain_val = round(ph_gain_var.get() / 100.0, 2)
            with self._slots_lock:
                target.audio_enabled = ph_enabled_var.get()
                target.mic_muted = ph_muted_var.get()
                target.noise_suppression = ph_ns_var.get()
                target.echo_cancellation = ph_aec_var.get()
                target.phone_gain = gain_val
                target.audio_source = src_key
            self._send_control_to_slot(
                target,
                {
                    "set_audio_config": {
                        "enabled": ph_enabled_var.get(),
                        "muted": ph_muted_var.get(),
                        "gain": gain_val,
                        "source": src_key,
                        "noise_suppression": ph_ns_var.get(),
                        "echo_cancellation": ph_aec_var.get(),
                    }
                },
            )

        r1 = tk.Frame(phone_box)
        r1.pack(fill=tk.X)
        tk.Checkbutton(r1, text="Enable Phone Mic", variable=ph_enabled_var, command=push_phone_audio_cfg).pack(side=tk.LEFT)
        tk.Checkbutton(r1, text="Mute Phone Mic", variable=ph_muted_var, command=push_phone_audio_cfg).pack(side=tk.LEFT, padx=(10, 0))
        ttk.Combobox(
            r1,
            textvariable=ph_src_var,
            values=list(src_labels.values()),
            state="readonly",
            width=20,
        ).pack(side=tk.RIGHT)
        r1.winfo_children()[-1].bind("<<ComboboxSelected>>", push_phone_audio_cfg)

        r2 = tk.Frame(phone_box)
        r2.pack(fill=tk.X, pady=(2, 0))
        tk.Checkbutton(r2, text="Noise Suppression", variable=ph_ns_var, command=push_phone_audio_cfg).pack(side=tk.LEFT)
        tk.Checkbutton(r2, text="Echo Cancellation", variable=ph_aec_var, command=push_phone_audio_cfg).pack(side=tk.LEFT, padx=(10, 0))

        r3 = tk.Frame(phone_box)
        r3.pack(fill=tk.X, pady=(2, 0))
        ph_gain_lbl = tk.Label(r3, text=f"Phone Mic Gain: {int(ph_gain_var.get())}%", font=("Segoe UI", 8))
        ph_gain_lbl.pack(side=tk.LEFT)

        def on_ph_gain(val: str) -> None:
            ph_gain_lbl.configure(text=f"Phone Mic Gain: {int(float(val))}%")
            push_phone_audio_cfg()

        tk.Scale(
            r3, from_=0, to=250, orient=tk.HORIZONTAL, showvalue=False,
            variable=ph_gain_var, command=on_ph_gain, length=330
        ).pack(side=tk.RIGHT)

        if audio_slot is None:
            for w_child in (*r1.winfo_children(), *r2.winfo_children(), *r3.winfo_children()):
                try:
                    w_child.configure(state=tk.DISABLED)
                except Exception:
                    pass

        err_lbl = tk.Label(win, text=self.audio.last_error, fg="#DC2626", font=("Segoe UI", 8))
        err_lbl.pack(anchor=tk.W, padx=16, pady=(2, 0))

        btn_row = tk.Frame(win)
        btn_row.pack(pady=8)

        def apply_device() -> None:
            chosen = selected_var.get()
            if chosen.startswith("[") and "]" in chosen:
                idx_str, rest = chosen[1:].split("]", 1)
                ok = self.audio.select_device(int(idx_str), rest.strip())
                if not ok:
                    err_lbl.configure(text=self.audio.last_error)
                    return
                if self.audio.muted:
                    self.audio.muted = False
                    self.audio.start()
                    self._sync_mic_button()
            win.destroy()

        tk.Button(
            btn_row,
            text="Use Selected Device & Unmute",
            command=apply_device,
            bg="#0284C7",
            fg="#FFFFFF",
            bd=0,
            padx=12,
            pady=7,
        ).pack(side=tk.LEFT, padx=5)

        if not self.audio.has_virtual_cable:
            def install_vbcable() -> None:
                install_btn.configure(state=tk.DISABLED, text="Downloading VB-Cable...")

                def worker() -> None:
                    ok, msg = install_vbcable_driver()

                    def done() -> None:
                        if win.winfo_exists():
                            install_btn.configure(state=tk.NORMAL, text="Install Virtual Mic (VB-Cable)")
                        if ok:
                            self._set_toast(msg, 5.0)
                            if win.winfo_exists():
                                err_lbl.configure(text=msg, fg="#0284C7")
                        else:
                            webbrowser.open("https://vb-audio.com/Cable/")
                            if win.winfo_exists():
                                err_lbl.configure(text=f"{msg} Opened vb-audio.com/Cable/", fg="#DC2626")

                    self.root.after(0, done)

                threading.Thread(target=worker, daemon=True).start()

            install_btn = tk.Button(
                btn_row,
                text="Install Virtual Mic (VB-Cable)",
                command=install_vbcable,
                bg="#16A34A",
                fg="#FFFFFF",
                bd=0,
                padx=10,
                pady=7,
            )
            install_btn.pack(side=tk.LEFT, padx=5)

        def refresh_list() -> None:
            self.audio.refresh_devices()
            win.destroy()
            self._open_voice_dialog()

        tk.Button(
            btn_row,
            text="Refresh",
            command=refresh_list,
            bg="#E2E8F0",
            fg="#334155",
            bd=0,
            padx=10,
            pady=7,
        ).pack(side=tk.LEFT, padx=5)

        def tick_voice_ui() -> None:
            if not win.winfo_exists():
                return
            cur_slot = self._get_audio_slot()
            if cur_slot is not None and not cur_slot.audio_enabled:
                rx_lbl.configure(text=f"Phone Mic ({cur_slot.device_name}): Disabled on phone", fg="#64748B")
            elif cur_slot is not None and cur_slot.mic_muted:
                rx_lbl.configure(text=f"Phone Mic ({cur_slot.device_name}): Muted on phone", fg="#DC2626")
            elif self.audio.is_receiving:
                rx_lbl.configure(
                    text=f"Phone Mic Signal: Receiving 48 kHz audio ({self.audio.out_sample_rate} Hz out) ✓",
                    fg="#16A34A",
                )
            else:
                rx_lbl.configure(
                    text="Phone Mic Signal: Waiting for phone audio (check Mic permission & unmute)",
                    fg="#D97706",
                )

            lvl = max(0.0, min(1.0, self.audio.level))
            cw = max(10, vu_canvas.winfo_width())
            vu_canvas.delete("all")
            fill_w = int(cw * lvl)
            bar_col = "#EF4444" if lvl > 0.85 else ("#F59E0B" if lvl > 0.55 else "#22C55E")
            if fill_w > 0:
                vu_canvas.create_rectangle(0, 0, fill_w, 12, fill=bar_col, outline="")
            vu_pct_lbl.configure(text=f"{int(round(lvl * 100))}%")
            win.after(60, tick_voice_ui)

        tick_voice_ui()

    def _toggle_test_pattern(self) -> None:
        with self._slots_lock:
            if self._slots:
                return
        self._test_mode = not self._test_mode
        if not self._test_mode:
            self.shm.clear_active()
            self._test_bgra = None
            ico = self._icons.get("test_off")
            if ico is not None:
                self.btn_test.configure(image=ico)
            else:
                self.btn_test.configure(text="▶", fg="#334155")
        else:
            ico = self._icons.get("test_on")
            if ico is not None:
                self.btn_test.configure(image=ico)
            else:
                self.btn_test.configure(text="⏹", fg="#0284C7")

    def _check_vcam_driver_once(self) -> None:
        if is_vcam_registered() or find_vcam_dll() is None:
            return
        ans = messagebox.askyesno(
            "Install Virtual Camera",
            "CamLink Virtual Camera driver is not registered on this PC yet.\n\n"
            "Install it now so Zoom, OBS, Chrome, and Teams can see your phone camera?",
        )
        if ans:
            ok, msg = install_or_uninstall_vcam(unregister=False)
            self._set_toast(msg if ok else f"Driver setup failed: {msg}", 4.0)

    def _check_vmic_driver_once(self) -> None:
        if not self.audio.available or self.audio.has_virtual_cable or self.audio.prompted_vbcable:
            return
        self.audio.prompted_vbcable = True
        ans = messagebox.askyesno(
            "Install Virtual Microphone (VB-Cable)",
            "No Virtual Microphone driver (VB-Cable) is installed on this PC.\n\n"
            "Without VB-Cable, Chrome / Google Meet / Zoom will say 'Microphone not found' "
            "even when phone audio works in CamLink.\n\n"
            "Download & launch the free VB-Cable driver installer now?",
        )
        if ans:
            def worker() -> None:
                ok, msg = install_vbcable_driver()
                if ok:
                    self.root.after(0, lambda: self._set_toast(msg, 5.0))
                else:
                    webbrowser.open("https://vb-audio.com/Cable/")
                    self.root.after(0, lambda: self._set_toast(f"{msg} Opened vb-audio.com/Cable/", 5.0))

            threading.Thread(target=worker, daemon=True).start()

    def _show_info(self) -> None:
        ips = get_local_ipv4s()
        ip_text = ", ".join(ips) if ips else "No LAN IPv4 detected"
        usb_text = (
            f"{self.adb_bridge.usb_count} USB device(s) bridged"
            if self.adb_bridge.usb_ready
            else "Waiting for USB phone"
        )
        vcam_status = "Registered" if is_vcam_registered() else "Not registered"
        vmic_status = "Ready (CABLE Output)" if self.audio.has_virtual_cable else "Not installed (required for Chrome/Meet Mic)"

        win = tk.Toplevel(self.root)
        win.title("CamLink Multi-Cam Info")
        win.geometry("500x330")
        win.resizable(False, False)
        win.transient(self.root)

        info_text = (
            f"PC Name: {self.discovery.hostname}\n"
            f"Wi-Fi IP(s): {ip_text}\n"
            f"Stream Port: {self.port} (UDP Discovery: {DISCOVERY_PORT})\n"
            f"USB Bridge: {usb_text}\n"
            f"Virtual Camera Driver: {vcam_status}\n"
            f"Virtual Microphone Driver: {vmic_status}\n"
            f"Max simultaneous phones: {MAX_SLOTS}\n\n"
            f"Tip: Click any phone tile in Grid view to send it to CamLink Virtual Camera."
        )
        tk.Label(win, text=info_text, justify=tk.LEFT, font=("Segoe UI", 9), padx=18, pady=14).pack(
            anchor=tk.W
        )

        btn_row = tk.Frame(win)
        btn_row.pack(pady=8)

        def do_reg(unreg: bool) -> None:
            ok, msg = install_or_uninstall_vcam(unregister=unreg)
            self._set_toast(msg, 4.0)
            if ok:
                win.destroy()
            else:
                messagebox.showerror("Virtual Camera", msg, parent=win)

        tk.Button(
            btn_row,
            text="Install Virtual Cam Driver",
            command=lambda: do_reg(False),
            bg="#0284C7",
            fg="#FFFFFF",
            bd=0,
            padx=12,
            pady=7,
        ).pack(side=tk.LEFT, padx=6)
        tk.Button(
            btn_row,
            text="Voice / Virtual Mic",
            command=lambda: (win.destroy(), self._open_voice_dialog()),
            bg="#E2E8F0",
            fg="#0F172A",
            bd=0,
            padx=12,
            pady=7,
        ).pack(side=tk.LEFT, padx=6)
        tk.Button(
            btn_row,
            text="Uninstall Driver",
            command=lambda: do_reg(True),
            bg="#E2E8F0",
            fg="#334155",
            bd=0,
            padx=12,
            pady=7,
        ).pack(side=tk.LEFT, padx=6)

    def _draw_waiting_screen(self, cw: int, ch: int) -> None:
        self.canvas.delete("all")
        self._tile_rects.clear()
        self._pulse_phase = (self._pulse_phase + 0.08) % (2.0 * math.pi)
        pulse = (math.sin(self._pulse_phase) + 1.0) * 0.5

        px = int(cw * 0.31)
        py = int(ch * 0.45)

        r_outer = int(112 + pulse * 16)
        r_mid = int(76 + pulse * 10)
        r_inner = 34

        self.canvas.create_oval(
            px - r_outer, py - r_outer, px + r_outer, py + r_outer,
            fill="#CFEAF7", outline=""
        )
        self.canvas.create_oval(
            px - r_mid, py - r_mid, px + r_mid, py + r_mid,
            fill="#7CC2E5", outline=""
        )
        self.canvas.create_oval(
            px - r_inner, py - r_inner, px + r_inner, py + r_inner,
            fill="#FFFFFF", outline="#6BAED6", width=2
        )

        self.canvas.create_rectangle(
            px - 11, py - 19, px + 11, py + 19,
            outline="#475569", width=2, fill="#FFFFFF"
        )
        self.canvas.create_rectangle(
            px - 8, py - 13, px + 8, py + 12,
            outline="#64748B", width=1
        )
        self.canvas.create_line(px - 5, py - 4, px + 2, py - 11, fill="#94A3B8", width=1)
        self.canvas.create_line(px - 4, py + 3, px + 5, py - 6, fill="#94A3B8", width=1)
        self.canvas.create_oval(px - 2, py + 14, px + 2, py + 17, fill="#64748B", outline="")

        lx = int(cw * 0.68)
        ly = int(ch * 0.44)
        self.canvas.create_polygon(
            lx - 54, ly - 58,
            lx + 52, ly - 80,
            lx + 58, ly - 6,
            lx - 48, ly + 16,
            fill="#FFFFFF", outline="#64748B", width=2
        )
        self.canvas.create_polygon(
            lx - 48, ly - 52,
            lx + 46, ly - 72,
            lx + 51, ly - 10,
            lx - 43, ly + 10,
            fill="#F8FAFC", outline="#94A3B8", width=1
        )
        self.canvas.create_polygon(
            lx - 48, ly + 16,
            lx + 58, ly - 6,
            lx + 96, ly + 22,
            lx - 10, ly + 48,
            fill="#FFFFFF", outline="#64748B", width=2
        )
        for i in range(1, 4):
            t = i / 4.0
            self.canvas.create_line(
                (lx - 42) + t * 28, (ly + 18) + t * 18,
                (lx + 52) + t * 28, (ly - 3) + t * 18,
                fill="#CBD5E1", width=1
            )
        self.canvas.create_polygon(
            lx + 24, ly + 25,
            lx + 48, ly + 19,
            lx + 56, ly + 27,
            lx + 32, ly + 33,
            fill="#F1F5F9", outline="#94A3B8", width=1
        )

        self.canvas.create_text(
            cw // 2,
            int(ch * 0.77),
            text="Waiting for CamLink connection...",
            fill="#52525B",
            font=("Segoe UI", 22),
        )

        ips = get_local_ipv4s()
        ip_hint = ips[0] if ips else "127.0.0.1"
        usb_hint = (
            f"USB Ready ({self.adb_bridge.usb_count})"
            if self.adb_bridge.usb_ready
            else "Wi-Fi Discovery Active"
        )
        self.canvas.create_text(
            cw // 2,
            int(ch * 0.85),
            text=f"PC: {self.discovery.hostname}  •  IP: {ip_hint}:{self.port}  •  {usb_hint}  •  Supports up to {MAX_SLOTS} phones",
            fill="#94A3B8",
            font=("Segoe UI", 10),
        )

    def _draw_bgra_into_rect(
        self,
        bgra: bytes,
        w: int,
        h: int,
        x0: int,
        y0: int,
        x1: int,
        y1: int,
    ) -> ImageTk.PhotoImage | None:
        if Image is None or ImageTk is None:
            return None
        box_w = max(1, x1 - x0)
        box_h = max(1, y1 - y0)
        img = Image.frombytes("RGBA", (w, h), bgra, "raw", "BGRA")
        scale = min(box_w / max(1, w), box_h / max(1, h))
        nw = max(1, int(w * scale))
        nh = max(1, int(h * scale))
        resized = img.resize((nw, nh), Image.Resampling.BILINEAR)
        photo = ImageTk.PhotoImage(resized)
        cx = (x0 + x1) // 2
        cy = (y0 + y1) // 2
        self.canvas.create_image(cx, cy, image=photo, anchor=tk.CENTER)
        return photo

    def _draw_slots(self, cw: int, ch: int, slots: list[PhoneSlot], active_id: int | None) -> None:
        self.canvas.delete("all")
        self.canvas.configure(bg="#0F172A")
        self._tile_rects.clear()

        if len(slots) == 1 or not self._grid_mode:
            target = next((s for s in slots if s.slot_id == active_id), slots[0])
            if target.latest_bgra is not None:
                target.photo = self._draw_bgra_into_rect(
                    target.latest_bgra, target.width, target.height, 0, 0, cw, ch
                )
            else:
                self.canvas.create_text(
                    cw // 2, ch // 2,
                    text=f"Connected: {target.device_name}\nWaiting for first video frame...",
                    fill="#CBD5E1", font=("Segoe UI", 14), justify=tk.CENTER
                )
            self._tile_rects.append((0, 0, cw, ch, target.slot_id))
            return

        # Multi-phone Grid (2 phones = 2x1 side-by-side; 3-4 phones = 2x2)
        cols = 2
        rows = 1 if len(slots) <= 2 else 2
        pad = 8
        tile_w = max(100, (cw - pad * (cols + 1)) // cols)
        tile_h = max(100, (ch - pad * (rows + 1)) // rows)

        for idx, slot in enumerate(slots[:4]):
            r = idx // cols
            c = idx % cols
            x0 = pad + c * (tile_w + pad)
            y0 = pad + r * (tile_h + pad)
            x1 = x0 + tile_w
            y1 = y0 + tile_h
            is_vcam = (slot.slot_id == active_id)

            self.canvas.create_rectangle(
                x0, y0, x1, y1,
                fill="#020617",
                outline="#22C55E" if is_vcam else "#334155",
                width=3 if is_vcam else 1,
            )

            if slot.latest_bgra is not None:
                slot.photo = self._draw_bgra_into_rect(
                    slot.latest_bgra, slot.width, slot.height,
                    x0 + 3, y0 + 3, x1 - 3, y1 - 3
                )
            else:
                self.canvas.create_text(
                    (x0 + x1) // 2, (y0 + y1) // 2,
                    text=f"{slot.device_name}\nWaiting for frames...",
                    fill="#94A3B8", font=("Segoe UI", 11), justify=tk.CENTER
                )

            audio_target_id = self._audio_slot_id if self._audio_slot_id is not None else active_id
            is_audio = (slot.slot_id == audio_target_id)
            mic_tag = ""
            if is_audio:
                if not slot.audio_enabled:
                    mic_tag = " [MIC OFF]"
                elif slot.mic_muted:
                    mic_tag = " [MIC MUTED]"
                else:
                    mic_tag = " [MIC]"

            badge = (
                f"#{slot.slot_id} {slot.device_name} • {slot.width}x{slot.height} @ {slot.fps:.1f}fps"
                + ("  [VIRTUAL CAM]" if is_vcam else "  (Click to use)")
                + mic_tag
            )
            self.canvas.create_rectangle(
                x0 + 6, y0 + 6, min(x1 - 6, x0 + 12 + len(badge) * 7), y0 + 30,
                fill="#0F172A", outline=""
            )
            self.canvas.create_text(
                x0 + 12, y0 + 18,
                text=badge,
                anchor=tk.W,
                fill="#4ADE80" if is_vcam else "#E2E8F0",
                font=("Segoe UI", 9, "bold" if is_vcam else "normal"),
            )
            self._tile_rects.append((x0, y0, x1, y1, slot.slot_id))

    def _ui_tick(self) -> None:
        if self._stop.is_set():
            return

        cw = max(200, self.canvas.winfo_width())
        ch = max(200, self.canvas.winfo_height())

        with self._slots_lock:
            slots = list(self._slots.values())
            active_id = self._active_vcam_slot_id

        if not self._hidden_to_tray:
            if slots:
                self._draw_slots(cw, ch, slots, active_id)
            elif self._test_mode and self._test_bgra is not None and Image is not None:
                self.canvas.delete("all")
                self.canvas.configure(bg="#0F172A")
                self._test_photo = self._draw_bgra_into_rect(
                    self._test_bgra, 1280, 720, 0, 0, cw, ch
                )
            else:
                self.canvas.configure(bg="#FFFFFF")
                self._draw_waiting_screen(cw, ch)

        if time.monotonic() < self._toast_until and self._toast_text:
            self.status_dot.configure(fg="#0284C7")
            self.status_label.configure(text=self._toast_text)
        elif slots:
            active_slot = next((s for s in slots if s.slot_id == active_id), slots[0])
            self.status_dot.configure(fg="#22C55E")
            if Image is None:
                self.status_label.configure(
                    text=f"{len(slots)} phone(s) connected (install Pillow for preview)"
                )
            else:
                audio_slot = self._get_audio_slot()
                mic_bars = "▮" * int(round(self.audio.level * 5))
                if audio_slot is not None and not audio_slot.audio_enabled:
                    mic_txt = "Phone Audio Off"
                elif audio_slot is not None and audio_slot.mic_muted:
                    mic_txt = "Phone Muted"
                elif self.audio.muted:
                    mic_txt = "PC Muted"
                else:
                    mic_txt = f"{self.audio.device_name[:18]} {mic_bars}"
                self.status_label.configure(
                    text=(
                        f"{len(slots)} phone(s) • VCam: #{active_slot.slot_id} "
                        f"{active_slot.device_name} ({active_slot.width}x{active_slot.height} @ {active_slot.fps:.1f}fps) • Mic: {mic_txt}"
                    )
                )
        elif self._test_mode:
            self.status_dot.configure(fg="#0284C7")
            self.status_label.configure(text="Test Pattern active (1280x720 @ 30.0 fps)")
        elif self._last_error:
            self.status_dot.configure(fg="#EF4444")
            self.status_label.configure(text=f"Error: {self._last_error}")
        else:
            self.status_dot.configure(fg="#94A3B8")
            usb_str = f" • {self.adb_bridge.usb_count} USB phone(s) ready" if self.adb_bridge.usb_ready else ""
            self.status_label.configure(text=f"Not connected{usb_str}")

        self.root.after(33, self._ui_tick)

    def _apply_window_icon(self) -> None:
        ico_path = find_app_asset("camlink.ico")
        if ico_path is not None:
            try:
                self.root.iconbitmap(default=str(ico_path))
            except Exception:
                pass
        png_path = find_app_asset("camlink_icon.png")
        if png_path is not None and Image is not None and ImageTk is not None:
            try:
                img = Image.open(png_path).resize((64, 64), Image.Resampling.LANCZOS)
                self._app_icon_photo = ImageTk.PhotoImage(img)
                self.root.iconphoto(True, self._app_icon_photo)
            except Exception:
                pass

    def _render_tray_image(self) -> "Image.Image":
        png_path = find_app_asset("camlink_icon.png")
        if png_path is not None:
            try:
                return Image.open(png_path).convert("RGBA").resize((64, 64), Image.Resampling.LANCZOS)
            except Exception:
                pass
        img = Image.new("RGBA", (64, 64), (15, 23, 42, 255))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle([8, 16, 56, 48], radius=8, outline="#38BDF8", width=4)
        d.ellipse([22, 22, 42, 42], outline="#38BDF8", width=4)
        d.ellipse([29, 29, 35, 35], fill="#22C55E")
        return img

    def _start_tray(self) -> None:
        if pystray is None or Image is None or ImageDraw is None:
            return
        menu = pystray.Menu(
            pystray.MenuItem("Open CamLink", lambda *_: self.root.after(0, self._restore_from_tray), default=True),
            pystray.MenuItem("Take Photo", lambda *_: self.root.after(0, self._take_photo)),
            pystray.MenuItem("Mute / Unmute Mic", lambda *_: self.root.after(0, self._toggle_mic_mute)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Exit CamLink", lambda *_: self.root.after(0, self._on_close)),
        )
        self._tray_icon = pystray.Icon("CamLink", self._render_tray_image(), "CamLink Virtual Camera", menu)
        threading.Thread(target=self._tray_icon.run, daemon=True, name="CamLinkTray").start()

    def _restore_from_tray(self) -> None:
        self._hidden_to_tray = False
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def _on_window_close(self) -> None:
        if self._tray_icon is not None:
            self._hidden_to_tray = True
            self.root.withdraw()
            return
        self._on_close()

    def _on_close(self) -> None:
        self._stop.set()
        self._stop_recording()
        if self._tray_icon is not None:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
            self._tray_icon = None
        self.audio.close()
        self.discovery.stop()
        self.adb_bridge.stop()
        with self._slots_lock:
            conns = [s.conn for s in self._slots.values()]
            self._slots.clear()
        for c in conns:
            try:
                c.close()
            except OSError:
                pass
        self.shm.close()
        self.root.destroy()


def main(port: int = DEFAULT_PORT) -> None:
    if "--register-vcam" in sys.argv:
        install_or_uninstall_vcam(unregister=False)
        return
    if "--unregister-vcam" in sys.argv:
        install_or_uninstall_vcam(unregister=True)
        return
    root = tk.Tk()
    app = CamLinkDesktopApp(root, port=port)
    if "--minimized" in sys.argv and app._tray_icon is not None:
        app._hidden_to_tray = True
        root.withdraw()
    root.mainloop()


if __name__ == "__main__":
    main()
