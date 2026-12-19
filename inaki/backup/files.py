"""Walks the folders an export packs, leaving out what never travels.

Never packed: hidden entries, ``__pycache__``, ``.git``, ``*.bak`` / ``*.tmp`` and
anything under an excluded path (previous backups, the instance's own config and databases
when a workspace contains the home). Symlinks are not followed: a link can point outside
the instance (or at another agent's data), so it is skipped and reported.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Iterator
from pathlib import Path

_SKIPPED_DIRS = frozenset({"__pycache__", ".git"})
_SKIPPED_SUFFIXES = (".bak", ".tmp", ".pyc")


def is_junk(name: str) -> bool:
    """``True`` for a file or folder name that never goes into a backup."""
    if name.startswith(".") or name in _SKIPPED_DIRS:
        return True
    lowered = name.lower()
    if lowered.endswith(_SKIPPED_SUFFIXES):
        return True
    # ``inaki.yaml.bak.20261009`` and ``tts.yaml.bak-20261213-perfiles`` are backups too.
    return "bak" in lowered.split(".")[1:] or ".bak-" in lowered


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def walk(
    root: Path,
    excluded: tuple[Path, ...] = (),
    unreadable: list[Path] | None = None,
) -> Iterator[tuple[Path, str] | tuple[None, str]]:
    """Yields ``(file, relative_posix_path)`` for every regular file under ``root``.

    ``excluded`` holds folders and files that never travel through this tree. Only the
    ones strictly BELOW ``root`` apply: an excluded ancestor of the root (the agents
    folder for an agent tree, an output folder that contains the instance) does not empty
    the tree. A skipped symlink is yielded as ``(None, relative_path)`` so the caller can
    warn about it. A folder that cannot be listed is appended to ``unreadable`` (when
    given): its files are not packed, and the caller must say so. Files are yielded in a
    stable (sorted) order.
    """
    root = root.resolve()
    applicable = tuple(
        e for e in (x.resolve() for x in excluded) if e != root and _is_within(e, root)
    )

    def on_error(exc: OSError) -> None:
        if unreadable is not None:
            unreadable.append(Path(exc.filename) if exc.filename else root)

    for current, dirnames, filenames in os.walk(root, onerror=on_error, followlinks=False):
        current_path = Path(current)
        kept: list[str] = []
        for name in sorted(dirnames):
            if is_junk(name):
                continue
            sub = current_path / name
            if any(_is_within(sub, e) for e in applicable):
                continue
            if sub.is_symlink():
                yield None, sub.relative_to(root).as_posix()
                continue
            kept.append(name)
        dirnames[:] = kept
        for name in sorted(filenames):
            if is_junk(name):
                continue
            path = current_path / name
            if any(_is_within(path, e) for e in applicable):
                continue
            rel = path.relative_to(root).as_posix()
            if path.is_symlink():
                yield None, rel
                continue
            if not path.is_file():
                continue
            yield path, rel


def under_any(path: Path, roots: Iterable[Path]) -> bool:
    """``True`` if ``path`` is one of ``roots`` or lies below one.

    Compared by FILE IDENTITY, not by spelling: on a case-insensitive filesystem (macOS)
    ``Secret.key`` and ``CONFIG/`` open ``secret.key`` and ``config/``, and ``resolve()``
    keeps the case as written. Neither an include nor a path read from a history row may get past
    the rules by changing case.
    """
    existing = [r for r in roots if r.exists()]
    for candidate in (path, *path.parents):
        for root in existing:
            if candidate == root:
                return True
            try:
                if os.path.samefile(candidate, root):
                    return True
            except OSError:
                continue
    return False
