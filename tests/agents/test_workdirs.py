"""Tests de ``WorkdirManager`` (filesystem real en ``tmp_path``).

Cubre REQ-BGW-2 (creación con ``secrets`` y colisiones), REQ-BGW-6 (borrado con la
compuerta de seguridad), REQ-BGW-7 (barrido de huérfanos), REQ-BGW-9 (``describe``) y
REQ-BGW-4 (texto para el hijo). La preparación de ``input_files`` (REQ-BGW-12/13) vive en
``TestPrepare``.
"""

from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path

import pytest

from inaki.agents.delegation import workdirs
from inaki.kernel.domain.background_task import InputFilesRejected
from inaki.agents.delegation.workdirs import (
    MAX_ENTRIES,
    MAX_INPUT_BYTES,
    MAX_INPUT_FILES,
    MAX_ATTEMPTS,
    NAME_RE,
    WorkdirManager,
    instruction_for_child,
    relative_path,
)

_LOGGER = "inaki.agents.delegation.workdirs"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


@pytest.fixture
def manager(root: Path) -> WorkdirManager:
    return WorkdirManager(workspaces={"ana": root}, with_workdir=["ana"])


def _force_names(monkeypatch: pytest.MonkeyPatch, *names: str) -> list[int]:
    """Hace que el generador de nombres devuelva ``nombres`` en orden (y repita el último)."""
    calls: list[int] = []

    def fake() -> str:
        calls.append(1)
        return names[min(len(calls), len(names)) - 1]

    monkeypatch.setattr(workdirs, "_random_name", fake)
    return calls


# ---------------------------------------------------------------------------
# tiene_workdir / crear (REQ-BGW-2)
# ---------------------------------------------------------------------------


class TestCreate:
    def test_with_flag_creates_dwss_name_inside_root(
        self, manager: WorkdirManager, root: Path
    ) -> None:
        path = manager.create("ana")

        assert path is not None
        assert path.is_dir()
        assert path.is_absolute()
        assert path.parent == root / "dwss"
        assert NAME_RE.fullmatch(path.name)

    def test_without_flag_creates_nothing_and_returns_none(self, root: Path) -> None:
        manager = WorkdirManager(workspaces={"ana": root, "bob": root}, with_workdir=["ana"])

        assert manager.create("bob") is None
        assert not (root / "dwss").exists()

    def test_unknown_caller_returns_none(self, manager: WorkdirManager) -> None:
        assert manager.create("nadie") is None

    def test_has_workdir_requires_flag_and_a_workspace(self, root: Path) -> None:
        manager = WorkdirManager(
            workspaces={"ana": root, "bob": root}, with_workdir=["ana", "fantasma"]
        )

        assert manager.has_workdir("ana") is True
        assert manager.has_workdir("bob") is False  # tiene workspace pero no el flag
        assert manager.has_workdir("fantasma") is False  # tiene el flag pero no workspace

    def test_two_creations_give_different_directories(self, manager: WorkdirManager) -> None:
        a, b = manager.create("ana"), manager.create("ana")

        assert a is not None and b is not None
        assert a != b

    def test_name_comes_from_alphabet_a_z_0_9(self, manager: WorkdirManager) -> None:
        for _ in range(30):
            path = manager.create("ana")
            assert path is not None
            assert re.fullmatch(r"[a-z0-9]{8}", path.name)

    def test_collision_retries_with_other_name_and_leaves_existing_intact(
        self, manager: WorkdirManager, root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """REQ-BGW-2 S2."""
        existing = root / "dwss" / "aaaaaaaa"
        existing.mkdir(parents=True)
        (existing / "mio.txt").write_text("no me toques")
        calls = _force_names(monkeypatch, "aaaaaaaa", "aaaaaaaa", "bbbbbbbb")

        path = manager.create("ana")

        assert path == root / "dwss" / "bbbbbbbb"
        assert len(calls) == 3
        assert (existing / "mio.txt").read_text() == "no me toques"

    def test_exhausted_attempts_raises_oserror(
        self, manager: WorkdirManager, root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (root / "dwss" / "aaaaaaaa").mkdir(parents=True)
        calls = _force_names(monkeypatch, "aaaaaaaa")

        with pytest.raises(OSError, match="aaaaaaaa|intentos"):
            manager.create("ana")

        assert len(calls) == MAX_ATTEMPTS

    def test_unwritable_dwss_raises_oserror(self, manager: WorkdirManager, root: Path) -> None:
        """REQ-BGW-2 S4 (la cola lo degrada): ``dwss`` existe pero es un fichero."""
        (root / "dwss").write_text("no soy un directorio")

        with pytest.raises(OSError):
            manager.create("ana")

    def test_dwss_symlink_raises_oserror_and_creates_nothing_in_target(
        self, manager: WorkdirManager, root: Path, tmp_path: Path
    ) -> None:
        outside = tmp_path / "afuera"
        outside.mkdir()
        (root / "dwss").symlink_to(outside, target_is_directory=True)

        with pytest.raises(OSError, match="es un symlink"):
            manager.create("ana")

        assert list(outside.iterdir()) == []


# ---------------------------------------------------------------------------
# borrar — la compuerta de seguridad (REQ-BGW-6)
# ---------------------------------------------------------------------------


class TestDelete:
    def test_deletes_valid_workdir_with_all_its_contents(
        self, manager: WorkdirManager, tmp_path: Path
    ) -> None:
        path = manager.create("ana")
        assert path is not None
        (path / "sub").mkdir()
        (path / "sub" / "x.txt").write_text("x")
        (path / "a.md").write_text("a")
        outside = tmp_path / "afuera.txt"
        outside.write_text("sobrevivo")
        (path / "enlace").symlink_to(outside)  # rmtree no sigue symlinks internos

        manager.delete("bg-1000", str(path))

        assert not path.exists()
        assert outside.read_text() == "sobrevivo"

    def test_nonexistent_directory_is_noop_without_error(
        self, manager: WorkdirManager, root: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG, logger=_LOGGER)

        manager.delete("bg-1000", str(root / "dwss" / "abcd1234"))

        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    @pytest.mark.parametrize(
        ("build", "reason"),
        [
            pytest.param(lambda r: Path("dwss/abcd1234"), "absoluta", id="ruta-relativa"),
            pytest.param(lambda r: r / "notas" / "abcd1234", "dwss", id="padre-no-es-dwss"),
            pytest.param(lambda r: r / "notas", "dwss", id="ruta-de-notas-del-usuario"),
            pytest.param(lambda r: r / "dwss" / "Mis-Notas", "nombre", id="nombre-con-formato"),
            pytest.param(lambda r: r / "dwss" / "abcdefg", "nombre", id="nombre-de-7"),
            pytest.param(lambda r: r / "dwss" / "abcdefghi", "nombre", id="nombre-de-9"),
            pytest.param(lambda r: r / "dwss" / "ABCD1234", "nombre", id="mayusculas"),
        ],
    )
    def test_gate_rejects_and_deletes_nothing(
        self,
        manager: WorkdirManager,
        root: Path,
        caplog: pytest.LogCaptureFixture,
        build,
        reason: str,
    ) -> None:
        """REQ-BGW-6 S2: fila con una ruta que no pasa la compuerta → dir intacto + ERROR."""
        path = build(root)
        if path.is_absolute():
            path.mkdir(parents=True)
            (path / "precioso.txt").write_text("no me borres")
        caplog.set_level(logging.ERROR, logger=_LOGGER)

        manager.delete("bg-1000", str(path))

        if path.is_absolute():
            assert (path / "precioso.txt").read_text() == "no me borres"
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert str(path) in errors[0].getMessage()
        assert reason in errors[0].getMessage()

    def test_symlink_is_neither_followed_nor_deleted(
        self, manager: WorkdirManager, root: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """REQ-BGW-6 S3."""
        target = tmp_path / "notas-reales"
        target.mkdir()
        (target / "importante.txt").write_text("vivo")
        link = root / "dwss" / "abcd1234"
        link.parent.mkdir()
        link.symlink_to(target, target_is_directory=True)
        caplog.set_level(logging.ERROR, logger=_LOGGER)

        manager.delete("bg-1000", str(link))

        assert link.is_symlink()
        assert (target / "importante.txt").read_text() == "vivo"
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert "es un symlink" in errors[0].getMessage()
        assert "NO se borra" in errors[0].getMessage()

    def test_dwss_symlink_not_followed_even_if_child_has_valid_name(
        self, manager: WorkdirManager, root: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Review: ``<ws>/dwss`` → ``/otro`` haría que ``<ws>/dwss/abcd1234`` apunte (por el
        padre) a ``/otro/abcd1234``. ``ruta.is_symlink()`` no lo ve: el symlink es el PADRE."""
        other = tmp_path / "otro"
        victim = other / "abcd1234"
        victim.mkdir(parents=True)
        (victim / "vivo.txt").write_text("no me borres")
        (root / "dwss").symlink_to(other, target_is_directory=True)
        caplog.set_level(logging.ERROR, logger=_LOGGER)

        manager.delete("bg-1000", str(root / "dwss" / "abcd1234"))

        assert (victim / "vivo.txt").read_text() == "no me borres"
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert "NO se borra" in errors[0].getMessage()
        assert "symlink" in errors[0].getMessage()

    def test_real_dwss_with_valid_child_still_deletes(
        self, manager: WorkdirManager, root: Path
    ) -> None:
        """Triangulación: el endurecimiento del padre no rechaza lo legítimo."""
        path = manager.create("ana")
        assert path is not None
        assert not (root / "dwss").is_symlink()

        manager.delete("bg-1000", str(path))

        assert not path.exists()

    @pytest.mark.parametrize(
        "suffix",
        [
            pytest.param("x/../dwss/abcd1234", id="sube-antes-del-dwss"),
            pytest.param("dwss/../dwss/abcd1234", id="rodea-el-dwss"),
        ],
    )
    def test_any_dotdot_in_path_is_rejected(
        self, manager: WorkdirManager, root: Path, caplog: pytest.LogCaptureFixture, suffix: str
    ) -> None:
        """Review: ``Path`` no normaliza ``..``; la ruta guardada se evalúa tal cual y un ``..``
        la hace apuntar a un sitio distinto del que dice su nombre."""
        path = Path(f"{root}/{suffix}")
        # Existe de verdad (a través de los ``..``) para que el rechazo no sea por inexistencia.
        (root / "x").mkdir(exist_ok=True)
        (root / "dwss").mkdir(exist_ok=True)
        real = root / "dwss" / "abcd1234"
        real.mkdir(exist_ok=True)
        (real / "vivo.txt").write_text("no me borres")
        assert ".." in path.parts
        caplog.set_level(logging.ERROR, logger=_LOGGER)

        manager.delete("bg-1000", str(path))

        assert (real / "vivo.txt").read_text() == "no me borres"
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert "NO se borra" in errors[0].getMessage()
        assert ".." in errors[0].getMessage()

    def test_if_rmtree_fails_logs_error_and_does_not_raise(
        self,
        manager: WorkdirManager,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """REQ-BGW-6 S4: el arranque no se cae por un directorio que no se pudo borrar."""
        path = manager.create("ana")
        assert path is not None

        def blows_up(*_a, **_k):
            raise PermissionError("sin permisos")

        monkeypatch.setattr(workdirs.shutil, "rmtree", blows_up)
        caplog.set_level(logging.ERROR, logger=_LOGGER)

        manager.delete("bg-1000", str(path))  # no lanza

        assert path.is_dir()
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert str(path) in errors[0].getMessage()
        assert "PermissionError" in errors[0].getMessage()

    def test_error_names_the_task(
        self, manager: WorkdirManager, root: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.ERROR, logger=_LOGGER)

        manager.delete("bg-1234", str(root / "notas"))

        assert "bg-1234" in caplog.text


# ---------------------------------------------------------------------------
# barrer — huérfanos (REQ-BGW-7)
# ---------------------------------------------------------------------------


class TestSweep:
    def test_deletes_orphan_and_respects_referenced_and_in_creation(
        self, manager: WorkdirManager, root: Path
    ) -> None:
        orphan = root / "dwss" / "huerfano"
        referenced = root / "dwss" / "ref00001"
        in_progress = root / "dwss" / "enc00001"
        for d in (orphan, referenced, in_progress):
            d.mkdir(parents=True)
            (d / "x").write_text("x")

        deleted_items = manager.sweep({str(referenced)}, being_created={str(in_progress)})

        assert deleted_items == 1
        assert not orphan.exists()
        assert referenced.is_dir()
        assert in_progress.is_dir()

    def test_ignores_what_does_not_match_pattern(self, manager: WorkdirManager, root: Path) -> None:
        """REQ-BGW-7 S2: ``dwss/mis-notas`` NO se toca."""
        notes = root / "dwss" / "mis-notas"
        notes.mkdir(parents=True)
        (notes / "a.md").write_text("a")
        (root / "dwss" / "ABCD1234").mkdir()
        (root / "dwss" / "suelto.txt").write_text("x")

        deleted_items = manager.sweep(set(), being_created=set())

        assert deleted_items == 0
        assert (notes / "a.md").read_text() == "a"
        assert (root / "dwss" / "ABCD1234").is_dir()
        assert (root / "dwss" / "suelto.txt").exists()

    def test_file_or_symlink_with_valid_name_is_untouched(
        self, manager: WorkdirManager, root: Path, tmp_path: Path
    ) -> None:
        (root / "dwss").mkdir()
        (root / "dwss" / "abcd1234").write_text("soy un fichero")
        outside = tmp_path / "afuera"
        outside.mkdir()
        (outside / "x").write_text("x")
        (root / "dwss" / "efgh5678").symlink_to(outside, target_is_directory=True)

        deleted_items = manager.sweep(set(), being_created=set())

        assert deleted_items == 0
        assert (root / "dwss" / "abcd1234").read_text() == "soy un fichero"
        assert (outside / "x").exists()

    def test_without_dwss_nothing_to_sweep(self, manager: WorkdirManager) -> None:
        assert manager.sweep(set(), being_created=set()) == 0

    def test_dwss_symlink_logs_error_and_is_not_traversed(
        self,
        manager: WorkdirManager,
        root: Path,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        outside = tmp_path / "afuera"
        (outside / "abcd1234").mkdir(parents=True)
        (root / "dwss").symlink_to(outside, target_is_directory=True)
        caplog.set_level(logging.ERROR, logger=_LOGGER)

        deleted_items = manager.sweep(set(), being_created=set())

        assert deleted_items == 0
        assert (outside / "abcd1234").is_dir()
        assert any("es un symlink" in r.getMessage() for r in caplog.records)

    def test_sweeps_root_of_each_known_caller_even_without_flag(self, tmp_path: Path) -> None:
        r1, r2 = tmp_path / "w1", tmp_path / "w2"
        for r in (r1, r2):
            (r / "dwss" / "huerfano").mkdir(parents=True)
        manager = WorkdirManager(workspaces={"ana": r1, "bob": r2}, with_workdir=["ana"])

        deleted_items = manager.sweep(set(), being_created=set())

        assert deleted_items == 2
        assert not (r1 / "dwss" / "huerfano").exists()
        assert not (r2 / "dwss" / "huerfano").exists()

    def test_two_callers_with_same_root_sweep_it_only_once(self, root: Path) -> None:
        (root / "dwss" / "huerfano").mkdir(parents=True)
        manager = WorkdirManager(workspaces={"ana": root, "bob": root}, with_workdir=["ana"])

        assert manager.sweep(set(), being_created=set()) == 1

    def test_workdir_under_other_root_untouched_even_if_orphaned(
        self, manager: WorkdirManager, tmp_path: Path
    ) -> None:
        """REQ-BGW-8 S2: huérfano bajo un workspace viejo → no se barre (riesgo aceptado)."""
        old = tmp_path / "w-viejo" / "dwss" / "huerfano"
        old.mkdir(parents=True)

        assert manager.sweep(set(), being_created=set()) == 0
        assert old.is_dir()

    def test_failure_deleting_one_does_not_prevent_sweeping_the_rest(
        self,
        manager: WorkdirManager,
        root: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        for name in ("aaaaaaaa", "bbbbbbbb"):
            (root / "dwss" / name).mkdir(parents=True)
        real = shutil.rmtree

        def sometimes(path, *a, **k):
            if Path(path).name == "aaaaaaaa":
                raise PermissionError("no")
            return real(path, *a, **k)

        monkeypatch.setattr(workdirs.shutil, "rmtree", sometimes)
        caplog.set_level(logging.ERROR, logger=_LOGGER)

        deleted_items = manager.sweep(set(), being_created=set())

        assert deleted_items == 1
        assert (root / "dwss" / "aaaaaaaa").is_dir()
        assert not (root / "dwss" / "bbbbbbbb").exists()


# ---------------------------------------------------------------------------
# describir (REQ-BGW-9)
# ---------------------------------------------------------------------------


class TestDescribe:
    def test_lists_files_with_name_type_and_size(self, manager: WorkdirManager, root: Path) -> None:
        """REQ-BGW-9 S1."""
        path = manager.create("ana")
        assert path is not None
        (path / "b.csv").write_text("12345")
        (path / "a.md").write_text("abc")
        (path / "carpeta").mkdir()

        status = manager.describe(str(path))

        assert status.exists is True
        assert status.path == str(path)
        assert status.relative_path == f"dwss/{path.name}/"
        assert status.note is None
        assert status.entries_total == 3
        assert [(e.name, e.kind, e.size_bytes) for e in status.entries] == [
            ("a.md", "file", 3),
            ("b.csv", "file", 5),
            ("carpeta", "dir", None),
        ]

    def test_inner_symlink_listed_as_other_without_following(
        self, manager: WorkdirManager, tmp_path: Path
    ) -> None:
        path = manager.create("ana")
        assert path is not None
        (tmp_path / "afuera.txt").write_text("hola")
        (path / "enlace").symlink_to(tmp_path / "afuera.txt")

        status = manager.describe(str(path))

        assert [(e.name, e.kind, e.size_bytes) for e in status.entries] == [
            ("enlace", "other", None)
        ]

    def test_listing_is_capped_at_20_but_counts_the_total(self, manager: WorkdirManager) -> None:
        path = manager.create("ana")
        assert path is not None
        for i in range(25):
            (path / f"f{i:02d}.txt").write_text("x")

        status = manager.describe(str(path))

        assert MAX_ENTRIES == 20
        assert len(status.entries) == 20
        assert status.entries_total == 25
        assert status.entries[0].name == "f00.txt"

    def test_empty_workdir_exists_with_zero_entries(self, manager: WorkdirManager) -> None:
        path = manager.create("ana")
        assert path is not None

        status = manager.describe(str(path))

        assert status.exists is True
        assert status.entries == []
        assert status.entries_total == 0

    def test_deleted_directory_says_no_longer_exists_without_faking_content(
        self, manager: WorkdirManager, root: Path
    ) -> None:
        """REQ-BGW-9 S2."""
        path = root / "dwss" / "abcd1234"

        status = manager.describe(str(path))

        assert status.exists is False
        assert status.entries == []
        assert status.entries_total == 0
        assert status.note == "workdir no longer exists"
        assert status.relative_path == "dwss/abcd1234/"

    def test_path_failing_the_gate_is_not_listed(self, manager: WorkdirManager, root: Path) -> None:
        notes = root / "notas"
        notes.mkdir()
        (notes / "secreto.txt").write_text("x")

        status = manager.describe(str(notes))

        assert status.entries == []
        assert status.entries_total == 0
        assert status.note == "unexpected workdir path; not listed"

    def test_if_listing_fails_says_so_in_note_and_does_not_raise(
        self, manager: WorkdirManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = manager.create("ana")
        assert path is not None

        def blows_up(_path):
            raise PermissionError("no")

        monkeypatch.setattr(workdirs.os, "scandir", blows_up)

        status = manager.describe(str(path))

        assert status.exists is True
        assert status.entries == []
        assert status.note is not None
        assert "PermissionError" in status.note

    def test_describe_neither_creates_nor_deletes_anything(
        self, manager: WorkdirManager, root: Path
    ) -> None:
        manager.describe(str(root / "dwss" / "abcd1234"))

        assert not (root / "dwss").exists()


# ---------------------------------------------------------------------------
# Helpers de texto (REQ-BGW-4)
# ---------------------------------------------------------------------------


class TestTextForChild:
    def test_relative_path_is_dwss_name_with_trailing_slash(self) -> None:
        assert relative_path("/home/pi/ws/dwss/x7k2p9qa") == "dwss/x7k2p9qa/"

    def test_instruction_names_the_relative_and_the_absolute(self) -> None:
        text = instruction_for_child("/home/pi/ws/dwss/x7k2p9qa", [])

        assert text.startswith("\n\n---\n")
        assert "`dwss/x7k2p9qa/`" in text
        assert "`/home/pi/ws/dwss/x7k2p9qa`" in text
        assert "Shell commands do not start in it" in text
        assert "Input files" not in text

    def test_instruction_with_inputs_adds_the_line(self) -> None:
        text = instruction_for_child("/ws/dwss/x7k2p9qa", ["a.md", "b.csv"])

        assert (
            "Input files provided for this task: a.md, b.csv (in your working directory)." in text
        )

    def test_inputs_line_is_separate_from_instruction(self) -> None:
        text = instruction_for_child("/ws/dwss/x7k2p9qa", ["a.md"])

        lines = text.strip().splitlines()
        assert lines[-1].startswith("Input files provided")
        assert not lines[-2].startswith("Input files provided")


# ---------------------------------------------------------------------------
# preparar — input_files (REQ-BGW-12 / REQ-BGW-13)
# ---------------------------------------------------------------------------


def _file(root: Path, rel: str, content: str = "contenido") -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    return target


def _rejection(manager: WorkdirManager, files: list[str]) -> InputFilesRejected:
    with pytest.raises(InputFilesRejected) as info:
        manager.prepare("ana", files)
    return info.value


class TestPrepare:
    def test_limits_are_20_files_and_50_mib(self) -> None:
        assert MAX_INPUT_FILES == 20
        assert MAX_INPUT_BYTES == 50 * 1024 * 1024

    def test_success_copies_flat_with_basename_and_identical_content(
        self, manager: WorkdirManager, root: Path
    ) -> None:
        """REQ-BGW-13 S1."""
        a = _file(root, "notas/a.md", "# hola")
        b = _file(root, "datos/b.csv", "x,y\n1,2\n")

        ready = manager.prepare("ana", ["notas/a.md", str(b)])

        assert ready.input_files == ["a.md", "b.csv"]
        assert ready.dir_path.parent == root / "dwss"
        assert NAME_RE.fullmatch(ready.dir_path.name)
        assert (ready.dir_path / "a.md").read_text() == "# hola"
        assert (ready.dir_path / "b.csv").read_text() == "x,y\n1,2\n"
        assert sorted(p.name for p in ready.dir_path.iterdir()) == ["a.md", "b.csv"]
        # los originales siguen donde estaban, sin tocar
        assert a.read_text() == "# hola"
        assert b.read_text() == "x,y\n1,2\n"

    def test_accepts_workspace_relative_and_absolute_paths_inside_it(
        self, manager: WorkdirManager, root: Path
    ) -> None:
        _file(root, "r.txt")
        abs_ = _file(root, "sub/a.txt")

        ready = manager.prepare("ana", ["r.txt", str(abs_)])

        assert ready.input_files == ["r.txt", "a.txt"]

    def test_symlink_inside_workspace_to_other_file_inside_is_copied(
        self, manager: WorkdirManager, root: Path
    ) -> None:
        real = _file(root, "real.md", "dato")
        (root / "enlace.md").symlink_to(real)

        ready = manager.prepare("ana", ["enlace.md"])

        assert ready.input_files == ["real.md"]
        assert (ready.dir_path / "real.md").read_text() == "dato"

    def test_empty_list_creates_workdir_without_files(self, manager: WorkdirManager) -> None:
        ready = manager.prepare("ana", [])

        assert ready.dir_path.is_dir()
        assert ready.input_files == []
        assert list(ready.dir_path.iterdir()) == []

    def test_without_flag_rejects_with_input_files_require_workdir(self, root: Path) -> None:
        manager = WorkdirManager(workspaces={"ana": root}, with_workdir=[])
        _file(root, "a.md")

        with pytest.raises(InputFilesRejected) as info:
            manager.prepare("ana", ["a.md"])

        assert info.value.reason == "input_files_require_workdir"
        assert not (root / "dwss").exists()

    # -- validación previa: nada se crea (REQ-BGW-12) -------------------------

    def test_outside_workspace_with_dotdot(self, manager: WorkdirManager, root: Path) -> None:
        """REQ-BGW-12 S1."""
        exc = _rejection(manager, ["../../etc/passwd"])

        assert exc.reason == "input_file_outside_workspace"
        assert exc.path == "../../etc/passwd"
        assert "../../etc/passwd" in str(exc)
        assert not (root / "dwss").exists()

    def test_absolute_path_outside_workspace(
        self, manager: WorkdirManager, root: Path, tmp_path: Path
    ) -> None:
        """REQ-BGW-12 S4: la contención es SIEMPRE estricta (el gestor ni la recibe)."""
        outside = tmp_path / "secreto.txt"
        outside.write_text("credenciales")

        exc = _rejection(manager, [str(outside)])

        assert exc.reason == "input_file_outside_workspace"
        assert exc.path == str(outside)
        assert not (root / "dwss").exists()

    def test_inner_symlink_pointing_outside(
        self, manager: WorkdirManager, root: Path, tmp_path: Path
    ) -> None:
        """REQ-BGW-12 S5: el symlink se resuelve ANTES de chequear la contención."""
        outside = tmp_path / "secreto.txt"
        outside.write_text("credenciales")
        (root / "inocente.txt").symlink_to(outside)

        exc = _rejection(manager, ["inocente.txt"])

        assert exc.reason == "input_file_outside_workspace"
        assert exc.path == "inocente.txt"
        assert not (root / "dwss").exists()

    def test_nonexistent_file(self, manager: WorkdirManager, root: Path) -> None:
        exc = _rejection(manager, ["notas/falta.md"])

        assert exc.reason == "input_file_not_found"
        assert exc.path == "notas/falta.md"
        assert "notas/falta.md" in str(exc)
        assert not (root / "dwss").exists()

    def test_directory_is_not_a_file(self, manager: WorkdirManager, root: Path) -> None:
        """REQ-BGW-12 S2."""
        (root / "notas").mkdir()

        exc = _rejection(manager, ["notas"])

        assert exc.reason == "input_file_not_a_file"
        assert exc.path == "notas"
        assert not (root / "dwss").exists()

    def test_repeated_basenames_in_different_dirs(
        self, manager: WorkdirManager, root: Path
    ) -> None:
        """REQ-BGW-12 S3."""
        _file(root, "a/x.md")
        _file(root, "b/x.md")

        exc = _rejection(manager, ["a/x.md", "b/x.md"])

        assert exc.reason == "input_file_name_collision"
        assert exc.path == "x.md"
        assert "x.md" in str(exc)
        assert not (root / "dwss").exists()

    def test_collision_ignores_case_because_fs_may_be_case_insensitive(
        self, manager: WorkdirManager, root: Path
    ) -> None:
        _file(root, "a/x.md")
        _file(root, "b/X.MD")

        assert _rejection(manager, ["a/x.md", "b/X.MD"]).reason == "input_file_name_collision"

    def test_same_file_twice_is_a_collision(self, manager: WorkdirManager, root: Path) -> None:
        _file(root, "a.md")

        assert _rejection(manager, ["a.md", "./a.md"]).reason == "input_file_name_collision"

    def test_more_than_20_files(self, manager: WorkdirManager, root: Path) -> None:
        names = [f"f{i:02d}.txt" for i in range(21)]
        for n in names:
            _file(root, n)

        exc = _rejection(manager, names)

        assert exc.reason == "input_files_too_many"
        assert "21" in str(exc) and "20" in str(exc)
        assert not (root / "dwss").exists()

    def test_exactly_20_files_are_accepted(self, manager: WorkdirManager, root: Path) -> None:
        names = [f"f{i:02d}.txt" for i in range(20)]
        for n in names:
            _file(root, n)

        ready = manager.prepare("ana", names)

        assert ready.input_files == names

    def test_file_larger_than_50_mib(self, manager: WorkdirManager, root: Path) -> None:
        """Con el tope REAL: un fichero disperso de 50 MiB + 1 byte (no ocupa disco)."""
        large = root / "grande.bin"
        with large.open("wb") as fh:
            fh.truncate(MAX_INPUT_BYTES + 1)

        exc = _rejection(manager, ["grande.bin"])

        assert exc.reason == "input_files_too_large"
        assert "50" in str(exc)
        assert not (root / "dwss").exists()

    def test_size_cap_is_on_the_sum_and_limit_is_inclusive(
        self, manager: WorkdirManager, root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(workdirs, "MAX_INPUT_BYTES", 10)
        _file(root, "a.txt", "12345")
        _file(root, "b.txt", "12345")
        _file(root, "c.txt", "123456")

        ready = manager.prepare("ana", ["a.txt", "b.txt"])  # 10 bytes: justo en el tope
        assert ready.input_files == ["a.txt", "b.txt"]

        assert _rejection(manager, ["a.txt", "c.txt"]).reason == "input_files_too_large"  # 11 bytes

    def test_error_in_second_file_leaves_nothing_created(
        self, manager: WorkdirManager, root: Path
    ) -> None:
        """Se valida TODO antes de crear: el primero (válido) no deja un dir huérfano."""
        _file(root, "bueno.md")

        exc = _rejection(manager, ["bueno.md", "../fuera.md"])

        assert exc.reason == "input_file_outside_workspace"
        assert not (root / "dwss").exists()

    # -- crear y copiar, con rollback (REQ-BGW-13) -----------------------------

    def test_unwritable_dwss_with_inputs_rejects_and_leaves_nothing(
        self, manager: WorkdirManager, root: Path
    ) -> None:
        """REQ-BGW-13 S3."""
        _file(root, "a.md")
        (root / "dwss").write_text("no soy un directorio")

        exc = _rejection(manager, ["a.md"])

        assert exc.reason == "input_files_workdir_unavailable"
        assert (root / "dwss").read_text() == "no soy un directorio"

    def test_file_vanishing_between_validate_and_copy_deletes_workdir(
        self, manager: WorkdirManager, root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """REQ-BGW-13 S2: el 2º fichero desaparece → rollback, sin task."""
        _file(root, "a.md")
        second = _file(root, "b.md")
        real = shutil.copy2
        calls: list[Path] = []

        def copy_with_race(src, dst, *a, **k):
            calls.append(Path(src))
            if len(calls) == 2:
                Path(src).unlink()  # otro proceso lo borró justo antes de copiarlo
            return real(src, dst, *a, **k)

        monkeypatch.setattr(workdirs.shutil, "copy2", copy_with_race)

        exc = _rejection(manager, ["a.md", "b.md"])

        assert exc.reason == "input_file_copy_failed"
        assert exc.path == "b.md"
        assert "b.md" in str(exc)
        assert len(calls) == 2
        assert not second.exists()
        # el workdir y el primer fichero ya copiado se eliminaron
        assert list((root / "dwss").iterdir()) == []

    def test_rollback_goes_through_gate_and_does_not_touch_originals(
        self, manager: WorkdirManager, root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        original = _file(root, "a.md", "intacto")

        def blows_up(*_a, **_k):
            raise PermissionError("disco de solo lectura")

        monkeypatch.setattr(workdirs.shutil, "copy2", blows_up)

        exc = _rejection(manager, ["a.md"])

        assert exc.reason == "input_file_copy_failed"
        assert original.read_text() == "intacto"
        assert list((root / "dwss").iterdir()) == []
