"""What the folder walker packs and what it leaves out."""

from pathlib import Path

import pytest

from inaki.backup.files import is_junk, walk


@pytest.mark.parametrize(
    "name",
    [
        ".env",
        ".git",
        "__pycache__",
        "mod.pyc",
        "inaki.yaml.bak",
        "inaki.yaml.20261029.bak",
        "inaki.yaml.bak.20261009",
        "tts.yaml.bak-20261213-perfiles",
        "x.zip.tmp",
    ],
)
def test_junk_names_never_travel(name: str) -> None:
    assert is_junk(name)


@pytest.mark.parametrize("name", ["SOUL.md", "config.yaml", "backup_notes.md", "bakery.txt"])
def test_regular_names_travel(name: str) -> None:
    assert not is_junk(name)


def test_walk_skips_junk_excluded_roots_and_reports_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "keep" / "__pycache__").mkdir(parents=True)
    (root / "keep" / "a.txt").write_text("a")
    (root / "keep" / "__pycache__" / "x.pyc").write_text("x")
    (root / ".hidden").write_text("h")
    (root / "notes.bak").write_text("b")
    (root / "backups").mkdir()
    (root / "backups" / "old.zip").write_text("z")
    outside = tmp_path / "secret.txt"
    outside.write_text("s")
    (root / "link.txt").symlink_to(outside)

    found = list(walk(root, excluded=(root / "backups",)))

    assert (root / "keep" / "a.txt", "keep/a.txt") in [(p, r) for p, r in found if p]
    assert [r for p, r in found if p] == ["keep/a.txt"]
    assert [r for p, r in found if p is None] == ["link.txt"]


def test_an_excluded_ancestor_of_the_root_does_not_empty_the_tree(tmp_path: Path) -> None:
    root = tmp_path / "agents" / "bot"
    root.mkdir(parents=True)
    (root / "SOUL.md").write_text("x")

    found = [r for p, r in walk(root, excluded=(tmp_path / "agents", tmp_path))]

    assert found == ["SOUL.md"]


def test_excluded_files_below_the_root_are_left_out(tmp_path: Path) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "history.db-wal").write_text("w")
    (tmp_path / "secret.key").write_text("k")
    (tmp_path / "notes.md").write_text("n")

    found = [r for p, r in walk(tmp_path, excluded=(tmp_path / "secret.key", tmp_path / "data"))]

    assert found == ["notes.md"]
