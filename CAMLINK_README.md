# CamLink — iVCam-Compatible Windows Virtual Webcam (Android + Python + C++ DLL)

This project implements a full Windows virtual webcam & voice pipeline with **automatic nearby PC discovery**, **multi-phone grid**, **photo capture**, and **voice routing**:

1. **`virtual-cam/` — C++ DirectShow Virtual Camera DLL (`camlink_vcam.dll`)**
   - Exposes `CamLink Virtual Camera` as a Windows `CLSID_VideoInputDeviceCategory` capture source (`YUY2`, `RGB32`, `NV12` at 480p / 720p / 1080p).
   - Reads live frames from `Local\CamLink_FrameBuffer_0` (`CamLinkShmHeader` + pixel buffer).
2. **`python-receiver/` — iVCam-Style Windows Desktop GUI + Multi-Cam & Voice Router**
   - [`desktop_gui.py`](python-receiver/desktop_gui.py) supports up to 4 phones simultaneously in a live grid, routes the clicked phone to `CamLink Virtual Camera`, saves snapshots to `captures/`, and routes phone microphone PCM16 audio via [`audio_output.py`](python-receiver/audio_output.py).
   - [`discovery.py`](python-receiver/discovery.py) broadcasts LAN UDP beacons (`19521`), answers Android `"CAMLINK_DISCOVER"` probes, and auto-runs `adb reverse` for every attached USB phone/emulator.
3. **`mobile-app/` — Flutter Android Camera & Mic Streamer**
   - Searching screen auto-detects nearby PCs over Wi-Fi (UDP `19521`), USB (`127.0.0.1`), and Android Emulator (`10.0.2.2`), then switches to full-screen camera once connected.
   - Streams hardware `Camera2` + `MediaCodec` H.264 (with automatic JPEG fallback) and `AudioRecord` 48 kHz PCM16 microphone audio, with **Photo** and **Mic Mute** controls.

---

## Quick Start

### 1. Register the Virtual Camera DLL (one-time)
```powershell
.\virtual-cam\register_vcam.bat
```

### 2. Install Python dependencies & Launch the PC Software
```powershell
pip install -r .\python-receiver\requirements.txt
.\start_camlink_pc.bat
```

### 3. Using Voice / Microphone as a Virtual Mic on Windows
- Click **Voice** in the PC bottom bar to choose where the phone's mic audio goes and adjust **Mic Gain**.
- To use your phone's mic in **Zoom, Teams, Discord, or OBS**, install **VB-Cable** (free Windows kernel virtual audio driver) — `desktop_gui.py` auto-selects `CABLE Input` when installed, and you select `CABLE Output` as your microphone in Zoom/OBS.

### 4. Run or Build the Android App
```powershell
cd mobile-app
flutter run
```
*(Or `flutter build apk --release` to install the APK on your phone.)*

---

## Build a Standalone PC `.exe` & Windows Installer
Run:
```powershell
.\build_pc_exe.bat
```
This creates:
- **`dist\CamLink.exe`** — standalone app (minimizes to the Windows System Tray on `X` so it keeps streaming in the background to Zoom/Chrome/Instagram/OBS).
- **`dist\CamLinkSetup.exe`** — full UAC Windows Setup Wizard that installs `CamLink.exe` to `Program Files\CamLink`, registers `camlink_vcam.dll`, creates Desktop & Start Menu shortcuts, supports optional Windows startup, and adds a Windows **Apps & Features** uninstaller.
