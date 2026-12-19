"""Streaming ZIP writer for backups.

- Written to a temp file in the output folder and moved into place with ``os.replace``:
  a crash never leaves a half ZIP with the final name.
- Created with mode 0600 before any byte is written: a backup gathers the instance's
  history, memories and identity database.
- zip64 forced on every entry: a database or a workspace video over 2 GiB must not fail
  at the very end.
- The sha256 of every entry is computed while streaming, for the manifest.
"""

from __future__ import annotations

import hashlib
import os
import zipfile
from collections.abc import Callable
from pathlib import Path
from types import TracebackType

from inaki.shared.errors import BackupCancelledError, BackupError

_CHUNK = 1024 * 1024
_FILE_MODE = (0o100600 & 0xFFFF) << 16


class SourceUnavailable(Exception):
    """A file to pack could not be opened; nothing of it reached the archive."""

    def __init__(self, path: Path, cause: OSError) -> None:
        super().__init__(f"{path}: {cause.strerror or cause}")
        self.path = path
        self.cause = cause


class BackupArchive:
    """Context manager: ``add_file``/``add_bytes`` entries, then the ZIP lands at ``output``."""

    def __init__(
        self,
        output: Path,
        date_time: tuple[int, int, int, int, int, int] = (1980, 1, 1, 0, 0, 0),
        tmp_tag: str = "",
        cancelled: Callable[[], bool] = lambda: False,
    ) -> None:
        """``cancelled`` is polled before every entry and every 1 MiB chunk: when it turns
        true the archive raises ``BackupCancelledError`` and no ZIP lands at ``output``."""
        self._output = output
        self._cancelled = cancelled
        self._date_time = date_time
        suffix = f".{tmp_tag}.tmp" if tmp_tag else ".tmp"
        self._tmp = output.with_name(f".{output.name}{suffix}")
        self._zip: zipfile.ZipFile | None = None
        self._names: set[str] = set()
        self.digests: dict[str, tuple[int, str]] = {}

    def __enter__(self) -> "BackupArchive":
        fd = os.open(self._tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        raw = os.fdopen(fd, "wb")
        self._zip = zipfile.ZipFile(raw, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        assert self._zip is not None
        fp = self._zip.fp
        try:
            try:
                self._zip.close()  # writes the central directory: can fail (disk full)
            finally:
                if fp is not None:
                    fp.close()
        except BaseException:
            self._tmp.unlink(missing_ok=True)
            raise
        if exc_type is None:
            os.replace(self._tmp, self._output)
        else:
            self._tmp.unlink(missing_ok=True)

    def check_cancelled(self) -> None:
        if self._cancelled():
            raise BackupCancelledError("Exportación cancelada.")

    def _info(self, name: str) -> zipfile.ZipInfo:
        self.check_cancelled()
        if name in self._names:
            raise BackupError(
                f"Dos ficheros distintos irían al mismo sitio del backup ({name}). "
                "Revisá la configuración de workspaces y extensiones."
            )
        self._names.add(name)
        info = zipfile.ZipInfo(name, date_time=self._date_time)
        info.compress_type = zipfile.ZIP_DEFLATED
        info.external_attr = _FILE_MODE
        return info

    def add_file(self, name: str, path: Path) -> None:
        """Streams ``path`` into the entry ``name``.

        Raises ``SourceUnavailable`` when ``path`` cannot be opened (it vanished or is
        unreadable): nothing was written, so the caller may skip it and go on. A failure
        after the first byte propagates: the archive is then unusable.
        """
        assert self._zip is not None
        try:
            src = path.open("rb")
        except OSError as exc:
            raise SourceUnavailable(path, exc) from exc
        with src:
            info = self._info(name)
            digest = hashlib.sha256()
            size = 0
            with self._zip.open(info, "w", force_zip64=True) as dst:
                while chunk := src.read(_CHUNK):
                    self.check_cancelled()
                    digest.update(chunk)
                    size += len(chunk)
                    dst.write(chunk)
        self.digests[name] = (size, digest.hexdigest())

    def add_bytes(self, name: str, data: bytes) -> None:
        assert self._zip is not None
        info = self._info(name)
        with self._zip.open(info, "w", force_zip64=True) as dst:
            dst.write(data)
        self.digests[name] = (len(data), hashlib.sha256(data).hexdigest())
