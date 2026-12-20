# toboggan/core/filemap.py

from __future__ import annotations

import json
import posixpath
import re
from pathlib import Path
from typing import NamedTuple

from loguru import logger

_LONG_FORMAT_HEAD = re.compile(r"^([dlcbps-])[rwxsStT-]{9}\s+")
_LONG_FORMAT_NAME = re.compile(
    r"[A-Za-z]{3}\s+\d{1,2}\s+(?:\d{1,2}:\d{2}|\d{4})\s+(.+?)(?:\s+->\s+.*)?$"
)
# Standard GNU/BusyBox long listing, with the fields kept for display.
_LONG_FORMAT_FULL = re.compile(
    r"^([dlcbps-])([rwxsStT-]{9})[.+]?\s+"
    r"\d+\s+"
    r"(\S+)\s+(\S+)\s+"
    r"(\d+(?:[.,]\d+)?[KMGTPE]?)\s+"
    r"([A-Za-z]{3}\s+\d{1,2}\s+(?:\d{1,2}:\d{2}|\d{4}))\s+"
    r"(.+?)(?:\s+->\s+.*)?$"
)


class LsEntry(NamedTuple):
    """A listing entry: its type, plus the long-format fields when known."""

    is_dir: bool | None
    detail: str = ""


class RemoteFileMap:
    """Progressive cache of the remote filesystem built from observed output.

    Entries are stored per-directory as ``{name: is_directory}`` where
    *is_directory* is ``True``, ``False``, or ``None`` (unknown, e.g. symlinks
    or simple listings without type information).
    """

    def __init__(self, persist_path: Path | None = None):
        self._listings: dict[str, dict[str, bool | None]] = {}
        self._details: dict[str, dict[str, str]] = {}
        self._persist_path = persist_path
        if persist_path:
            self._load(persist_path)

    # -- mutation ----------------------------------------------------------

    def update(
        self,
        directory: str,
        entries: dict[str, bool | None] | dict[str, LsEntry],
        replace: bool = False,
    ) -> None:
        """Merge *entries* into the cache for *directory*.

        Values are either a type (``bool | None``) or an :class:`LsEntry`
        carrying long-format detail. With *replace*, the directory's previous
        contents are dropped first, so the stored order matches this listing.
        """
        key = _norm(directory)
        if replace:
            self._listings.pop(key, None)
            self._details.pop(key, None)
        bucket = self._listings.setdefault(key, {})
        details = self._details.setdefault(key, {})
        for name, value in entries.items():
            is_dir, detail = value if isinstance(value, LsEntry) else (value, "")
            if not (name in bucket and bucket[name] is not None and is_dir is None):
                bucket[name] = is_dir
            if detail:
                details[name] = detail

    def mark_directory(self, path: str) -> None:
        """Record that *path* is a valid directory (from a successful ``cd``)."""
        path = _norm(path)
        parent, name = posixpath.split(path)
        if name:
            self._listings.setdefault(parent or "/", {})[name] = True

    # -- query -------------------------------------------------------------

    def entries(self, directory: str) -> dict[str, bool | None] | None:
        """Return ``{name: is_dir}`` for *directory*, or None if not cached."""
        return self._listings.get(_norm(directory))

    def detail(self, directory: str, name: str) -> str:
        """Return the long-format detail for *name*, or an empty string."""
        return self._details.get(_norm(directory), {}).get(name, "")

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
            types = {}
            for directory, entries in self._listings.items():
                types[directory] = {n: (_type_to_int(v)) for n, v in entries.items()}
            data = {"types": types, "details": {d: e for d, e in self._details.items() if e}}
            self._persist_path.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
        except Exception as exc:
            logger.debug(f"Failed to save filemap: {exc}")

    def _load(self, path: Path) -> None:
        if not path.is_file():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            types = raw.get("types", raw)
            for directory, entries in types.items():
                bucket = self._listings.setdefault(directory, {})
                for name, val in entries.items():
                    bucket[name] = _int_to_type(val)
            for directory, entries in raw.get("details", {}).items():
                self._details.setdefault(directory, {}).update(entries)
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
        return {
            name: entry.is_dir for name, entry in RemoteFileMap.parse_ls_entries(output).items()
        }

    @staticmethod
    def parse_ls_entries(output: str) -> dict[str, LsEntry]:
        """Extract ``{name: LsEntry}`` from ``ls`` output, in listing order.

        Long-format lines also yield the permissions, owner, group, size and
        date for display; other formats yield the type alone.
        """
        entries: dict[str, LsEntry] = {}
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
                if full := _LONG_FORMAT_FULL.match(stripped):
                    kind, perms, owner, group, size, date, name = full.groups()
                    if name in (".", ".."):
                        continue
                    entries[name] = LsEntry(
                        _kind_to_type(kind), f"{kind}{perms} {owner} {group} {size} {date}"
                    )
                    continue
                head = _LONG_FORMAT_HEAD.match(stripped)
                tail = _LONG_FORMAT_NAME.search(stripped)
                if head and tail:
                    name = tail.group(1)
                    if name in (".", ".."):
                        continue
                    entries[name] = LsEntry(_kind_to_type(head.group(1)))
            else:
                name = stripped.rstrip("/")
                if not name or name in (".", ".."):
                    continue
                entries[name] = LsEntry(True if stripped.endswith("/") else None)

        return entries


def _norm(path: str) -> str:
    return posixpath.normpath(path)


def _kind_to_type(kind: str) -> bool | None:
    """Map an ``ls`` type character to is_dir; symlinks stay unknown."""
    if kind == "d":
        return True
    if kind == "l":
        return None
    return False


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
