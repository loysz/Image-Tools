import argparse
import hashlib
import os
import platform
import subprocess
import sys
from pathlib import Path
from typing import Dict, List


ROOT = Path(__file__).resolve().parent
DIST_DIR = ROOT / "dist"


def get_targets() -> Dict[str, Dict[str, object]]:
    return {
        "4k": {
            "script": "4K Video Search.py",
            "name": "4K-Video-Search",
            "extra_args": [
                "--collect-binaries",
                "pymediainfo",
                "--collect-data",
                "pymediainfo",
                "--hidden-import",
                "send2trash",
                "--collect-submodules",
                "send2trash",
                "--exclude-module",
                "PIL",
                "--exclude-module",
                "pytest",
            ],
        },
        "thumbnail": {
            "script": "Thumbnail Search.py",
            "name": "Thumbnail-Cleaner",
            "extra_args": [
                "--hidden-import",
                "PIL.ImageTk",
                "--hidden-import",
                "PIL.ImageOps",
                "--hidden-import",
                "send2trash",
                "--collect-submodules",
                "send2trash",
                "--exclude-module",
                "pymediainfo",
                "--exclude-module",
                "pytest",
            ],
        },
    }


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def build_target(key: str, cfg: Dict[str, object]) -> Path:
    script = ROOT / str(cfg["script"])
    if not script.is_file():
        raise FileNotFoundError(f"Entry script not found: {script}")

    name = str(cfg["name"])
    extra_args = list(cfg["extra_args"])  # type: ignore[arg-type]

    cmd: List[str] = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--onefile",
        "--windowed",
        "--noconfirm",
        "--clean",
        "--name",
        name,
        "--distpath",
        str(DIST_DIR),
        "--workpath",
        str(ROOT / "build" / name),
        "--specpath",
        str(ROOT / "build"),
        *extra_args,
        str(script),
    ]

    print(f"Building {name} from {script.name}...")
    subprocess.run(cmd, cwd=str(ROOT), check=True)

    ext = ".exe" if platform.system() == "Windows" else ""
    out_path = DIST_DIR / f"{name}{ext}"
    if not out_path.is_file() or out_path.stat().st_size == 0:
        raise RuntimeError(f"Expected output binary was not produced: {out_path}")

    size_mb = out_path.stat().st_size / (1024 * 1024)
    print(f"Built {out_path.name} ({size_mb:.2f} MB)")
    return out_path


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build standalone executables for Image-Tools using PyInstaller."
    )
    parser.add_argument(
        "--target",
        choices=("all", "4k", "thumbnail"),
        default="all",
        help="Which executable(s) to build (default: all).",
    )
    args = parser.parse_args()

    targets = get_targets()
    selected = list(targets.keys()) if args.target == "all" else [args.target]

    os.makedirs(DIST_DIR, exist_ok=True)
    built_files: List[Path] = []
    for key in selected:
        built_files.append(build_target(key, targets[key]))

    checksums_path = DIST_DIR / "SHA256SUMS.txt"
    lines = [f"{sha256_file(path)}  {path.name}\n" for path in built_files]
    checksums_path.write_text("".join(lines), encoding="utf-8")
    print(f"Wrote checksums to {checksums_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
