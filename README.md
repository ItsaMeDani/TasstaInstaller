# Tassta Quick Installer

One click: install the Tassta PTT APK on an i.safe IS440.1 over USB and log it in.

> **Tested only with:**
> - Phone: **i.safe MOBILE IS440.1**
> - App: **Tassta PTT 5.6.90.2** (`com.tassta.flex`)
>
> Other phones or Tassta versions may not work. The login and settings features rely on how this Tassta version works inside, and a newer version could change that.

## One-time setup (laptop)
1. Install Python 3 from python.org (tick **Add python.exe to PATH**).
2. Double-click **Start Tassta Installer.bat**.
3. If it says *ADB not found*, click **Download ADB** (it gets Google's official platform-tools into this folder).

## One-time setup (each phone)
1. Settings > About phone > tap **Build number** 7 times (turns on Developer options).
2. Settings > System > Developer options > turn on **USB debugging**.
3. Plug in USB. On the phone, tick **Always allow from this computer** and tap **Allow**.

## How to use tool
1. Plug in, press **Refresh**, choose the APK version, check login details.
2. Press **INSTALL + LOGIN**. Wait for the green "DONE".
3. **Login only** = skip the install and just log in again (e.g. a different user).


===================================================

# Misc info

## What it does
- `adb install -r -g` installs/updates the app and grants all runtime permissions, so the "allow Files to install apps" prompt never shows up.
- Allows "display over other apps" (Tassta checks this before it logs in) and, if ticked, turns off battery optimisation.
- Logs in through Tassta's own service API (`com.tassta.api.configure` + `com.tassta.api.login`). I found this inside APK v5.6.90.2.
- If the app is still on the login screen after ~25 s, it types into the login fields on screen and taps Sign in.
- **Popups:** while waiting, if a popup covers Tassta (permission question, app dialog, system message), the tool writes what it says in the log, then taps a safe button (Allow, OK, Got it, Close, Later...) or presses Back. If the popup still won't close after 3 tries, it restarts Tassta and sends the login again (at most 2 restarts).
- **Screen:** while it runs, the tool keeps the phone's screen on as long as USB is plugged in (Android's "stay awake while charging" setting for USB), and puts the old setting back at the end. Before every on-screen step it wakes and unlocks the phone. The lock screen is never mistaken for a popup, so it never causes a restart. Unlocking only works on phones **without a PIN/pattern** - if a phone has one, unlock it by hand when the log asks.
- If **Turn on device admins** is ticked, it switches on the two device admin apps that come with Tassta: **TASSTA** and **Samsung device admin** (`dpm set-active-admin`).

## Device admins (TASSTA + Samsung device admin)
Found inside APK v5.6.90.2:
- Both ask for **no** device admin powers (no screen lock, no wipe).
- **TASSTA** only logs when it is switched on or off. The main real effect: Android will not let the app be uninstalled while it is on.
- **Samsung device admin** is for Samsung Knox (taking over the hardware PTT / side keys). The app only uses it when the phone maker is Samsung, so on the IS440.1 it does nothing.
- They do **not** turn on kiosk mode. That needs "device owner", which is different.

**Clean install with device admins on:** the tool turns them off first. It tries `dpm remove-active-admin`, but Android only allows that for test builds, so it will most likely fall back to tapping **Deactivate** in Settings > Device admin apps. If that also fails, the log tells you to turn them off by hand (Settings > Security > Device admin apps) and run it again.

## Tassta app settings (section 4)
| Setting | How the tool sets it |
|---|---|
| Use Name Alias, Screen Orientation, Event and Voice in same output, Mic Volume level, Volume level | Copies `tflex_settings.json` to `Android/data/com.tassta.flex/files/Download/` before login. Tassta applies it when the main screen opens, then deletes it. The tool checks that the file was used. |
| Remote Control (accept remote audio / camera / video) | Tassta broadcast `com.tassta.api.remote.listening` |
| Font Size | No file or API option exists for it, so the tool taps menu > Settings > Font Size > your choice. Best-effort: if it fails, the log tells you to set it by hand. |

Volume "Normal / Higher / Highest" = 1 / 1.5 / 2 (the app's own values).

## Troubleshooting: phone shows in "This PC" but not in the tool
"This PC" uses MTP (file transfer). ADB is a separate USB connection, so seeing the phone in Explorer does not mean ADB can see it.
1. **USB debugging on?** Check Developer options > USB debugging. Some phones turn it off after a reboot or update.
2. **Allow prompt:** unplug and plug back in, then unlock the phone. Tap **Allow** on "Allow USB debugging?" (tick Always allow).
   No prompt? In Developer options, tap **Revoke USB debugging authorisations** and replug.
3. **Driver:** open Device Manager while the phone is plugged in.
   - "ADB Interface" / "Android Composite ADB Interface" with no warning = OK.
   - Shows under "Other devices" with a yellow "!" = driver missing. Download the Google USB Driver
     (https://developer.android.com/studio/run/win-usb) and unzip it. Right-click the device > Update driver >
     Browse my computer > Let me pick > Have Disk > choose `android_winusb.inf` > **Android ADB Interface**.
     Or ask i.safe MOBILE / your supplier for the IS440.1 USB driver.
4. Try another cable or port. Some cables are charge-only or flaky.

**Stop having to pick File Transfer every time:** Developer options > **Default USB configuration** > File transfer.
(ADB usually works in any USB mode once debugging is on, so this is only for convenience.)

## Notes
- APKs are read from `..\APKs` by default. Use **Browse...** to choose another folder.
- Settings are saved in `tassta_installer_config.json`. The password is only saved if you tick "Remember password", and it is stored as **plain text**.
- **Clean install** uninstalls first. Use it when going back to an older version or when the signature is different. It wipes the app's data on the phone.
- The password is never written to the log window.
