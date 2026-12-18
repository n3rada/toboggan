# toboggan/core/filemap.py

from __future__ import annotations

import json
import posixpath
import re
from pathlib import Path

from loguru import logger

_LONG_FORMAT_HEAD = re.compile(r"^([dlcbps-])[rwxsStT-]{9}\s+")
_LONG_FORMAT_NAME = re.compile(
    r"[A-Za-z]{3}\s+\d{1,2}\s+(?:\d{1,2}:\d{2}|\d{4})\s+(.+?)(?:\s+->\s+.*)?$"
)


class RemoteFileMap:
    """Progressive cache of the remote filesystem built from observed output.

    Entries are stored per-directory as ``{name: is_directory}`` where
    *is_directory* is ``True``, ``False``, or ``None`` (unknown, e.g. symlinks
    or simple listings without type information).
    """

    def __init__(self, persist_path: Path | None = None):
        self._listings: dict[str, dict[str, bool | None]] = {}
        self._persist_path = persist_path
        if persist_path:
            self._load(persist_path)

    # -- mutation ----------------------------------------------------------

    def update(self, directory: str, entries: dict[str, bool | None]) -> None:
        """Merge *entries* into the cache for *directory*."""
        bucket = self._listings.setdefault(_norm(directory), {})
        for name, is_dir in entries.items():
            if name in bucket and bucket[name] is not None and is_dir is None:
                continue
            bucket[name] = is_dir

    def mark_directory(self, path: str) -> None:
        """Record that *path* is a valid directory (from a successful ``cd``)."""
        path = _norm(path)
        parent, name = posixpath.split(path)
        if name:
            self._listings.setdefault(parent or "/", {})[name] = True

    # -- query -------------------------------------------------------------

    def completions(
        self, partial: str, cwd: str, dirs_only: bool = False
    ) -> list[tuple[str, bool | None]]:
        """Return ``(name, is_dir)`` pairs that match *partial* inside *cwd*."""
        if "/" in partial:
            dir_part, prefix = partial.rsplit("/", 1)
            dir_part = dir_part or "/"
            if not dir_part.startswith("/"):
                dir_part = posixpath.normpath(posixpath.join(cwd, dir_part))
        else:
            dir_part = cwd
            prefix = partial

        dir_part = _norm(dir_part)
        bucket = self._listings.get(dir_part)
        if bucket is None:
            return []

        results = []
        for name, is_dir in sorted(bucket.items()):
            if not name.startswith(prefix):
                continue
            if dirs_only and is_dir is False:
                continue
            results.append((name, is_dir))
        return results

    # -- persistence ---------------------------------------------------------

    def save(self) -> None:
        """Write the map to disk if a persist path was given."""
        if not self._persist_path:
            return
        try:
            # bool | None → 1 / 0 / -1 for compact JSON
            data = {}
            for directory, entries in self._listings.items():
                data[directory] = {n: (_type_to_int(v)) for n, v in entries.items()}
            self._persist_path.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
        except Exception as exc:
            logger.debug(f"Failed to save filemap: {exc}")

    def _load(self, path: Path) -> None:
        if not path.is_file():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            for directory, entries in raw.items():
                bucket = self._listings.setdefault(directory, {})
                for name, val in entries.items():
                    bucket[name] = _int_to_type(val)
            logger.debug(f"Loaded filemap ({sum(len(v) for v in self._listings.values())} entries)")
        except Exception as exc:
            logger.debug(f"Failed to load filemap: {exc}")

    # -- display -------------------------------------------------------------

    @property
    def entry_count(self) -> int:
        return sum(len(v) for v in self._listings.values())

    @property
    def directory_count(self) -> int:
        return len(self._listings)

    def render_tree(self, root: str = "/", max_depth: int = 8) -> str:
        """Return a text tree of the cached filesystem from *root*."""
        lines: list[str] = [root]
        self._render_subtree(lines, _norm(root), "", max_depth, 0)
        return "\n".join(lines)

    def _render_subtree(
        self, lines: list[str], directory: str, indent: str, max_depth: int, depth: int
    ) -> None:
        if depth >= max_depth:
            return
        bucket = self._listings.get(directory)
        if not bucket:
            return
        entries = sorted(bucket.items())
        for i, (name, is_dir) in enumerate(entries):
            is_last = i == len(entries) - 1
            connector = "└── " if is_last else "├── "
            suffix = "/" if is_dir else ("" if is_dir is False else "")
            lines.append(f"{indent}{connector}{name}{suffix}")
            if is_dir is not False:
                child_path = posixpath.join(directory, name)
                child_indent = indent + ("    " if is_last else "│   ")
                self._render_subtree(lines, _norm(child_path), child_indent, max_depth, depth + 1)

    # -- output parsing ----------------------------------------------------

    @staticmethod
    def parse_ls_output(output: str) -> dict[str, bool | None]:
        """Extract ``{name: is_directory}`` from ``ls`` output."""
        entries: dict[str, bool | None] = {}
        lines = output.strip().splitlines()
        if not lines:
            return entries

        # Detect long format from first data line
        is_long = False
        for line in lines:
            stripped = line.strip()
            if stripped and not stripped.startswith("total "):
                is_long = bool(_LONG_FORMAT_HEAD.match(stripped))
                break

        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("total "):
                continue

            if is_long:
                head = _LONG_FORMAT_HEAD.match(stripped)
                tail = _LONG_FORMAT_NAME.search(stripped)
                if head and tail:
                    name = tail.group(1)
                    if name in (".", ".."):
                        continue
                    entry_type = head.group(1)
                    if entry_type == "d":
                        entries[name] = True
                    elif entry_type == "l":
                        entries[name] = None
                    else:
                        entries[name] = False
            else:
                name = stripped.rstrip("/")
                if not name or name in (".", ".."):
                    continue
                entries[name] = True if stripped.endswith("/") else None

        return entries


def _norm(path: str) -> str:
    return posixpath.normpath(path)


def _type_to_int(val: bool | None) -> int:
    if val is True:
        return 1
    if val is False:
        return 0
    return -1


def _int_to_type(val: int) -> bool | None:
    if val == 1:
        return True
    if val == 0:
        return False
    return None
