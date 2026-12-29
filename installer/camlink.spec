# -*- mode: python ; coding: utf-8 -*-

import os
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent
PY_DIR = ROOT / "python-receiver"
VCAM_CANDIDATES = [
    ROOT / "virtual-cam" / "build" / "camlink_vcam.dll",
    Path(os.environ.get("LOCALAPPDATA", "")) / "CamLink" / "camlink_vcam.dll",
]
VCAM_DLL = next((p for p in VCAM_CANDIDATES if p.exists()), VCAM_CANDIDATES[0])
ADB_DIR = Path(r"C:\Android\platform-tools")
ASSETS_DIR = ROOT / "assets"
ICON_ICO = ASSETS_DIR / "camlink.ico"
ICON_PNG = ASSETS_DIR / "camlink_icon.png"

binaries = []
datas = []
if VCAM_DLL.exists():
    binaries.append((str(VCAM_DLL), "."))
if ICON_ICO.exists():
    datas.append((str(ICON_ICO), "."))
if ICON_PNG.exists():
    datas.append((str(ICON_PNG), "."))

for adb_file in ("adb.exe", "AdbWinApi.dll", "AdbWinUsbApi.dll"):
    p = ADB_DIR / adb_file
    if p.exists():
        binaries.append((str(p), "."))

a = Analysis(
    [str(PY_DIR / "desktop_gui.py")],
    pathex=[str(PY_DIR)],
    binaries=binaries,
    datas=datas,
    hiddenimports=[
        "av",
        "cv2",
        "numpy",
        "PIL",
        "PIL.Image",
        "PIL.ImageDraw",
        "PIL.ImageTk",
        "pystray",
        "pystray._win32",
        "sounddevice",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="CamLink",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ICON_ICO) if ICON_ICO.exists() else None,
)
