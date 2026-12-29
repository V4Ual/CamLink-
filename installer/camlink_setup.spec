# -*- mode: python ; coding: utf-8 -*-

import os
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent
DIST_EXE = ROOT / "dist" / "CamLink.exe"
VCAM_CANDIDATES = [
    ROOT / "virtual-cam" / "build" / "camlink_vcam.dll",
    Path(os.environ.get("LOCALAPPDATA", "")) / "CamLink" / "camlink_vcam.dll",
]
VCAM_DLL = next((p for p in VCAM_CANDIDATES if p.exists()), VCAM_CANDIDATES[0])
ADB_DIR = Path(r"C:\Android\platform-tools")
ASSETS_DIR = ROOT / "assets"
ICON_ICO = ASSETS_DIR / "camlink.ico"

datas = []
binaries = []

if DIST_EXE.exists():
    datas.append((str(DIST_EXE), "."))
if ICON_ICO.exists():
    datas.append((str(ICON_ICO), "."))
if VCAM_DLL.exists():
    binaries.append((str(VCAM_DLL), "."))
for adb_file in ("adb.exe", "AdbWinApi.dll", "AdbWinUsbApi.dll"):
    p = ADB_DIR / adb_file
    if p.exists():
        binaries.append((str(p), "."))

a = Analysis(
    [str(ROOT / "installer" / "setup_gui.py")],
    pathex=[str(ROOT / "installer")],
    binaries=binaries,
    datas=datas,
    hiddenimports=[],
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
    name="CamLinkSetup",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    uac_admin=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ICON_ICO) if ICON_ICO.exists() else None,
)
