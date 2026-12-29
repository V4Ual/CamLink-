"""PC audio output / virtual-cable router for CamLink PCM microphone frames."""

from __future__ import annotations

from array import array
from collections import deque
import ctypes
import json
import math
import os
from pathlib import Path
import platform
import re
import subprocess
import threading
import time
from typing import List, Tuple
import urllib.request
import zipfile

try:
    import numpy as np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]

try:
    import sounddevice as sd  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    sd = None

INPUT_SAMPLE_RATE = 48000


def default_settings_path() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "CamLink"
    return base / "audio_settings.json"


def install_vbcable_driver() -> tuple[bool, str]:
    """Downloads the official VB-Cable zip and launches its UAC setup executable."""
    work_dir = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "CamLink" / "vbcable"
    work_dir.mkdir(parents=True, exist_ok=True)
    zip_path = work_dir / "VBCABLE_Driver_Pack.zip"
    extract_dir = work_dir / "extracted"

    download_url = "https://download.vb-audio.com/Download_CABLE/VBCABLE_Driver_Pack46.zip"
    try:
        req = urllib.request.Request(
            "https://vb-audio.com/Cable/",
            headers={"User-Agent": "CamLink/0.1"},
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
        m = re.search(r'https?://[^\s"\'<>]*VBCABLE_Driver_Pack\d+\.zip', html, re.IGNORECASE)
        if m:
            download_url = m.group(0)
        else:
            rel = re.search(r'([^\s"\'<>]*VBCABLE_Driver_Pack\d+\.zip)', html, re.IGNORECASE)
            if rel:
                path_part = rel.group(1).lstrip("/")
                if path_part.lower().startswith("download_cable/"):
                    download_url = f"https://download.vb-audio.com/{path_part}"
                else:
                    download_url = f"https://download.vb-audio.com/Download_CABLE/{path_part}"
    except Exception:
        pass

    try:
        req = urllib.request.Request(download_url, headers={"User-Agent": "CamLink/0.1"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            zip_path.write_bytes(resp.read())
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(extract_dir)
    except Exception as exc:
        return False, f"Could not download VB-Cable automatically ({exc})."

    is_64 = platform.machine().endswith("64") or "64" in os.environ.get("PROCESSOR_ARCHITECTURE", "")
    exe_name = "VBCABLE_Setup_x64.exe" if is_64 else "VBCABLE_Setup.exe"
    matches = list(extract_dir.rglob(exe_name))
    if not matches:
        matches = list(extract_dir.rglob("VBCABLE_Setup*.exe"))
    if not matches:
        return False, "Downloaded VB-Cable archive did not contain VBCABLE_Setup_x64.exe."

    setup_exe = matches[0]
    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", str(setup_exe), None, str(setup_exe.parent), 1)
    if rc <= 32:
        return False, f"Failed to launch VB-Cable setup (code {rc})."
    return True, "VB-Cable installer launched. Click 'Install Driver', then click Refresh (or reboot if prompted)."


class AudioOutputRouter:
    """Plays incoming 16-bit signed PCM mono 48kHz audio to a Windows audio device."""

    def __init__(self, settings_path: Path | None = None) -> None:
        self._settings_path = settings_path or default_settings_path()
        self._buf_lock = threading.Lock()
        self._chunks: deque[bytes] = deque()
        self._pending_head = bytearray()
        self._max_queued_bytes = INPUT_SAMPLE_RATE * 4  # ~500ms stereo 16-bit
        self._queued_bytes = 0

        self._muted = False
        self._gain = 1.0
        self._noise_gate = 0.0  # 0.0..1.0 normalized threshold (mapped from 0..100% slider)
        self._level = 0.0
        self._packets_rx = 0
        self._last_rx_ts = 0.0
        self._last_retry_open_ts = 0.0

        self._device_index: int | None = None
        self._device_name: str = "Disabled"
        self._user_picked_device: bool = False
        self._prompted_vbcable: bool = False
        self._out_sample_rate: int = INPUT_SAMPLE_RATE
        self._out_channels: int = 2
        self._stream = None
        self._stream_lock = threading.Lock()
        self._last_open_error: str = ""

        saved = self._load_settings()
        if "gain" in saved:
            try:
                self._gain = max(0.0, min(3.0, float(saved["gain"])))
            except (TypeError, ValueError):
                pass
        if "noise_gate" in saved:
            try:
                self._noise_gate = max(0.0, min(1.0, float(saved["noise_gate"])))
            except (TypeError, ValueError):
                pass
        self._user_picked_device = bool(saved.get("user_picked_device", False))
        self._prompted_vbcable = bool(saved.get("prompted_vbcable", False))

        if sd is not None:
            pref = saved.get("device_name") if self._user_picked_device else None
            self._auto_select_device(preferred_name=pref)
            if self._user_picked_device and "muted" in saved and isinstance(saved["muted"], bool):
                self._muted = saved["muted"]
                if self._muted:
                    with self._stream_lock:
                        self._close_stream()

    @property
    def available(self) -> bool:
        return sd is not None

    @property
    def muted(self) -> bool:
        return self._muted

    @muted.setter
    def muted(self, value: bool) -> None:
        self._muted = bool(value)
        if self._muted:
            with self._buf_lock:
                self._chunks.clear()
                self._pending_head.clear()
                self._queued_bytes = 0
        self.save_settings()

    @property
    def gain(self) -> float:
        return self._gain

    @gain.setter
    def gain(self, value: float) -> None:
        self._gain = max(0.0, min(3.0, float(value)))
        self.save_settings()

    @property
    def noise_gate(self) -> float:
        return self._noise_gate

    @noise_gate.setter
    def noise_gate(self, value: float) -> None:
        self._noise_gate = max(0.0, min(1.0, float(value)))
        self.save_settings()

    @property
    def level(self) -> float:
        if time.monotonic() - self._last_rx_ts > 1.5:
            return 0.0
        return self._level

    @property
    def is_receiving(self) -> bool:
        return self._packets_rx > 0 and (time.monotonic() - self._last_rx_ts) < 2.0

    @property
    def packets_rx(self) -> int:
        return self._packets_rx

    @property
    def out_sample_rate(self) -> int:
        return self._out_sample_rate

    @property
    def device_name(self) -> str:
        return self._device_name

    @property
    def last_error(self) -> str:
        return self._last_open_error

    def _load_settings(self) -> dict:
        try:
            if self._settings_path.exists():
                data = json.loads(self._settings_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
        return {}

    @property
    def prompted_vbcable(self) -> bool:
        return self._prompted_vbcable

    @prompted_vbcable.setter
    def prompted_vbcable(self, value: bool) -> None:
        self._prompted_vbcable = bool(value)
        self.save_settings()

    def save_settings(self) -> None:
        try:
            self._settings_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "device_name": self._device_name,
                "user_picked_device": self._user_picked_device,
                "prompted_vbcable": self._prompted_vbcable,
                "gain": round(self._gain, 3),
                "noise_gate": round(self._noise_gate, 3),
                "muted": self._muted,
            }
            self._settings_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except Exception:
            pass

    @staticmethod
    def _is_voicemeeter_running() -> bool:
        try:
            res = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq voicemeeter*"],
                capture_output=True,
                text=True,
                timeout=2,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                check=False,
            )
            return "voicemeeter" in res.stdout.lower()
        except Exception:
            return False

    @property
    def has_virtual_cable(self) -> bool:
        vm_active = self._is_voicemeeter_running()
        for _, name in self.list_output_devices():
            low = name.lower()
            if "cable input" in low or "virtual audio cable" in low:
                return True
            if vm_active and "voicemeeter input" in low:
                return True
        return False

    def virtual_cable_status(self) -> tuple[bool, str]:
        devices = self.list_output_devices()
        has_vbcable = any(
            "cable input" in name.lower() or "virtual audio cable" in name.lower()
            for _, name in devices
        )
        has_vm_dev = any("voicemeeter input" in name.lower() for _, name in devices)
        vm_active = self._is_voicemeeter_running()

        if has_vbcable:
            return True, (
                "Virtual Mic Ready: VB-Cable detected. Select 'CABLE Output' as Microphone in Chrome, Zoom, OBS, or Discord."
            )
        if has_vm_dev and vm_active:
            return True, (
                "Virtual Mic Ready: Voicemeeter is running. Select 'Voicemeeter Out B1' as Microphone in Chrome, Zoom, or OBS."
            )
        if has_vm_dev:
            return False, (
                "Virtual Mic Status: Found Voicemeeter devices, but Voicemeeter is not running.\n"
                "Start Voicemeeter or install VB-Cable so apps see your phone as a Microphone."
            )
        return False, (
            "Virtual Mic Status: No virtual audio cable installed (streaming to PC speakers only when unmuted).\n"
            "Install free VB-Cable so Chrome, Zoom, Teams & OBS see your phone as a Microphone."
        )

    @staticmethod
    def list_output_devices() -> List[Tuple[int, str]]:
        """Lists output devices, preferring DirectSound / MME / WASAPI over WDM-KS."""
        if sd is None:
            return []
        devices: List[Tuple[int, str]] = []
        try:
            hostapis = sd.query_hostapis()
            all_devs = sd.query_devices()
            for idx, dev in enumerate(all_devs):
                if dev.get("max_output_channels", 0) <= 0:
                    continue
                host_idx = dev.get("hostapi", 0)
                host_name = str(hostapis[host_idx].get("name", "")) if host_idx < len(hostapis) else ""
                if "wdm-ks" in host_name.lower():
                    continue
                label = f"{dev.get('name', f'Device {idx}')} ({host_name})" if host_name else str(dev.get("name", f"Device {idx}"))
                devices.append((idx, label))
        except Exception:
            pass
        return devices

    def _auto_select_device(self, preferred_name: str | None = None) -> None:
        devices = self.list_output_devices()
        # Rank WASAPI/DirectSound ahead of MME for lowest latency
        ranked = sorted(
            devices,
            key=lambda item: (
                0 if "wasapi" in item[1].lower() else (1 if "directsound" in item[1].lower() else 2),
                item[0],
            ),
        )

        if preferred_name:
            if preferred_name == "Disabled":
                self._device_index = None
                self._device_name = "Disabled"
                self._muted = True
                return
            pref_low = preferred_name.lower()
            pref_base = pref_low.split(" (")[0]
            vm_active = self._is_voicemeeter_running()
            for idx, name in ranked:
                low = name.lower()
                if "voicemeeter" in low and not vm_active:
                    continue
                if low == pref_low or low.startswith(pref_base):
                    if self.select_device(idx, name, save=False):
                        self._muted = False
                        return

        # Prefer dedicated passive loopback drivers (VB-Cable: "CABLE Input")
        for idx, name in ranked:
            low = name.lower()
            if "cable input" in low or "virtual audio cable" in low:
                if self.select_device(idx, name, save=False):
                    self._muted = False
                    return

        if self._is_voicemeeter_running():
            for idx, name in ranked:
                if "voicemeeter input" in name.lower():
                    if self.select_device(idx, name, save=False):
                        self._muted = False
                        return

        # No virtual cable yet -> pick a working WASAPI/DirectSound speaker lazily (avoid broken MME/Voicemeeter)
        try:
            default_out = sd.default.device[1]
        except Exception:
            default_out = None

        speaker_candidates = [
            item
            for item in ranked
            if "voicemeeter" not in item[1].lower()
        ]
        non_mme = [item for item in speaker_candidates if "mme" not in item[1].lower()]
        mme_list = [item for item in speaker_candidates if "mme" in item[1].lower()]
        candidates = non_mme + mme_list

        if default_out is not None and int(default_out) in dict(devices):
            def_name = dict(devices)[int(default_out)]
            base_name = def_name.split(" (")[0].lower()
            matching = [item for item in non_mme if item[1].lower().startswith(base_name)]
            if matching:
                self._device_index, self._device_name = matching[0]
            elif non_mme:
                self._device_index, self._device_name = non_mme[0]
            else:
                self._device_index = int(default_out)
                self._device_name = def_name
        elif candidates:
            self._device_index, self._device_name = candidates[0]
        self._muted = True

    def refresh_devices(self) -> None:
        pref = self._device_name if self._user_picked_device else None
        self._auto_select_device(preferred_name=pref)

    def select_device(self, device_index: int | None, name: str = "", save: bool = True) -> bool:
        with self._stream_lock:
            self._close_stream()
            self._device_index = device_index
            self._device_name = name or (f"Device #{device_index}" if device_index is not None else "Disabled")
            ok = True
            if device_index is not None and sd is not None:
                ok = self._open_stream(device_index)
        if ok and save:
            self._user_picked_device = True
            self.save_settings()
        return ok

    def _audio_callback(self, outdata: bytearray, frames: int, time_info: object, status: object) -> None:
        needed = frames * self._out_channels * 2
        out = memoryview(outdata)
        filled = 0

        with self._buf_lock:
            while filled < needed:
                if self._pending_head:
                    take = min(needed - filled, len(self._pending_head))
                    out[filled : filled + take] = self._pending_head[:take]
                    del self._pending_head[:take]
                    self._queued_bytes -= take
                    filled += take
                elif self._chunks:
                    self._pending_head.extend(self._chunks.popleft())
                else:
                    break

        if filled < needed:
            out[filled:needed] = b"\x00" * (needed - filled)

    def _open_stream(self, device_index: int) -> bool:
        if sd is None:
            return False
        self._last_open_error = ""
        try:
            dev_info = sd.query_devices(device_index)
            default_sr = int(round(float(dev_info.get("default_samplerate", INPUT_SAMPLE_RATE))))
            max_ch = int(dev_info.get("max_output_channels", 2))
        except Exception:
            default_sr = INPUT_SAMPLE_RATE
            max_ch = 2

        sr_candidates = []
        for sr in (INPUT_SAMPLE_RATE, default_sr, 44100):
            if sr > 0 and sr not in sr_candidates:
                sr_candidates.append(sr)

        ch_candidates = [2, 1] if max_ch >= 2 else [1]

        last_err = None
        for ch in ch_candidates:
            for sr in sr_candidates:
                try:
                    stream = sd.RawOutputStream(
                        samplerate=sr,
                        channels=ch,
                        dtype="int16",
                        device=device_index,
                        blocksize=0,
                        callback=self._audio_callback,
                    )
                    stream.start()
                    self._stream = stream
                    self._out_sample_rate = sr
                    self._out_channels = ch
                    return True
                except Exception as exc:
                    last_err = exc

        self._last_open_error = str(last_err or "Failed to open output stream")
        print(f"[Audio] Could not open device {device_index}: {self._last_open_error}", flush=True)
        self._stream = None
        return False

    def _close_stream(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        with self._buf_lock:
            self._chunks.clear()
            self._pending_head.clear()
            self._queued_bytes = 0

    def start(self) -> None:
        if sd is None or self._muted:
            return
        if self._device_index is not None and self._stream is None:
            with self._stream_lock:
                if self._open_stream(self._device_index):
                    return
                # Try any working WASAPI / DirectSound speaker device
                devices = [
                    d for d in self.list_output_devices()
                    if d[0] != self._device_index and "voicemeeter" not in d[1].lower()
                ]
                devices.sort(
                    key=lambda item: (
                        0 if "wasapi" in item[1].lower() else (1 if "directsound" in item[1].lower() else 2),
                        item[0],
                    )
                )
                for idx, name in devices:
                    if self._open_stream(idx):
                        self._device_index, self._device_name = idx, name
                        return

    def push_pcm16(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes:
            return
        now = time.monotonic()
        self._packets_rx += 1
        self._last_rx_ts = now

        if not self._muted and sd is not None and self._stream is None and self._device_index is not None:
            if now - self._last_retry_open_ts >= 2.0:
                self._last_retry_open_ts = now
                self.start()

        gate_rms = self._noise_gate * 0.15

        if np is not None:
            samples = np.frombuffer(pcm_bytes, dtype=np.int16)
            if samples.size > 0:
                rms = float(np.sqrt(np.mean(samples.astype(np.float32) ** 2))) / 32768.0
                gated = self._noise_gate > 0.0 and rms < gate_rms
                self._level = 0.0 if gated else min(1.0, rms * 4.0)
            else:
                gated = False
            if self._muted or sd is None or self._stream is None or samples.size == 0:
                return

            if gated:
                out_len = samples.size
                if self._out_sample_rate != INPUT_SAMPLE_RATE:
                    out_len = max(1, int(round(samples.size * self._out_sample_rate / INPUT_SAMPLE_RATE)))
                out_bytes = b"\x00" * (out_len * self._out_channels * 2)
            else:
                f_samples = samples.astype(np.float32) * self._gain
                if self._out_sample_rate != INPUT_SAMPLE_RATE:
                    new_len = max(1, int(round(samples.size * self._out_sample_rate / INPUT_SAMPLE_RATE)))
                    x_old = np.linspace(0.0, 1.0, samples.size, endpoint=False)
                    x_new = np.linspace(0.0, 1.0, new_len, endpoint=False)
                    f_samples = np.interp(x_new, x_old, f_samples)

                clipped = np.clip(f_samples, -32768.0, 32767.0).astype(np.int16)
                if self._out_channels == 2:
                    clipped = np.repeat(clipped[:, None], 2, axis=1)
                out_bytes = clipped.tobytes()
        else:
            samples_arr = array("h")
            samples_arr.frombytes(pcm_bytes[: len(pcm_bytes) - (len(pcm_bytes) % 2)])
            gated = False
            if samples_arr:
                step = max(1, len(samples_arr) // 64)
                acc = sum(s * s for s in samples_arr[::step])
                rms = math.sqrt(acc / max(1, len(samples_arr[::step]))) / 32768.0
                gated = self._noise_gate > 0.0 and rms < gate_rms
                self._level = 0.0 if gated else min(1.0, rms * 4.0)
            if self._muted or sd is None or self._stream is None or not samples_arr:
                return
            if gated:
                out_bytes = b"\x00" * (len(samples_arr) * self._out_channels * 2)
            else:
                if self._gain != 1.0:
                    for i in range(len(samples_arr)):
                        v = int(samples_arr[i] * self._gain)
                        samples_arr[i] = max(-32768, min(32767, v))
                if self._out_channels == 2:
                    stereo = array("h")
                    for s in samples_arr:
                        stereo.append(s)
                        stereo.append(s)
                    out_bytes = stereo.tobytes()
                else:
                    out_bytes = samples_arr.tobytes()

        with self._buf_lock:
            while self._queued_bytes > self._max_queued_bytes and self._chunks:
                dropped = self._chunks.popleft()
                self._queued_bytes -= len(dropped)
            self._chunks.append(out_bytes)
            self._queued_bytes += len(out_bytes)

    def close(self) -> None:
        with self._stream_lock:
            self._close_stream()
