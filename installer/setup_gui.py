"""Standalone Windows GUI Installer for CamLink (CamLinkSetup.exe)."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import winreg


APP_NAME = "CamLink"
APP_VERSION = "0.1.0"
UNINSTALL_REG_PATH = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\CamLink"
STARTUP_REG_PATH = r"SOFTWARE\Microsoft\CurrentVersion\Run"


def bundle_dir() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    return Path(__file__).resolve().parent.parent


def create_shortcut(
    shortcut_path: Path,
    target_path: Path,
    args: str = "",
    work_dir: Path | None = None,
    icon_path: Path | None = None,
) -> None:
    shortcut_path.parent.mkdir(parents=True, exist_ok=True)
    wd = str(work_dir or target_path.parent)
    icon_line = f'$s.IconLocation = "{icon_path}"; ' if icon_path and icon_path.exists() else ""
    ps = (
        f'$s = (New-Object -ComObject WScript.Shell).CreateShortcut("{shortcut_path}"); '
        f'$s.TargetPath = "{target_path}"; '
        f'$s.Arguments = "{args}"; '
        f'$s.WorkingDirectory = "{wd}"; '
        f'{icon_line}'
        f'$s.Save()'
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        check=False,
    )


class SetupWizard:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(f"{APP_NAME} Setup ({APP_VERSION})")
        self.root.geometry("540x430")
        self.root.resizable(False, False)
        self.root.configure(bg="#FFFFFF")
        for cand in (bundle_dir() / "camlink.ico", bundle_dir() / "assets" / "camlink.ico"):
            if cand.exists():
                try:
                    self.root.iconbitmap(default=str(cand))
                except Exception:
                    pass
                break

        default_dir = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / APP_NAME
        self.dir_var = tk.StringVar(value=str(default_dir))
        self.vcam_var = tk.BooleanVar(value=True)
        self.desktop_var = tk.BooleanVar(value=True)
        self.startmenu_var = tk.BooleanVar(value=True)
        self.autostart_var = tk.BooleanVar(value=False)
        self.launch_var = tk.BooleanVar(value=True)

        self._build_ui()

    def _build_ui(self) -> None:
        header = tk.Frame(self.root, bg="#0F172A", height=82)
        header.pack(fill=tk.X)
        header.pack_propagate(False)
        tk.Label(
            header,
            text="CamLink Setup Wizard",
            fg="#FFFFFF",
            bg="#0F172A",
            font=("Segoe UI", 16, "bold"),
        ).pack(anchor=tk.W, padx=22, pady=(16, 2))
        tk.Label(
            header,
            text="Install CamLink Virtual Webcam, Voice Router & Desktop Receiver",
            fg="#94A3B8",
            bg="#0F172A",
            font=("Segoe UI", 9),
        ).pack(anchor=tk.W, padx=22)

        body = tk.Frame(self.root, bg="#FFFFFF")
        body.pack(fill=tk.BOTH, expand=True, padx=22, pady=16)

        tk.Label(
            body, text="Destination Folder:", bg="#FFFFFF", fg="#1E293B", font=("Segoe UI", 9, "bold")
        ).pack(anchor=tk.W)

        dir_row = tk.Frame(body, bg="#FFFFFF")
        dir_row.pack(fill=tk.X, pady=(4, 12))
        ttk.Entry(dir_row, textvariable=self.dir_var).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(dir_row, text="Browse...", command=self._browse).pack(side=tk.LEFT, padx=(8, 0))

        chk_opts = {"bg": "#FFFFFF", "fg": "#334155", "activebackground": "#FFFFFF", "font": ("Segoe UI", 9)}
        tk.Checkbutton(
            body, text="Install & register CamLink Virtual Camera driver", variable=self.vcam_var, **chk_opts
        ).pack(anchor=tk.W, pady=2)
        tk.Checkbutton(
            body, text="Create Desktop shortcut", variable=self.desktop_var, **chk_opts
        ).pack(anchor=tk.W, pady=2)
        tk.Checkbutton(
            body, text="Create Start Menu shortcut", variable=self.startmenu_var, **chk_opts
        ).pack(anchor=tk.W, pady=2)
        tk.Checkbutton(
            body, text="Start CamLink in background on Windows startup", variable=self.autostart_var, **chk_opts
        ).pack(anchor=tk.W, pady=2)
        tk.Checkbutton(
            body, text="Launch CamLink after installation", variable=self.launch_var, **chk_opts
        ).pack(anchor=tk.W, pady=2)

        self.progress = ttk.Progressbar(body, mode="determinate", maximum=100)
        self.progress.pack(fill=tk.X, pady=(16, 6))

        self.status_lbl = tk.Label(
            body, text="Ready to install.", bg="#FFFFFF", fg="#64748B", font=("Segoe UI", 9)
        )
        self.status_lbl.pack(anchor=tk.W)

        footer = tk.Frame(self.root, bg="#F8FAFC", height=54)
        footer.pack(fill=tk.X, side=tk.BOTTOM)
        footer.pack_propagate(False)
        tk.Frame(self.root, height=1, bg="#E2E8F0").pack(fill=tk.X, side=tk.BOTTOM)

        self.btn_install = tk.Button(
            footer,
            text="Install",
            command=self._start_install,
            bg="#0284C7",
            fg="#FFFFFF",
            bd=0,
            padx=22,
            pady=7,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
        )
        self.btn_install.pack(side=tk.RIGHT, padx=(8, 18), pady=10)

        tk.Button(
            footer,
            text="Cancel",
            command=self.root.destroy,
            bg="#E2E8F0",
            fg="#334155",
            bd=0,
            padx=16,
            pady=7,
            font=("Segoe UI", 9),
            cursor="hand2",
        ).pack(side=tk.RIGHT, pady=10)

    def _browse(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.dir_var.get())
        if chosen:
            self.dir_var.set(str(Path(chosen) / APP_NAME))

    def _set_status(self, pct: int, text: str) -> None:
        self.root.after(0, lambda: (self.progress.configure(value=pct), self.status_lbl.configure(text=text)))

    def _start_install(self) -> None:
        self.btn_install.configure(state=tk.DISABLED)
        threading.Thread(target=self._run_install, daemon=True).start()

    def _run_install(self) -> None:
        try:
            src = bundle_dir()
            dest = Path(self.dir_var.get().strip())
            dest.mkdir(parents=True, exist_ok=True)

            self._set_status(20, "Copying CamLink.exe...")
            exe_src = src / "CamLink.exe"
            if not exe_src.exists():
                exe_src = src / "dist" / "CamLink.exe"
            exe_dest = dest / "CamLink.exe"
            shutil.copy2(exe_src, exe_dest)

            self._set_status(40, "Copying Virtual Camera DLL & ADB tools...")
            for name, alt in (
                ("camlink.ico", src / "assets" / "camlink.ico"),
                (
                    "camlink_vcam.dll",
                    src / "virtual-cam" / "build" / "camlink_vcam.dll"
                    if (src / "virtual-cam" / "build" / "camlink_vcam.dll").exists()
                    else Path(os.environ.get("LOCALAPPDATA", "")) / "CamLink" / "camlink_vcam.dll",
                ),
                ("adb.exe", Path(r"C:\Android\platform-tools\adb.exe")),
                ("AdbWinApi.dll", Path(r"C:\Android\platform-tools\AdbWinApi.dll")),
                ("AdbWinUsbApi.dll", Path(r"C:\Android\platform-tools\AdbWinUsbApi.dll")),
            ):
                p = src / name
                if not p.exists():
                    p = alt
                if p.exists():
                    shutil.copy2(p, dest / name)

            if self.vcam_var.get() and (dest / "camlink_vcam.dll").exists():
                self._set_status(60, "Registering CamLink Virtual Camera...")
                subprocess.run(
                    ["regsvr32.exe", "/s", str(dest / "camlink_vcam.dll")],
                    check=False,
                )

            self._set_status(75, "Creating shortcuts & uninstaller...")
            uninstall_bat = dest / "Uninstall.bat"
            uninstall_bat.write_text(
                "@echo off\n"
                "taskkill /F /IM CamLink.exe >nul 2>&1\n"
                f'regsvr32 /s /u "{dest / "camlink_vcam.dll"}"\n'
                f'reg delete "HKLM\\{UNINSTALL_REG_PATH}" /f >nul 2>&1\n'
                f'reg delete "HKCU\\{STARTUP_REG_PATH}" /v "CamLink" /f >nul 2>&1\n'
                f'del /Q "%PUBLIC%\\Desktop\\CamLink.lnk" >nul 2>&1\n'
                f'del /Q "%USERPROFILE%\\Desktop\\CamLink.lnk" >nul 2>&1\n'
                f'rmdir /S /Q "{dest}"\n',
                encoding="utf-8",
            )

            icon_dest = dest / "camlink.ico"
            if self.desktop_var.get():
                desktop = Path(os.environ.get("PUBLIC", str(Path.home()))) / "Desktop"
                if not desktop.exists():
                    desktop = Path.home() / "Desktop"
                create_shortcut(desktop / "CamLink.lnk", exe_dest, icon_path=icon_dest)

            if self.startmenu_var.get():
                programs = Path(os.environ.get("ProgramData", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / APP_NAME
                create_shortcut(programs / "CamLink.lnk", exe_dest, icon_path=icon_dest)
                create_shortcut(programs / "Uninstall CamLink.lnk", uninstall_bat)

            # Register in Windows Add/Remove Programs
            try:
                with winreg.CreateKey(winreg.HKEY_LOCAL_MACHINE, UNINSTALL_REG_PATH) as key:
                    winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, "CamLink Virtual Camera")
                    winreg.SetValueEx(key, "DisplayVersion", 0, winreg.REG_SZ, APP_VERSION)
                    winreg.SetValueEx(key, "Publisher", 0, winreg.REG_SZ, "CamLink")
                    winreg.SetValueEx(key, "InstallLocation", 0, winreg.REG_SZ, str(dest))
                    winreg.SetValueEx(key, "UninstallString", 0, winreg.REG_SZ, f'"{uninstall_bat}"')
            except OSError:
                pass

            if self.autostart_var.get():
                try:
                    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, STARTUP_REG_PATH) as key:
                        winreg.SetValueEx(key, "CamLink", 0, winreg.REG_SZ, f'"{exe_dest}" --minimized')
                except OSError:
                    pass

            self._set_status(100, "Installation complete!")
            if self.launch_var.get():
                subprocess.Popen([str(exe_dest)], cwd=str(dest))
            self.root.after(
                0,
                lambda: (
                    messagebox.showinfo("CamLink Setup", f"CamLink installed to:\n{dest}"),
                    self.root.destroy(),
                ),
            )
        except Exception as exc:
            self.root.after(
                0,
                lambda: (
                    messagebox.showerror("Install Failed", str(exc)),
                    self.btn_install.configure(state=tk.NORMAL),
                ),
            )


def main() -> None:
    root = tk.Tk()
    SetupWizard(root)
    root.mainloop()


if __name__ == "__main__":
    main()
