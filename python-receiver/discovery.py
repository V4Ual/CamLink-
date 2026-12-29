"""LAN UDP discovery responder/beacon and USB ADB auto-forwarder for CamLink."""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

from camlink_protocol import DEFAULT_PORT, DISCOVERY_PORT, PROTOCOL_VERSION

DISCOVER_MAGIC = "CAMLINK_DISCOVER"


def get_local_ipv4s() -> list[str]:
    ips: list[str] = []
    # Trick to get primary outbound interface IP even if hostname resolves to 127.0.0.1
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            primary = s.getsockname()[0]
            if primary and not primary.startswith("127."):
                ips.append(primary)
    except OSError:
        pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips


class DiscoveryService:
    """Responds to Android UDP discovery probes and emits periodic LAN beacons."""

    def __init__(self, tcp_port: int = DEFAULT_PORT, discovery_port: int = DISCOVERY_PORT) -> None:
        self.tcp_port = tcp_port
        self.discovery_port = discovery_port
        self.hostname = socket.gethostname() or "Windows-PC"
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    def _build_announce_payload(self, target_ip: str | None = None) -> bytes:
        ips = get_local_ipv4s()
        ip = target_ip or (ips[0] if ips else "127.0.0.1")
        data = {
            "type": "CAMLINK_PC",
            "version": PROTOCOL_VERSION,
            "name": self.hostname,
            "ip": ip,
            "ips": ips,
            "port": self.tcp_port,
        }
        return json.dumps(data, separators=(",", ":")).encode("utf-8")

    def start(self) -> None:
        self._stop.clear()
        t_resp = threading.Thread(target=self._responder_loop, daemon=True, name="DiscoveryResponder")
        t_beacon = threading.Thread(target=self._beacon_loop, daemon=True, name="DiscoveryBeacon")
        t_resp.start()
        t_beacon.start()
        self._threads = [t_resp, t_beacon]

    def stop(self) -> None:
        self._stop.set()

    def _responder_loop(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(1.0)
        try:
            sock.bind(("0.0.0.0", self.discovery_port))
        except OSError:
            sock.close()
            return

        try:
            while not self._stop.is_set():
                try:
                    data, addr = sock.recvfrom(1024)
                except socket.timeout:
                    continue
                except OSError:
                    break
                text = data.decode("utf-8", errors="ignore").strip()
                if text.startswith(DISCOVER_MAGIC):
                    # Pick best local IP matching requester subnet if possible
                    ips = get_local_ipv4s()
                    best_ip = ips[0] if ips else "127.0.0.1"
                    prefix = ".".join(addr[0].split(".")[:3]) + "."
                    for candidate in ips:
                        if candidate.startswith(prefix):
                            best_ip = candidate
                            break
                    try:
                        sock.sendto(self._build_announce_payload(best_ip), addr)
                    except OSError:
                        pass
        finally:
            sock.close()

    def _beacon_loop(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        try:
            while not self._stop.is_set():
                ips = get_local_ipv4s()
                # Broadcast globally and per-subnet (helps Windows multi-NIC setups)
                targets = {("255.255.255.255", self.discovery_port)}
                for ip in ips:
                    parts = ip.split(".")
                    if len(parts) == 4:
                        targets.add((f"{parts[0]}.{parts[1]}.{parts[2]}.255", self.discovery_port))
                payload = self._build_announce_payload()
                for target in targets:
                    try:
                        sock.sendto(payload, target)
                    except OSError:
                        pass
                self._stop.wait(1.5)
        finally:
            sock.close()


class AdbAutoBridge:
    """Periodically ensures `adb reverse` is active for every attached USB phone/emulator."""

    def __init__(self, port: int = DEFAULT_PORT) -> None:
        self.port = port
        self._stop = threading.Event()
        self.usb_ready = False
        self.usb_count = 0
        self._adb_exe = self._find_adb()

    @staticmethod
    def _find_adb() -> str:
        candidates = []
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "adb.exe")
        candidates.append(Path(sys.executable).resolve().parent / "adb.exe")
        candidates.append(Path(r"C:\Android\platform-tools\adb.exe"))
        for c in candidates:
            if c.exists():
                return str(c)
        return "adb"

    def start(self) -> None:
        self._stop.clear()
        threading.Thread(target=self._loop, daemon=True, name="AdbAutoBridge").start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        while not self._stop.is_set():
            ready_count = 0
            try:
                dev_res = subprocess.run(
                    [self._adb_exe, "devices"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                    creationflags=creation_flags,
                )
                if dev_res.returncode == 0:
                    serials = []
                    for line in dev_res.stdout.splitlines()[1:]:
                        parts = line.strip().split()
                        if len(parts) >= 2 and parts[1] == "device":
                            serials.append(parts[0])
                    for serial in serials:
                        rev = subprocess.run(
                            [self._adb_exe, "-s", serial, "reverse", f"tcp:{self.port}", f"tcp:{self.port}"],
                            capture_output=True,
                            text=True,
                            timeout=3,
                            check=False,
                            creationflags=creation_flags,
                        )
                        if rev.returncode == 0:
                            ready_count += 1
            except Exception:
                ready_count = 0
            self.usb_count = ready_count
            self.usb_ready = ready_count > 0
            self._stop.wait(3.0)
