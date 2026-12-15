import argparse
import csv
import ctypes
import json
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from queue import Empty
from typing import Any, Dict, List, Optional, Tuple

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

try:
    from send2trash import send2trash
except ImportError:
    send2trash = None  # type: ignore[assignment]

APP_NAME = "4K Video Search Tool"
APP_VERSION = "1.0.0"

VIDEO_EXTENSIONS: Tuple[str, ...] = (
    ".mp4",
    ".mov",
    ".avi",
    ".mkv",
    ".flv",
    ".webm",
    ".m4v",
    ".wmv",
    ".ts",
    ".m2ts",
    ".mts",
    ".mpg",
    ".mpeg",
)

# Common 4K / UHD / high-res presets (including portrait orientation when matched)
FOURK_RESOLUTIONS: Tuple[Tuple[int, int], ...] = (
    (3840, 2160),
    (4096, 2160),
    (3840, 2560),
    (2160, 3840),
    (2880, 2160),
    (4000, 3000),
    (4096, 3072),
    (3840, 2400),
    (3200, 1800),
)
_FOURK_SET = frozenset(FOURK_RESOLUTIONS)

MODE_4K_PLUS = "4k_plus"
MODE_EXACT = "exact"

MODE_LABELS: Dict[str, str] = {
    "4K+ (Standard & Cropped)": MODE_4K_PLUS,
    "Exact 4K Presets": MODE_EXACT,
}
MODE_VALUES_TO_LABELS: Dict[str, str] = {v: k for k, v in MODE_LABELS.items()}

FILENAME_RES_RE = re.compile(r"(?<!\d)(\d{3,5})\s*[xX×]\s*(\d{3,5})(?!\d)")

_MEDIAINFO_LOCK = threading.Lock()
_MEDIAINFO_CHECKED = False
_MEDIAINFO_AVAILABLE = False
_MEDIAINFO_LIB_PATH: Optional[str] = None


@dataclass(frozen=True)
class VideoResult:
    path: str
    size_bytes: int
    width: int
    height: int
    source: str

    @property
    def size_mb(self) -> float:
        return self.size_bytes / (1024 * 1024)

    @property
    def resolution_str(self) -> str:
        return f"{self.width}x{self.height}"

    @property
    def filename(self) -> str:
        return os.path.basename(self.path)

    @property
    def pixels(self) -> int:
        return self.width * self.height


def format_size(size_bytes: int) -> str:
    """Format byte count into human-readable size string."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    value = float(size_bytes)
    for unit in ("KB", "MB", "GB", "TB"):
        value /= 1024.0
        if value < 1024.0 or unit == "TB":
            return f"{value:.2f} {unit}"
    return f"{value:.2f} TB"


def enable_windows_dpi_awareness() -> None:
    """Enable sharp DPI scaling on Windows if supported."""
    if platform.system() != "Windows":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # type: ignore[attr-defined]
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()  # type: ignore[attr-defined]
        except Exception:
            pass


def _get_config_path() -> str:
    if platform.system() == "Windows":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base, "Image-Tools", "video_search_config.json")
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "image-tools", "video_search_config.json")


def load_config() -> Dict[str, Any]:
    """Load persisted user preferences silently."""
    try:
        path = _get_config_path()
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
    except Exception:
        pass
    return {}


def save_config(data: Dict[str, Any]) -> None:
    """Persist user preferences silently."""
    try:
        path = _get_config_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception:
        pass


def detect_potplayer() -> Optional[str]:
    """Silently check standard Windows PotPlayer locations."""
    if platform.system() != "Windows":
        return None
    candidates = [
        r"C:\Program Files\DAUM\PotPlayer\PotPlayerMini64.exe",
        r"C:\Program Files (x86)\DAUM\PotPlayer\PotPlayerMini.exe",
        r"C:\Program Files\DAUM\PotPlayer\PotPlayerMini.exe",
    ]
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.extend(
            [
                os.path.join(local_app_data, "DAUM", "PotPlayer", "PotPlayerMini64.exe"),
                os.path.join(local_app_data, "DAUM", "PotPlayer", "PotPlayerMini.exe"),
            ]
        )
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


def is_4k_resolution(width: int, height: int, mode: str = MODE_4K_PLUS) -> bool:
    """Return True if dimensions match 4K criteria under the selected mode."""
    if width <= 0 or height <= 0:
        return False
    if (width, height) in _FOURK_SET or (height, width) in _FOURK_SET:
        return True
    if mode == MODE_EXACT:
        return False
    # 4K+ handles standard 4K, cropped/cinemascope 4K (e.g. 3840x1600, 4096x1716), 5K, 8K
    return max(width, height) >= 3840 or min(width, height) >= 2160


def detect_resolution_from_filename(
    file_path: str, mode: str = MODE_4K_PLUS
) -> Optional[Tuple[int, int]]:
    """Extract 4K resolution from filename if explicitly embedded."""
    filename = os.path.basename(file_path)
    for match in FILENAME_RES_RE.finditer(filename):
        try:
            w = int(match.group(1))
            h = int(match.group(2))
        except ValueError:
            continue
        if is_4k_resolution(w, h, mode=mode):
            return (w, h)
    return None


def _find_mediainfo_library() -> Optional[str]:
    """Locate bundled MediaInfo shared library when frozen with PyInstaller."""
    if not (getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS")):
        return None
    meipass = getattr(sys, "_MEIPASS")
    system = platform.system()
    if system == "Windows":
        lib_names = ("MediaInfo.dll",)
    elif system == "Darwin":
        lib_names = ("libmediainfo.0.dylib", "libmediainfo.dylib")
    else:
        lib_names = ("libmediainfo.so.0", "libmediainfo.so")

    search_dirs = (
        os.path.join(meipass, "pymediainfo"),
        meipass,
    )
    for directory in search_dirs:
        for name in lib_names:
            candidate = os.path.join(directory, name)
            if os.path.isfile(candidate):
                return candidate
    return None


def _init_mediainfo() -> Tuple[bool, Optional[str]]:
    """Thread-safe one-time check for pymediainfo availability."""
    global _MEDIAINFO_CHECKED, _MEDIAINFO_AVAILABLE, _MEDIAINFO_LIB_PATH
    if _MEDIAINFO_CHECKED:
        return _MEDIAINFO_AVAILABLE, _MEDIAINFO_LIB_PATH
    with _MEDIAINFO_LOCK:
        if _MEDIAINFO_CHECKED:
            return _MEDIAINFO_AVAILABLE, _MEDIAINFO_LIB_PATH
        try:
            from pymediainfo import MediaInfo

            lib_path = _find_mediainfo_library()
            kwargs = {"library_file": lib_path} if lib_path else {}
            if MediaInfo.can_parse(**kwargs):
                _MEDIAINFO_AVAILABLE = True
                _MEDIAINFO_LIB_PATH = lib_path
            elif lib_path and MediaInfo.can_parse():
                _MEDIAINFO_AVAILABLE = True
                _MEDIAINFO_LIB_PATH = None
        except Exception:
            _MEDIAINFO_AVAILABLE = False
            _MEDIAINFO_LIB_PATH = None
        _MEDIAINFO_CHECKED = True
        return _MEDIAINFO_AVAILABLE, _MEDIAINFO_LIB_PATH


def _parse_int_dimension(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    text = re.sub(r"[^0-9.]", "", str(value))
    if not text:
        return 0
    return int(float(text))


def probe_with_mediainfo(file_path: str) -> Optional[Tuple[int, int]]:
    """Probe video resolution via pymediainfo without spawning external processes."""
    available, lib_path = _init_mediainfo()
    if not available:
        return None
    try:
        from pymediainfo import MediaInfo

        kwargs = {"library_file": lib_path} if lib_path else {}
        media_info = MediaInfo.parse(file_path, full=True, parse_speed=0.1, **kwargs)
        for track in media_info.tracks:
            if getattr(track, "track_type", None) == "Video":
                w = _parse_int_dimension(getattr(track, "width", None))
                h = _parse_int_dimension(getattr(track, "height", None))
                if w > 0 and h > 0:
                    return (w, h)
    except Exception:
        return None
    return None


def find_ffprobe() -> Optional[str]:
    """Locate ffprobe binary on PATH or beside the executable."""
    found = shutil.which("ffprobe")
    if found:
        return found
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    names = ("ffprobe.exe",) if platform.system() == "Windows" else ("ffprobe",)
    for name in names:
        candidate = os.path.join(exe_dir, name)
        if os.path.isfile(candidate):
            return candidate
    return None


def probe_with_ffprobe(
    file_path: str, ffprobe_path: Optional[str] = None, timeout: float = 15.0
) -> Optional[Tuple[int, int]]:
    """Fallback probe using ffprobe CLI without console window flashes on Windows."""
    exe = ffprobe_path or find_ffprobe()
    if not exe:
        return None
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            [
                exe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height",
                "-of",
                "json",
                file_path,
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=creationflags,
        )
        if proc.returncode != 0 or not proc.stdout:
            return None
        data = json.loads(proc.stdout)
        streams = data.get("streams") or []
        if streams:
            w = _parse_int_dimension(streams[0].get("width"))
            h = _parse_int_dimension(streams[0].get("height"))
            if w > 0 and h > 0:
                return (w, h)
    except Exception:
        return None
    return None


def probe_video_resolution(file_path: str) -> Tuple[Optional[Tuple[int, int]], str]:
    """Probe video resolution via MediaInfo first, falling back to ffprobe."""
    dims = probe_with_mediainfo(file_path)
    if dims is not None:
        return dims, "MediaInfo"
    dims = probe_with_ffprobe(file_path)
    if dims is not None:
        return dims, "ffprobe"
    return None, "none"


def get_probe_backend_status() -> str:
    """Human-readable status of available video probing backends."""
    available, _ = _init_mediainfo()
    if available:
        return "MediaInfo (built-in)"
    if find_ffprobe():
        return "ffprobe"
    return "Filename-only"


def open_file_location(path: str) -> None:
    """Open system file manager selecting or showing the target file."""
    norm = os.path.normpath(os.path.abspath(path))
    system = platform.system()
    if system == "Windows":
        subprocess.Popen(f'explorer /select,"{norm}"')
    elif system == "Darwin":
        subprocess.Popen(["open", "-R", norm])
    else:
        subprocess.Popen(["xdg-open", os.path.dirname(norm)])


def open_with_default_player(path: str) -> None:
    """Open video using the operating system's default media player."""
    norm = os.path.normpath(os.path.abspath(path))
    system = platform.system()
    if system == "Windows":
        os.startfile(norm)  # type: ignore[attr-defined]
    elif system == "Darwin":
        subprocess.Popen(["open", norm])
    else:
        subprocess.Popen(["xdg-open", norm])


class VideoScanner:
    """Two-phase recursive scanner using a bounded thread pool for metadata probing."""

    CHUNK_SIZE = 256

    def __init__(
        self,
        root_folder: str,
        mode: str = MODE_4K_PLUS,
        fast_filename_first: bool = True,
        max_workers: Optional[int] = None,
        scan_id: int = 0,
    ) -> None:
        self.root_folder = root_folder
        self.mode = mode
        self.fast_filename_first = fast_filename_first
        self.max_workers = max_workers or min(8, max(2, os.cpu_count() or 4))
        self.scan_id = scan_id
        self.stop_event = threading.Event()
        self.result_queue: "queue.Queue[VideoResult]" = queue.Queue()
        self.progress_queue: "queue.Queue[Tuple[Any, ...]]" = queue.Queue()

    def stop(self) -> None:
        self.stop_event.set()

    def _inspect_file(self, file_path: str) -> Optional[VideoResult]:
        if self.stop_event.is_set():
            return None

        dims: Optional[Tuple[int, int]] = None
        source = ""

        if self.fast_filename_first:
            dims = detect_resolution_from_filename(file_path, mode=self.mode)
            if dims is not None:
                source = "Filename"

        if dims is None:
            probed_dims, backend = probe_video_resolution(file_path)
            if probed_dims is not None and is_4k_resolution(
                probed_dims[0], probed_dims[1], mode=self.mode
            ):
                dims = probed_dims
                source = backend

        if dims is None:
            return None

        try:
            size_bytes = os.path.getsize(file_path)
        except OSError:
            return None

        return VideoResult(
            path=file_path,
            size_bytes=size_bytes,
            width=dims[0],
            height=dims[1],
            source=source,
        )

    def scan(self) -> None:
        start_time = time.monotonic()
        candidates: List[str] = []
        last_update = 0.0

        try:
            # Phase 1: discover candidate video files
            for root, _, files in os.walk(self.root_folder, onerror=lambda _: None):
                if self.stop_event.is_set():
                    break
                for name in files:
                    if self.stop_event.is_set():
                        break
                    if name.lower().endswith(VIDEO_EXTENSIONS):
                        candidates.append(os.path.join(root, name))
                        now = time.monotonic()
                        if now - last_update >= 0.12:
                            last_update = now
                            self.progress_queue.put(("discover", len(candidates), root))

            total = len(candidates)
            if self.stop_event.is_set() or total == 0:
                self.progress_queue.put(
                    ("done", 0, total, self.stop_event.is_set(), time.monotonic() - start_time)
                )
                return

            # Warm up probing backends on the scanning thread before starting pool workers
            _init_mediainfo()
            find_ffprobe()

            processed = 0
            last_update = 0.0
            self.progress_queue.put(("progress", 0, total, self.root_folder))

            # Phase 2: inspect candidates concurrently in bounded chunks
            executor = ThreadPoolExecutor(max_workers=self.max_workers)
            try:
                for start in range(0, total, self.CHUNK_SIZE):
                    if self.stop_event.is_set():
                        break
                    chunk = candidates[start : start + self.CHUNK_SIZE]
                    pending: Dict[Future[Optional[VideoResult]], str] = {
                        executor.submit(self._inspect_file, path): path for path in chunk
                    }

                    while pending:
                        if self.stop_event.is_set():
                            for fut in pending:
                                fut.cancel()
                            break
                        done_set, _ = wait(
                            pending.keys(), timeout=0.1, return_when=FIRST_COMPLETED
                        )
                        for fut in done_set:
                            path = pending.pop(fut)
                            processed += 1
                            try:
                                result = fut.result()
                            except Exception:
                                result = None
                            if result is not None:
                                self.result_queue.put(result)

                            now = time.monotonic()
                            if now - last_update >= 0.1 or processed == total:
                                last_update = now
                                self.progress_queue.put(
                                    ("progress", processed, total, os.path.dirname(path))
                                )
            finally:
                executor.shutdown(wait=not self.stop_event.is_set(), cancel_futures=True)

            self.progress_queue.put(
                ("done", processed, total, self.stop_event.is_set(), time.monotonic() - start_time)
            )
        except Exception as exc:
            self.progress_queue.put(("error", str(exc)))


class VideoSearchApp:
    """Desktop GUI application for searching and managing 4K video files."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(f"{APP_NAME} v{APP_VERSION}")
        self.root.geometry("1050x680")
        self.root.minsize(820, 520)

        self.config = load_config()
        saved_player = self.config.get("player_path")
        if isinstance(saved_player, str) and saved_player and os.path.isfile(saved_player):
            self.player_path: Optional[str] = saved_player
        else:
            self.player_path = detect_potplayer()

        self.scanner: Optional[VideoScanner] = None
        self.scan_thread: Optional[threading.Thread] = None
        self.scan_id = 0
        self._closing = False
        self._after_id: Optional[str] = None
        self._progress_indeterminate = False

        self.all_results: List[VideoResult] = []
        self.items_by_iid: Dict[str, VideoResult] = {}
        self.sort_col: Optional[str] = None
        self.sort_reverse = False
        self.backend_status = get_probe_backend_status()

        self.folder_var = tk.StringVar()
        last_folder = self.config.get("last_folder")
        if isinstance(last_folder, str) and os.path.isdir(last_folder):
            self.folder_var.set(last_folder)

        self.mode_label_var = tk.StringVar(value=MODE_VALUES_TO_LABELS[MODE_4K_PLUS])
        self.fast_check_var = tk.BooleanVar(value=True)
        self.filter_var = tk.StringVar()
        self.progress_var = tk.DoubleVar(value=0.0)
        self.progress_text_var = tk.StringVar(value="Ready")
        self.player_label_var = tk.StringVar()
        self.status_var = tk.StringVar()

        self._create_widgets()
        self._update_player_label()
        self._update_status_summary()

        self.filter_var.trace_add("write", lambda *_: self._refresh_tree())
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._poll_queues()

    def _create_widgets(self) -> None:
        self.root.grid_columnconfigure(0, weight=1)
        self.root.grid_rowconfigure(3, weight=1)

        # Row 0: Folder selection & scan actions
        control_frame = ttk.Frame(self.root, padding=(10, 8, 10, 4))
        control_frame.grid(row=0, column=0, sticky="ew")
        control_frame.grid_columnconfigure(1, weight=1)

        ttk.Label(control_frame, text="Folder:").grid(row=0, column=0, padx=(0, 6))
        self.folder_entry = ttk.Entry(control_frame, textvariable=self.folder_var)
        self.folder_entry.grid(row=0, column=1, sticky="ew", padx=(0, 6))

        self.browse_btn = ttk.Button(control_frame, text="Browse...", command=self.browse_folder)
        self.browse_btn.grid(row=0, column=2, padx=(0, 6))

        self.search_btn = ttk.Button(control_frame, text="Search", command=self.start_search)
        self.search_btn.grid(row=0, column=3, padx=(0, 6))

        self.stop_btn = ttk.Button(
            control_frame, text="Stop", command=self.stop_search, state="disabled"
        )
        self.stop_btn.grid(row=0, column=4)

        # Row 1: Detection mode, options, player selector, live filter
        options_frame = ttk.Frame(self.root, padding=(10, 2, 10, 4))
        options_frame.grid(row=1, column=0, sticky="ew")
        options_frame.grid_columnconfigure(6, weight=1)

        ttk.Label(options_frame, text="Mode:").grid(row=0, column=0, padx=(0, 4))
        self.mode_combo = ttk.Combobox(
            options_frame,
            textvariable=self.mode_label_var,
            values=list(MODE_LABELS.keys()),
            state="readonly",
            width=25,
        )
        self.mode_combo.grid(row=0, column=1, padx=(0, 10))

        self.fast_check_btn = ttk.Checkbutton(
            options_frame, text="Fast filename check", variable=self.fast_check_var
        )
        self.fast_check_btn.grid(row=0, column=2, padx=(0, 12))

        ttk.Label(options_frame, textvariable=self.player_label_var).grid(
            row=0, column=3, padx=(0, 6)
        )

        self.player_menu_btn = ttk.Menubutton(options_frame, text="Set Player...")
        player_menu = tk.Menu(self.player_menu_btn, tearoff=0)
        player_menu.add_command(label="Choose Player Executable...", command=self.choose_player)
        player_menu.add_command(label="Auto-detect PotPlayer", command=self.autodetect_player)
        player_menu.add_command(
            label="Use System Default Player", command=self.reset_player_to_default
        )
        self.player_menu_btn["menu"] = player_menu
        self.player_menu_btn.grid(row=0, column=4, padx=(0, 12))

        ttk.Label(options_frame, text="Filter:").grid(row=0, column=5, padx=(0, 4))
        self.filter_entry = ttk.Entry(options_frame, textvariable=self.filter_var)
        self.filter_entry.grid(row=0, column=6, sticky="ew")

        # Row 2: Progress bar & status
        progress_frame = ttk.Frame(self.root, padding=(10, 2, 10, 4))
        progress_frame.grid(row=2, column=0, sticky="ew")
        progress_frame.grid_columnconfigure(0, weight=1)

        self.progress = ttk.Progressbar(
            progress_frame, variable=self.progress_var, maximum=100, mode="determinate"
        )
        self.progress.grid(row=0, column=0, sticky="ew")

        self.progress_label = ttk.Label(progress_frame, textvariable=self.progress_text_var)
        self.progress_label.grid(row=1, column=0, sticky="w", pady=(2, 0))

        # Row 3: Results Treeview
        tree_frame = ttk.Frame(self.root, padding=(10, 4, 10, 4))
        tree_frame.grid(row=3, column=0, sticky="nsew")
        tree_frame.grid_rowconfigure(0, weight=1)
        tree_frame.grid_columnconfigure(0, weight=1)

        columns = ("resolution", "size", "source", "path")
        self.tree = ttk.Treeview(
            tree_frame, columns=columns, show="headings", selectmode="extended"
        )
        self.tree.heading(
            "resolution", text="Resolution", command=lambda: self.sort_by_column("resolution")
        )
        self.tree.heading("size", text="Size", command=lambda: self.sort_by_column("size"))
        self.tree.heading("source", text="Detected Via", command=lambda: self.sort_by_column("source"))
        self.tree.heading("path", text="File Path", command=lambda: self.sort_by_column("path"))

        self.tree.column("resolution", width=110, anchor="center", stretch=False)
        self.tree.column("size", width=100, anchor="e", stretch=False)
        self.tree.column("source", width=110, anchor="center", stretch=False)
        self.tree.column("path", width=680, anchor="w", stretch=True)

        vsb = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(tree_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)

        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")

        # Context menu & bindings
        self.context_menu = tk.Menu(self.root, tearoff=0)
        self.context_menu.add_command(label="Preview Video", command=self.preview_video)
        self.context_menu.add_command(label="Open File Location", command=self.open_location)
        self.context_menu.add_command(label="Copy File Path", command=self.copy_selected_path)
        self.context_menu.add_separator()
        trash_label = "Move to Recycle Bin" if send2trash is not None else "Delete Permanently"
        self.context_menu.add_command(label=trash_label, command=self.trash_selected)

        self.tree.bind("<Button-3>", self.show_context_menu)
        self.tree.bind("<Double-1>", lambda _e: self.preview_video())
        self.tree.bind("<Return>", lambda _e: self.preview_video())
        self.tree.bind("<Delete>", lambda _e: self.trash_selected())

        # Row 4: Bottom bar with Export CSV + summary status
        bottom_frame = ttk.Frame(self.root, padding=(10, 4, 10, 8))
        bottom_frame.grid(row=4, column=0, sticky="ew")
        bottom_frame.grid_columnconfigure(1, weight=1)

        self.export_btn = ttk.Button(bottom_frame, text="Export CSV...", command=self.export_csv)
        self.export_btn.grid(row=0, column=0, padx=(0, 10))

        self.status_bar = ttk.Label(
            bottom_frame, textvariable=self.status_var, relief="sunken", anchor="w", padding=(6, 2)
        )
        self.status_bar.grid(row=0, column=1, sticky="ew")

    def _update_player_label(self) -> None:
        if self.player_path and os.path.isfile(self.player_path):
            name = os.path.basename(self.player_path)
            if "potplayer" in name.lower():
                self.player_label_var.set("Player: PotPlayer")
            else:
                self.player_label_var.set(f"Player: {name}")
        else:
            self.player_label_var.set("Player: System Default")

    def _persist_prefs(self) -> None:
        self.config["player_path"] = self.player_path or ""
        folder = self.folder_var.get().strip()
        if folder and os.path.isdir(folder):
            self.config["last_folder"] = folder
        save_config(self.config)

    def choose_player(self) -> None:
        filetypes = (
            [("Executable Files", "*.exe"), ("All Files", "*.*")]
            if platform.system() == "Windows"
            else [("All Files", "*")]
        )
        path = filedialog.askopenfilename(title="Select Video Player", filetypes=filetypes)
        if path and os.path.isfile(path):
            self.player_path = path
            self._update_player_label()
            self._persist_prefs()

    def autodetect_player(self) -> None:
        detected = detect_potplayer()
        if detected:
            self.player_path = detected
            self._update_player_label()
            self._persist_prefs()
        else:
            messagebox.showinfo(
                APP_NAME,
                "PotPlayer was not found in standard installation directories.\n"
                "System Default Player will be used unless you pick a custom executable.",
            )

    def reset_player_to_default(self) -> None:
        self.player_path = None
        self._update_player_label()
        self._persist_prefs()

    def browse_folder(self) -> None:
        initial = self.folder_var.get().strip() or os.path.expanduser("~")
        folder = filedialog.askdirectory(initialdir=initial if os.path.isdir(initial) else None)
        if folder:
            self.folder_var.set(folder)
            self._persist_prefs()

    def _set_progress_mode(self, indeterminate: bool) -> None:
        if indeterminate == self._progress_indeterminate:
            return
        self._progress_indeterminate = indeterminate
        if indeterminate:
            self.progress.configure(mode="indeterminate")
            self.progress.start(12)
        else:
            self.progress.stop()
            self.progress.configure(mode="determinate")

    def _get_filtered_sorted_results(self) -> List[VideoResult]:
        query = self.filter_var.get().strip().lower()
        if query:
            results = [
                r
                for r in self.all_results
                if query in r.path.lower()
                or query in r.resolution_str.lower()
                or query in r.source.lower()
            ]
        else:
            results = list(self.all_results)

        if self.sort_col == "resolution":
            results.sort(key=lambda r: (r.pixels, r.width, r.height), reverse=self.sort_reverse)
        elif self.sort_col == "size":
            results.sort(key=lambda r: r.size_bytes, reverse=self.sort_reverse)
        elif self.sort_col == "source":
            results.sort(key=lambda r: r.source.lower(), reverse=self.sort_reverse)
        elif self.sort_col == "path":
            results.sort(key=lambda r: r.path.lower(), reverse=self.sort_reverse)
        return results

    def _insert_tree_row(self, result: VideoResult) -> None:
        iid = self.tree.insert(
            "",
            "end",
            values=(result.resolution_str, format_size(result.size_bytes), result.source, result.path),
        )
        self.items_by_iid[iid] = result

    def _matches_filter(self, result: VideoResult) -> bool:
        query = self.filter_var.get().strip().lower()
        if not query:
            return True
        return (
            query in result.path.lower()
            or query in result.resolution_str.lower()
            or query in result.source.lower()
        )

    def _refresh_tree(self) -> None:
        self.tree.delete(*self.tree.get_children())
        self.items_by_iid.clear()
        visible = self._get_filtered_sorted_results()
        for res in visible:
            self._insert_tree_row(res)
        self._update_status_summary(len(visible))

    def _update_status_summary(self, visible_count: Optional[int] = None) -> None:
        total_count = len(self.all_results)
        total_bytes = sum(r.size_bytes for r in self.all_results)
        if visible_count is None:
            visible_count = len(self.items_by_iid)
        if visible_count != total_count:
            count_text = f"Showing {visible_count} of {total_count} videos"
        else:
            count_text = f"Found {total_count} videos"
        self.status_var.set(
            f"{count_text} ({format_size(total_bytes)})  |  Backend: {self.backend_status}"
        )

    def sort_by_column(self, col: str) -> None:
        if self.sort_col == col:
            self.sort_reverse = not self.sort_reverse
        else:
            self.sort_col = col
            self.sort_reverse = col in ("resolution", "size")
        self._refresh_tree()

    def start_search(self) -> None:
        folder = self.folder_var.get().strip()
        if not folder or not os.path.isdir(folder):
            messagebox.showerror("Error", "Please select a valid folder.")
            return

        self._persist_prefs()
        self.all_results.clear()
        self.items_by_iid.clear()
        self.tree.delete(*self.tree.get_children())
        self.progress_var.set(0.0)
        self.progress_text_var.set("Discovering video files...")
        self._set_progress_mode(True)
        self._update_status_summary(0)

        self.search_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")

        self.scan_id += 1
        mode = MODE_LABELS.get(self.mode_label_var.get(), MODE_4K_PLUS)
        self.scanner = VideoScanner(
            root_folder=folder,
            mode=mode,
            fast_filename_first=bool(self.fast_check_var.get()),
            scan_id=self.scan_id,
        )
        self.scan_thread = threading.Thread(target=self.scanner.scan, daemon=True)
        self.scan_thread.start()

    def stop_search(self) -> None:
        if self.scanner:
            self.scanner.stop()
            self.progress_text_var.set("Stopping scan...")
            self.stop_btn.configure(state="disabled")

    def _poll_queues(self) -> None:
        if self._closing:
            return
        scanner = self.scanner
        if scanner and scanner.scan_id == self.scan_id:
            added = 0
            while added < 100:
                try:
                    res = scanner.result_queue.get_nowait()
                except Empty:
                    break
                self.all_results.append(res)
                if self._matches_filter(res):
                    if self.sort_col is None:
                        self._insert_tree_row(res)
                    added += 1
            if added:
                if self.sort_col is not None:
                    self._refresh_tree()
                else:
                    self._update_status_summary()

            while True:
                try:
                    msg = scanner.progress_queue.get_nowait()
                except Empty:
                    break
                kind = msg[0]
                if kind == "discover":
                    _, count, folder = msg
                    short_dir = folder if len(folder) <= 65 else "..." + folder[-62:]
                    self.progress_text_var.set(f"Discovering files ({count} videos)... {short_dir}")
                elif kind == "progress":
                    _, processed, total, folder = msg
                    self._set_progress_mode(False)
                    pct = (processed / total * 100.0) if total else 0.0
                    self.progress_var.set(pct)
                    short_dir = folder if len(folder) <= 55 else "..." + folder[-52:]
                    self.progress_text_var.set(
                        f"Inspecting {processed}/{total} ({pct:.1f}%): {short_dir}"
                    )
                elif kind == "done":
                    _, processed, total, stopped, elapsed = msg
                    self._set_progress_mode(False)
                    self.progress_var.set(100.0 if not stopped and total > 0 else self.progress_var.get())
                    state_word = "stopped" if stopped else "complete"
                    self.progress_text_var.set(
                        f"Scan {state_word}: inspected {processed}/{total} video(s) in {elapsed:.1f}s"
                    )
                    self.stop_btn.configure(state="disabled")
                    self.search_btn.configure(state="normal")
                    self._update_status_summary()
                elif kind == "error":
                    self._set_progress_mode(False)
                    self.stop_btn.configure(state="disabled")
                    self.search_btn.configure(state="normal")
                    messagebox.showerror("Error", msg[1])

        self._after_id = self.root.after(50, self._poll_queues)

    def _get_selected_results(self) -> List[VideoResult]:
        return [
            self.items_by_iid[iid]
            for iid in self.tree.selection()
            if iid in self.items_by_iid
        ]

    def show_context_menu(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        item = self.tree.identify_row(event.y)
        if item:
            if item not in self.tree.selection():
                self.tree.selection_set(item)
            self.context_menu.post(event.x_root, event.y_root)

    def preview_video(self) -> None:
        selected = self._get_selected_results()
        if not selected:
            return
        path = selected[0].path
        if not os.path.isfile(path):
            messagebox.showerror("Error", f"File not found:\n{path}")
            return
        try:
            if self.player_path and os.path.isfile(self.player_path):
                subprocess.Popen([self.player_path, path], shell=False)
            else:
                open_with_default_player(path)
        except Exception as exc:
            messagebox.showerror("Error", f"Failed to open player:\n{exc}")

    def open_location(self) -> None:
        selected = self._get_selected_results()
        if not selected:
            return
        path = selected[0].path
        if not os.path.exists(path) and not os.path.isdir(os.path.dirname(path)):
            messagebox.showerror("Error", f"Location not found:\n{path}")
            return
        try:
            open_file_location(path)
        except Exception as exc:
            messagebox.showerror("Error", f"Could not open location:\n{exc}")

    def copy_selected_path(self) -> None:
        selected = self._get_selected_results()
        if not selected:
            return
        text = "\n".join(item.path for item in selected)
        self.root.clipboard_clear()
        self.root.clipboard_append(text)

    def trash_selected(self) -> None:
        selected_iids = [iid for iid in self.tree.selection() if iid in self.items_by_iid]
        if not selected_iids:
            return
        targets = [self.items_by_iid[iid] for iid in selected_iids]
        total_size = sum(t.size_bytes for t in targets)
        use_trash = send2trash is not None
        action_desc = (
            "move these file(s) to the Recycle Bin / Trash"
            if use_trash
            else "PERMANENTLY delete these file(s)"
        )
        confirm = messagebox.askyesno(
            "Confirm Delete",
            f"Are you sure you want to {action_desc}?\n\n"
            f"Files: {len(targets)}\nTotal size: {format_size(total_size)}",
            icon=messagebox.WARNING,
        )
        if not confirm:
            return

        removed_paths = set()
        errors: List[str] = []
        for item in targets:
            try:
                if use_trash:
                    send2trash(os.path.normpath(os.path.abspath(item.path)))
                else:
                    os.remove(item.path)
                removed_paths.add(item.path)
            except Exception as exc:
                errors.append(f"{item.path}: {exc}")

        if removed_paths:
            self.all_results = [r for r in self.all_results if r.path not in removed_paths]
            self._refresh_tree()

        if errors:
            messagebox.showwarning(
                "Partial Completion",
                f"Removed {len(removed_paths)} file(s), failed {len(errors)}:\n"
                + "\n".join(errors[:10]),
            )

    def export_csv(self) -> None:
        rows = self._get_filtered_sorted_results()
        if not rows:
            messagebox.showinfo(APP_NAME, "No results to export.")
            return
        save_path = filedialog.asksaveasfilename(
            title="Export 4K Video Results",
            defaultextension=".csv",
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")],
            initialfile="4k_videos.csv",
        )
        if not save_path:
            return
        try:
            with open(save_path, "w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(
                    ["File Name", "Resolution", "Width", "Height", "Size (Bytes)", "Size", "Detected Via", "File Path"]
                )
                for res in rows:
                    writer.writerow(
                        [
                            res.filename,
                            res.resolution_str,
                            res.width,
                            res.height,
                            res.size_bytes,
                            format_size(res.size_bytes),
                            res.source,
                            res.path,
                        ]
                    )
            messagebox.showinfo(APP_NAME, f"Exported {len(rows)} row(s) to:\n{save_path}")
        except Exception as exc:
            messagebox.showerror("Export Error", f"Failed to export CSV:\n{exc}")

    def on_close(self) -> None:
        self._closing = True
        if self._after_id is not None:
            try:
                self.root.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None
        if self.scanner:
            self.scanner.stop()
        self._persist_prefs()
        self.root.destroy()


def run_self_test(argv: List[str]) -> int:
    """Headless self-test mode for verifying frozen executables and probing backends."""
    parser = argparse.ArgumentParser(description=f"{APP_NAME} self-test")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--sample-4k", default=None)
    parser.add_argument("--sample-non4k", default=None)
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)

    mediainfo_ok, lib_path = _init_mediainfo()
    report: Dict[str, Any] = {
        "app": APP_NAME,
        "version": APP_VERSION,
        "frozen": bool(getattr(sys, "frozen", False)),
        "tkinter_ok": tk is not None,
        "mediainfo_ok": mediainfo_ok,
        "mediainfo_lib": lib_path or "system/wheel",
        "ffprobe_path": find_ffprobe(),
        "send2trash_ok": send2trash is not None,
        "backend": get_probe_backend_status(),
        "checks": {},
        "passed": False,
    }

    passed = mediainfo_ok and report["send2trash_ok"]

    if args.sample_4k:
        dims, backend = probe_video_resolution(args.sample_4k)
        is_4k = bool(dims and is_4k_resolution(dims[0], dims[1], MODE_4K_PLUS))
        report["checks"]["sample_4k"] = {
            "path": args.sample_4k,
            "dims": list(dims) if dims else None,
            "backend": backend,
            "is_4k": is_4k,
        }
        passed = passed and is_4k

    if args.sample_non4k:
        dims, backend = probe_video_resolution(args.sample_non4k)
        not_4k = bool(dims and not is_4k_resolution(dims[0], dims[1], MODE_4K_PLUS))
        report["checks"]["sample_non4k"] = {
            "path": args.sample_non4k,
            "dims": list(dims) if dims else None,
            "backend": backend,
            "not_4k": not_4k,
        }
        passed = passed and not_4k

    report["passed"] = bool(passed)
    payload = json.dumps(report, indent=2)
    print(payload)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(payload)
    return 0 if report["passed"] else 1


def main() -> None:
    if "--self-test" in sys.argv[1:]:
        raise SystemExit(run_self_test(sys.argv[1:]))
    enable_windows_dpi_awareness()
    root = tk.Tk()
    VideoSearchApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()