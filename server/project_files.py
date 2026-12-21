"""Text files and folders the Storyboard AD writes into a board's own project folder.

The AD proposes ``make_folder`` / ``write_file`` (and ``write_acestep_preset``,
which becomes a ``write_file`` of a JSON preset, see ``acestep_preset``); the
user applies them and the browser calls the ``/files`` and ``/folders``
endpoints, which land here. Everything stays inside the project folder:

- paths are relative, with no ``..``, no hidden parts and plain characters;
- the board file and the folders the app manages itself (``shots``,
  ``frames``) are off limits, so a write can never touch a render;
- only text files (.txt, .md, .json, .lrc, .srt), up to ``MAX_BYTES``;
- an existing file is replaced only when the request says ``overwrite``,
  and its old version is first copied to ``work/file-backups/``.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from .store import BOARD_FILE

TEXT_SUFFIXES = {".txt", ".md", ".json", ".lrc", ".srt"}
MAX_BYTES = 256 * 1024
MAX_DEPTH = 4
#: Top-level folders the app writes itself.
RESERVED_TOP = {"shots", "frames", "scene-versions"}
BACKUP_DIR = "work/file-backups"
_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.()+-]*")
#: Listing for the AD's context: how many entries, and folders not worth listing.
LIST_LIMIT = 120
LIST_DEPTH = 3
#: How much of one file the AD reads in a turn (``readFiles``).
READ_MAX_BYTES = 64 * 1024
LIST_SKIP = {"shots", "frames", "scene-versions", "file-backups", "__pycache__"}


def clean_rel_path(rel: Any, *, folder: bool = False) -> str | None:
    """*rel* as a safe path inside a project folder, or None.

    Backslashes count as separators and a leading ``./`` or ``/`` is
    dropped, so ``music\\song.txt`` and ``/music/song.txt`` both mean
    ``music/song.txt``. A file needs a text suffix; a folder must not look
    like one of those files.
    """
    if not isinstance(rel, str):
        return None
    text = rel.strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = text.strip("/")
    parts = [p for p in text.split("/")]
    if not text or len(parts) > MAX_DEPTH:
        return None
    for part in parts:
        if part in ("", ".", "..") or not _PART.fullmatch(part) or part.endswith((" ", ".")):
            return None
    if parts[0].lower() in RESERVED_TOP:
        return None
    suffix = Path(parts[-1]).suffix.lower()
    if folder:
        if suffix in TEXT_SUFFIXES:
            return None
    else:
        if suffix not in TEXT_SUFFIXES or len(parts) == 1 and parts[0].lower() == BOARD_FILE.lower():
            return None
    return "/".join(parts)


def _inside(project_dir: Path, rel: str) -> Path:
    root = project_dir.resolve()
    target = (root / rel).resolve()
    if target != root and root not in target.parents:
        raise ValueError(f"{rel} is outside the project folder")
    return target


def make_folder(project_dir: Path, rel: Any) -> dict[str, Any]:
    clean = clean_rel_path(rel, folder=True)
    if clean is None:
        raise ValueError(f"not a folder path this project can use: {rel!r}")
    target = _inside(project_dir, clean)
    if target.exists() and not target.is_dir():
        raise ValueError(f"{clean} already exists and is a file")
    created = not target.exists()
    target.mkdir(parents=True, exist_ok=True)
    return {"path": clean + "/", "created": created}


def write_text(project_dir: Path, rel: Any, content: Any, overwrite: bool = False) -> dict[str, Any]:
    """Write *content* to *rel* in the project folder; returns what happened.

    Raises FileExistsError when the file exists and *overwrite* is false, so
    the AD's proposal can never replace a file by accident.
    """
    clean = clean_rel_path(rel)
    if clean is None:
        raise ValueError(f"not a text-file path this project can use: {rel!r} "
                         f"(use .txt, .md, .json, .lrc or .srt, inside the project folder)")
    if not isinstance(content, str):
        raise ValueError("content must be text")
    data = content.encode("utf-8")
    if len(data) > MAX_BYTES:
        raise ValueError(f"{clean} would be {len(data)} bytes; the limit is {MAX_BYTES}")
    if clean.lower().endswith(".json"):
        try:
            json.loads(content)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{clean} is not valid JSON: {exc}") from exc
    target = _inside(project_dir, clean)
    if target.exists() and target.is_dir():
        raise ValueError(f"{clean} is a folder")
    backup = None
    if target.exists():
        if not overwrite:
            raise FileExistsError(f"{clean} already exists; ask to replace it to overwrite")
        if target.read_bytes() == data:
            return {"path": clean, "bytes": len(data), "created": False, "unchanged": True, "backup": None}
        stamp = time.strftime("%Y%m%d-%H%M%S")
        name = clean.replace("/", "__")
        backup_rel = f"{BACKUP_DIR}/{Path(name).stem}.{stamp}{Path(name).suffix}"
        backup_path = _inside(project_dir, backup_rel)
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        backup_path.write_bytes(target.read_bytes())
        backup = backup_rel
    created = not target.exists()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp")
    tmp.write_bytes(data)
    tmp.replace(target)
    return {"path": clean, "bytes": len(data), "created": created, "unchanged": False, "backup": backup}


def listing(project_dir: Path | None, limit: int = LIST_LIMIT) -> list[str]:
    """The project folder's contents for the AD: relative paths, folders
    ending in "/", ``LIST_DEPTH`` levels deep, without render output or backups."""
    if project_dir is None or not project_dir.is_dir():
        return []
    out: list[str] = []

    def walk(folder: Path, prefix: str, depth: int) -> None:
        for entry in sorted(folder.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if len(out) >= limit:
                return
            name = entry.name
            if name.startswith(".") or name in LIST_SKIP or (not prefix and name == BOARD_FILE):
                continue
            if entry.is_dir():
                out.append(f"{prefix}{name}/")
                if depth < LIST_DEPTH:
                    walk(entry, f"{prefix}{name}/", depth + 1)
            else:
                out.append(f"{prefix}{name}")

    walk(project_dir, "", 1)
    return out


def read_text(project_dir: Path | None, rel: Any) -> str:
    """One text file from the project folder for the AD to read, as a block
    that names it; a file it may not read, or cannot, says so instead."""
    clean = clean_rel_path(rel)
    if clean is None or project_dir is None:
        return f"FILE {rel}: not a text file in this project (.txt, .md, .json, .lrc or .srt)."
    try:
        target = _inside(project_dir, clean)
        data = target.read_bytes()
    except (OSError, ValueError):
        return f"FILE {clean}: not found."
    text = data[:READ_MAX_BYTES].decode("utf-8", errors="replace")
    cut = f" (first {READ_MAX_BYTES // 1024} KB of {len(data) // 1024} KB)" if len(data) > READ_MAX_BYTES else ""
    return f"FILE {clean}{cut}:\n{text}"
