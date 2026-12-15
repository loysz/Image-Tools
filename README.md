# Image-Tools

A collection of two **standalone** desktop GUI utilities for finding 4K+ video files and cleaning up thumbnail / cache files. Available both as pre-built Windows executables and cross-platform Python scripts.

> **Note:** Each tool is an independent application with its own window and can be used or run separately.

---

## Downloads (Windows Releases)

Pre-built standalone Windows executables (no Python or FFmpeg installation required) are published on the [**GitHub Releases**](https://github.com/loysz/Image-Tools/releases) page:

- **`4K-Video-Search.exe`** — Standalone executable for `4K Video Search.py` (includes bundled MediaInfo binary)
- **`Thumbnail-Cleaner.exe`** — Standalone executable for `Thumbnail Search.py`
- **`SHA256SUMS.txt`** — SHA-256 verification checksums for both executables

Download the `.exe` you need and run it directly.

---

## Tools

### 1. `4K Video Search.py` (`4K-Video-Search.exe`)

Recursively scans folders using a bounded multi-threaded worker pool to locate 4K+ videos quickly without freezing the UI.

- **Supported extensions:** `.mp4`, `.mov`, `.avi`, `.mkv`, `.flv`, `.webm`, `.m4v`, `.wmv`, `.ts`, `.m2ts`, `.mts`, `.mpg`, `.mpeg`
- **Detection modes:**
  - **4K+ (Standard & Cropped)** *(default)*: Matches standard UHD/DCI 4K, cropped/cinemascope 4K (e.g. `3840x1600`, `4096x1716`), portrait 4K (`2160x3840`), and higher resolutions (5K/8K).
  - **Exact 4K Presets**: Matches explicit 4K/high-resolution presets (`3840x2160`, `4096x2160`, `3840x2560`, `2160x3840`, `2880x2160`, `4000x3000`, `4096x3072`, `3840x2400`, `3200x1800`).
- **Resolution probing:**
  1. Optional **Fast filename check** (`WxH` / `HxW` patterns in filenames) for instant matching.
  2. Built-in **MediaInfo** (`pymediainfo`) inspection for accurate stream dimensions without spawning subprocesses, with automatic **`ffprobe`** fallback if available.
- **Features:**
  - Live progress bar, file counter, and instant **Stop** support
  - Silent **PotPlayer** auto-detection on Windows with seamless **System Default Player** fallback (configurable via **Set Player...**, persisted automatically)
  - Clickable column headers for sorting (`Resolution`, `Size`, `Detected Via`, `File Path`) and live **Filter** box
  - Right-click context menu & keyboard shortcuts: **Preview Video** (`Double-Click` / `Enter`), **Open File Location**, **Copy File Path**, and **Move to Recycle Bin** (`Delete`)
  - **Export CSV...** for saving matched results

---

### 2. `Thumbnail Search.py` (`Thumbnail-Cleaner.exe`)

Recursively scans folders in a background thread for thumbnail and thumbnail-cache files, provides EXIF-aware image previews, and safely cleans selected items.

- **Detected patterns:**
  - `Thumbs.db`, `ehthumbs.db`, `ehthumbs_vista.db` (Windows thumbnail databases)
  - Files starting with `.thumbnails` or located inside a `.thumbnails/` cache directory
  - Prefixes: `thumbnail_`, `mini_`, `small_`
  - Infixes/suffixes before extension: `_thumb.`, `_thumbnail.`, `.thumb.`, `.thumbnail.`, `.small.`, `.mini.`
  - Dimension patterns such as `~100x100.`
- **Features:**
  - Non-blocking background scan with live progress and **Stop** button
  - Checkbox selection column (`✓` / `Space` key), **Select All**, **Deselect All**, **Invert Selection**, and live selected count + total reclaimable size
  - Clickable column sorting and live **Filter** box
  - Side-by-side **Image Preview** (EXIF orientation aware, up to `320x320` for `.png`, `.jpg`, `.jpeg`, `.gif`, `.bmp`, `.webp`, `.tif`, `.tiff`, `.ico`) with immediate file-handle release so files are never locked on deletion
  - **Safe by default:** Moves selected files to the **Recycle Bin / Trash** via `Send2Trash` (with an optional **Permanent delete** checkbox if you want to skip the Recycle Bin)
  - Right-click context menu: **Toggle Selection**, **Open File**, **Open File Location**, and **Copy File Path**

---

## Running from Source

### Requirements

- **Python 3.9+** with `tkinter`
  - Included by default in Windows and macOS official Python installers
  - On Debian/Ubuntu Linux: `sudo apt-get install python3-tk`
- Install runtime dependencies:
  ```bash
  pip install -r requirements.txt
  ```

[`requirements.txt`](requirements.txt) installs:
- `Pillow>=10.0.0`
- `pymediainfo>=6.1.0` (includes bundled MediaInfo native library wheels on Windows, macOS, and Linux)
- `Send2Trash>=1.8.2`

### Launch

Because filenames contain spaces, wrap script names in quotes (`python3` on Linux/macOS):

```bash
python "4K Video Search.py"
```

```bash
python "Thumbnail Search.py"
```

---

## Building Standalone Executables

To build standalone executables locally (building `.exe` targets must be run on Windows):

```bash
pip install -r requirements-build.txt
python build_exe.py
```

Outputs are written to `dist/`:
- `dist/4K-Video-Search.exe`
- `dist/Thumbnail-Cleaner.exe`
- `dist/SHA256SUMS.txt`

You can also build a single target with `python build_exe.py --target 4k` or `python build_exe.py --target thumbnail`.

---

## Running Tests

```bash
pip install -r requirements-build.txt
pytest -v
```

On headless Linux (CI / remote environments), run under `xvfb-run`:

```bash
xvfb-run -a pytest -v
```
