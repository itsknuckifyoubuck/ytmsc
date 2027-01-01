import sys
import os
import re
import uuid
import shutil
import subprocess
import threading
import queue
import urllib.parse
import urllib.request
import hashlib
import zipfile
import tarfile
import tempfile
import webbrowser
import json
import faulthandler
import platform
import traceback
import unicodedata
from datetime import datetime
from pathlib import Path

from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QRadioButton,
    QFileDialog, QTextEdit, QMessageBox, QDialog, QFrame, QComboBox,
    QListWidget, QListWidgetItem, QFormLayout, QSpinBox
)
from PyQt6.QtCore import Qt, pyqtSignal, QObject, QByteArray, QBuffer, QIODevice
from PyQt6.QtGui import QPixmap

from mutagen.id3 import (
    ID3, ID3NoHeaderError, TIT2, TPE1, TPE2, TALB, TRCK, TPOS, APIC
)


def get_config_path() -> Path:
    """Vrátí uživatelsky zapisovatelnou cestu ke konfiguraci mimo složku aplikace."""
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / "YTMSC" / "downloader_config.json"


def get_user_bin_dir() -> Path:
    """Vrátí uživatelskou složku pro stažené binární nástroje (yt-dlp, ffmpeg)."""
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return base / "YTMSC" / "bin"


def get_log_path() -> Path:
    """Vrátí uživatelsky zapisovatelnou cestu k logu (s fallbackem do Path.home())."""
    primary = get_config_path().parent / "ytmsc.log"
    try:
        primary.parent.mkdir(parents=True, exist_ok=True)
        return primary
    except OSError:
        return Path.home() / "ytmsc.log"


_LOG_LOCK = threading.Lock()
_LOG_MAX_BYTES = 2 * 1024 * 1024
_FAULT_LOG_FH = None


def _mask_home(text: str) -> str:
    home = str(Path.home())
    return text.replace(home, "~") if home else text


def append_log_file(line: str):
    """Thread-safe zápis do ytmsc.log s ISO časem a rotací (~2 MB -> ytmsc.log.1)."""
    ts = datetime.now().isoformat(timespec="seconds")
    msg = str(line).rstrip("\r\n")
    entry = f"[{ts}] {msg}\n"
    with _LOG_LOCK:
        log_path = get_log_path()
        try:
            if log_path.exists() and log_path.stat().st_size >= _LOG_MAX_BYTES:
                backup = log_path.with_name(f"{log_path.name}.1")
                os.replace(log_path, backup)
            with open(log_path, "a", encoding="utf-8", errors="replace") as f:
                f.write(entry)
        except OSError:
            pass


def _get_tool_version(tool_path: str | None, args: list[str]) -> str:
    if not tool_path:
        return "missing"
    try:
        kwargs = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "encoding": "utf-8",
            "errors": "ignore",
            "timeout": 4,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        res = subprocess.run([tool_path, *args], **kwargs)
        first_line = (res.stdout or "").strip().splitlines()
        return first_line[0].strip() if first_line else f"exit={res.returncode}"
    except Exception as exc:
        return f"error({exc})"


def log_startup_diagnostics():
    """Zapíše diagnostiku prostředí a nástrojů do ytmsc.log (bez citlivých údajů)."""
    append_log_file(
        f"[STARTUP] OS={platform.system()} {platform.release()} ({platform.machine()}) | "
        f"Python={sys.version.split()[0]} | frozen={getattr(sys, 'frozen', False)}"
    )

    def _probe_tools():
        checks = [
            ("yt-dlp", ["--version"]),
            ("ffmpeg", ["-version"]),
            ("spotdl", ["--version"]),
        ]
        for name, ver_args in checks:
            resolved = _resolve_tool(name)
            masked = _mask_home(resolved) if resolved else "None"
            ver = _get_tool_version(resolved, ver_args)
            append_log_file(f"[TOOL] {name}: path={masked} | version={ver}")

    threading.Thread(target=_probe_tools, daemon=True).start()


def install_crash_handlers():
    """Zachytí neošetřené výjimky GUI, vláken a nativní pády (faulthandler)."""
    global _FAULT_LOG_FH
    orig_sys_hook = sys.excepthook
    orig_thread_hook = threading.excepthook

    def _sys_hook(exc_type, exc_value, exc_tb):
        tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        append_log_file(f"[CRASH] Uncaught exception:\n{tb_text}")
        if orig_sys_hook:
            orig_sys_hook(exc_type, exc_value, exc_tb)

    def _thread_hook(args):
        tname = getattr(args.thread, "name", "unknown")
        tb_text = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
        append_log_file(f"[THREAD CRASH:{tname}] Uncaught exception:\n{tb_text}")
        if orig_thread_hook:
            orig_thread_hook(args)

    sys.excepthook = _sys_hook
    threading.excepthook = _thread_hook

    try:
        log_path = get_log_path()
        _FAULT_LOG_FH = open(log_path, "a", encoding="utf-8", errors="replace")
        faulthandler.enable(file=_FAULT_LOG_FH, all_threads=True)
    except Exception:
        pass


def _resolve_tool(name: str) -> str | None:
    """
    Vyhledá externí nástroj v pořadí:
    (a) sys._MEIPASS / složka vedle spustitelného souboru
    (b) uživatelská bin složka (~/.local/share/YTMSC/bin nebo %LOCALAPPDATA%\\YTMSC\\bin)
    (c) systémová PATH
    """
    candidates = [f"{name}.exe", name] if sys.platform == "win32" else [name]

    search_dirs: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        mp = Path(meipass)
        search_dirs.extend([mp, mp / "bin"])

    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        search_dirs.extend([exe_dir, exe_dir / "bin"])
    else:
        script_dir = Path(__file__).resolve().parent
        search_dirs.extend([script_dir, script_dir / "bin"])

    search_dirs.append(get_user_bin_dir())

    for directory in search_dirs:
        for fname in candidates:
            candidate = directory / fname
            if candidate.is_file() and (sys.platform == "win32" or os.access(candidate, os.X_OK)):
                return str(candidate)

    for fname in candidates:
        found = shutil.which(fname)
        if found:
            return found
    return None


CONFIG_FILE = get_config_path()

# Regulární výrazy pro čištění názvů a extrakci hostů (stejná logika jako při organizaci knihovny)
FEAT_BRACKET_RE = re.compile(
    r"\s*[\(\[]\s*(?:feat\.?|ft\.?|with|\+)\s*([^\)\]]+)[\)\]]",
    re.IGNORECASE,
)
FEAT_INLINE_RE = re.compile(
    r"\s+\b(?:feat\.?|ft\.?)\s+(.+)$",
    re.IGNORECASE,
)
PROD_RE = re.compile(
    r"\s*[\(\[]\s*prod\.?\s+[^\)\]]+[\)\]]",
    re.IGNORECASE,
)
NOISE_TAG_RE = re.compile(
    r"\s*[\(\[]\s*(?:official\s*(?:audio|video|music\s*video|visualizer)|lyrics?|audio|visualizer|hd|hq)\s*[\)\]]",
    re.IGNORECASE,
)
ARTIST_SPLIT_RE = re.compile(
    r"\s*(?:/|,|;|\s+&\s+|\s+x\s+|\s+feat\.?\s+|\s+ft\.?\s+|\s+with\s+)\s*",
    re.IGNORECASE,
)
SC_INDEX_PREFIX_RE = re.compile(r"^(\d{2,3})\s*-\s*(.+)$")


def sanitize_fs_name(name: str, is_title: bool = False) -> str:
    """Převede řetězec na bezpečný název souboru/složky pro Windows i Linux."""
    s = name.strip()
    if is_title:
        s = s.replace("/", " ⧸ ")
    else:
        s = s.replace("/", ", ")
    s = s.replace(":", "-")
    s = re.sub(r'[*?"<>|\\]', "", s)
    s = re.sub(r"\s{2,}", " ", s).strip()
    # Windows neumožňuje tečku ani mezeru na konci názvu složky/souboru
    s = s.rstrip(". ")
    return s or "Unknown"


def _normalize_artist_key(name: str) -> str:
    """Normalizuje Unicode/plnošířkové znaky a dekorativní symboly pro porovnání interpretů."""
    norm = unicodedata.normalize("NFKC", name)
    norm = re.sub(r"[^\w\s]", "", norm, flags=re.UNICODE)
    return re.sub(r"\s+", " ", norm).strip().casefold()


def split_artists(raw_list) -> list[str]:
    """Rozdělí interprety a odstraní duplicity při zachování pořadí."""
    if isinstance(raw_list, str):
        raw_list = [raw_list]
    result = []
    seen = set()
    for item in raw_list:
        normalized_item = unicodedata.normalize("NFKC", str(item))
        for part in ARTIST_SPLIT_RE.split(normalized_item):
            clean = part.strip()
            key = _normalize_artist_key(clean)
            if clean and key and key not in seen:
                seen.add(key)
                result.append(clean)
    return result


def parse_track_title(raw_title: str, known_artists: list[str]) -> tuple[str, list[str]]:
    """
    Vyčistí název skladby:
    - odstraní duplicitní prefix 'Artist - ' (časté u SoundCloudu)
    - vytáhne hosty z (ft. ...), (feat. ...), (with ...), (+...), [+...]
    - odstraní [prod. ...] a (Official Audio)
    Vrací (cisty_title, seznam_extrahovanych_hostu).
    """
    title = raw_title.strip()

    # Odstranění prefixu "Artist - " pokud odpovídá některému známému interpretovi
    if " - " in title:
        prefix, rest = title.split(" - ", 1)
        prefix_artists = {a.lower() for a in split_artists(prefix)}
        known_lower = {a.lower() for a in known_artists}
        if prefix_artists and prefix_artists.issubset(known_lower):
            title = rest.strip()

    extracted_guests = []

    def _collect_bracket_guests(match):
        guests_raw = match.group(1)
        extracted_guests.extend(split_artists(guests_raw))
        return ""

    title = FEAT_BRACKET_RE.sub(_collect_bracket_guests, title)

    inline_match = FEAT_INLINE_RE.search(title)
    if inline_match:
        extracted_guests.extend(split_artists(inline_match.group(1)))
        title = title[:inline_match.start()]

    title = PROD_RE.sub("", title)
    title = NOISE_TAG_RE.sub("", title)
    title = re.sub(r"\s{2,}", " ", title).strip()

    return title or raw_title.strip(), extracted_guests


MIX_LIST_PREFIXES = ("RD", "RDAMVM", "RDMM", "RDCLAK")


def sanitize_youtube_url(url: str, platform: str, dl_type: str) -> tuple[str, str | None]:
    """
    Odstraní parametry Radio/Mix playlistu (list=RD..., start_radio, pp) z YouTube watch URL,
    pokud nejde o explicitní stažení reálného alba/playlistu.
    """
    parsed = urllib.parse.urlsplit(url)
    host = parsed.netloc.lower()
    if not any(h in host for h in ("youtube.com", "youtu.be")):
        return url, None

    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    list_vals = query.get("list", [])
    if not list_vals:
        return url, None

    list_id = list_vals[0]
    is_mix = list_id.upper().startswith(MIX_LIST_PREFIXES)
    is_watch = parsed.path.rstrip("/") == "/watch" or "v" in query or "youtu.be" in host
    is_real_album_mode = (platform == "ytb" and dl_type == "album" and not is_mix)

    if is_mix and (is_watch or platform == "yt_beat" or dl_type == "single") and not is_real_album_mode:
        for param in ("list", "start_radio", "pp"):
            query.pop(param, None)
        new_query = urllib.parse.urlencode(query, doseq=True)
        cleaned = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_query, parsed.fragment))
        return cleaned, f"[WARNING] Stripped YouTube Mix/Radio params (list={list_id})."

    return url, None


def cleanup_orphaned_staging_dirs(dirs: list[str], log_fn=None):
    """Remove orphaned _staging_* directories left over from interrupted runs."""
    seen: set[Path] = set()
    for raw_dir in dirs:
        if not raw_dir:
            continue
        base = Path(raw_dir)
        if base in seen or not base.is_dir():
            continue
        seen.add(base)
        try:
            for entry in base.iterdir():
                if entry.is_dir() and entry.name.startswith("_staging_"):
                    shutil.rmtree(entry, ignore_errors=True)
                    if log_fn:
                        log_fn(f"[CLEANUP] Removed orphaned staging folder: {_mask_home(str(entry))}")
        except OSError:
            pass


def parse_track_num(val: str) -> int:
    try:
        return int(str(val).split("/")[0].strip())
    except (ValueError, IndexError):
        return 9999


class WorkerSignals(QObject):
    log_msg = pyqtSignal(str)
    deps_finished = pyqtSignal(bool, str)
    track_saved = pyqtSignal(str)


class DownloadWorker(threading.Thread):
    def __init__(self, dl_queue, signals):
        super().__init__(daemon=True)
        self.dl_queue = dl_queue
        self.signals = signals

    def log(self, msg):
        self.signals.log_msg.emit(msg)

    def run(self):
        while True:
            task = self.dl_queue.get()
            self.execute_download(task)
            self.dl_queue.task_done()

    def execute_download(self, task):
        url = task["url"]
        platform = task["platform"]  # "ytb", "scdl", "yt_beat"
        dl_type = task["type"]       # "album", "single", "beat"
        browser = task["browser"]

        url, mix_warning = sanitize_youtube_url(url, platform, dl_type)

        if platform == "yt_beat":
            base_dir = task["beats_dir"]
            label = "BEATS (YouTube MP3)"
        elif dl_type == "single":
            base_dir = task["singles_dir"]
            label = "SINGLES"
        else:
            base_dir = task["albums_dir"]
            label = "ALBUMS / EPs"

        try:
            os.makedirs(base_dir, exist_ok=True)
            staging_dir = os.path.join(base_dir, f"_staging_{uuid.uuid4().hex[:8]}")
            os.makedirs(staging_dir, exist_ok=True)
        except OSError:
            staging_dir = tempfile.mkdtemp(prefix="ytmsc_")

        self.log(f"\n[START] Downloading to {label}:")
        if mix_warning:
            self.log(mix_warning)
        self.log(f"-> {url}")

        try:
            ffmpeg_path = _resolve_tool("ffmpeg")
            if not ffmpeg_path:
                self.log("[ERROR] Missing 'ffmpeg'. Click 'Install Tools (yt-dlp / ffmpeg)' or add it to PATH.")
                return

            ffmpeg_dir = str(Path(ffmpeg_path).parent)
            env = os.environ.copy()
            extra_paths = [str(get_user_bin_dir()), ffmpeg_dir]
            env["PATH"] = os.pathsep.join(extra_paths + ([env["PATH"]] if env.get("PATH") else []))
            use_browser_cookies = browser not in ("None", "Žádný", "")

            if platform == "ytb":
                spotdl_path = _resolve_tool("spotdl")
                ytdlp_path = _resolve_tool("yt-dlp")
                if spotdl_path:
                    output_template = os.path.join(staging_dir, "{artists} - {title}.{output-ext}")
                    cmd = [
                        spotdl_path, url,
                        "--bitrate", "320k",
                        "--format", "mp3",
                        "--output", output_template,
                    ]
                    if use_browser_cookies:
                        cmd.extend(["--yt-dlp-args", f"--cookies-from-browser {browser}"])
                        self.log(f"[INFO] Using browser cookies: {browser}")
                        if browser.lower() == "edge" and sys.platform == "win32":
                            self.log("[WARNING] Make sure Microsoft Edge is CLOSED (otherwise it locks cookies).")
                elif ytdlp_path and any(h in url.lower() for h in ("youtube.com", "youtu.be")):
                    self.log("[INFO] spotdl not found, using yt-dlp fallback for YouTube Music.")
                    output_template = os.path.join(
                        staging_dir, "%(playlist_index|0)03d - %(artist,uploader)s - %(title)s.%(ext)s"
                    )
                    cmd = [
                        ytdlp_path,
                        "--ffmpeg-location", ffmpeg_dir,
                        "-x", "--audio-format", "mp3", "--audio-quality", "0",
                        "--embed-metadata", "--embed-thumbnail",
                        "--convert-thumbnails", "jpg",
                        "-o", output_template,
                    ]
                    if dl_type == "single":
                        cmd.append("--no-playlist")
                    cmd.append(url)
                    if use_browser_cookies:
                        cmd.extend(["--cookies-from-browser", browser])
                        self.log(f"[INFO] Using browser cookies: {browser}")
                        if browser.lower() == "edge" and sys.platform == "win32":
                            self.log("[WARNING] Make sure Microsoft Edge is CLOSED (otherwise it locks cookies).")
                else:
                    self.log("[ERROR] Missing 'spotdl' (Spotify URLs require spotdl). Install spotdl to PATH or use a YouTube Music URL with yt-dlp.")
                    return

            elif platform == "scdl":
                ytdlp_path = _resolve_tool("yt-dlp")
                if not ytdlp_path:
                    self.log("[ERROR] Missing 'yt-dlp'. Click 'Install Tools (yt-dlp / ffmpeg)'.")
                    return
                output_template = os.path.join(
                    staging_dir, "%(playlist_index|0)03d - %(uploader)s - %(title)s.%(ext)s"
                )
                cmd = [
                    ytdlp_path,
                    "--ffmpeg-location", ffmpeg_dir,
                    "-x", "--audio-format", "mp3", "--audio-quality", "0",
                    "--embed-metadata", "--embed-thumbnail",
                    "--convert-thumbnails", "jpg",
                    "-o", output_template,
                ]
                if dl_type == "single":
                    cmd.append("--no-playlist")
                cmd.append(url)
                if use_browser_cookies:
                    cmd.extend(["--cookies-from-browser", browser])
                    self.log(f"[INFO] Using browser cookies: {browser}")
                    if browser.lower() == "edge" and sys.platform == "win32":
                        self.log("[WARNING] Make sure Microsoft Edge is CLOSED (otherwise it locks cookies).")

            elif platform == "yt_beat":
                ytdlp_path = _resolve_tool("yt-dlp")
                if not ytdlp_path:
                    self.log("[ERROR] Missing 'yt-dlp'. Click 'Install Tools (yt-dlp / ffmpeg)'.")
                    return
                output_template = os.path.join(staging_dir, "%(title)s.%(ext)s")
                cmd = [
                    ytdlp_path,
                    "--ffmpeg-location", ffmpeg_dir,
                    "--no-playlist",
                    "-f", "bestaudio/best",
                    "-x", "--audio-format", "mp3", "--audio-quality", "0",
                    "--embed-metadata", "--embed-thumbnail",
                    "--convert-thumbnails", "jpg",
                    "-o", output_template,
                    url,
                ]
                if use_browser_cookies:
                    cmd.extend(["--cookies-from-browser", browser])
                    self.log(f"[INFO] Using browser cookies: {browser}")

            popen_kwargs = {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "text": True,
                "cwd": staging_dir,
                "env": env,
                "encoding": "utf-8",
                "errors": "ignore",
            }
            if sys.platform == "win32":
                popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

            process = subprocess.Popen(cmd, **popen_kwargs)

            for line in process.stdout:
                line_clean = line.strip()
                if not line_clean:
                    continue
                if "[download]" in line_clean and "ETA" in line_clean and "%" in line_clean:
                    continue
                self.log(line_clean)

            process.wait()

            if process.returncode == 0:
                mp3s = sorted(Path(staging_dir).rglob("*.mp3"))
                if mp3s:
                    self.log("[POST-PROCESS] Trimming digital silence (-inf dB) & normalizing loudness (-14 LUFS)...")
                    for mp3_file in mp3s:
                        self.normalize_and_trim_mp3(mp3_file, ffmpeg_path)
                self.log("[POST-PROCESS] Normalizing ID3v2.3 tags and folder structure...")
                if platform == "yt_beat":
                    self.finalize_beats(staging_dir, base_dir)
                else:
                    self.finalize_library_tracks(staging_dir, base_dir, dl_type)
                self.log("[DONE] Process completed successfully.")
            else:
                self.log(f"[ERROR] Download failed (Exit code {process.returncode})")

        except Exception as e:
            self.log(f"[CRITICAL ERROR] {str(e)}")
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)

    def normalize_and_trim_mp3(self, mp3_path: Path, ffmpeg_path: str):
        """Ořeže čistě tiché (-inf dB) okraje a normalizuje hlasitost na -14 LUFS."""
        tmp_path = mp3_path.with_name(f".trim_{mp3_path.name}")
        cmd = [
            ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(mp3_path),
            "-af", (
                "silenceremove=start_periods=1:start_threshold=0,"
                "areverse,"
                "silenceremove=start_periods=1:start_threshold=0,"
                "areverse,"
                "loudnorm=I=-14:TP=-1.0:LRA=11"
            ),
            "-map", "0:a", "-map", "0:v?", "-c:v", "copy",
            "-c:a", "libmp3lame", "-b:a", "320k",
            "-map_metadata", "0", "-id3v2_version", "3",
            str(tmp_path),
        ]
        kwargs = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            res = subprocess.run(cmd, **kwargs)
            if res.returncode == 0 and tmp_path.exists() and tmp_path.stat().st_size > 2048:
                os.replace(tmp_path, mp3_path)
            else:
                if tmp_path.exists():
                    tmp_path.unlink()
                self.log(f"[WARNING] Silence trim/normalization skipped for {mp3_path.name}")
        except Exception as exc:
            if tmp_path.exists():
                tmp_path.unlink()
            self.log(f"[WARNING] Silence trim/normalization failed for {mp3_path.name}: {exc}")

    def finalize_beats(self, staging_dir: str, beats_dir: str):
        """Save beats directly into the beats folder with clean titles and basic ID3v2.3 tags."""
        mp3_files = sorted(Path(staging_dir).rglob("*.mp3"))
        if not mp3_files:
            self.log("[WARNING] No MP3 files found in downloaded output.")
            return

        for p in mp3_files:
            try:
                tags = ID3(p)
            except ID3NoHeaderError:
                tags = ID3()

            raw_title = str(tags["TIT2"].text[0]) if "TIT2" in tags and tags["TIT2"].text else p.stem
            raw_artist = list(tags["TPE1"].text) if "TPE1" in tags and tags["TPE1"].text else []

            clean_title = NOISE_TAG_RE.sub("", raw_title).strip() or p.stem
            artists = split_artists(raw_artist)

            tags["TIT2"] = TIT2(encoding=3, text=[clean_title])
            if artists:
                tags["TPE1"] = TPE1(encoding=3, text=artists)
                tags["TPE2"] = TPE2(encoding=3, text=artists)
            tags["TALB"] = TALB(encoding=3, text=["Beats"])
            tags["TRCK"] = TRCK(encoding=3, text=["1/1"])
            tags["TPOS"] = TPOS(encoding=3, text=["1/1"])
            tags.save(p, v2_version=3)

            dest_name = f"{sanitize_fs_name(clean_title, is_title=True)}.mp3"
            dest_path = Path(beats_dir) / dest_name
            if dest_path.exists():
                dest_path.unlink()
            shutil.move(str(p), str(dest_path))
            self.signals.track_saved.emit(str(dest_path))
            self.log(f"   -> Beat saved: {dest_path.name}")

    def finalize_library_tracks(self, staging_dir: str, base_dir: str, dl_type: str):
        """
        Apply library rules:
        - Single: {base_dir}/{Artist1, Artist2}/{Title}.mp3 | Album='Single', Track='1/1'
        - Album/EP: {base_dir}/{AlbumArtist} - {Album}/{Title} (ft. ...).mp3 | Track='X/N', TPOS='1/1'
        """
        mp3_files = sorted(Path(staging_dir).rglob("*.mp3"))
        if not mp3_files:
            self.log("[WARNING] No MP3 files found in downloaded output.")
            return

        records = []
        for p in mp3_files:
            try:
                tags = ID3(p)
            except ID3NoHeaderError:
                tags = ID3()

            # Získání pořadí z prefixu SoundCloudu (pokud existuje)
            stem = p.stem
            sc_idx = 9999
            m_idx = SC_INDEX_PREFIX_RE.match(stem)
            if m_idx:
                sc_idx = int(m_idx.group(1))
                stem = m_idx.group(2).strip()

            raw_title = str(tags["TIT2"].text[0]) if "TIT2" in tags and tags["TIT2"].text else stem
            raw_tpe1 = list(tags["TPE1"].text) if "TPE1" in tags and tags["TPE1"].text else []
            raw_tpe2 = list(tags["TPE2"].text) if "TPE2" in tags and tags["TPE2"].text else []
            raw_album = str(tags["TALB"].text[0]).strip() if "TALB" in tags and tags["TALB"].text else ""
            raw_trck = str(tags["TRCK"].text[0]).strip() if "TRCK" in tags and tags["TRCK"].text else ""

            if not raw_tpe1 and " - " in stem:
                raw_tpe1 = [stem.split(" - ", 1)[0]]

            base_artists = split_artists(raw_tpe1)
            album_artists = split_artists(raw_tpe2)
            clean_title, extra_guests = parse_track_title(raw_title, base_artists + album_artists)

            # Sloučení hlavních interpretů a extrahovaných hostů bez duplicit
            all_artists = split_artists(base_artists + extra_guests)
            if not all_artists:
                all_artists = ["Unknown Artist"]

            track_no = parse_track_num(raw_trck)
            if track_no == 9999:
                track_no = sc_idx

            records.append({
                "path": p,
                "tags": tags,
                "title": clean_title,
                "artists": all_artists,
                "album_artists": album_artists,
                "album": raw_album,
                "track_no": track_no,
            })

        if dl_type == "single":
            for rec in records:
                tags = rec["tags"]
                artists = rec["artists"]
                title = rec["title"]

                tags["TIT2"] = TIT2(encoding=3, text=[title])
                tags["TPE1"] = TPE1(encoding=3, text=artists)
                tags["TPE2"] = TPE2(encoding=3, text=artists)
                tags["TALB"] = TALB(encoding=3, text=["Single"])
                tags["TRCK"] = TRCK(encoding=3, text=["1/1"])
                tags["TPOS"] = TPOS(encoding=3, text=["1/1"])
                tags.save(rec["path"], v2_version=3)

                folder_name = sanitize_fs_name(", ".join(artists), is_title=False)
                file_name = f"{sanitize_fs_name(title, is_title=True)}.mp3"
                dest_dir = Path(base_dir) / folder_name
                dest_dir.mkdir(parents=True, exist_ok=True)
                dest_path = dest_dir / file_name

                if dest_path.exists():
                    dest_path.unlink()
                shutil.move(str(rec["path"]), str(dest_path))
                self.signals.track_saved.emit(str(dest_path))
                self.log(f"   -> Single: {folder_name}/{file_name} | Artist='{'/'.join(artists)}'")

        else:
            # Album / EP
            records.sort(key=lambda r: (r["track_no"], r["title"].lower()))

            # Určení jednotného AlbumArtist napříč celým releasem
            common = set(records[0]["artists"])
            for r in records[1:]:
                common &= set(r["artists"])

            if records[0]["album_artists"]:
                unified_album_artists = records[0]["album_artists"]
            elif common:
                unified_album_artists = [a for a in records[0]["artists"] if a in common]
            else:
                unified_album_artists = [records[0]["artists"][0]]

            album_name = records[0]["album"] or "Unknown Album"
            album_keys = {_normalize_artist_key(a) for a in unified_album_artists}
            total = len(records)

            folder_name = f"{sanitize_fs_name(', '.join(unified_album_artists), is_title=False)} - {sanitize_fs_name(album_name, is_title=False)}"
            dest_dir = Path(base_dir) / folder_name
            dest_dir.mkdir(parents=True, exist_ok=True)

            for idx, rec in enumerate(records, start=1):
                tags = rec["tags"]
                artists = rec["artists"]
                title = rec["title"]
                guests = [a for a in artists if _normalize_artist_key(a) not in album_keys]

                tags["TIT2"] = TIT2(encoding=3, text=[title])
                tags["TPE1"] = TPE1(encoding=3, text=artists)
                tags["TPE2"] = TPE2(encoding=3, text=unified_album_artists)
                tags["TALB"] = TALB(encoding=3, text=[album_name])
                tags["TRCK"] = TRCK(encoding=3, text=[f"{idx}/{total}"])
                tags["TPOS"] = TPOS(encoding=3, text=["1/1"])
                tags.save(rec["path"], v2_version=3)

                clean_file_title = sanitize_fs_name(title, is_title=True)
                if guests:
                    clean_guests = sanitize_fs_name(", ".join(guests), is_title=False)
                    file_name = f"{clean_file_title} (ft. {clean_guests}).mp3"
                else:
                    file_name = f"{clean_file_title}.mp3"

                dest_path = dest_dir / file_name
                if dest_path.exists():
                    dest_path.unlink()
                shutil.move(str(rec["path"]), str(dest_path))
                self.signals.track_saved.emit(str(dest_path))
                self.log(f"   -> [{idx}/{total}] {folder_name}\\{file_name} | Artist='{'/'.join(artists)}'")


def _download_file(url: str, dest: Path, timeout: int = 60):
    req = urllib.request.Request(url, headers={"User-Agent": "YTMSC/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest, "wb") as out:
        shutil.copyfileobj(resp, out)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def download_official_tools(signals: WorkerSignals):
    """Stáhne oficiální standalone binárky yt-dlp a ffmpeg do uživatelské bin složky."""
    bin_dir = get_user_bin_dir()
    bin_dir.mkdir(parents=True, exist_ok=True)
    arch = os.uname().machine.lower() if hasattr(os, "uname") else "x86_64"
    is_arm = arch in ("aarch64", "arm64")

    try:
        if not _resolve_tool("yt-dlp"):
            if sys.platform == "win32":
                asset = "yt-dlp.exe"
                target_name = "yt-dlp.exe"
            elif is_arm:
                asset = "yt-dlp_linux_aarch64"
                target_name = "yt-dlp"
            else:
                asset = "yt-dlp_linux"
                target_name = "yt-dlp"

            base_url = "https://github.com/yt-dlp/yt-dlp/releases/latest/download"
            signals.log_msg.emit(f"[TOOLS] Downloading official {asset}...")
            with tempfile.TemporaryDirectory(prefix="ytmsc_dl_") as tmp:
                tmp_path = Path(tmp)
                sums_file = tmp_path / "SHA2-256SUMS"
                bin_tmp = tmp_path / target_name
                _download_file(f"{base_url}/SHA2-256SUMS", sums_file, timeout=30)
                _download_file(f"{base_url}/{asset}", bin_tmp, timeout=120)

                expected_hash = None
                for line in sums_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].lstrip("*") == asset:
                        expected_hash = parts[0].lower()
                        break

                if not expected_hash:
                    raise RuntimeError(f"Checksum for {asset} not found in SHA2-256SUMS.")
                actual_hash = _sha256_file(bin_tmp)
                if actual_hash != expected_hash:
                    raise RuntimeError(f"SHA256 mismatch for {asset} ({actual_hash} != {expected_hash}).")

                dest = bin_dir / target_name
                shutil.move(str(bin_tmp), str(dest))
                if sys.platform != "win32":
                    os.chmod(dest, 0o755)
            signals.log_msg.emit(f"[TOOLS] yt-dlp saved to: {bin_dir}")

        if not _resolve_tool("ffmpeg"):
            if sys.platform == "win32":
                ff_asset = "ffmpeg-master-latest-win64-gpl.zip"
                wanted = ("ffmpeg.exe", "ffprobe.exe")
            elif is_arm:
                ff_asset = "ffmpeg-master-latest-linuxarm64-gpl.tar.xz"
                wanted = ("ffmpeg", "ffprobe")
            else:
                ff_asset = "ffmpeg-master-latest-linux64-gpl.tar.xz"
                wanted = ("ffmpeg", "ffprobe")

            ff_url = f"https://github.com/yt-dlp/FFmpeg-Builds/releases/download/latest/{ff_asset}"
            signals.log_msg.emit(f"[TOOLS] Downloading official {ff_asset} (may take 15–60s)...")
            with tempfile.TemporaryDirectory(prefix="ytmsc_ff_") as tmp:
                tmp_path = Path(tmp)
                archive = tmp_path / ff_asset
                _download_file(ff_url, archive, timeout=300)

                if ff_asset.endswith(".zip"):
                    with zipfile.ZipFile(archive, "r") as zf:
                        for member in zf.infolist():
                            name = Path(member.filename).name
                            if name in wanted and not member.is_dir():
                                out_path = bin_dir / name
                                with zf.open(member) as src, open(out_path, "wb") as dst:
                                    shutil.copyfileobj(src, dst)
                else:
                    with tarfile.open(archive, "r:xz") as tf:
                        for member in tf.getmembers():
                            name = Path(member.name).name
                            if name in wanted and member.isfile():
                                src = tf.extractfile(member)
                                if src is not None:
                                    out_path = bin_dir / name
                                    with src, open(out_path, "wb") as dst:
                                        shutil.copyfileobj(src, dst)
                                    os.chmod(out_path, 0o755)
            signals.log_msg.emit(f"[TOOLS] ffmpeg saved to: {bin_dir}")

        signals.deps_finished.emit(True, "Tools are ready.")
    except Exception as exc:
        signals.log_msg.emit(f"[TOOLS ERROR] {exc}")
        signals.deps_finished.emit(False, str(exc))


class TagEditorDialog(QDialog):
    """Edit filename, cover art (APIC), and existing ID3 tags in-place without adding extra text frames."""

    EDITABLE_FRAMES = [
        ("TIT2", "Title:"),
        ("TPE1", "Artist:"),
        ("TPE2", "Album Artist:"),
        ("TALB", "Album:"),
        ("TRCK", "Track:"),
        ("TPOS", "Disc:"),
    ]

    COVER_SIZES = {
        "500x500 (MP3 players)": 500,
        "1000x1000": 1000,
        "300x300": 300,
        "Custom": -1,
        "Original": 0,
    }

    def __init__(self, track_path: Path, parent=None):
        super().__init__(parent)
        self.track_path = Path(track_path)
        self.updated_path = str(self.track_path)
        self._raw_new_cover: tuple[str, QPixmap] | None = None
        self._existing_cover: tuple[str, bytes] | None = None
        self.setWindowTitle("Tag Editor")
        self.resize(540, 360)

        try:
            self.tags = ID3(self.track_path)
        except ID3NoHeaderError:
            self.tags = ID3()

        layout = QVBoxLayout(self)

        # Cover art preview + change/resize controls
        lay_cover = QHBoxLayout()
        self.label_cover = QLabel("No Cover")
        self.label_cover.setFixedSize(96, 96)
        self.label_cover.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.label_cover.setStyleSheet("border: 1px solid #6b7280; border-radius: 4px; color: #888;")
        self._load_existing_cover()
        lay_cover.addWidget(self.label_cover)

        lay_cover_ctrl = QVBoxLayout()
        btn_cover = QPushButton("🖼️ Change Cover")
        btn_cover.clicked.connect(self.pick_cover)
        lay_cover_ctrl.addWidget(btn_cover)

        lay_size = QHBoxLayout()
        lay_size.addWidget(QLabel("Cover size:"))
        self.combo_cover_size = QComboBox()
        self.combo_cover_size.addItems(list(self.COVER_SIZES.keys()))
        self.combo_cover_size.setCurrentText("500x500 (MP3 players)")
        self.combo_cover_size.currentTextChanged.connect(self._on_cover_opts_changed)
        lay_size.addWidget(self.combo_cover_size)

        self.spin_cover_w = QSpinBox()
        self.spin_cover_w.setRange(16, 4096)
        self.spin_cover_w.setValue(500)
        self.spin_cover_h = QSpinBox()
        self.spin_cover_h.setRange(16, 4096)
        self.spin_cover_h.setValue(500)
        self.label_cover_x = QLabel("x")
        lay_size.addWidget(self.spin_cover_w)
        lay_size.addWidget(self.label_cover_x)
        lay_size.addWidget(self.spin_cover_h)
        lay_cover_ctrl.addLayout(lay_size)

        lay_mode = QHBoxLayout()
        lay_mode.addWidget(QLabel("Scaling:"))
        self.combo_cover_mode = QComboBox()
        self.combo_cover_mode.addItems(["Fit", "Stretch", "Scale"])
        self.combo_cover_mode.setCurrentText("Fit")
        lay_mode.addWidget(self.combo_cover_mode)
        lay_mode.addStretch(1)
        lay_cover_ctrl.addLayout(lay_mode)

        self._on_cover_opts_changed()
        lay_cover_ctrl.addStretch(1)

        lay_cover.addLayout(lay_cover_ctrl)
        lay_cover.addStretch(1)
        layout.addLayout(lay_cover)

        form = QFormLayout()

        self.input_filename = QLineEdit(self.track_path.stem)
        form.addRow("File (.mp3):", self.input_filename)

        self.frame_inputs: dict[str, QLineEdit] = {}
        for frame_id, label in self.EDITABLE_FRAMES:
            if frame_id in self.tags:
                raw_text = " / ".join(str(x) for x in getattr(self.tags[frame_id], "text", []))
                edit = QLineEdit(raw_text)
                self.frame_inputs[frame_id] = edit
                form.addRow(label, edit)

        layout.addLayout(form)

        lay_btns = QHBoxLayout()
        lay_btns.addStretch(1)
        btn_cancel = QPushButton("Cancel")
        btn_cancel.clicked.connect(self.reject)
        lay_btns.addWidget(btn_cancel)

        btn_save = QPushButton("Save")
        btn_save.setStyleSheet("background-color: #4CAF50; color: white; font-weight: bold; padding: 6px 14px;")
        btn_save.clicked.connect(self.save_changes)
        lay_btns.addWidget(btn_save)
        layout.addLayout(lay_btns)

    def _set_cover_preview(self, img_bytes: bytes):
        pix = QPixmap()
        if pix.loadFromData(img_bytes):
            self.label_cover.setPixmap(
                pix.scaled(94, 94, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            )
            self.label_cover.setText("")

    def _load_existing_cover(self):
        apics = self.tags.getall("APIC")
        if apics and getattr(apics[0], "data", None):
            mime = getattr(apics[0], "mime", "image/jpeg") or "image/jpeg"
            self._existing_cover = (mime, apics[0].data)
            self._set_cover_preview(apics[0].data)

    def _on_cover_opts_changed(self):
        choice = self.combo_cover_size.currentText()
        is_custom = choice == "Custom"
        for widget in (self.spin_cover_w, self.label_cover_x, self.spin_cover_h):
            widget.setVisible(is_custom)
        self.combo_cover_mode.setEnabled(choice != "Original")

    def _get_target_cover_size(self) -> tuple[int, int]:
        val = self.COVER_SIZES.get(self.combo_cover_size.currentText(), 0)
        if val == -1:
            return self.spin_cover_w.value(), self.spin_cover_h.value()
        return val, val

    def _encode_cover(self, pix: QPixmap, mime: str) -> bytes:
        target_w, target_h = self._get_target_cover_size()
        mode = self.combo_cover_mode.currentText()
        if target_w > 0 and target_h > 0:
            if mode == "Stretch":
                pix = pix.scaled(target_w, target_h, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
            elif mode == "Scale":
                pix = pix.scaled(target_w, target_h, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
                x = max(0, (pix.width() - target_w) // 2)
                y = max(0, (pix.height() - target_h) // 2)
                pix = pix.copy(x, y, target_w, target_h)
            else:  # Fit
                if pix.width() > target_w or pix.height() > target_h:
                    pix = pix.scaled(target_w, target_h, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        fmt = "PNG" if mime == "image/png" else "JPG"
        ba = QByteArray()
        buf = QBuffer(ba)
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        pix.save(buf, fmt)
        buf.close()
        return bytes(ba)

    def pick_cover(self):
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Select Cover Image",
            "",
            "Images (*.jpg *.jpeg *.png *.webp *.bmp)",
        )
        if not file_path:
            return
        pix = QPixmap(file_path)
        if pix.isNull():
            QMessageBox.warning(self, "Error", "Failed to load the selected image.")
            return

        mime = "image/png" if Path(file_path).suffix.lower() == ".png" else "image/jpeg"
        self._raw_new_cover = (mime, pix)
        self._set_cover_preview(self._encode_cover(pix, mime))

    def save_changes(self):
        new_stem = sanitize_fs_name(self.input_filename.text(), is_title=True)
        target_path = self.track_path.with_name(f"{new_stem}{self.track_path.suffix}")

        if target_path != self.track_path and target_path.exists():
            QMessageBox.warning(self, "Error", f"File '{target_path.name}' already exists.")
            return

        for frame_id, edit in self.frame_inputs.items():
            val = edit.text().strip()
            if frame_id in ("TPE1", "TPE2"):
                new_list = split_artists(val) if val else [""]
            else:
                new_list = [val]
            self.tags[frame_id].text = new_list

        cover_to_save: tuple[str, bytes] | None = None
        if self._raw_new_cover is not None:
            mime, pix = self._raw_new_cover
            cover_to_save = (mime, self._encode_cover(pix, mime))
        elif self._existing_cover is not None:
            target_w, target_h = self._get_target_cover_size()
            if target_w > 0 and target_h > 0:
                pix = QPixmap()
                if pix.loadFromData(self._existing_cover[1]):
                    mode = self.combo_cover_mode.currentText()
                    needs_resize = (
                        (mode in ("Stretch", "Scale") and (pix.width() != target_w or pix.height() != target_h))
                        or (mode == "Fit" and (pix.width() > target_w or pix.height() > target_h))
                    )
                    if needs_resize:
                        mime = self._existing_cover[0]
                        cover_to_save = (mime, self._encode_cover(pix, mime))

        if cover_to_save is not None:
            mime, img_bytes = cover_to_save
            self.tags.delall("APIC")
            self.tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=img_bytes))

        try:
            if self.frame_inputs or cover_to_save is not None:
                self.tags.save(self.track_path, v2_version=3)
            if target_path != self.track_path:
                os.replace(self.track_path, target_path)
                self.track_path = target_path
            self.updated_path = str(self.track_path)
            self.accept()
        except Exception as exc:
            QMessageBox.warning(self, "Save Error", str(exc))


class MusicDownloaderApp(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("YTMSC")
        self.resize(740, 860)

        self.config = self.load_config()

        self.dl_queue = queue.Queue()
        self.signals = WorkerSignals()
        self.signals.log_msg.connect(self.update_log)
        self.signals.deps_finished.connect(self.on_deps_finished)
        self.signals.track_saved.connect(self.on_track_saved)

        self.worker = DownloadWorker(self.dl_queue, self.signals)
        self.worker.start()

        self.init_ui()
        cleanup_orphaned_staging_dirs(
            [
                self.config.get("albums_dir", ""),
                self.config.get("singles_dir", ""),
                self.config.get("beats_dir", ""),
            ],
            self.update_log,
        )
        self.refresh_tools_status(log_missing=True)

    def load_config(self):
        if CONFIG_FILE.exists():
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {"albums_dir": "", "singles_dir": "", "beats_dir": "", "browser": "None"}

    def save_current_config(self):
        config_data = {
            "albums_dir": self.input_albums.text().strip(),
            "singles_dir": self.input_singles.text().strip(),
            "beats_dir": self.input_beats.text().strip(),
            "browser": self.combo_browser.currentText(),
        }
        try:
            CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(config_data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _make_section(self) -> tuple[QFrame, QVBoxLayout]:
        frame = QFrame()
        frame.setFrameShape(QFrame.Shape.StyledPanel)
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)
        return frame, layout

    def init_ui(self):
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        main_layout = QVBoxLayout(central_widget)
        main_layout.setSpacing(8)

        # 1. Výstupní složky & nástroje
        sec_dirs, layout_dirs = self._make_section()

        for label_text, attr_name, value in [
            ("Albums:", "input_albums", self.config.get("albums_dir", "")),
            ("Singles:", "input_singles", self.config.get("singles_dir", "")),
            ("Beats:", "input_beats", self.config.get("beats_dir", "")),
        ]:
            row = QHBoxLayout()
            lbl = QLabel(label_text)
            lbl.setMinimumWidth(68)
            row.addWidget(lbl)
            line_edit = QLineEdit(value)
            line_edit.textChanged.connect(self.save_current_config)
            setattr(self, attr_name, line_edit)
            row.addWidget(line_edit)
            btn_browse = QPushButton("Browse")
            btn_browse.clicked.connect(lambda _=False, le=line_edit: self.browse_dir(le))
            row.addWidget(btn_browse)
            layout_dirs.addLayout(row)

        lay_browser = QHBoxLayout()
        lbl_browser = QLabel("Browser:")
        lbl_browser.setMinimumWidth(68)
        lay_browser.addWidget(lbl_browser)
        self.combo_browser = QComboBox()
        self.combo_browser.setFixedWidth(140)
        self.combo_browser.addItems(["None", "firefox", "chrome", "brave", "edge", "opera", "vivaldi", "safari"])
        saved_browser = self.config.get("browser", "None")
        if saved_browser == "Žádný":
            saved_browser = "None"
        self.combo_browser.setCurrentText(saved_browser)
        self.combo_browser.currentTextChanged.connect(self.save_current_config)
        lay_browser.addWidget(self.combo_browser)
        lbl_browser_hint = QLabel("(only if a download fails – may fix it)")
        lbl_browser_hint.setStyleSheet("color: #888888; font-size: 11px;")
        lay_browser.addWidget(lbl_browser_hint)
        lay_browser.addStretch(1)
        layout_dirs.addLayout(lay_browser)

        lay_tools = QHBoxLayout()
        self.label_tools_status = QLabel("Tools: checking...")
        lay_tools.addWidget(self.label_tools_status, 1)
        self.btn_install_tools = QPushButton("⬇️ Install Tools (yt-dlp / ffmpeg)")
        self.btn_install_tools.clicked.connect(self.start_install_tools)
        lay_tools.addWidget(self.btn_install_tools)
        layout_dirs.addLayout(lay_tools)

        main_layout.addWidget(sec_dirs)

        # 2. Platform & Download Type
        lay_options = QHBoxLayout()

        sec_platform, layout_platform = self._make_section()
        lay_plat_row = QHBoxLayout()
        self.radio_ytb = QRadioButton("YT Music")
        self.radio_scdl = QRadioButton("SoundCloud")
        self.radio_ytb.setChecked(True)
        lay_plat_row.addWidget(self.radio_ytb)
        lay_plat_row.addWidget(self.radio_scdl)
        layout_platform.addLayout(lay_plat_row)
        lay_options.addWidget(sec_platform)

        sec_type, layout_type = self._make_section()
        lay_type_row = QHBoxLayout()
        self.radio_album = QRadioButton("Album/EP")
        self.radio_single = QRadioButton("Single")
        self.radio_album.setChecked(True)
        lay_type_row.addWidget(self.radio_album)
        lay_type_row.addWidget(self.radio_single)
        layout_type.addLayout(lay_type_row)
        lay_options.addWidget(sec_type)

        main_layout.addLayout(lay_options)

        input_style = (
            "QLineEdit { font-size: 14px; padding: 6px 8px; "
            "border: 1.5px solid #6b7280; border-radius: 4px; } "
            "QLineEdit:focus { border: 2px solid #4CAF50; }"
        )

        # 3. Library Search / URL
        sec_action, layout_action = self._make_section()
        self.input_search = QLineEdit()
        self.input_search.setStyleSheet(input_style)
        self.input_search.returnPressed.connect(self.handle_library_enter)
        layout_action.addWidget(self.input_search)

        lay_buttons = QHBoxLayout()
        btn_search = QPushButton("🌐 Open YT Music / SoundCloud")
        btn_search.setStyleSheet("padding: 7px; font-weight: bold;")
        btn_search.clicked.connect(self.open_browser)
        lay_buttons.addWidget(btn_search)

        btn_direct = QPushButton("⬇️ Download")
        btn_direct.setStyleSheet("padding: 7px; font-weight: bold;")
        btn_direct.clicked.connect(lambda: self.add_to_queue(self.input_search.text()))
        lay_buttons.addWidget(btn_direct)

        layout_action.addLayout(lay_buttons)
        main_layout.addWidget(sec_action)

        # 4. YouTube Beat Downloader (MP3)
        sec_beat, layout_beat = self._make_section()
        lbl_beat = QLabel("YouTube Beat Downloader (MP3):")
        lbl_beat.setStyleSheet("font-weight: bold;")
        layout_beat.addWidget(lbl_beat)

        lay_beat_row = QHBoxLayout()
        self.input_beat_url = QLineEdit()
        self.input_beat_url.setStyleSheet(input_style)
        self.input_beat_url.returnPressed.connect(self.handle_beat_enter)
        lay_beat_row.addWidget(self.input_beat_url, 1)

        btn_beat_dl = QPushButton("🔥 Download Beat (MP3)")
        btn_beat_dl.setStyleSheet("padding: 7px 14px; font-weight: bold;")
        btn_beat_dl.clicked.connect(lambda: self.add_beat_to_queue(self.input_beat_url.text()))
        lay_beat_row.addWidget(btn_beat_dl)
        layout_beat.addLayout(lay_beat_row)
        main_layout.addWidget(sec_beat)

        # 5. Tag Editor (Session Tracks) & Log
        sec_log = QWidget()
        layout_log = QVBoxLayout(sec_log)
        layout_log.setContentsMargins(0, 0, 0, 0)
        layout_log.setSpacing(6)

        lbl_tag_editor = QLabel("Tag Editor (click a downloaded track to edit):")
        lbl_tag_editor.setStyleSheet("font-weight: bold;")
        layout_log.addWidget(lbl_tag_editor)

        self.list_session_tracks = QListWidget()
        self.list_session_tracks.setMaximumHeight(110)
        self.list_session_tracks.itemClicked.connect(self.open_tag_editor)
        layout_log.addWidget(self.list_session_tracks)

        self.text_log = QTextEdit()
        self.text_log.setReadOnly(True)
        self.text_log.setStyleSheet("background-color: #1e1e1e; color: #00ff00; font-family: monospace;")
        layout_log.addWidget(self.text_log, 1)

        lay_log_actions = QHBoxLayout()
        btn_open_log_dir = QPushButton("📂 Open Log Folder")
        btn_open_log_dir.clicked.connect(self.open_log_dir)
        lay_log_actions.addWidget(btn_open_log_dir)

        btn_copy_log_path = QPushButton("📋 Copy Log Path")
        btn_copy_log_path.clicked.connect(self.copy_log_path)
        lay_log_actions.addWidget(btn_copy_log_path)
        lay_log_actions.addStretch(1)
        layout_log.addLayout(lay_log_actions)

        main_layout.addWidget(sec_log, 1)

    def refresh_tools_status(self, log_missing: bool = False):
        ytdlp = _resolve_tool("yt-dlp")
        ffmpeg = _resolve_tool("ffmpeg")
        spotdl = _resolve_tool("spotdl")

        parts = [
            f"yt-dlp: {'OK' if ytdlp else 'MISSING'}",
            f"ffmpeg: {'OK' if ffmpeg else 'MISSING'}",
            f"spotdl: {'OK' if spotdl else 'missing (yt-dlp fallback)'}",
        ]
        self.label_tools_status.setText(" | ".join(parts))
        missing_core = not (ytdlp and ffmpeg)
        self.btn_install_tools.setEnabled(missing_core)
        if missing_core:
            self.btn_install_tools.setText("⬇️ Install Missing Tools (yt-dlp / ffmpeg)")
            if log_missing:
                self.update_log("[WARNING] Missing yt-dlp or ffmpeg. Click 'Install Missing Tools' above.")
        else:
            self.btn_install_tools.setText("✓ yt-dlp & ffmpeg ready")

    def start_install_tools(self):
        self.btn_install_tools.setEnabled(False)
        self.btn_install_tools.setText("Downloading tools...")
        threading.Thread(target=download_official_tools, args=(self.signals,), daemon=True).start()

    def on_deps_finished(self, ok: bool, message: str):
        self.refresh_tools_status(log_missing=False)
        if not ok:
            QMessageBox.warning(self, "Tool Installation Failed", message)

    def on_track_saved(self, path_str: str):
        p = Path(path_str)
        label = f"{p.parent.name}/{p.name}"
        for i in range(self.list_session_tracks.count()):
            existing = self.list_session_tracks.item(i)
            if existing.data(Qt.ItemDataRole.UserRole) == path_str:
                existing.setText(label)
                return
        item = QListWidgetItem(label)
        item.setData(Qt.ItemDataRole.UserRole, path_str)
        self.list_session_tracks.addItem(item)
        self.list_session_tracks.scrollToBottom()

    def open_tag_editor(self, item: QListWidgetItem):
        path_str = item.data(Qt.ItemDataRole.UserRole)
        if not path_str or not Path(path_str).exists():
            QMessageBox.warning(self, "Error", "File no longer exists.")
            return
        dialog = TagEditorDialog(Path(path_str), self)
        if dialog.exec():
            new_path = Path(dialog.updated_path)
            item.setData(Qt.ItemDataRole.UserRole, str(new_path))
            item.setText(f"{new_path.parent.name}/{new_path.name}")
            self.update_log(f"[EDITED] {new_path.name}")

    def browse_dir(self, line_edit):
        folder = QFileDialog.getExistingDirectory(self, "Select Folder")
        if folder:
            line_edit.setText(folder)
            self.save_current_config()

    def open_log_dir(self):
        log_dir = get_log_path().parent
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            if sys.platform == "win32":
                os.startfile(str(log_dir))
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(log_dir)])
            else:
                subprocess.Popen(["xdg-open", str(log_dir)])
        except Exception as exc:
            QMessageBox.warning(self, "Error", f"Failed to open log folder: {exc}")

    def copy_log_path(self):
        path_str = str(get_log_path())
        QApplication.clipboard().setText(path_str)
        self.update_log(f"[INFO] Log path copied to clipboard: {path_str}")

    def update_log(self, text):
        append_log_file(text)
        self.text_log.append(text)
        scrollbar = self.text_log.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def handle_beat_enter(self):
        self.add_beat_to_queue(self.input_beat_url.text())

    def handle_library_enter(self):
        val = self.input_search.text().strip()
        if val.startswith("http"):
            self.add_to_queue(val)
        else:
            self.open_browser()

    def add_beat_to_queue(self, url):
        url = url.strip()
        if not url.startswith("http"):
            QMessageBox.warning(self, "Error", "Please enter a valid YouTube URL!")
            return

        beats_dir = self.input_beats.text().strip()
        if not beats_dir:
            QMessageBox.warning(self, "Error", "Please set the 'Beats' folder above first!")
            return

        task = {
            "url": url,
            "platform": "yt_beat",
            "type": "beat",
            "beats_dir": beats_dir,
            "browser": self.combo_browser.currentText(),
        }
        self.dl_queue.put(task)
        self.input_beat_url.clear()
        self.update_log(f"[QUEUED - BEAT] {url[:65]}...")

    def open_browser(self):
        query = self.input_search.text().strip()
        if query.startswith("http"):
            self.add_to_queue(query)
            return

        is_ytb = self.radio_ytb.isChecked()
        if query:
            safe_query = urllib.parse.quote(query)
            url = f"https://music.youtube.com/search?q={safe_query}" if is_ytb else f"https://soundcloud.com/search?q={safe_query}"
        else:
            url = "https://music.youtube.com" if is_ytb else "https://soundcloud.com"
        webbrowser.open(url)

    def add_to_queue(self, url):
        url = url.strip()
        if not url.startswith("http"):
            QMessageBox.warning(self, "Error", "Please enter a valid URL!")
            return

        albums_dir = self.input_albums.text().strip()
        singles_dir = self.input_singles.text().strip()

        if not albums_dir or not singles_dir:
            QMessageBox.warning(self, "Error", "Please set both 'Albums' and 'Singles' folders above first!")
            return

        task = {
            "url": url,
            "platform": "ytb" if self.radio_ytb.isChecked() else "scdl",
            "type": "album" if self.radio_album.isChecked() else "single",
            "albums_dir": albums_dir,
            "singles_dir": singles_dir,
            "browser": self.combo_browser.currentText(),
        }

        self.dl_queue.put(task)
        self.input_search.clear()
        self.update_log(f"[QUEUED] {url[:65]}...")


if __name__ == "__main__":
    install_crash_handlers()
    log_startup_diagnostics()
    app = QApplication(sys.argv)
    window = MusicDownloaderApp()
    window.show()
    sys.exit(app.exec())
