"""pack_artifact: a workspace folder with index.html at its root → a deterministic .iart ZIP."""

from __future__ import annotations

import os
import time
import zipfile
from pathlib import Path

import pytest

from inaki.tools.builtin.artifact_packager import ArtifactError, pack_artifact


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


def _artifact(workspace: Path, name: str = "grafico") -> Path:
    folder = workspace / "artifacts" / name
    (folder / "assets").mkdir(parents=True)
    (folder / "index.html").write_text("<script src='assets/app.js'></script>")
    (folder / "assets" / "app.js").write_text("console.log(1)")
    return folder


def test_packs_the_folder_into_a_sibling_iart(workspace: Path) -> None:
    folder = _artifact(workspace)

    packed = pack_artifact("artifacts/grafico", workspace)

    assert packed.path == workspace / "artifacts" / "grafico.iart"
    assert packed.files == 2
    assert sorted(p.name for p in folder.parent.iterdir()) == ["grafico", "grafico.iart"]
    with zipfile.ZipFile(packed.path) as zf:
        assert zf.namelist() == ["assets/app.js", "index.html"]
        assert zf.read("index.html") == (folder / "index.html").read_bytes()


def test_accepts_an_absolute_path_inside_the_workspace(workspace: Path) -> None:
    folder = _artifact(workspace)

    packed = pack_artifact(str(folder), workspace)

    assert packed.path == folder.with_name("grafico.iart")


def test_overwrites_the_previous_iart(workspace: Path) -> None:
    folder = _artifact(workspace)
    pack_artifact("artifacts/grafico", workspace)
    (folder / "index.html").write_text("<p>v2</p>")

    packed = pack_artifact("artifacts/grafico", workspace)

    with zipfile.ZipFile(packed.path) as zf:
        assert zf.read("index.html") == b"<p>v2</p>"


def test_same_content_gives_the_same_bytes(workspace: Path) -> None:
    folder = _artifact(workspace)
    first = pack_artifact("artifacts/grafico", workspace).path.read_bytes()

    # Mismo contenido, otras fechas: el ZIP no puede cambiar (el gateway deduplica por sha256).
    later = time.time() + 3600
    for path in folder.rglob("*"):
        os.utime(path, (later, later))
    second = pack_artifact("artifacts/grafico", workspace).path.read_bytes()

    assert first == second


def test_missing_index_html_is_rejected_naming_it(workspace: Path) -> None:
    folder = _artifact(workspace)
    (folder / "index.html").unlink()

    with pytest.raises(ArtifactError, match="index.html"):
        pack_artifact("artifacts/grafico", workspace)
    assert not folder.with_name("grafico.iart").exists()


def test_nested_index_html_is_pointed_out(workspace: Path) -> None:
    folder = _artifact(workspace)
    (folder / "index.html").rename(folder / "assets" / "index.html")

    with pytest.raises(ArtifactError, match="assets/index.html"):
        pack_artifact("artifacts/grafico", workspace)


def test_missing_folder_is_rejected(workspace: Path) -> None:
    with pytest.raises(ArtifactError, match="no existe"):
        pack_artifact("artifacts/nada", workspace)


def test_a_file_instead_of_a_folder_is_rejected(workspace: Path) -> None:
    (workspace / "index.html").write_text("x")

    with pytest.raises(ArtifactError, match="carpeta"):
        pack_artifact("index.html", workspace)


def test_symlinked_file_inside_is_rejected_naming_it(workspace: Path, tmp_path: Path) -> None:
    folder = _artifact(workspace)
    secret = tmp_path / "secret.txt"
    secret.write_text("no")
    (folder / "assets" / "leak.txt").symlink_to(secret)

    with pytest.raises(ArtifactError, match="assets/leak.txt"):
        pack_artifact("artifacts/grafico", workspace)


def test_symlinked_directory_inside_is_rejected(workspace: Path, tmp_path: Path) -> None:
    folder = _artifact(workspace)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.js").write_text("x")
    (folder / "lib").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ArtifactError, match="lib"):
        pack_artifact("artifacts/grafico", workspace)


def test_symlinked_folder_is_rejected(workspace: Path) -> None:
    folder = _artifact(workspace)
    (workspace / "atajo").symlink_to(folder, target_is_directory=True)

    with pytest.raises(ArtifactError, match="enlace simbólico"):
        pack_artifact("atajo", workspace)


def test_folder_escaping_the_workspace_is_rejected(workspace: Path, tmp_path: Path) -> None:
    outside = tmp_path / "fuera"
    outside.mkdir()
    (outside / "index.html").write_text("x")

    with pytest.raises(ArtifactError, match="escapa"):
        pack_artifact("../fuera", workspace)
    assert not (tmp_path / "fuera.iart").exists()


def test_workspace_root_is_rejected(workspace: Path) -> None:
    (workspace / "index.html").write_text("x")

    with pytest.raises(ArtifactError, match="raíz del workspace"):
        pack_artifact(".", workspace)
    assert not workspace.with_name("ws.iart").exists()


def test_empty_path_is_rejected(workspace: Path) -> None:
    with pytest.raises(ArtifactError, match="path"):
        pack_artifact("  ", workspace)


def test_file_count_cap(workspace: Path) -> None:
    folder = _artifact(workspace)
    (folder / "assets" / "b.js").write_text("b")

    with pytest.raises(ArtifactError, match="más de 2 ficheros"):
        pack_artifact("artifacts/grafico", workspace, max_files=2)


def test_total_size_cap_names_the_heaviest_file(workspace: Path) -> None:
    folder = _artifact(workspace)
    (folder / "assets" / "video.bin").write_bytes(b"x" * 2048)

    with pytest.raises(ArtifactError, match="assets/video.bin"):
        pack_artifact("artifacts/grafico", workspace, max_total_bytes=1024)
    assert not folder.with_name("grafico.iart").exists()
