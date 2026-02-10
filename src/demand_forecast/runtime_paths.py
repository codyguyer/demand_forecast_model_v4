from __future__ import annotations

import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from .paths import DATA_DIR, OUTPUTS_DIR, REPO_ROOT


def _default_input_dirs() -> list[Path]:
    return [
        DATA_DIR / "processed",
        DATA_DIR / "interim",
        DATA_DIR / "raw",
        REPO_ROOT,
    ]


def resolve_input_file(
    filename: str,
    search_dirs: Optional[Iterable[Path]] = None,
    required: bool = True,
) -> Path:
    dirs = list(search_dirs) if search_dirs is not None else _default_input_dirs()
    for directory in dirs:
        candidate = directory / filename
        if candidate.exists():
            return candidate
    if required:
        searched = ", ".join(str(d) for d in dirs)
        raise FileNotFoundError(f"Could not find input file '{filename}' in: {searched}")
    return dirs[0] / filename


def resolve_optional_input_file(
    filename: str,
    search_dirs: Optional[Iterable[Path]] = None,
) -> Optional[Path]:
    path = resolve_input_file(filename, search_dirs=search_dirs, required=False)
    return path if path.exists() else None


def create_run_dir(script_name: str) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    safe_name = "".join(ch if ch.isalnum() or ch in {"_", "-"} else "_" for ch in script_name).strip("_")
    run_dir = OUTPUTS_DIR / f"{stamp}_{safe_name}"
    run_dir.mkdir(parents=True, exist_ok=True)
    return run_dir


def publish_to_processed(output_path: Path, target_name: Optional[str] = None) -> Path:
    processed_dir = DATA_DIR / "processed"
    processed_dir.mkdir(parents=True, exist_ok=True)
    target = processed_dir / (target_name or output_path.name)
    shutil.copy2(output_path, target)
    return target

