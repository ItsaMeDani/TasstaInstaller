"""
Tassta Quick Installer
----------------------
One-click install + auto-login of Tassta PTT (com.tassta.flex) on an Android
device (e.g. i.safe MOBILE IS440.1) connected by USB.

How it logs in:
  1. Primary  - Tassta's own service API (intents com.tassta.api.configure and
                com.tassta.api.login on com.tassta.flex.service.TasstaService),
                found inside the APK. No screen tapping needed.
  2. Fallback - if the app is still on the login screen afterwards, the tool
                reads the screen (uiautomator) and types into the fields
                editTextServer / editTextPort / editTextUsername /
                editTextPassword, then taps btnSignIn.

Requirements: Windows/macOS/Linux, Python 3.8+, USB debugging enabled on the
phone. ADB is found automatically or can be downloaded from the app.
"""

import json
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, scrolledtext

APP_TITLE = "Tassta Quick Installer"
SCRIPT_DIR = os.path.dirname(os.path.abspath(sys.argv[0]))
CONFIG_PATH = os.path.join(SCRIPT_DIR, "tassta_installer_config.json")
DEFAULT_APK_DIR = os.path.join(os.path.dirname(SCRIPT_DIR), "APKs")
SERVICE_CLASS = "com.tassta.flex.service.TasstaService"
API_RECEIVER_CLASS = "com.tassta.flex.service.api.TasstaApiReceiver"
LOGIN_ACTIVITY_HINTS = ("LoginActivity", "SplashActivity", "PermissionsActivity")
# Tassta reads this file on its main screen, applies it, then deletes it.
SETTINGS_FILE_DIR = "/sdcard/Android/data/{pkg}/files/Download"
SETTINGS_FILE_NAME = "tflex_settings.json"
# Device admin parts declared in the APK (found inside APK 5.6.90.2): class -> label on the phone.
# Both list no policies. The Samsung one only does anything on Samsung phones (Knox).
DEVICE_ADMINS = {
    "com.tassta.flex.DeviceAdminReceiver": "TASSTA",
    "com.tassta.flex.service.hardware.samsung.SamsungBroadcastReceiverWrapper": "Samsung device admin",
}
# label shown in the app -> value used in tflex_settings.json / in-app list
ORIENTATIONS = {"Portrait": "portrait", "Landscape": "landscape", "Sensor-defined": "sensor"}
VOLUME_LEVELS = {"Normal": 1.0, "Higher": 1.5, "Highest": 2.0}
FONT_SIZES = ["(don't change)", "Normal", "Large", "Extra Large", "Largest"]
ADB_ZIP_URL = {
    "win32": "https://dl.google.com/android/repository/platform-tools-latest-windows.zip",
    "darwin": "https://dl.google.com/android/repository/platform-tools-latest-darwin.zip",
    "linux": "https://dl.google.com/android/repository/platform-tools-latest-linux.zip",
}
NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0  # hide console popups


# --------------------------------------------------------------------------
# APK manifest reader (binary AndroidManifest.xml) -> package, versionName
# --------------------------------------------------------------------------
def read_apk_info(apk_path):
    """Return dict(package=..., version=...) by parsing the binary manifest."""
    with zipfile.ZipFile(apk_path) as z:
        data = z.read("AndroidManifest.xml")

    strings = []
    pos = 8  # skip XML file header
    info = {}
    while pos < len(data):
        ctype, hsize, csize = struct.unpack_from("<HHI", data, pos)
        if csize == 0:
            break
        if ctype == 0x0001:  # string pool
            count, _styles, flags, str_start, _ = struct.unpack_from("<IIIII", data, pos + 8)
            utf8 = bool(flags & 0x100)
            offsets = struct.unpack_from("<%dI" % count, data, pos + hsize)
            base = pos + str_start
            for off in offsets:
                p = base + off
                if utf8:
                    n = data[p]; p += 2 if n & 0x80 else 1          # utf16 length
                    n = data[p]
                    if n & 0x80:
                        n = ((n & 0x7F) << 8) | data[p + 1]; p += 2
                    else:
                        p += 1
                    strings.append(data[p:p + n].decode("utf-8", "replace"))
                else:
                    n = struct.unpack_from("<H", data, p)[0]; p += 2
                    if n & 0x8000:
                        n = ((n & 0x7FFF) << 16) | struct.unpack_from("<H", data, p)[0]; p += 2
                    strings.append(data[p:p + n * 2].decode("utf-16-le", "replace"))
        elif ctype == 0x0102:  # start element
            name_idx = struct.unpack_from("<I", data, pos + 20)[0]
            if strings[name_idx] == "manifest":
                a_start, a_size, a_count = struct.unpack_from("<HHH", data, pos + 24)
                ap = pos + 16 + a_start
                for i in range(a_count):
                    _ns, an, raw, _sz, _r0, dtype, val = struct.unpack_from("<IIIHBBI", data, ap + i * a_size)
                    aname = strings[an] if an < len(strings) else ""
                    if aname in ("package", "versionName"):
                        if raw != 0xFFFFFFFF:
                            info[aname] = strings[raw]
                        elif dtype == 0x03:
                            info[aname] = strings[val]
                    if aname == "versionCode" and dtype in (0x10, 0x11):
                        info["versionCode"] = val
                break
        pos += csize
    return {"package": info.get("package", ""), "version": info.get("versionName", "?"),
            "code": info.get("versionCode")}


def sh_quote(s):
    """Quote a string for the Android (mksh) shell."""
    return "'" + str(s).replace("'", "'\\''") + "'"


# --------------------------------------------------------------------------
# ADB helpers
# --------------------------------------------------------------------------
class Adb:
    def __init__(self, log):
        self.log = log
        self.path = self.find()
        self.serial = None

    @staticmethod
    def find():
        exe = "adb.exe" if sys.platform == "win32" else "adb"
        candidates = [
            os.path.join(SCRIPT_DIR, "platform-tools", exe),
            os.path.join(SCRIPT_DIR, exe),
        ]
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(os.path.join(local, "Android", "Sdk", "platform-tools", exe))
        home = os.path.expanduser("~")
        candidates += [os.path.join(home, "Library", "Android", "sdk", "platform-tools", exe),
                       os.path.join(home, "Android", "Sdk", "platform-tools", exe)]
        for c in candidates:
            if os.path.isfile(c):
                return c
        return shutil.which("adb")

    def download(self):
        url = ADB_ZIP_URL.get(sys.platform if sys.platform in ADB_ZIP_URL else "linux")
        dest = os.path.join(SCRIPT_DIR, "platform-tools.zip")
        self.log(f"Downloading ADB from Google: {url}")
        urllib.request.urlretrieve(url, dest)
        with zipfile.ZipFile(dest) as z:
            z.extractall(SCRIPT_DIR)
        os.remove(dest)
        if sys.platform != "win32":
            os.chmod(os.path.join(SCRIPT_DIR, "platform-tools", "adb"), 0o755)
        self.path = self.find()
        self.log(f"ADB ready: {self.path}")

    def run(self, *args, timeout=60, use_serial=True):
        cmd = [self.path]
        if use_serial and self.serial:
            cmd += ["-s", self.serial]
        cmd += list(args)
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                               creationflags=NO_WINDOW, encoding="utf-8", errors="replace")
            return p.returncode, (p.stdout or "") + (p.stderr or "")
        except subprocess.TimeoutExpired:
            return -1, "timeout"

    def shell(self, command, timeout=60):
        return self.run("shell", command, timeout=timeout)

    def devices(self):
        _, out = self.run("devices", use_serial=False, timeout=30)
        devs = []
        for line in out.splitlines():
            # real entries look like "SERIAL<TAB>state"; skip "* daemon started" etc.
            if "\t" not in line or line.startswith("*"):
                continue
            serial, state = line.split("\t", 1)
            devs.append((serial.strip(), state.strip()))
        return devs

    @staticmethod
    def windows_usb_check():
        """Look at Windows' device list to see if the phone's ADB driver is installed."""
        if sys.platform != "win32":
            return ""
        ps = ("Get-PnpDevice -PresentOnly | Where-Object { $_.FriendlyName -match "
              "'ADB|Android|IS440|i.safe|MTP' } | ForEach-Object { $_.Status + ' | ' + $_.Class + ' | ' + $_.FriendlyName }")
        try:
            p = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True,
                               text=True, timeout=30, creationflags=NO_WINDOW)
            return p.stdout.strip()
        except Exception as e:
            return f"(could not query Windows devices: {e})"


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("760x920")
        self.minsize(680, 760)
        self.busy = False
        self.cfg = self.load_cfg()
        self.adb = Adb(self.log)
        self.build_ui()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.refresh_apks()
        self.after(300, self.refresh_devices)

    def on_close(self):
        if self.busy and not messagebox.askyesno(
                APP_TITLE, "A phone is still being set up. Closing now can leave it half-installed.\n\nClose anyway?"):
            return
        # stop the background ADB server so it doesn't keep running after the tool is closed
        if self.adb.path:
            try:
                subprocess.run([self.adb.path, "kill-server"], capture_output=True, timeout=10,
                               creationflags=NO_WINDOW)
            except Exception:
                pass
        self.destroy()

    # ---------- config ----------
    def load_cfg(self):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def save_cfg(self):
        cfg = {
            "apk_dir": self.apk_dir.get(),
            "last_apk": self.apk_var.get(),
            "username": self.user_var.get(),
            "server": self.server_var.get(),
            "port": self.port_var.get(),
            "remember_password": self.remember_var.get(),
            "password": self.pass_var.get() if self.remember_var.get() else "",
            "autologin": self.autologin_var.get(),
            "battery": self.battery_var.get(),
            "device_admin": self.admin_var.get(),
            "app_settings": {k: v.get() for k, v in self.s.items()},
            "font_swipes": self.cfg.get("font_swipes"),
        }
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2)
        except Exception as e:
            self.log(f"(Could not save settings: {e})")

    # ---------- UI ----------
    def build_ui(self):
        pad = {"padx": 8, "pady": 4}
        c = self.cfg

        top = ttk.LabelFrame(self, text="1. Device")
        top.pack(fill="x", **pad)
        self.adb_label = ttk.Label(top, text="")
        self.adb_label.grid(row=0, column=0, columnspan=3, sticky="w", padx=6)
        self.adb_btn = ttk.Button(top, text="Download ADB", command=self.download_adb)
        self.adb_btn.grid(row=0, column=3, sticky="e", padx=6)
        ttk.Label(top, text="Phone:").grid(row=1, column=0, sticky="w", padx=6, pady=4)
        self.device_var = tk.StringVar()
        self.device_cb = ttk.Combobox(top, textvariable=self.device_var, state="readonly", width=50)
        self.device_cb.grid(row=1, column=1, columnspan=2, sticky="we", pady=4)
        ttk.Button(top, text="Refresh", command=self.refresh_devices).grid(row=1, column=3, padx=6)
        top.columnconfigure(1, weight=1)

        apkf = ttk.LabelFrame(self, text="2. APK version")
        apkf.pack(fill="x", **pad)
        self.apk_dir = tk.StringVar(value=c.get("apk_dir") or DEFAULT_APK_DIR)
        ttk.Label(apkf, text="Folder:").grid(row=0, column=0, sticky="w", padx=6)
        ttk.Entry(apkf, textvariable=self.apk_dir).grid(row=0, column=1, sticky="we", pady=4)
        ttk.Button(apkf, text="Browse...", command=self.browse_dir).grid(row=0, column=2, padx=6)
        ttk.Label(apkf, text="APK:").grid(row=1, column=0, sticky="w", padx=6)
        self.apk_var = tk.StringVar()
        self.apk_cb = ttk.Combobox(apkf, textvariable=self.apk_var, state="readonly")
        self.apk_cb.grid(row=1, column=1, sticky="we", pady=4)
        self.apk_cb.bind("<<ComboboxSelected>>", lambda e: self.show_apk_info())
        ttk.Button(apkf, text="Rescan", command=self.refresh_apks).grid(row=1, column=2, padx=6)
        self.apk_info = ttk.Label(apkf, text="", foreground="#555")
        self.apk_info.grid(row=2, column=1, sticky="w")
        apkf.columnconfigure(1, weight=1)

        cred = ttk.LabelFrame(self, text="3. Login details")
        cred.pack(fill="x", **pad)
        self.user_var = tk.StringVar(value=c.get("username", ""))
        self.pass_var = tk.StringVar(value=c.get("password", ""))
        self.server_var = tk.StringVar(value=c.get("server", ""))
        self.port_var = tk.StringVar(value=c.get("port", ""))
        rows = [("Username", self.user_var), ("Password", self.pass_var),
                ("Server", self.server_var), ("Port", self.port_var)]
        for i, (lbl, var) in enumerate(rows):
            ttk.Label(cred, text=lbl + ":").grid(row=i, column=0, sticky="w", padx=6, pady=3)
            e = ttk.Entry(cred, textvariable=var, show="*" if lbl == "Password" else "")
            e.grid(row=i, column=1, sticky="we", pady=3)
            if lbl == "Password":
                self.pass_entry = e
        self.show_pw = tk.BooleanVar(value=False)
        ttk.Checkbutton(cred, text="Show", variable=self.show_pw,
                        command=lambda: self.pass_entry.config(show="" if self.show_pw.get() else "*")
                        ).grid(row=1, column=2, padx=6)
        cred.columnconfigure(1, weight=1)

        opt = ttk.LabelFrame(self, text="Options")
        opt.pack(fill="x", **pad)
        self.autologin_var = tk.BooleanVar(value=c.get("autologin", True))
        self.remember_var = tk.BooleanVar(value=c.get("remember_password", False))
        self.battery_var = tk.BooleanVar(value=c.get("battery", True))
        self.clean_var = tk.BooleanVar(value=False)
        self.admin_var = tk.BooleanVar(value=c.get("device_admin", True))
        ttk.Checkbutton(opt, text="App auto-logs in after reboot", variable=self.autologin_var).grid(row=0, column=0, sticky="w", padx=6)
        ttk.Checkbutton(opt, text="Exclude app from battery optimisation", variable=self.battery_var).grid(row=0, column=1, sticky="w", padx=6)
        ttk.Checkbutton(opt, text="Remember password on this laptop", variable=self.remember_var).grid(row=1, column=0, sticky="w", padx=6)
        ttk.Checkbutton(opt, text="Clean install (uninstall first - wipes app data)", variable=self.clean_var).grid(row=1, column=1, sticky="w", padx=6)
        ttk.Checkbutton(opt, text="Turn on device admins (TASSTA + Samsung device admin)",
                        variable=self.admin_var).grid(row=2, column=0, columnspan=2, sticky="w", padx=6)

        # ---- Tassta in-app settings ----
        s_cfg = c.get("app_settings", {})
        self.s = {
            "apply": tk.BooleanVar(value=s_cfg.get("apply", True)),
            "name_alias": tk.BooleanVar(value=s_cfg.get("name_alias", True)),
            "font_size": tk.StringVar(value=s_cfg.get("font_size", "Large")),
            "orientation": tk.StringVar(value=s_cfg.get("orientation", "Portrait")),
            "rc_audio": tk.BooleanVar(value=s_cfg.get("rc_audio", True)),
            "rc_camera": tk.BooleanVar(value=s_cfg.get("rc_camera", True)),
            "rc_video": tk.BooleanVar(value=s_cfg.get("rc_video", True)),
            "same_output": tk.BooleanVar(value=s_cfg.get("same_output", True)),
            "mic_volume": tk.StringVar(value=s_cfg.get("mic_volume", "Higher")),
            "volume": tk.StringVar(value=s_cfg.get("volume", "Higher")),
        }
        sf = ttk.LabelFrame(self, text="4. Tassta app settings")
        sf.pack(fill="x", **pad)
        s = self.s
        ttk.Checkbutton(sf, text="Apply these settings", variable=s["apply"]).grid(row=0, column=0, sticky="w", padx=6)
        ttk.Checkbutton(sf, text="Use Name Alias", variable=s["name_alias"]).grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(sf, text="Font Size:").grid(row=1, column=0, sticky="w", padx=6)
        ttk.Combobox(sf, textvariable=s["font_size"], values=FONT_SIZES, state="readonly", width=16
                     ).grid(row=1, column=1, sticky="w", pady=2)
        ttk.Label(sf, text="Screen Orientation:").grid(row=1, column=2, sticky="w", padx=6)
        ttk.Combobox(sf, textvariable=s["orientation"], values=list(ORIENTATIONS), state="readonly", width=16
                     ).grid(row=1, column=3, sticky="w", pady=2)
        ttk.Label(sf, text="Remote Control:").grid(row=2, column=0, sticky="w", padx=6)
        rc = ttk.Frame(sf)
        rc.grid(row=2, column=1, columnspan=3, sticky="w")
        ttk.Checkbutton(rc, text="Remote audio", variable=s["rc_audio"]).pack(side="left", padx=(0, 8))
        ttk.Checkbutton(rc, text="Remote camera", variable=s["rc_camera"]).pack(side="left", padx=8)
        ttk.Checkbutton(rc, text="Remote video", variable=s["rc_video"]).pack(side="left", padx=8)
        ttk.Checkbutton(sf, text="Event and Voice in same output", variable=s["same_output"]
                        ).grid(row=3, column=0, columnspan=2, sticky="w", padx=6)
        ttk.Label(sf, text="Mic Volume:").grid(row=4, column=0, sticky="w", padx=6)
        ttk.Combobox(sf, textvariable=s["mic_volume"], values=list(VOLUME_LEVELS), state="readonly", width=16
                     ).grid(row=4, column=1, sticky="w", pady=2)
        ttk.Label(sf, text="Volume level:").grid(row=4, column=2, sticky="w", padx=6)
        ttk.Combobox(sf, textvariable=s["volume"], values=list(VOLUME_LEVELS), state="readonly", width=16
                     ).grid(row=4, column=3, sticky="w", pady=2)

        btns = ttk.Frame(self)
        btns.pack(fill="x", **pad)
        style = ttk.Style(self)
        style.configure("Big.TButton", font=("Segoe UI", 12, "bold"), padding=8)
        self.install_btn = ttk.Button(btns, text="INSTALL + LOGIN", style="Big.TButton",
                                      command=lambda: self.start(install=True))
        self.install_btn.pack(side="left", expand=True, fill="x", padx=(0, 4))
        self.login_btn = ttk.Button(btns, text="Login only", command=lambda: self.start(install=False))
        self.login_btn.pack(side="left", padx=4)

        self.status = ttk.Label(self, text="Ready", font=("Segoe UI", 10, "bold"))
        self.status.pack(fill="x", padx=10)
        self.logbox = scrolledtext.ScrolledText(self, height=14, font=("Consolas", 9), state="disabled")
        self.logbox.pack(fill="both", expand=True, **pad)
        self.update_adb_label()

    def update_adb_label(self):
        if self.adb.path:
            self.adb_label.config(text=f"ADB: {self.adb.path}", foreground="#2a7")
            self.adb_btn.grid_remove()
        else:
            self.adb_label.config(text="ADB not found - click 'Download ADB' (official Google platform-tools)",
                                  foreground="#c33")
            self.adb_btn.grid()

    # ---------- small helpers ----------
    def log(self, msg):
        def _do():
            self.logbox.config(state="normal")
            self.logbox.insert("end", time.strftime("%H:%M:%S  ") + msg + "\n")
            self.logbox.see("end")
            self.logbox.config(state="disabled")
        self.after(0, _do)

    def set_status(self, msg, color="black"):
        self.after(0, lambda: self.status.config(text=msg, foreground=color))

    def browse_dir(self):
        d = filedialog.askdirectory(initialdir=self.apk_dir.get() or SCRIPT_DIR)
        if d:
            self.apk_dir.set(d)
            self.refresh_apks()

    def refresh_apks(self):
        d = self.apk_dir.get()
        files = []
        if os.path.isdir(d):
            files = sorted([f for f in os.listdir(d) if f.lower().endswith(".apk")],
                           key=lambda f: os.path.getmtime(os.path.join(d, f)), reverse=True)
        self.apk_cb["values"] = files
        last = self.cfg.get("last_apk")
        if last in files:
            self.apk_var.set(last)
        elif files:
            self.apk_var.set(files[0])
        else:
            self.apk_var.set("")
        self.show_apk_info()

    def apk_path(self):
        return os.path.join(self.apk_dir.get(), self.apk_var.get()) if self.apk_var.get() else ""

    def show_apk_info(self):
        p = self.apk_path()
        if not p or not os.path.isfile(p):
            self.apk_info.config(text="No APK found in this folder")
            return
        try:
            i = read_apk_info(p)
            self.apk_info.config(text=f"package {i['package']}   version {i['version']}")
        except Exception as e:
            self.apk_info.config(text=f"Could not read APK: {e}")

    def download_adb(self):
        def work():
            try:
                self.adb.download()
            except Exception as e:
                self.log(f"ADB download failed: {e}")
            self.after(0, self.update_adb_label)
            self.after(0, self.refresh_devices)
        threading.Thread(target=work, daemon=True).start()

    def refresh_devices(self):
        if not self.adb.path:
            return
        def work():
            devs = self.adb.devices()
            usb_info = self.adb.windows_usb_check() if not any(s == "device" for _, s in devs) else ""
            items = []
            for serial, state in devs:
                label = serial
                if state == "device":
                    self.adb.serial = serial
                    _, model = self.adb.shell("getprop ro.product.model", timeout=10)
                    _, ver = self.adb.shell("getprop ro.build.version.release", timeout=10)
                    label = f"{serial}  -  {model.strip()}  (Android {ver.strip()})"
                elif state == "unauthorized":
                    label = f"{serial}  -  UNAUTHORISED: tap 'Allow' on the phone, then Refresh"
                else:
                    label = f"{serial}  -  {state}"
                items.append(label)
            def ui():
                self.device_cb["values"] = items
                if items:
                    cur = self.device_var.get()
                    self.device_var.set(cur if cur in items else items[0])
                    self.log(f"Found {len(items)} device(s).")
                else:
                    self.device_var.set("")
                    self.log("No device found by ADB.")
                if usb_info:
                    self.log("Windows sees these USB devices:\n    " + usb_info.replace("\n", "\n    "))
                    if "ADB" not in usb_info.upper():
                        self.log("-> No 'ADB Interface' listed: USB debugging is OFF on the phone, "
                                 "or the ADB driver is missing (see README > Troubleshooting).")
                    elif "Error" in usb_info or "Unknown" in usb_info:
                        self.log("-> ADB interface found but its driver has a problem (see README > Troubleshooting).")
            self.after(0, ui)
        threading.Thread(target=work, daemon=True).start()

    # ---------- main job ----------
    def start(self, install):
        if self.busy:
            return
        if not self.adb.path:
            messagebox.showerror(APP_TITLE, "ADB not found. Click 'Download ADB' first.")
            return
        if not self.device_var.get():
            messagebox.showerror(APP_TITLE, "No phone selected. Plug it in and press Refresh.")
            return
        if install and not os.path.isfile(self.apk_path()):
            messagebox.showerror(APP_TITLE, "Pick an APK first.")
            return
        missing = [n for n, v in (("Username", self.user_var), ("Password", self.pass_var),
                                  ("Server", self.server_var), ("Port", self.port_var)) if not v.get().strip()]
        if missing:
            messagebox.showerror(APP_TITLE, "Please fill in: " + ", ".join(missing))
            return
        if not self.port_var.get().strip().isdigit():
            messagebox.showerror(APP_TITLE, "Port must be a number.")
            return
        if self.clean_var.get() and install and not messagebox.askyesno(
                APP_TITLE, "Clean install will UNINSTALL Tassta first and wipe its data on the phone. Continue?"):
            return
        self.save_cfg()
        self.busy = True
        self.install_btn.config(state="disabled")
        self.login_btn.config(state="disabled")
        threading.Thread(target=self.job, args=(install,), daemon=True).start()

    def job(self, install):
        self._old_stayon = None
        self._lock_tries = 0
        try:
            ok = self.run_steps(install)
            if ok:
                self.set_status("DONE - logged in. Unplug and connect the next phone.", "#1a7f37")
            else:
                self.set_status("Finished with problems - see log.", "#c33")
        except Exception as e:
            self.log(f"ERROR: {e}")
            self.set_status("Failed - see log.", "#c33")
        finally:
            self.restore_stay_awake()
            self.busy = False
            self.after(0, lambda: (self.install_btn.config(state="normal"),
                                   self.login_btn.config(state="normal")))

    def run_steps(self, install):
        adb = self.adb
        adb.serial = self.device_var.get().split()[0]
        user = self.user_var.get().strip()
        pw = self.pass_var.get()
        server = self.server_var.get().strip()
        port = int(self.port_var.get().strip())

        # --- check device ---
        self.set_status("Checking phone...")
        state = dict(adb.devices()).get(adb.serial)
        if state != "device":
            self.log(f"Phone state is '{state}'. If 'unauthorized', accept the USB debugging prompt on the phone.")
            return False
        self.keep_screen_on()

        pkg = "com.tassta.flex"
        if install:
            apk = self.apk_path()
            info = read_apk_info(apk)
            pkg = info["package"] or pkg
            self.log(f"APK: {os.path.basename(apk)}  ({pkg} v{info['version']})")
            _, dump = adb.shell(f"dumpsys package {pkg} | grep versionName", timeout=20)
            m = re.search(r"versionName=(\S+)", dump)
            self.log(f"Currently on phone: {m.group(1) if m else 'not installed'}")

            if self.clean_var.get() and m:
                # Android will not uninstall an app while its device admin is on
                if not self.remove_device_admins(pkg):
                    return False
                self.set_status("Uninstalling old version...")
                _, out = adb.run("uninstall", pkg, timeout=120)
                self.log("Uninstall: " + out.strip())
                if "Success" not in out:
                    if "DEVICE_POLICY_MANAGER" in out:
                        self.log("Uninstall blocked by device admin. Turn off TASSTA and Samsung device admin in "
                                 "Settings > Security > Device admin apps, then try again.")
                    return False

            # --- install ---
            self.set_status("Installing APK (can take ~30s)...")
            adb.shell("input keyevent KEYCODE_WAKEUP")
            rc, out = adb.run("install", "-r", "-g", apk, timeout=600)
            self.log("Install: " + out.strip().splitlines()[-1] if out.strip() else "Install: (no output)")
            if "Success" not in out:
                if "VERSION_DOWNGRADE" in out or "UPDATE_INCOMPATIBLE" in out:
                    self.log("The phone has a newer/differently-signed version. Tick 'Clean install' and try again.")
                elif "USER_RESTRICTED" in out or "verification" in out.lower():
                    self.log("Install was blocked on the phone. Check the screen for a prompt, or enable "
                             "'Install via USB' in Developer options.")
                return False
            self.log("Installed OK (all runtime permissions granted with -g).")
        else:
            _, out = adb.shell(f"pm path {pkg}")
            if "package:" not in out:
                self.log(f"{pkg} is not installed on this phone.")
                return False

        # --- special permissions that -g does not cover ---
        self.set_status("Setting permissions...")
        for cmd in (f"appops set {pkg} SYSTEM_ALERT_WINDOW allow",   # needed by Tassta's login check
                    f"appops set {pkg} WRITE_SETTINGS allow",
                    f"pm grant {pkg} android.permission.POST_NOTIFICATIONS"):
            adb.shell(cmd + " 2>/dev/null")
        if self.battery_var.get():
            adb.shell(f"dumpsys deviceidle whitelist +{pkg}")
            self.log("Battery optimisation disabled for the app.")
        if self.admin_var.get():
            self.enable_device_admins(pkg)

        # --- launch the app (also brings it to foreground so the service can start) ---
        self.set_status("Starting Tassta...")
        adb.shell("input keyevent KEYCODE_WAKEUP")
        adb.shell("wm dismiss-keyguard")
        adb.shell(f"monkey -p {pkg} -c android.intent.category.LAUNCHER 1")
        time.sleep(3)
        self.wait_app_front(pkg, 8)  # clears any popup that opened on first start

        # --- drop the settings file before login, so the main screen picks it up ---
        settings_pushed = False
        if self.s["apply"].get():
            settings_pushed = self.push_settings_file(pkg)

        # --- primary login: Tassta service API ---
        self.set_status("Logging in via Tassta API...")
        extras = (f"--es server {sh_quote(server)} --ei port {port} "
                  f"--es username {sh_quote(user)} --es password {sh_quote(pw)} "
                  f"--ez autologin {str(self.autologin_var.get()).lower()} "
                  f"--ez autostart {str(self.autologin_var.get()).lower()} "
                  + (f"--ez usealias {str(self.s['name_alias'].get()).lower()} " if self.s["apply"].get() else "") +
                  f""
                  f"--ez savePassword true --ez restoresession true --ez allowLogCrashlytics false")
        comp = f"{pkg}/{SERVICE_CLASS}"
        for action, ex in (("com.tassta.api.configure", extras), ("com.tassta.api.login", "")):
            out = self.start_service(comp, action, ex)
            self.log(f"{action.split('.')[-1]}: {out.strip() or 'sent'}")
            time.sleep(3)

        if self.wait_logged_in(pkg, 25):
            self.log("Login confirmed - app has left the login screen.")
            return self.after_login(pkg, settings_pushed)

        # --- fallback: type into the login screen ---
        self.log("Still on the login screen - trying screen automation fallback...")
        self.set_status("Filling login form on screen...")
        if self.ui_login(pkg, user, pw, server, port) and self.wait_logged_in(pkg, 25):
            self.log("Login confirmed via screen automation.")
            return self.after_login(pkg, settings_pushed)
        self.log("Could not confirm login. Check the phone screen (wrong password/server, or no network?).")
        return False

    # ---------- device admins ----------
    def active_admins(self, pkg):
        """Return the set of this app's device admin classes that are switched on."""
        _, out = self.adb.shell("dumpsys device_policy", timeout=30)
        active = set()
        for cls in DEVICE_ADMINS:
            # phones print the short form "pkg/.Class"; some print the full "pkg/pkg.Class"
            short = cls[len(pkg):] if cls.startswith(pkg + ".") else cls
            if re.search(re.escape(f"{pkg}/{short}") + r"[\s:}]", out) or \
               re.search(re.escape(f"{pkg}/{cls}") + r"[\s:}]", out):
                active.add(cls)
        return active

    def enable_device_admins(self, pkg):
        self.set_status("Turning on device admins...")
        active = self.active_admins(pkg)
        ok = True
        for cls, label in DEVICE_ADMINS.items():
            if cls in active:
                self.log(f"Device admin '{label}' is already on.")
                continue
            _, out = self.adb.shell(f"dpm set-active-admin --user current {sh_quote(pkg + '/' + cls)}")
            if "Success" in out:
                self.log(f"Device admin '{label}' turned on.")
            else:
                self.log(f"Device admin '{label}' could not be turned on: {out.strip()}  "
                         "-> turn it on by hand in Settings > Security > Device admin apps.")
                ok = False
        return ok

    def remove_device_admins(self, pkg):
        """Switch off this app's device admins so it can be uninstalled. Returns True when none are left on."""
        active = self.active_admins(pkg)
        if not active:
            return True
        self.set_status("Turning off device admins before uninstall...")
        # 1. ADB command. Android only allows this for test builds, so it will most likely be refused.
        for cls in active:
            _, out = self.adb.shell(f"dpm remove-active-admin --user current {sh_quote(pkg + '/' + cls)}")
            self.log(f"remove-active-admin {DEVICE_ADMINS[cls]}: {out.strip() or 'sent'}")
        time.sleep(1)
        active = self.active_admins(pkg)
        # 2. Fallback: tap "Deactivate" in Settings > Device admin apps.
        if active:
            self.log("ADB could not turn them off - trying through the Settings screen...")
            self.remove_admins_ui(active)
            time.sleep(1)
            active = self.active_admins(pkg)
        if active:
            names = " and ".join(DEVICE_ADMINS[c] for c in active)
            self.log(f"Could not turn off {names}. Turn {'them' if len(active) > 1 else 'it'} off by hand in Settings > Security > "
                     "Device admin apps, then press INSTALL + LOGIN again.")
            return False
        self.log("Device admins turned off.")
        return True

    def remove_admins_ui(self, classes):
        adb = self.adb
        w, h = self.screen_size()
        adb.shell("input keyevent KEYCODE_WAKEUP")
        adb.shell("wm dismiss-keyguard")
        for cls in classes:
            label = DEVICE_ADMINS[cls]
            adb.shell("am start -n " + sh_quote("com.android.settings/.Settings$DeviceAdminSettingsActivity"))
            time.sleep(2)
            row = None
            for _ in range(5):
                root = self.dump_ui()
                row = self.find_text(root, label) if root is not None else None
                if row is not None:
                    break
                adb.shell(f"input swipe {w // 2} {int(h * 0.75)} {w // 2} {int(h * 0.30)} 300")
                time.sleep(0.8)
            if row is None:
                self.log(f"Device admin: '{label}' not found on the Device admin apps screen.")
                continue
            self.tap(row)
            time.sleep(1.5)
            for _ in range(2):  # the button, then a possible "are you sure" dialog
                root = self.dump_ui()
                btn = self.find_text(root, "Deactivate this device admin app", "Deactivate this device admin",
                                     "Deactivate", "Turn off", "OK") if root is not None else None
                if btn is None:
                    break
                self.log(f"Device admin: tapping '{btn.get('text') or btn.get('content-desc')}' for {label}")
                self.tap(btn)
                time.sleep(1.2)
        adb.shell("input keyevent KEYCODE_HOME")

    # ---------- Tassta app settings ----------
    def build_settings_json(self):
        s = self.s
        return {
            "name_alias_enable": s["name_alias"].get(),
            "select_orientation": ORIENTATIONS[s["orientation"].get()],
            "use_audio_sound_n_voice_same_output": s["same_output"].get(),
            "mic_volume_level": VOLUME_LEVELS[s["mic_volume"].get()],
            "volume_level": VOLUME_LEVELS[s["volume"].get()],
        }

    def push_settings_file(self, pkg):
        """Put tflex_settings.json where Tassta looks for it."""
        self.set_status("Copying settings file to phone...")
        data = self.build_settings_json()
        local = os.path.join(SCRIPT_DIR, SETTINGS_FILE_NAME)
        with open(local, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        remote_dir = SETTINGS_FILE_DIR.format(pkg=pkg)
        self.adb.shell(f"mkdir -p {remote_dir}")
        self.adb.shell("logcat -c")  # so we can spot Tassta's "applied" log line later
        _, out = self.adb.run("push", local, f"{remote_dir}/{SETTINGS_FILE_NAME}", timeout=60)
        try:
            os.remove(local)
        except OSError:
            pass
        if "pushed" in out or "1 file" in out:
            self.log(f"Settings file copied: {json.dumps(data)}")
            return True
        self.log("Could not copy settings file: " + out.strip())
        return False

    def settings_applied(self, pkg):
        remote = f"{SETTINGS_FILE_DIR.format(pkg=pkg)}/{SETTINGS_FILE_NAME}"
        _, out = self.adb.shell(f"ls {remote} 2>&1")
        if "No such file" in out:
            return True  # Tassta deletes the file after applying it
        _, log = self.adb.shell("logcat -d 2>/dev/null | grep 'file=tflex_settings.json' | tail -3", timeout=30)
        return "done file=tflex_settings.json" in log

    def wait_settings_applied(self, pkg, seconds):
        end = time.time() + seconds
        while time.time() < end:
            if self.settings_applied(pkg):
                return True
            time.sleep(2)
        return False

    def set_remote_control(self, pkg):
        s = self.s
        b = lambda v: str(v.get()).lower()
        # remoteAudio -> "remote audio", remoteVideo -> "remote video", remotePicture -> "remote camera"
        cmd = (f"am broadcast -f 32 -n {pkg}/{API_RECEIVER_CLASS} -a com.tassta.api.remote.listening "
               f"--ez remoteAudioAcceptAlways {b(s['rc_audio'])} "
               f"--ez remoteVideoAcceptAlways {b(s['rc_video'])} "
               f"--ez remotePictureAcceptAlways {b(s['rc_camera'])}")
        _, out = self.adb.shell(cmd)
        ok = "Broadcast completed" in out
        self.log("Remote Control settings " + ("sent." if ok else "may have failed: " + out.strip()))
        return ok

    def after_login(self, pkg, settings_pushed):
        if not self.s["apply"].get():
            return True
        self.set_status("Applying Tassta settings...")
        ok = self.set_remote_control(pkg)
        if settings_pushed:
            if self.wait_settings_applied(pkg, 15):
                self.log("Settings file applied by Tassta (Name Alias, orientation, audio, volumes).")
            else:
                self.log("Settings file not picked up yet - restarting Tassta once...")
                self.adb.shell(f"am force-stop {pkg}")
                time.sleep(1)
                self.adb.shell(f"monkey -p {pkg} -c android.intent.category.LAUNCHER 1")
                time.sleep(5)
                if not self.wait_logged_in(pkg, 10):
                    self.start_service(f"{pkg}/{SERVICE_CLASS}", "com.tassta.api.login", "")
                    self.wait_logged_in(pkg, 20)
                if self.wait_settings_applied(pkg, 20):
                    self.log("Settings file applied by Tassta after restart.")
                else:
                    self.log("Tassta did not apply the settings file - set those options manually.")
                    ok = False
        font = self.s["font_size"].get()
        if font in FONT_SIZES[1:]:
            if not self.set_font_size_ui(pkg, font):
                self.log(f"Font Size: please set '{font}' manually (Settings > Font Size).")
                ok = False
        return ok

    # ---------- Font Size via screen (no API/file support for it) ----------
    @staticmethod
    def find_text(root, *texts):
        want = {t.lower() for t in texts}
        for n in root.iter("node"):
            if (n.get("text") or "").strip().lower() in want or \
               (n.get("content-desc") or "").strip().lower() in want:
                return n
        return None

    def screen_size(self):
        _, out = self.adb.shell("wm size")
        m = re.findall(r"(\d+)x(\d+)", out)
        return (int(m[-1][0]), int(m[-1][1])) if m else (1080, 2160)

    def set_font_size_ui(self, pkg, label):
        self.set_status(f"Setting Font Size to {label} on screen...")
        adb = self.adb
        w, h = self.screen_size()
        adb.shell("input keyevent KEYCODE_WAKEUP")
        adb.shell(f"monkey -p {pkg} -c android.intent.category.LAUNCHER 1")
        time.sleep(3)

        # 1. open the side menu and tap "Settings"
        root = self.dump_ui()
        node = self.find_text(root, "Settings") if root is not None else None
        if node is None and root is not None:
            menu = next((n for n in root.iter("node")
                         if re.search(r"navigation|drawer|menu", n.get("content-desc") or "", re.I)), None)
            if menu is not None:
                self.tap(menu)
            else:
                adb.shell(f"input swipe 5 {h // 2} {int(w * 0.7)} {h // 2} 300")  # swipe in from left edge
            time.sleep(1.5)
            root = self.dump_ui()
            node = self.find_text(root, "Settings") if root is not None else None
        if node is None:
            self.log("Font Size: could not find 'Settings' in the app menu.")
            return False
        self.tap(node)
        time.sleep(2)

        # 2. find "Font Size" (jump straight to the remembered spot first), tap it, pick the option
        known = self.cfg.get("font_swipes")
        if isinstance(known, int) and known > 0:
            for _ in range(known):
                self.swipe_list(w, h, up=False)
                time.sleep(0.25)
            time.sleep(0.4)
            root = self.timed_dump("after jump")
            if root is not None and self.find_text(root, "Font Size") is not None:
                return self.pick_font(root, label, known, "remembered spot")
            self.log(f"Font Size not at the remembered spot ({known} swipes) - searching from the top.")
            for _ in range(known + 2):
                self.swipe_list(w, h, up=True)
                time.sleep(0.25)
            time.sleep(0.4)

        last_texts, unchanged = None, 0
        for swipes in range(15):
            root = self.timed_dump(f"swipe {swipes}")
            if root is None:
                time.sleep(1)
                continue
            texts = [n.get("text") for n in root.iter("node") if n.get("text")]
            unchanged = unchanged + 1 if texts == last_texts else 0
            if unchanged >= 2:
                break  # screen did not move after 2 swipes = reached the bottom of the list
            last_texts = texts
            if any(n.get("password") == "true" for n in root.iter("node")):
                self.log("Font Size: Tassta settings are password-protected - set it manually.")
                adb.shell("input keyevent KEYCODE_BACK")
                return False
            if self.find_text(root, "Font Size") is not None:
                return self.pick_font(root, label, swipes, "search")
            self.swipe_list(w, h, up=False)
            time.sleep(0.5)
        self.log("Font Size: setting not found on the Settings screen.")
        adb.shell("input keyevent KEYCODE_BACK")
        return False

    def swipe_list(self, w, h, up=False):
        # steady swipe (no fling) from 80% to 20% of the screen
        y1, y2 = (int(h * 0.20), int(h * 0.80)) if up else (int(h * 0.80), int(h * 0.20))
        self.adb.shell(f"input swipe {w // 2} {y1} {w // 2} {y2} 250")

    def timed_dump(self, where):
        t = time.time()
        root = self.dump_ui()
        self.log(f"  (screen read {where}: {time.time() - t:.1f}s)")
        return root

    def pick_font(self, root, label, swipes, how):
        adb = self.adb
        self.tap(self.find_text(root, "Font Size"))
        time.sleep(1.2)
        root = self.dump_ui()
        opt = self.find_text(root, label) if root is not None else None
        if opt is None:
            self.log(f"Font Size: option '{label}' not found in the list.")
            adb.shell("input keyevent KEYCODE_BACK")
            return False
        self.tap(opt)
        time.sleep(1)
        self.log(f"Font Size set to {label} (found after {swipes} swipe(s), {how}).")
        if self.cfg.get("font_swipes") != swipes:
            self.remember("font_swipes", swipes)
        adb.shell("input keyevent KEYCODE_BACK")
        return True

    def remember(self, key, value):
        """Save one value into the config file without touching the rest (safe from the worker thread)."""
        self.cfg[key] = value
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}
        data[key] = value
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            self.log(f"(Could not save {key}: {e})")

    def start_service(self, comp, action, extras):
        _, out = self.adb.shell(f"am startservice -n {comp} -a {action} {extras}")
        if "Error" in out or "not allowed" in out.lower() or "Exception" in out:
            # Android 8+ background restriction: retry as foreground service
            _, out = self.adb.shell(f"am start-foreground-service -n {comp} -a {action} {extras}")
        # never echo the password into the log
        return out.replace(self.pass_var.get(), "******") if self.pass_var.get() else out

    def focused_activity(self):
        _, out = self.adb.shell("dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'", timeout=20)
        return out

    def wait_logged_in(self, pkg, seconds, relogin=True):
        end = time.time() + seconds
        stuck = 0      # popups in a row that would not go away
        restarts = 0
        while time.time() < end:
            focus = self.focused_activity()
            if self.screen_off_or_locked(focus):
                self.handle_lock(focus)
                continue
            if self.popup_in_front(focus):
                if self.clear_popup(pkg, focus):
                    stuck = 0
                else:
                    stuck += 1
                if stuck >= 3 and restarts < 2:
                    restarts += 1
                    stuck = 0
                    self.log(f"Popup will not close - restarting Tassta (restart {restarts} of 2)...")
                    self.restart_app(pkg)
                    if relogin:
                        out = self.start_service(f"{pkg}/{SERVICE_CLASS}", "com.tassta.api.login", "")
                        self.log(f"login (after restart): {out.strip() or 'sent'}")
                    end = max(end, time.time() + 15)  # give the restarted app time
                time.sleep(1)
                continue
            if pkg in focus and not any(h in focus for h in LOGIN_ACTIVITY_HINTS):
                return True
            time.sleep(2)
        self.log("Current screen: " + " | ".join(l.strip() for l in self.focused_activity().splitlines()))
        return False

    # ---------- screen on / lock screen ----------
    LOCK_WINDOWS = ("NotificationShade", "Keyguard", "StatusBar", "LockScreen", "AOD", "Dream")

    def keep_screen_on(self):
        """Stop the screen timing out while USB is plugged in. The old value is put back when the job ends."""
        _, old = self.adb.shell("settings get global stay_on_while_plugged_in", timeout=15)
        old = old.strip()
        self._old_stayon = old if old.isdigit() else "0"
        if self._old_stayon in ("0", "1", "4", "5"):  # USB bit (2) not set yet
            self.adb.shell(f"settings put global stay_on_while_plugged_in {int(self._old_stayon) | 2}")
            self.log("Screen kept on while USB is plugged in (put back at the end).")
        self.wake_unlock()

    def restore_stay_awake(self):
        old = getattr(self, "_old_stayon", None)
        if old is None:
            return
        try:
            self.adb.shell(f"settings put global stay_on_while_plugged_in {old}", timeout=15)
        except Exception:
            pass
        self._old_stayon = None

    def wake_unlock(self):
        self.adb.shell("input keyevent KEYCODE_WAKEUP")
        self.adb.shell("wm dismiss-keyguard")
        time.sleep(0.6)

    def screen_off_or_locked(self, focus):
        cur, _ = self.focus_parts(focus)
        if any(k.lower() in cur.lower() for k in self.LOCK_WINDOWS):
            return True
        if not self.popup_in_front(focus):
            return False  # Tassta itself is in front - no need to ask the power service
        return self.screen_off_or_locked_power()

    def handle_lock(self, focus):
        """Wake and unlock instead of treating the lock screen as a popup (never restarts the app)."""
        self.wake_unlock()
        focus = self.focused_activity()
        cur, _ = self.focus_parts(focus)
        if "NotificationShade" in cur and not self.screen_off_or_locked_power():
            self.adb.shell("input keyevent KEYCODE_BACK")  # pulled-down notification panel: close it
            time.sleep(0.5)
            focus = self.focused_activity()
        if self.screen_off_or_locked(focus):
            self._lock_tries = getattr(self, "_lock_tries", 0) + 1
            if self._lock_tries == 3:
                self.log("Phone stays on the lock screen - it probably has a PIN/pattern. "
                         "Unlock it on the phone (or remove the screen lock) so the tool can continue.")
            time.sleep(2)
        else:
            self._lock_tries = 0

    def screen_off_or_locked_power(self):
        _, power = self.adb.shell("dumpsys power | grep -m1 mWakefulness=", timeout=15)
        return "Asleep" in power or "Dozing" in power

    # ---------- popups ----------
    POPUP_BUTTONS = ("allow", "ok", "okay", "accept", "agree", "continue", "while using the app",
                     "allow all the time", "only this time", "got it", "close", "dismiss", "later",
                     "not now", "skip", "next", "done", "wait")

    @staticmethod
    def focus_parts(focus):
        """Return (window with focus, app activity) from the dumpsys lines."""
        cur = re.search(r"mCurrentFocus=Window\{\S+ \S+ ([^}]*)\}", focus)
        app = re.search(r"mFocusedApp=.*?(\S+/\S+?)[\s}]", focus)
        return (cur.group(1).strip() if cur else ""), (app.group(1) if app else "")

    def popup_in_front(self, focus):
        """True when the focused window is not the app's own screen (a dialog, permission prompt, system popup)."""
        cur, app = self.focus_parts(focus)
        if not cur or cur == "null":
            return False  # nothing focused yet (screen changing) - not a popup
        if app and app.split("/")[-1].lstrip(".") in cur:
            return False  # the app's own screen has focus
        return True  # a dialog, permission prompt or another app's window is on top

    def clear_popup(self, pkg, focus):
        """Try to close the popup. Returns True if something was tapped/pressed."""
        cur, _ = self.focus_parts(focus)
        root = self.dump_ui()
        texts = []
        btn = None
        if root is not None:
            for n in root.iter("node"):
                t = (n.get("text") or "").strip()
                if t:
                    texts.append(t)
                if btn is None and n.get("clickable") == "true" and t.lower() in self.POPUP_BUTTONS:
                    btn = n
        shown = " | ".join(texts[:8])[:200]
        self.log(f"Popup on screen [{cur}]: {shown or '(no text)'}")
        if btn is not None:
            self.log(f"Popup: tapping '{btn.get('text')}'")
            self.tap(btn)
        else:
            self.log("Popup: no known button - pressing Back")
            self.adb.shell("input keyevent KEYCODE_BACK")
        time.sleep(1)
        return not self.popup_in_front(self.focused_activity())

    def restart_app(self, pkg):
        self.adb.shell(f"am force-stop {pkg}")
        time.sleep(1)
        self.adb.shell(f"monkey -p {pkg} -c android.intent.category.LAUNCHER 1")
        time.sleep(4)

    def wait_app_front(self, pkg, seconds):
        """Wait for Tassta to be in front, closing popups on the way."""
        end = time.time() + seconds
        while time.time() < end:
            focus = self.focused_activity()
            if self.screen_off_or_locked(focus):
                self.handle_lock(focus)
                continue
            if self.popup_in_front(focus):
                self.clear_popup(pkg, focus)
                continue
            if pkg in focus:
                return True
            time.sleep(1)
        return False

    # ---------- screen automation fallback ----------
    def dump_ui(self):
        # fast way: print the screen layout straight back in one ADB call
        _, xml = self.adb.shell("uiautomator dump /dev/tty", timeout=30)
        if "<?xml" not in xml:
            # some phones refuse /dev/tty - use the slower file method
            self.adb.shell("uiautomator dump /sdcard/tassta_ui.xml", timeout=30)
            _, xml = self.adb.shell("cat /sdcard/tassta_ui.xml", timeout=20)
        start = xml.find("<?xml")
        if start < 0:
            return None
        try:
            return ET.fromstring(xml[start:xml.rfind(">") + 1])
        except ET.ParseError:
            return None

    @staticmethod
    def center(node):
        x1, y1, x2, y2 = map(int, re.findall(r"\d+", node.get("bounds", "[0,0][0,0]")))
        return (x1 + x2) // 2, (y1 + y2) // 2

    def tap(self, node):
        x, y = self.center(node)
        self.adb.shell(f"input tap {x} {y}")
        time.sleep(0.4)

    def type_into(self, node, text):
        self.tap(node)
        cur = node.get("text", "") or ""
        self.adb.shell("input keyevent KEYCODE_MOVE_END")
        dels = max(len(cur), 40)
        self.adb.shell("input keyevent " + " ".join(["KEYCODE_DEL"] * dels))
        # 'input text' needs spaces as %s
        self.adb.shell("input text " + sh_quote(str(text).replace(" ", "%s")))
        time.sleep(0.3)

    def ui_login(self, pkg, user, pw, server, port):
        self.wake_unlock()
        for attempt in range(4):
            root = self.dump_ui()
            if root is None:
                time.sleep(2)
                continue
            nodes = {n.get("resource-id", "").split("/")[-1]: n for n in root.iter("node")}
            if "editTextUsername" not in nodes and "etUsername" not in nodes:
                # maybe a dialog is in the way - press a harmless confirm button
                for n in root.iter("node"):
                    t = (n.get("text") or "").strip().lower()
                    if n.get("clickable") == "true" and t in ("allow", "ok", "accept", "agree", "continue",
                                                               "while using the app", "allow all the time",
                                                               "only this time", "got it", "next", "skip"):
                        self.log(f"Dismissing dialog: '{n.get('text')}'")
                        self.tap(n)
                        break
                else:
                    self.adb.shell(f"monkey -p {pkg} -c android.intent.category.LAUNCHER 1")
                time.sleep(2)
                continue
            fields = [("editTextServer", server), ("editTextPort", port),
                      ("editTextUsername", user), ("etUsername", user),
                      ("editTextPassword", pw), ("etPassword", pw)]
            done = set()
            for rid, val in fields:
                key = "user" if "sername" in rid else "pass" if "assword" in rid else rid
                if rid in nodes and key not in done:
                    self.type_into(nodes[rid], val)
                    done.add(key)
                    self.log(f"Filled {rid}")
            self.adb.shell("input keyevent KEYCODE_ESCAPE")  # hide keyboard
            time.sleep(0.5)
            root = self.dump_ui() or root
            btn = next((n for n in root.iter("node") if n.get("resource-id", "").endswith("/btnSignIn")), None)
            if btn is None:
                btn = next((n for n in root.iter("node") if (n.get("text") or "").strip().lower()
                            in ("sign in", "login", "log in", "connect")), None)
            if btn is None:
                self.log("Sign-in button not found on screen.")
                return False
            self.tap(btn)
            self.log("Tapped Sign in.")
            return True
        self.log("Login form not found on screen.")
        return False


if __name__ == "__main__":
    App().mainloop()
