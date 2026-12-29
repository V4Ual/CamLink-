# CamLink — Windows Virtual Webcam & Phone Microphone (Android + Python)

CamLink turns up to 4 Android phones into a low-latency **Windows Virtual Webcam** and **Microphone** over **Wi-Fi** or **USB (`adb reverse`)**, with an iVCam-style desktop receiver, multi-phone grid, photo/MP4 recording, and full two-way audio management.

---

## Project Structure

| Path | Description |
| :--- | :--- |
| [`python-receiver/`](python-receiver/) | Windows desktop GUI ([`desktop_gui.py`](python-receiver/desktop_gui.py)), CLI receiver ([`receiver.py`](python-receiver/receiver.py)), audio router ([`audio_output.py`](python-receiver/audio_output.py)), LAN/USB discovery ([`discovery.py`](python-receiver/discovery.py)), H.264/JPEG decoder ([`decoder.py`](python-receiver/decoder.py)), and wire/SHM protocol ([`camlink_protocol.py`](python-receiver/camlink_protocol.py), [`camlink_shm.py`](python-receiver/camlink_shm.py)) |
| [`mobile-app/`](mobile-app/) | Flutter + Kotlin Android app streaming Camera2 + MediaCodec H.264 (with JPEG fallback) and 48 kHz mono PCM16 microphone audio ([`main.dart`](mobile-app/lib/main.dart), [`AudioStreamer.kt`](mobile-app/android/app/src/main/kotlin/com/camlink/camlink_mobile/AudioStreamer.kt), [`CameraH264Streamer.kt`](mobile-app/android/app/src/main/kotlin/com/camlink/camlink_mobile/CameraH264Streamer.kt)) |
| [`installer/`](installer/) | PyInstaller specs ([`camlink.spec`](installer/camlink.spec), [`camlink_setup.spec`](installer/camlink_setup.spec)), UAC Windows Setup Wizard ([`setup_gui.py`](installer/setup_gui.py)), Inno Setup script ([`CamLinkSetup.iss`](installer/CamLinkSetup.iss)), and icon generator ([`generate_icons.py`](installer/generate_icons.py)) |
| [`assets/`](assets/) | CamLink app icon assets (`camlink.ico`, `camlink_icon.png`) |

---

## Features

- **Automatic Discovery & USB Support**: LAN UDP broadcast/probe on port `19521`, TCP streaming on port `19520`, and automatic `adb reverse` bridging for USB-connected Android devices.
- **Multi-Phone Grid (up to 4 phones)**: View up to 4 connected phones in Grid or Focus mode; click any tile to route it to `CamLink Virtual Camera`.
- **Camera Controls**: Switch front/back camera, torch, zoom, rotate 90°, horizontal mirror, vertical flip, orientation lock, photo snapshots (`captures/*.png`), and MP4 video + AAC mic recording (`captures/*.mp4`).
- **Full Audio & Microphone Management**:
  - **Mobile App**: Audio & Microphone sheet with live VU meter, enable/disable audio stream, mute toggle, mic gain (`0%–250%`), mic source (`Default Mic`, `Clear Voice (Call)`, `Camcorder Mic`, `Raw / Unprocessed`), hardware **Noise Suppression**, **Echo Cancellation**, and **Auto Gain Control (AGC)**.
  - **PC Voice / Audio Manager**: Live VU meter, output device selector, PC output mute & gain (`0%–250%`), **PC Noise Gate** (`0%–100%`), per-phone audio input routing (`Follow Active Virtual Cam` or `#1..#4`), remote phone mic controls synced over TCP, persisted settings (`%LOCALAPPDATA%\CamLink\audio_settings.json`), and a **1-click VB-Cable Virtual Mic installer**.
- **System Tray Background Mode**: Closing the PC window minimizes to the Windows System Tray so Zoom, Google Meet, Chrome, OBS, and Discord keep receiving video and audio.

---

## Quick Start

### 1. Install Python Dependencies & Launch the PC App
```powershell
pip install -r .\python-receiver\requirements.txt
.\start_camlink_pc.bat
```
*(Or launch with PowerShell via `.\start_camlink_pc.ps1`, or run CLI mode: `py python-receiver\receiver.py --cli --usb`.)*

### 2. Virtual Camera & Virtual Microphone Setup on Windows
- **Virtual Camera (`CamLink Virtual Camera`)**:
  - On first launch, CamLink prompts to register `camlink_vcam.dll` (or click **Info (?) → Install Virtual Cam Driver**).
- **Virtual Microphone (for Chrome, Google Meet, Zoom, Discord, OBS)**:
  - Recording MP4 inside CamLink works immediately because Python captures `AUDIO_FRAME` packets directly.
  - Browsers and conferencing apps require a Windows virtual audio driver so a recording endpoint exists. In CamLink, click **Yes** on the **Install Virtual Microphone (VB-Cable)** prompt (or open **Voice (🔊) → Install Virtual Mic (VB-Cable)**) to download and run the official VB-Cable setup.
  - After installing (and rebooting if prompted), CamLink automatically routes phone audio to `CABLE Input (VB-Audio Virtual Cable)`. Select **`CABLE Output (VB-Audio Virtual Cable)`** as your Microphone in Google Meet / Chrome / Zoom / OBS, and keep your PC speakers/headphones as Windows' default playback device.

### 3. Build or Run the Android App
```powershell
cd mobile-app
flutter run
```
To build an installable release APK:
```powershell
cd mobile-app
flutter build apk --release
```
Output APK: `mobile-app\build\app\outputs\flutter-apk\app-release.apk`.

---

## Build Standalone PC `.exe` & Windows Installer

Run:
```powershell
.\build_pc_exe.bat
```
*(Pass `--no-pause` for CI/automated runs: `.\build_pc_exe.bat --no-pause`.)*

Outputs:
- **`dist\CamLink.exe`** — standalone portable desktop receiver.
- **`dist\CamLinkSetup.exe`** — UAC Windows Setup Wizard installing `CamLink.exe` to `Program Files\CamLink`, registering `camlink_vcam.dll`, creating Desktop & Start Menu shortcuts, and adding an **Apps & Features** uninstaller.

To regenerate all Windows `.ico`, `.png`, and Android adaptive launcher icons:
```powershell
py .\installer\generate_icons.py
```

---

## Tests & Checks

- **Python protocol, shared-memory & audio router tests**:
  ```powershell
  py -m unittest discover -s python-receiver -p "test_*.py" -v
  ```
- **Flutter analysis & tests**:
  ```powershell
  cd mobile-app
  flutter analyze
  flutter test
  ```
