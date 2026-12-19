"""The ZIP lands atomically, private, zip64 and with correct digests."""

import hashlib
import stat
import struct
import zipfile
from pathlib import Path

import pytest

from inaki.backup.archive import BackupArchive, SourceUnavailable
from inaki.shared.errors import BackupError


def test_zip_is_private_and_digests_match(tmp_path: Path) -> None:
    src = tmp_path / "a.bin"
    src.write_bytes(b"hello" * 1000)
    out = tmp_path / "b.zip"

    with BackupArchive(out) as archive:
        archive.add_file("data/a.bin", src)
        archive.add_bytes("manifest.json", b"{}")

    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert archive.digests["data/a.bin"] == (5000, hashlib.sha256(src.read_bytes()).hexdigest())
    with zipfile.ZipFile(out) as zf:
        assert zf.read("data/a.bin") == src.read_bytes()
        assert zf.testzip() is None
    assert not list(tmp_path.glob(".*.tmp"))


def test_entries_carry_zip64_headers(tmp_path: Path) -> None:
    out = tmp_path / "b.zip"
    with BackupArchive(out) as archive:
        archive.add_bytes("x", b"1")
    raw = out.read_bytes()
    # Local file header: extra field length at offset 28, name at 30.
    name_len, extra_len = struct.unpack("<HH", raw[26:30])
    extra = raw[30 + name_len : 30 + name_len + extra_len]
    assert struct.unpack("<H", extra[:2])[0] == 0x0001  # zip64 extended information


def test_failure_leaves_no_zip_and_no_temp(tmp_path: Path) -> None:
    out = tmp_path / "b.zip"
    with pytest.raises(RuntimeError):
        with BackupArchive(out) as archive:
            archive.add_bytes("x", b"1")
            raise RuntimeError("boom")
    assert list(tmp_path.iterdir()) == []


def test_duplicate_entry_is_refused_and_leaves_no_temp_file(tmp_path: Path) -> None:
    with pytest.raises(BackupError, match="mismo sitio"):
        with BackupArchive(tmp_path / "b.zip") as archive:
            archive.add_bytes("x", b"1")
            archive.add_bytes("x", b"2")
    assert list(tmp_path.iterdir()) == []


def test_unreadable_source_writes_nothing_and_the_archive_stays_usable(tmp_path: Path) -> None:
    with BackupArchive(tmp_path / "b.zip") as archive:
        with pytest.raises(SourceUnavailable):
            archive.add_file("gone", tmp_path / "missing.txt")
        archive.add_file("gone", _write(tmp_path / "later.txt", b"ok"))
    with zipfile.ZipFile(tmp_path / "b.zip") as zf:
        assert zf.namelist() == ["gone"]
        assert zf.read("gone") == b"ok"


def test_failed_close_removes_the_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_close(self: zipfile.ZipFile) -> None:
        self.fp = None  # like the real close, which releases the file even when it fails
        raise OSError(28, "No space left on device")

    with pytest.raises(OSError):
        with BackupArchive(tmp_path / "b.zip") as archive:
            archive.add_bytes("x", b"1")
            monkeypatch.setattr(zipfile.ZipFile, "close", broken_close)
    monkeypatch.undo()
    assert list(tmp_path.iterdir()) == []


def _write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path
