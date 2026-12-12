# Third-party notices

Browser2ONVIF itself is proprietary (see [LICENSE](LICENSE)). It includes or builds on the open-source components below,
which stay under their own licenses. Nothing in the Browser2ONVIF license limits the rights those licenses give you.

## FFmpeg (bundled, separate executable)

| | |
|---|---|
| What | `ffmpeg` is shipped as its own executable that Browser2ONVIF starts as a child process (JPEG frames in, H.264 out). It is not linked into the app. |
| License | **GNU LGPL**, built without `--enable-gpl`, `--enable-nonfree` and without libx264 / libx265 / fdk-aac. |
| macOS | FFmpeg **8.1.4**, built from the official source tarball (SHA-256 `8155bdaf6640bfcec206d543a152832d1737a225eb64edf7d9e4f912f0f04bac`) by [`scripts/build_ffmpeg_lgpl.sh`](scripts/build_ffmpeg_lgpl.sh): LGPL **v2.1 or later**, `--disable-gpl --disable-nonfree --disable-version3 --disable-autodetect`, no third-party libraries, Apple VideoToolbox for hardware H.264 (no software H.264 encoder is included on macOS). CI verifies this with `otool -L` ([`scripts/verify_ffmpeg_lgpl_macos.sh`](scripts/verify_ffmpeg_lgpl_macos.sh)). |
| Windows | FFmpeg **n8.1.4** win64 LGPL static build from [FFmpeg-Builds](https://github.com/BtbN/FFmpeg-Builds) (release `autobuild-2026-12-12-12-49`, SHA-256 pinned in `windows/build_win.ps1`). That build is LGPL **v3** and statically includes libraries such as OpenH264 (BSD-2-Clause), AMF and the NVIDIA / Intel video headers; its own `LICENSE.txt` ships next to the app. |
| Source | https://ffmpeg.org/releases/ffmpeg-8.1.4.tar.xz (macOS, with the exact configure line above); build scripts and sources for the Windows binary are at https://github.com/BtbN/FFmpeg-Builds. |
| Your rights | `ffmpeg` is a separate file you may replace with your own LGPL-compatible build (macOS: `Browser2ONVIF.app/Contents/Resources/ffmpeg`; Windows: `vendor\ffmpeg.exe` in the install folder). License texts: `licenses/` inside the app. |
| Note | FFmpeg is a trademark of Fabrice Bellard. The OpenH264 code in the Windows build is compiled from source, so Cisco's patent-license program for its own binaries does not cover it; H.264 patents are the distributor's and user's responsibility in some jurisdictions. Most Windows PCs use the GPU encoders (NVENC / QuickSync / AMF) instead. |

## Bundled in the Windows installer

| Component | License |
|---|---|
| Python runtime (and Tcl/Tk for tkinter message boxes) | PSF License / Tcl-Tk (BSD-style) |
| [PyInstaller](https://pyinstaller.org) bootloader (build tool) | GPL-2.0 **with the bootloader exception**, which allows the resulting app to be distributed under any license |
| [Pillow](https://python-pillow.org) | MIT-CMU (HPND) |
| [PyYAML](https://pyyaml.org) (only if imported at build time) | MIT |
| [Inno Setup](https://jrsoftware.org/isinfo.php) (builds the installer; its setup stub is redistributable) | Inno Setup License |

## Optional, not bundled by the official builds

| Component | License | Used for |
|---|---|---|
| [pywebview](https://pywebview.flowrl.com) | BSD-3-Clause | Native Windows window (Edge WebView2); otherwise Edge / Chrome `--app` mode is used |
| [pystray](https://github.com/moses-palmer/pystray) | **LGPL-3.0** | Windows tray icon; if you add it to a build you must keep it replaceable (PyInstaller one-folder builds do) and ship its license |

## macOS

The macOS app uses only Apple system frameworks (Cocoa, WebKit, ScreenCaptureKit, VideoToolbox, Security) and the
Python 3 standard library. Google Chrome (webpage cameras) is not included and is licensed by Google.
