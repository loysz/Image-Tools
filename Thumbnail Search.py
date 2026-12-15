import argparse
import ctypes
import json
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from queue import Empty
from typing import Any, Dict, List, Optional, Set, Tuple

import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from PIL import Image, ImageOps, ImageTk

try:
    from send2trash import send2trash
except ImportError:
    send2trash = None  # type: ignore[assignment]

APP_NAME = "Thumbnail Cleaner"
APP_VERSION = "1.0.0"

IMAGE_PREVIEW_EXTENSIONS: Tuple[str, ...] = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".bmp",
    ".webp",
    ".tif",
    ".tiff",
    ".ico",
)

RESAMPLE_LANCZOS = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)

THUMBNAIL_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), reason)
    for pattern, reason in (
        (r"^thumbs\.db$", "Windows thumbnail database"),
        (r"^ehthumbs(?:_vista)?\.db$", "Windows Media Center thumbnail database"),
        (r"^\.thumbnails", "Linux thumbnail cache"),
        (r"^thumbnail_", 'Filename starts with "thumbnail_"'),
        (r"_thumb(?:nail)?\.", 'Contains "_thumb" or "_thumbnail" before extension'),
        (r"\.thumb(?:nail)?\.", 'Contains ".thumb" or ".thumbnail" before extension'),
        (r"~[0-9]+x[0-9]+\.", "Contains dimensions like ~100x100 in filename"),
        (r"\.small\.", 'Contains ".small." in filename'),
        (r"\.mini\.", 'Contains ".mini." in filename'),
        (r"^mini_", 'Filename starts with "mini_"'),
        (r"^small_", 'Filename starts with "small_"'),
    )
)


@dataclass(frozen=True)
class ThumbnailMatch:
    path: str
    size_bytes: int
    reason: str

    @property
    def filename(self) -> str:
        return os.path.basename(self.path)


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
        return os.path.join(base, "Image-Tools", "thumbnail_cleaner_config.json")
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "image-tools", "thumbnail_cleaner_config.json")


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


def match_thumbnail(file_path: str, root_folder: Optional[str] = None) -> Optional[str]:
    """Return human-readable reason if file_path looks like a thumbnail or thumbnail cache."""
    filename = os.path.basename(file_path)
    for pattern, reason in THUMBNAIL_PATTERNS:
        if pattern.search(filename):
            return reason

    abs_dir = os.path.dirname(os.path.abspath(file_path))
    if root_folder:
        try:
            rel_dir = os.path.relpath(abs_dir, os.path.abspath(root_folder))
        except ValueError:
            rel_dir = abs_dir
    else:
        rel_dir = abs_dir

    if rel_dir and rel_dir != ".":
        parts = [p for p in re.split(r"[\\/]+", rel_dir) if p and p != "."]
        if any(part.lower() == ".thumbnails" for part in parts):
            return "Inside .thumbnails cache directory"

    return None


def load_preview_image(
    file_path: str, max_size: Tuple[int, int] = (320, 320)
) -> Tuple[Image.Image, Tuple[int, int]]:
    """Load and resize an image safely, releasing the OS file handle immediately."""
    with Image.open(file_path) as img:
        try:
            transposed = ImageOps.exif_transpose(img)
        except Exception:
            transposed = img
        orig_size = transposed.size
        transposed.load()
        copy = transposed.copy()

    if copy.mode not in ("RGB", "RGBA", "L"):
        target_mode = "RGBA" if "transparency" in copy.info else "RGB"
        copy = copy.convert(target_mode)
    copy.thumbnail(max_size, RESAMPLE_LANCZOS)
    return copy, orig_size


def delete_file(file_path: str, permanent: bool = False) -> None:
    """Move a file to Recycle Bin / Trash by default, or remove permanently."""
    norm = os.path.normpath(os.path.abspath(file_path))
    if permanent or send2trash is None:
        os.remove(norm)
    else:
        send2trash(norm)


def open_file(path: str) -> None:
    """Open file using the operating system's default viewer."""
    norm = os.path.normpath(os.path.abspath(path))
    system = platform.system()
    if system == "Windows":
        os.startfile(norm)  # type: ignore[attr-defined]
    elif system == "Darwin":
        subprocess.Popen(["open", norm])
    else:
        subprocess.Popen(["xdg-open", norm])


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


class ThumbnailScanner:
    """Background thread scanner that detects thumbnail files without blocking the GUI."""

    def __init__(self, root_folder: str, scan_id: int = 0) -> None:
        self.root_folder = root_folder
        self.scan_id = scan_id
        self.stop_event = threading.Event()
        self.result_queue: "queue.Queue[ThumbnailMatch]" = queue.Queue()
        self.progress_queue: "queue.Queue[Tuple[Any, ...]]" = queue.Queue()

    def stop(self) -> None:
        self.stop_event.set()

    def scan(self) -> None:
        start_time = time.monotonic()
        scanned = 0
        matched = 0
        last_update = 0.0

        try:
            for root, _, files in os.walk(self.root_folder, onerror=lambda _: None):
                if self.stop_event.is_set():
                    break
                for filename in files:
                    if self.stop_event.is_set():
                        break
                    scanned += 1
                    full_path = os.path.join(root, filename)
                    reason = match_thumbnail(full_path, root_folder=self.root_folder)
                    if reason is not None:
                        try:
                            size_bytes = os.path.getsize(full_path)
                        except OSError:
                            size_bytes = 0
                        matched += 1
                        self.result_queue.put(
                            ThumbnailMatch(path=full_path, size_bytes=size_bytes, reason=reason)
                        )

                    now = time.monotonic()
                    if now - last_update >= 0.1:
                        last_update = now
                        self.progress_queue.put(("progress", scanned, matched, root))

            self.progress_queue.put(
                ("done", scanned, matched, self.stop_event.is_set(), time.monotonic() - start_time)
            )
        except Exception as exc:
            self.progress_queue.put(("error", str(exc)))


class ThumbnailCleanerApp:
    """Desktop GUI application for finding, previewing, and cleaning thumbnail files."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(f"{APP_NAME} v{APP_VERSION}")
        self.root.geometry("1100x720")
        self.root.minsize(880, 540)

        self.config = load_config()
        self.folder_path = tk.StringVar()
        last_folder = self.config.get("last_folder")
        if isinstance(last_folder, str) and os.path.isdir(last_folder):
            self.folder_path.set(last_folder)

        self.filter_var = tk.StringVar()
        self.progress_text_var = tk.StringVar(value="Ready")
        self.summary_var = tk.StringVar()
        self.permanent_delete_var = tk.BooleanVar(value=send2trash is None)

        self.scanner: Optional[ThumbnailScanner] = None
        self.scan_thread: Optional[threading.Thread] = None
        self.scan_id = 0
        self._closing = False
        self._after_id: Optional[str] = None
        self._progress_running = False

        self.all_matches: List[ThumbnailMatch] = []
        self.items_by_iid: Dict[str, ThumbnailMatch] = {}
        self.selected_paths: Set[str] = set()
        self.sort_col: Optional[str] = None
        self.sort_reverse = False

        self.current_preview_image: Optional[ImageTk.PhotoImage] = None
        self.current_preview_path: Optional[str] = None

        self._create_widgets()
        self._update_delete_button_label()
        self._update_summary()

        self.filter_var.trace_add("write", lambda *_: self._refresh_tree())
        self.permanent_delete_var.trace_add("write", lambda *_: self._update_delete_button_label())
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._poll_queues()

    def _create_widgets(self) -> None:
        self.root.grid_columnconfigure(0, weight=1)
        self.root.grid_rowconfigure(1, weight=1)

        # Row 0: Folder selection & scan controls
        folder_frame = ttk.LabelFrame(self.root, text="Folder Selection", padding=8)
        folder_frame.grid(row=0, column=0, sticky="ew", padx=10, pady=(8, 4))
        folder_frame.grid_columnconfigure(1, weight=1)

        ttk.Label(folder_frame, text="Folder:").grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.folder_entry = ttk.Entry(folder_frame, textvariable=self.folder_path)
        self.folder_entry.grid(row=0, column=1, sticky="ew", padx=(0, 6))

        self.browse_btn = ttk.Button(folder_frame, text="Browse...", command=self.browse_folder)
        self.browse_btn.grid(row=0, column=2, padx=(0, 6))

        self.search_btn = ttk.Button(
            folder_frame, text="Search Thumbnails", command=self.search_thumbnails
        )
        self.search_btn.grid(row=0, column=3, padx=(0, 6))

        self.stop_btn = ttk.Button(
            folder_frame, text="Stop", command=self.stop_search, state="disabled"
        )
        self.stop_btn.grid(row=0, column=4)

        # Progress & filter row
        status_row = ttk.Frame(folder_frame)
        status_row.grid(row=1, column=0, columnspan=5, sticky="ew", pady=(6, 0))
        status_row.grid_columnconfigure(1, weight=1)

        self.progress = ttk.Progressbar(status_row, mode="indeterminate", length=180)
        self.progress.grid(row=0, column=0, padx=(0, 8))

        self.progress_label = ttk.Label(status_row, textvariable=self.progress_text_var)
        self.progress_label.grid(row=0, column=1, sticky="ew", padx=(0, 10))

        ttk.Label(status_row, text="Filter:").grid(row=0, column=2, padx=(0, 4))
        self.filter_entry = ttk.Entry(status_row, textvariable=self.filter_var, width=28)
        self.filter_entry.grid(row=0, column=3, sticky="e")

        # Row 1: Main split pane (Results | Image Preview)
        content_frame = ttk.Frame(self.root)
        content_frame.grid(row=1, column=0, sticky="nsew", padx=10, pady=4)
        content_frame.grid_columnconfigure(0, weight=3)
        content_frame.grid_columnconfigure(1, weight=1, minsize=330)
        content_frame.grid_rowconfigure(0, weight=1)

        # Left pane: Results Treeview
        results_frame = ttk.LabelFrame(content_frame, text="Found Thumbnails", padding=8)
        results_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        results_frame.grid_rowconfigure(0, weight=1)
        results_frame.grid_columnconfigure(0, weight=1)

        columns = ("selected", "size", "reason", "file")
        self.tree = ttk.Treeview(
            results_frame, columns=columns, show="headings", selectmode="browse"
        )
        self.tree.heading("selected", text="✓", command=lambda: self.sort_by_column("selected"))
        self.tree.heading("size", text="Size", command=lambda: self.sort_by_column("size"))
        self.tree.heading("reason", text="Reason", command=lambda: self.sort_by_column("reason"))
        self.tree.heading("file", text="File Path", command=lambda: self.sort_by_column("file"))

        self.tree.column("selected", width=42, anchor="center", stretch=False)
        self.tree.column("size", width=90, anchor="e", stretch=False)
        self.tree.column("reason", width=210, anchor="w", stretch=False)
        self.tree.column("file", width=420, anchor="w", stretch=True)

        self.tree.tag_configure("selected", background="#d8f5d8")
        self.tree.tag_configure("unselected", background="")

        vsb = ttk.Scrollbar(results_frame, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(results_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)

        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")

        # Right pane: Non-overlapping Image Preview
        self.preview_frame = ttk.LabelFrame(content_frame, text="Image Preview", padding=8)
        self.preview_frame.grid(row=0, column=1, sticky="nsew")
        self.preview_frame.grid_rowconfigure(0, weight=1)
        self.preview_frame.grid_rowconfigure(1, weight=0)
        self.preview_frame.grid_columnconfigure(0, weight=1)

        self.preview_image_label = ttk.Label(
            self.preview_frame, text="No image selected", anchor="center"
        )
        self.preview_image_label.grid(row=0, column=0, sticky="nsew")

        self.preview_info_label = ttk.Label(
            self.preview_frame, text="", wraplength=290, justify="left", anchor="w"
        )
        self.preview_info_label.grid(row=1, column=0, sticky="ew", pady=(8, 0))

        # Context menu & bindings
        self.context_menu = tk.Menu(self.root, tearoff=0)
        self.context_menu.add_command(label="Toggle Selection", command=self.toggle_focused_item)
        self.context_menu.add_separator()
        self.context_menu.add_command(label="Open File", command=self.open_focused_file)
        self.context_menu.add_command(label="Open File Location", command=self.open_focused_location)
        self.context_menu.add_command(label="Copy File Path", command=self.copy_focused_path)

        self.tree.bind("<Button-1>", self.on_tree_click)
        self.tree.bind("<Button-3>", self.show_context_menu)
        self.tree.bind("<<TreeviewSelect>>", self.on_tree_select)
        self.tree.bind("<space>", lambda _e: self.toggle_focused_item())

        # Row 2: Bottom action bar
        button_frame = ttk.Frame(self.root, padding=(10, 4, 10, 8))
        button_frame.grid(row=2, column=0, sticky="ew")

        ttk.Button(button_frame, text="Select All", command=self.select_all).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(button_frame, text="Deselect All", command=self.deselect_all).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(button_frame, text="Invert Selection", command=self.invert_selection).pack(
            side=tk.LEFT, padx=(0, 12)
        )

        ttk.Label(button_frame, textvariable=self.summary_var).pack(side=tk.LEFT, padx=(0, 12))

        self.delete_btn = ttk.Button(button_frame, command=self.delete_selected)
        self.delete_btn.pack(side=tk.RIGHT)

        self.perm_check = ttk.Checkbutton(
            button_frame,
            text="Permanent delete (skip Recycle Bin)",
            variable=self.permanent_delete_var,
        )
        if send2trash is None:
            self.perm_check.configure(state="disabled")
        self.perm_check.pack(side=tk.RIGHT, padx=(0, 12))

    def _update_delete_button_label(self) -> None:
        if self.permanent_delete_var.get() or send2trash is None:
            self.delete_btn.configure(text="Delete Selected Permanently")
        else:
            self.delete_btn.configure(text="Move Selected to Recycle Bin")

    def _persist_folder(self) -> None:
        folder = self.folder_path.get().strip()
        if folder and os.path.isdir(folder):
            self.config["last_folder"] = folder
            save_config(self.config)

    def browse_folder(self) -> None:
        initial = self.folder_path.get().strip() or os.path.expanduser("~")
        folder = filedialog.askdirectory(initialdir=initial if os.path.isdir(initial) else None)
        if folder:
            self.folder_path.set(folder)
            self._persist_folder()
            self.clear_results()

    def clear_results(self) -> None:
        self.tree.delete(*self.tree.get_children())
        self.all_matches.clear()
        self.items_by_iid.clear()
        self.selected_paths.clear()
        self.update_preview(None)
        self._update_summary()

    def _set_progress_running(self, running: bool) -> None:
        if running == self._progress_running:
            return
        self._progress_running = running
        if running:
            self.progress.start(12)
        else:
            self.progress.stop()

    def _matches_filter(self, match: ThumbnailMatch) -> bool:
        query = self.filter_var.get().strip().lower()
        if not query:
            return True
        return query in match.path.lower() or query in match.reason.lower()

    def _get_filtered_sorted_matches(self) -> List[ThumbnailMatch]:
        matches = [m for m in self.all_matches if self._matches_filter(m)]
        if self.sort_col == "selected":
            matches.sort(key=lambda m: m.path in self.selected_paths, reverse=self.sort_reverse)
        elif self.sort_col == "size":
            matches.sort(key=lambda m: m.size_bytes, reverse=self.sort_reverse)
        elif self.sort_col == "reason":
            matches.sort(key=lambda m: m.reason.lower(), reverse=self.sort_reverse)
        elif self.sort_col == "file":
            matches.sort(key=lambda m: m.path.lower(), reverse=self.sort_reverse)
        return matches

    def _insert_tree_row(self, match: ThumbnailMatch) -> None:
        is_sel = match.path in self.selected_paths
        mark = "☑" if is_sel else "☐"
        tag = "selected" if is_sel else "unselected"
        iid = self.tree.insert(
            "",
            "end",
            values=(mark, format_size(match.size_bytes), match.reason, match.path),
            tags=(tag,),
        )
        self.items_by_iid[iid] = match

    def _refresh_tree(self) -> None:
        self.tree.delete(*self.tree.get_children())
        self.items_by_iid.clear()
        for match in self._get_filtered_sorted_matches():
            self._insert_tree_row(match)
        self._update_summary()

    def _update_row_visual(self, iid: str) -> None:
        match = self.items_by_iid.get(iid)
        if not match:
            return
        is_sel = match.path in self.selected_paths
        mark = "☑" if is_sel else "☐"
        tag = "selected" if is_sel else "unselected"
        self.tree.item(
            iid,
            values=(mark, format_size(match.size_bytes), match.reason, match.path),
            tags=(tag,),
        )

    def _update_summary(self) -> None:
        total_count = len(self.all_matches)
        selected_matches = [m for m in self.all_matches if m.path in self.selected_paths]
        selected_bytes = sum(m.size_bytes for m in selected_matches)
        self.summary_var.set(
            f"Selected: {len(selected_matches)} / {total_count} ({format_size(selected_bytes)})"
        )

    def sort_by_column(self, col: str) -> None:
        if self.sort_col == col:
            self.sort_reverse = not self.sort_reverse
        else:
            self.sort_col = col
            self.sort_reverse = col in ("selected", "size")
        self._refresh_tree()

    def search_thumbnails(self) -> None:
        folder = self.folder_path.get().strip()
        if not folder:
            messagebox.showwarning("Warning", "Please select a folder first.")
            return
        if not os.path.isdir(folder):
            messagebox.showerror("Error", "The specified path is not a valid directory.")
            return

        self._persist_folder()
        self.clear_results()
        self.progress_text_var.set("Scanning files...")
        self._set_progress_running(True)
        self.search_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")

        self.scan_id += 1
        self.scanner = ThumbnailScanner(root_folder=folder, scan_id=self.scan_id)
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
            while added < 120:
                try:
                    match = scanner.result_queue.get_nowait()
                except Empty:
                    break
                self.all_matches.append(match)
                if self._matches_filter(match):
                    if self.sort_col is None:
                        self._insert_tree_row(match)
                    added += 1
            if added:
                if self.sort_col is not None:
                    self._refresh_tree()
                else:
                    self._update_summary()

            while True:
                try:
                    msg = scanner.progress_queue.get_nowait()
                except Empty:
                    break
                kind = msg[0]
                if kind == "progress":
                    _, scanned, matched, folder = msg
                    short_dir = folder if len(folder) <= 45 else "..." + folder[-42:]
                    self.progress_text_var.set(
                        f"Scanned {scanned} files, found {matched} thumbnails: {short_dir}"
                    )
                elif kind == "done":
                    _, scanned, matched, stopped, elapsed = msg
                    self._set_progress_running(False)
                    self.stop_btn.configure(state="disabled")
                    self.search_btn.configure(state="normal")
                    state_word = "stopped" if stopped else "complete"
                    self.progress_text_var.set(
                        f"Scan {state_word}: scanned {scanned} files, found {matched} thumbnails in {elapsed:.1f}s"
                    )
                    self._update_summary()
                    if not stopped and matched == 0:
                        messagebox.showinfo("Info", "No thumbnail files found.")
                elif kind == "error":
                    self._set_progress_running(False)
                    self.stop_btn.configure(state="disabled")
                    self.search_btn.configure(state="normal")
                    messagebox.showerror("Error", msg[1])

        self._after_id = self.root.after(50, self._poll_queues)

    def _toggle_item_selection(self, iid: str) -> None:
        match = self.items_by_iid.get(iid)
        if not match:
            return
        if match.path in self.selected_paths:
            self.selected_paths.remove(match.path)
        else:
            self.selected_paths.add(match.path)
        self._update_row_visual(iid)
        self._update_summary()

    def on_tree_click(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        item = self.tree.identify_row(event.y)
        if not item:
            return
        col = self.tree.identify_column(event.x)
        if col == "#1":
            self._toggle_item_selection(item)

    def on_tree_select(self, _event: tk.Event) -> None:  # type: ignore[type-arg]
        selected_item = self.tree.focus()
        if selected_item and selected_item in self.items_by_iid:
            self.update_preview(self.items_by_iid[selected_item])

    def update_preview(self, match: Optional[ThumbnailMatch]) -> None:
        if match is None:
            self.current_preview_image = None
            self.current_preview_path = None
            self.preview_image_label.configure(image="", text="No image selected")
            self.preview_info_label.configure(text="")
            return

        self.current_preview_path = match.path
        if not match.path.lower().endswith(IMAGE_PREVIEW_EXTENSIONS):
            self.current_preview_image = None
            self.preview_image_label.configure(image="", text="Not an image file")
            self.preview_info_label.configure(
                text=(
                    f"File: {match.filename}\n"
                    f"Size: {format_size(match.size_bytes)}\n"
                    f"Reason: {match.reason}"
                )
            )
            return

        try:
            pil_img, orig_size = load_preview_image(match.path, max_size=(320, 320))
            photo = ImageTk.PhotoImage(pil_img)
            self.current_preview_image = photo
            self.preview_image_label.configure(image=photo, text="")
            self.preview_info_label.configure(
                text=(
                    f"File: {match.filename}\n"
                    f"Dimensions: {orig_size[0]} x {orig_size[1]}\n"
                    f"Size: {format_size(match.size_bytes)}\n"
                    f"Reason: {match.reason}"
                )
            )
        except Exception as exc:
            self.current_preview_image = None
            self.preview_image_label.configure(image="", text=f"Error loading image:\n{exc}")
            self.preview_info_label.configure(
                text=f"File: {match.filename}\nReason: {match.reason}"
            )

    def toggle_focused_item(self) -> str:
        item = self.tree.focus()
        if item:
            self._toggle_item_selection(item)
        return "break"

    def show_context_menu(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        item = self.tree.identify_row(event.y)
        if item:
            self.tree.focus(item)
            self.tree.selection_set(item)
            self.context_menu.post(event.x_root, event.y_root)

    def _get_focused_match(self) -> Optional[ThumbnailMatch]:
        item = self.tree.focus()
        return self.items_by_iid.get(item) if item else None

    def open_focused_file(self) -> None:
        match = self._get_focused_match()
        if not match:
            return
        if not os.path.isfile(match.path):
            messagebox.showerror("Error", f"File not found:\n{match.path}")
            return
        try:
            open_file(match.path)
        except Exception as exc:
            messagebox.showerror("Error", f"Could not open file:\n{exc}")

    def open_focused_location(self) -> None:
        match = self._get_focused_match()
        if not match:
            return
        try:
            open_file_location(match.path)
        except Exception as exc:
            messagebox.showerror("Error", f"Could not open location:\n{exc}")

    def copy_focused_path(self) -> None:
        match = self._get_focused_match()
        if not match:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(match.path)

    def select_all(self) -> None:
        for iid, match in self.items_by_iid.items():
            self.selected_paths.add(match.path)
            self._update_row_visual(iid)
        self._update_summary()

    def deselect_all(self) -> None:
        for iid, match in self.items_by_iid.items():
            self.selected_paths.discard(match.path)
            self._update_row_visual(iid)
        self._update_summary()

    def invert_selection(self) -> None:
        for iid, match in self.items_by_iid.items():
            if match.path in self.selected_paths:
                self.selected_paths.remove(match.path)
            else:
                self.selected_paths.add(match.path)
            self._update_row_visual(iid)
        self._update_summary()

    def get_selected_matches(self) -> List[ThumbnailMatch]:
        return [m for m in self.all_matches if m.path in self.selected_paths]

    def delete_selected(self) -> None:
        targets = self.get_selected_matches()
        if not targets:
            messagebox.showwarning("Warning", "No files selected for deletion.")
            return

        permanent = bool(self.permanent_delete_var.get()) or send2trash is None
        total_size = sum(m.size_bytes for m in targets)
        if permanent:
            prompt = (
                f"Are you sure you want to PERMANENTLY delete {len(targets)} file(s) "
                f"({format_size(total_size)})?\n\nThis action cannot be undone."
            )
        else:
            prompt = (
                f"Move {len(targets)} selected file(s) ({format_size(total_size)}) "
                f"to the Recycle Bin / Trash?"
            )

        confirm = messagebox.askyesno("Confirm Deletion", prompt, icon=messagebox.WARNING)
        if not confirm:
            return

        target_paths = {m.path for m in targets}
        if self.current_preview_path in target_paths:
            self.update_preview(None)

        deleted_paths: Set[str] = set()
        errors: List[str] = []

        for match in targets:
            try:
                delete_file(match.path, permanent=permanent)
                deleted_paths.add(match.path)
            except Exception as exc:
                errors.append(f"{match.path}: {exc}")

        if deleted_paths:
            self.selected_paths -= deleted_paths
            self.all_matches = [m for m in self.all_matches if m.path not in deleted_paths]
            self._refresh_tree()

        action_word = "permanently deleted" if permanent else "moved to Recycle Bin / Trash"
        message = f"Successfully {action_word} {len(deleted_paths)} file(s)."
        if errors:
            message += f"\n\nFailed for {len(errors)} file(s):\n" + "\n".join(errors[:15])
        messagebox.showinfo("Deletion Complete", message)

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
        self.current_preview_image = None
        self._persist_folder()
        self.root.destroy()


def run_self_test(argv: List[str]) -> int:
    """Headless self-test mode for verifying frozen executables, preview handle release, and trash API."""
    parser = argparse.ArgumentParser(description=f"{APP_NAME} self-test")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--sample-dir", default=None)
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)

    report: Dict[str, Any] = {
        "app": APP_NAME,
        "version": APP_VERSION,
        "frozen": bool(getattr(sys, "frozen", False)),
        "tkinter_ok": tk is not None,
        "pillow_ok": Image is not None and ImageTk is not None and ImageOps is not None,
        "send2trash_ok": send2trash is not None,
        "checks": {},
        "passed": False,
    }

    passed = bool(report["tkinter_ok"] and report["pillow_ok"] and report["send2trash_ok"])

    if args.sample_dir:
        scanner = ThumbnailScanner(args.sample_dir)
        scanner.scan()
        matches: List[ThumbnailMatch] = []
        while True:
            try:
                matches.append(scanner.result_queue.get_nowait())
            except Empty:
                break

        preview_tested = False
        handle_released = False
        preview_dims: Optional[List[int]] = None

        for match in matches:
            if match.path.lower().endswith(IMAGE_PREVIEW_EXTENSIONS):
                img, orig_size = load_preview_image(match.path)
                preview_dims = list(orig_size)
                preview_tested = img.width <= 320 and img.height <= 320
                with tempfile.TemporaryDirectory() as tmpdir:
                    copy_path = os.path.join(tmpdir, os.path.basename(match.path))
                    shutil.copy2(match.path, copy_path)
                    _img2, _ = load_preview_image(copy_path)
                    os.remove(copy_path)
                    handle_released = not os.path.exists(copy_path)
                break

        report["checks"]["sample_dir"] = {
            "path": args.sample_dir,
            "matches_found": len(matches),
            "preview_tested": preview_tested,
            "preview_orig_dims": preview_dims,
            "handle_released": handle_released,
        }
        passed = passed and len(matches) > 0 and preview_tested and handle_released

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
    ThumbnailCleanerApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()