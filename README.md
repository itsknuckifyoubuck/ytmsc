# YTMSC

A portable, single-file desktop music downloader for **YouTube Music**, **SoundCloud**, and **YouTube Beats** with automatic **MP3 conversion**, **ID3v2.3 metadata normalization**, and structured library organization.

## Features

- **Multi-platform support** — download tracks, albums, EPs, and sets from **YouTube Music** and **SoundCloud**, plus standalone **YouTube Beats** in highest-quality MP3.
- **Clean ID3v2.3 tagging** — automatically parses featured artists (`feat.`, `ft.`, `with`), removes `[prod. ...]` and video noise tags, and sets consistent `TIT2`, `TPE1`, `TPE2`, `TALB`, `TRCK`, and `TPOS` frames.
- **Automatic folder organization** — sorts downloads directly into separate **Albums/EPs**, **Singles**, and **Beats** directories.
- **Mix/Radio protection** — automatically strips YouTube Radio/Mix playlist parameters (`list=RD...`) on single-track and beat links to prevent runaway downloads.
- **Browser cookies & self-healing tools** — supports cookie extraction from installed browsers and includes built-in resolution/download of standalone `yt-dlp` and `ffmpeg` binaries.
- **Single-file portability** — available as a standalone **Linux AppImage** (`YTMSC-x86_64.AppImage`) and **Windows executable** (`YTMSC.exe`) with no Python installation required.

## Installation

Download the latest release from the [Releases](https://github.com/itsknuckifyoubuck/ytmsc/releases) page:

### Linux (AppImage)
```bash
chmod +x YTMSC-x86_64.AppImage
./YTMSC-x86_64.AppImage
```

### Windows
Download `YTMSC.exe` and run it directly.

> **Note:** On first launch, if `yt-dlp` or `ffmpeg` are not found in your system `PATH`, you can download them directly from the app into your local user directory (`~/.local/share/YTMSC/bin` on Linux, `%LOCALAPPDATA%\YTMSC\bin` on Windows). Spotify URLs additionally require `spotdl` installed on the system.

## Building from Source

```bash
pip install PyQt6 mutagen pyinstaller
pyinstaller --noconfirm YTMSC_onefile.spec
```

## Disclaimer

This project is intended for personal, educational, and offline archival use only. Please respect copyright laws and the terms of service of the respective platforms.
