# YTMSC Portable Packaging & Runtime Notes

## Single-File Build (PyInstaller)

Requirements:
```bash
pip install pyinstaller PyQt6 mutagen
```

Build:
```bash
pyinstaller --noconfirm --clean YTMSC_onefile.spec
```
Output:
- Linux: `dist/YTMSC`
- Windows: `dist/YTMSC.exe`

CI workflow: [build_desktop.yml](.github/workflows/build_desktop.yml) builds both targets on `workflow_dispatch` and `v*` tags.

## Runtime Paths & Self-Heal

- Config:
  - Linux: `~/.config/YTMSC/downloader_config.json` (respects `XDG_CONFIG_HOME`)
  - Windows: `%APPDATA%\YTMSC\downloader_config.json`
- User-managed binaries (`yt-dlp`, `ffmpeg`, `ffprobe`):
  - Linux: `~/.local/share/YTMSC/bin` (respects `XDG_DATA_HOME`)
  - Windows: `%LOCALAPPDATA%\YTMSC\bin`
- Tool lookup order (`_resolve_tool`):
  1. `sys._MEIPASS` / directory next to the executable
  2. User-managed `bin` directory
  3. System `PATH`
- If `yt-dlp` or `ffmpeg` is missing, click **Doplnit chybějící nástroje (yt-dlp / ffmpeg)** in the UI to download official standalone builds (with SHA256 verification for `yt-dlp`).

## `spotdl` Caveats in Single-File Builds

- `spotdl` is **not** bundled into the PyInstaller binary because it pulls a large Python dependency tree (and Spotify API / yt-dlp coupling breaks often when frozen).
- When `spotdl` is not present on `PATH` or next to the executable:
  - **YouTube Music (`ytb`) URLs** (`youtube.com` / `youtu.be`) automatically fall back to `yt-dlp` with MP3 320k/V0 extraction and metadata/thumbnail embedding, preserving the same ID3v2.3 post-processing and folder structure.
  - **Spotify URLs** still require `spotdl` installed in `PATH` (or placed in the user `bin` directory).
