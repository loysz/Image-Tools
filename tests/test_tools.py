import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from queue import Empty
from unittest import mock

import pytest
import tkinter as tk
from PIL import Image


REPO_ROOT = Path(__file__).resolve().parent.parent


def load_module(filename: str, module_name: str):
    path = REPO_ROOT / filename
    spec = importlib.util.spec_from_file_location(module_name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


video_mod = load_module("4K Video Search.py", "video_search_mod")
thumb_mod = load_module("Thumbnail Search.py", "thumbnail_search_mod")


def _find_video_generator() -> str:
    if shutil.which("ffmpeg"):
        return "ffmpeg"
    try:
        import av  # noqa: F401

        return "av"
    except ImportError:
        pass
    try:
        import imageio_ffmpeg  # noqa: F401

        return "imageio_ffmpeg"
    except ImportError:
        pass
    return ""


def create_synthetic_mp4(out_path: Path, width: int, height: int) -> None:
    backend = _find_video_generator()
    if not backend:
        pytest.skip("No ffmpeg / av / imageio-ffmpeg available to generate synthetic MP4")

    if backend in ("ffmpeg", "imageio_ffmpeg"):
        if backend == "ffmpeg":
            exe = shutil.which("ffmpeg")
        else:
            import imageio_ffmpeg

            exe = imageio_ffmpeg.get_ffmpeg_exe()
        assert exe is not None
        subprocess.run(
            [
                exe,
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"color=c=black:s={width}x{height}:d=0.1",
                "-frames:v",
                "1",
                "-c:v",
                "mpeg4",
                str(out_path),
            ],
            check=True,
            capture_output=True,
        )
        return

    import av

    container = av.open(str(out_path), mode="w")
    try:
        stream = container.add_stream("mpeg4", rate=1)
        stream.width = width
        stream.height = height
        stream.pix_fmt = "yuv420p"
        frame = av.VideoFrame(width, height, "yuv420p")
        for packet in stream.encode(frame):
            container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
    finally:
        container.close()


def _drain_queue(q):
    items = []
    while True:
        try:
            items.append(q.get_nowait())
        except Empty:
            break
    return items


# ---------------------------------------------------------------------------
# 4K Video Search tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "w,h,mode,expected",
    [
        (3840, 2160, video_mod.MODE_4K_PLUS, True),
        (2160, 3840, video_mod.MODE_4K_PLUS, True),
        (4096, 2160, video_mod.MODE_4K_PLUS, True),
        (3840, 1600, video_mod.MODE_4K_PLUS, True),
        (4096, 1716, video_mod.MODE_4K_PLUS, True),
        (3200, 1800, video_mod.MODE_4K_PLUS, True),
        (7680, 4320, video_mod.MODE_4K_PLUS, True),
        (1920, 1080, video_mod.MODE_4K_PLUS, False),
        (2560, 1440, video_mod.MODE_4K_PLUS, False),
        (1280, 720, video_mod.MODE_4K_PLUS, False),
        (0, 0, video_mod.MODE_4K_PLUS, False),
        (-3840, 2160, video_mod.MODE_4K_PLUS, False),
        # Exact mode tests
        (3840, 2160, video_mod.MODE_EXACT, True),
        (2160, 3840, video_mod.MODE_EXACT, True),
        (4096, 2160, video_mod.MODE_EXACT, True),
        (3200, 1800, video_mod.MODE_EXACT, True),
        (3840, 1600, video_mod.MODE_EXACT, False),
        (7680, 4320, video_mod.MODE_EXACT, False),
    ],
)
def test_is_4k_resolution(w: int, h: int, mode: str, expected: bool) -> None:
    assert video_mod.is_4k_resolution(w, h, mode=mode) is expected


def test_detect_resolution_from_filename() -> None:
    assert video_mod.detect_resolution_from_filename("clip_3840x2160.mp4") == (3840, 2160)
    assert video_mod.detect_resolution_from_filename("2160X3840_vertical.mov") == (2160, 3840)
    assert video_mod.detect_resolution_from_filename("cinema_3840×1600.mkv") == (3840, 1600)
    assert video_mod.detect_resolution_from_filename("mix_1920x1080_3840x2160.mp4") == (3840, 2160)
    assert video_mod.detect_resolution_from_filename("movie_1920x1080.mp4") is None
    assert video_mod.detect_resolution_from_filename("vacation_2025.mp4") is None
    assert (
        video_mod.detect_resolution_from_filename("cinema_3840x1600.mkv", mode=video_mod.MODE_EXACT)
        is None
    )


def test_probe_real_synthetic_videos(tmp_path: Path) -> None:
    vid_4k = tmp_path / "alpha.mp4"
    vid_1080p = tmp_path / "beta.mp4"
    create_synthetic_mp4(vid_4k, 3840, 2160)
    create_synthetic_mp4(vid_1080p, 1920, 1080)

    dims_4k, backend_4k = video_mod.probe_video_resolution(str(vid_4k))
    assert dims_4k == (3840, 2160)
    assert backend_4k in ("MediaInfo", "ffprobe")
    assert video_mod.is_4k_resolution(*dims_4k)

    dims_1080p, backend_1080p = video_mod.probe_video_resolution(str(vid_1080p))
    assert dims_1080p == (1920, 1080)
    assert backend_1080p in ("MediaInfo", "ffprobe")
    assert not video_mod.is_4k_resolution(*dims_1080p)


def test_video_scanner_multithreaded_concurrent(tmp_path: Path) -> None:
    sub = tmp_path / "nested"
    sub.mkdir()

    # 4 real 4K MP4s without resolution in filename
    base_4k = tmp_path / "master_4k.mp4"
    create_synthetic_mp4(base_4k, 3840, 2160)
    real_4k_paths = []
    for idx in range(4):
        dst = (sub if idx % 2 else tmp_path) / f"clip_{idx}.mp4"
        shutil.copy2(base_4k, dst)
        real_4k_paths.append(dst)

    # 8 real 1080p MP4s (should be ignored)
    base_1080 = tmp_path / "master_1080.mp4"
    create_synthetic_mp4(base_1080, 1920, 1080)
    for idx in range(8):
        dst = (sub if idx % 2 else tmp_path) / f"hd_{idx}.mp4"
        shutil.copy2(base_1080, dst)

    # Remove masters so counts are exact
    base_4k.unlink()
    base_1080.unlink()

    # 4 filename-tagged 4K files + 1 corrupt mp4 + 1 non-video file
    tagged_paths = []
    for idx in range(4):
        p = sub / f"render_{idx}_3840x2160.mkv"
        p.write_bytes(b"fake-mkv-payload")
        tagged_paths.append(p)

    (tmp_path / "corrupt.mp4").write_bytes(b"not a valid mp4 stream")
    (tmp_path / "readme_3840x2160.txt").write_text("ignore non-video", encoding="utf-8")

    scanner = video_mod.VideoScanner(
        str(tmp_path), mode=video_mod.MODE_4K_PLUS, fast_filename_first=True, max_workers=4
    )
    scanner.scan()

    results = _drain_queue(scanner.result_queue)
    progress = _drain_queue(scanner.progress_queue)

    found_paths = {Path(r.path) for r in results}
    expected_paths = set(real_4k_paths + tagged_paths)
    assert found_paths == expected_paths

    for r in results:
        assert (r.width, r.height) == (3840, 2160)
        if Path(r.path) in real_4k_paths:
            assert r.source in ("MediaInfo", "ffprobe")
        else:
            assert r.source == "Filename"

    done_msgs = [m for m in progress if m[0] == "done"]
    assert len(done_msgs) == 1
    _, processed, total, stopped, _elapsed = done_msgs[0]
    assert total == 17  # 4 real 4K + 8 1080p + 4 tagged + 1 corrupt
    assert processed == 17
    assert stopped is False


def test_video_scanner_stop(tmp_path: Path) -> None:
    for idx in range(25):
        (tmp_path / f"v_{idx}.mp4").write_bytes(b"dummy")

    scanner = video_mod.VideoScanner(str(tmp_path), max_workers=2)
    scanner.stop()
    scanner.scan()
    progress = _drain_queue(scanner.progress_queue)
    done_msgs = [m for m in progress if m[0] == "done"]
    assert len(done_msgs) == 1
    assert done_msgs[0][3] is True


def test_video_search_cli_self_test(tmp_path: Path) -> None:
    sample_4k = tmp_path / "alpha.mp4"
    sample_non4k = tmp_path / "beta.mp4"
    out_json = tmp_path / "report.json"
    create_synthetic_mp4(sample_4k, 3840, 2160)
    create_synthetic_mp4(sample_non4k, 1920, 1080)

    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "4K Video Search.py"),
            "--self-test",
            "--sample-4k",
            str(sample_4k),
            "--sample-non4k",
            str(sample_non4k),
            "--out",
            str(out_json),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert data["passed"] is True
    assert data["mediainfo_ok"] is True
    assert data["send2trash_ok"] is True
    assert data["checks"]["sample_4k"]["is_4k"] is True
    assert data["checks"]["sample_non4k"]["not_4k"] is True


def test_video_search_gui_smoke(tmp_path: Path) -> None:
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"No display available for Tk GUI test: {exc}")

    app = video_mod.VideoSearchApp(root)
    try:
        r1 = video_mod.VideoResult(str(tmp_path / "b_clip.mp4"), 5000, 3840, 2160, "MediaInfo")
        r2 = video_mod.VideoResult(str(tmp_path / "a_clip.mp4"), 9000, 4096, 2160, "Filename")
        app.all_results = [r1, r2]
        app._refresh_tree()
        assert len(app.tree.get_children()) == 2

        app.sort_by_column("size")
        ordered_paths = [app.items_by_iid[i].path for i in app.tree.get_children()]
        assert ordered_paths == [r2.path, r1.path]

        app.filter_var.set("a_clip")
        root.update()
        assert len(app.tree.get_children()) == 1
    finally:
        app.on_close()


# ---------------------------------------------------------------------------
# Thumbnail Cleaner tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rel_path,should_match",
    [
        ("Thumbs.db", True),
        ("THUMBS.DB", True),
        ("ehthumbs.db", True),
        ("ehthumbs_vista.db", True),
        (".thumbnails_cache", True),
        ("thumbnail_01.jpg", True),
        ("pic_thumb.png", True),
        ("pic_thumbnail.JPEG", True),
        ("pic.thumb.jpg", True),
        ("pic.thumbnail.png", True),
        ("img~100x100.jpg", True),
        ("banner.small.png", True),
        ("avatar.mini.webp", True),
        ("mini_icon.jpg", True),
        ("small_photo.png", True),
        (".thumbnails/nested/abc123.png", True),
        ("vacation.jpg", False),
        ("thumbelina.jpg", False),
        ("notes.txt", False),
    ],
)
def test_match_thumbnail_patterns(tmp_path: Path, rel_path: str, should_match: bool) -> None:
    full_path = tmp_path / rel_path
    reason = thumb_mod.match_thumbnail(str(full_path), root_folder=str(tmp_path))
    if should_match:
        assert reason is not None
    else:
        assert reason is None


def test_match_thumbnail_ignores_ancestor_dot_thumbnails(tmp_path: Path) -> None:
    unrelated_root = tmp_path / ".thumbnails" / "photos"
    unrelated_root.mkdir(parents=True)
    target = unrelated_root / "family_portrait.jpg"
    assert thumb_mod.match_thumbnail(str(target), root_folder=str(unrelated_root)) is None


def test_thumbnail_scanner_background_and_stop(tmp_path: Path) -> None:
    cache_dir = tmp_path / ".thumbnails"
    cache_dir.mkdir()
    (tmp_path / "Thumbs.db").write_bytes(b"db")
    (tmp_path / "photo_thumb.png").write_bytes(b"png")
    (cache_dir / "cached_img.png").write_bytes(b"cache")
    (tmp_path / "holiday.jpg").write_bytes(b"keep")

    scanner = thumb_mod.ThumbnailScanner(str(tmp_path))
    scanner.scan()
    matches = _drain_queue(scanner.result_queue)
    progress = _drain_queue(scanner.progress_queue)

    matched_names = {Path(m.path).name for m in matches}
    assert matched_names == {"Thumbs.db", "photo_thumb.png", "cached_img.png"}
    done_msgs = [m for m in progress if m[0] == "done"]
    assert len(done_msgs) == 1
    assert done_msgs[0][1] == 4
    assert done_msgs[0][2] == 3
    assert done_msgs[0][3] is False

    # Verify stop halts scan cleanly
    stopped_scanner = thumb_mod.ThumbnailScanner(str(tmp_path))
    stopped_scanner.stop()
    stopped_scanner.scan()
    stopped_progress = _drain_queue(stopped_scanner.progress_queue)
    assert stopped_progress[-1][0] == "done"
    assert stopped_progress[-1][3] is True


def test_load_preview_image_releases_handle(tmp_path: Path) -> None:
    for ext in ("png", "jpg", "webp"):
        img_path = tmp_path / f"sample_thumb.{ext}"
        src = Image.new("RGB", (640, 480), color=(40, 120, 200))
        src.save(img_path)

        preview, orig_size = thumb_mod.load_preview_image(str(img_path), max_size=(320, 320))
        assert orig_size == (640, 480)
        assert preview.width <= 320
        assert preview.height <= 320

        # Immediately unlink to prove OS file descriptor is released
        os.remove(img_path)
        assert not img_path.exists()


def test_delete_file_trash_and_permanent(tmp_path: Path) -> None:
    perm_file = tmp_path / "perm_thumb.png"
    perm_file.write_bytes(b"123")
    thumb_mod.delete_file(str(perm_file), permanent=True)
    assert not perm_file.exists()

    trash_file = tmp_path / "trash_thumb.png"
    trash_file.write_bytes(b"456")
    with mock.patch.object(thumb_mod, "send2trash") as mocked_trash:
        thumb_mod.delete_file(str(trash_file), permanent=False)
        mocked_trash.assert_called_once_with(os.path.normpath(os.path.abspath(str(trash_file))))


def test_thumbnail_cleaner_cli_self_test(tmp_path: Path) -> None:
    sample_dir = tmp_path / "thumbs_sample"
    sample_dir.mkdir()
    img_path = sample_dir / "photo_thumb.png"
    Image.new("RGB", (400, 300), color=(255, 0, 0)).save(img_path)
    (sample_dir / "Thumbs.db").write_bytes(b"db")
    (sample_dir / "keep.jpg").write_bytes(b"keep")
    out_json = tmp_path / "thumb_report.json"

    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "Thumbnail Search.py"),
            "--self-test",
            "--sample-dir",
            str(sample_dir),
            "--out",
            str(out_json),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert data["passed"] is True
    assert data["pillow_ok"] is True
    assert data["send2trash_ok"] is True
    assert data["checks"]["sample_dir"]["matches_found"] == 2
    assert data["checks"]["sample_dir"]["preview_tested"] is True
    assert data["checks"]["sample_dir"]["handle_released"] is True


def test_thumbnail_cleaner_gui_smoke(tmp_path: Path) -> None:
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"No display available for Tk GUI test: {exc}")

    img_path = tmp_path / "pic_thumb.png"
    Image.new("RGB", (400, 200), color=(10, 180, 90)).save(img_path)
    db_path = tmp_path / "Thumbs.db"
    db_path.write_bytes(b"db")

    app = thumb_mod.ThumbnailCleanerApp(root)
    try:
        app.folder_path.set(str(tmp_path))
        app.search_thumbnails()

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and len(app.all_matches) < 2:
            root.update()
            time.sleep(0.05)

        root.update()
        assert len(app.all_matches) == 2

        # Select first item and trigger preview
        children = app.tree.get_children()
        assert len(children) == 2
        app.tree.focus(children[0])
        app.tree.selection_set(children[0])
        app.on_tree_select(None)  # type: ignore[arg-type]
        root.update()

        app.select_all()
        assert len(app.get_selected_matches()) == 2

        app.permanent_delete_var.set(True)
        with mock.patch.object(thumb_mod.messagebox, "askyesno", return_value=True), mock.patch.object(
            thumb_mod.messagebox, "showinfo"
        ):
            app.delete_selected()

        assert not img_path.exists()
        assert not db_path.exists()
        assert len(app.all_matches) == 0
    finally:
        app.on_close()
