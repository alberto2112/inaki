"""``discover_extensions``: recorre ``app.ext_dirs`` e importa cada ``manifest.py``.

Solo descubrimiento: lo que devuelve son clases, paths y factories tal cual las
declara el manifest. Registrarlas es del composition root (ver
``test_container_extensions*.py``).
"""

from __future__ import annotations

import logging
import os
import sys
import textwrap
from pathlib import Path

import pytest

from inaki.kernel.ports.tool_port import ITool, ToolResult
from inaki.extensions import Extension, discover_extensions, forget_extension_modules
from inaki.extensions import loader as loader_module

_PROJECT_ROOT = Path(__file__).resolve().parents[2]


class _Tool(ITool):
    name = "una_tool"
    description = "tool de prueba"
    parameters_schema = {"type": "object", "properties": {}}

    async def execute(self, **kwargs) -> ToolResult:  # pragma: no cover
        return ToolResult(tool_name=self.name, output="ok", success=True)


def _manifest(ext_dir: Path, name: str, content: str) -> Path:
    directory = ext_dir / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "manifest.py").write_text(textwrap.dedent(content), encoding="utf-8")
    return directory


@pytest.fixture(autouse=True)
def _clean_manifest_modules():
    yield
    for k in [k for k in sys.modules if k.startswith("_inaki_ext_")]:
        del sys.modules[k]


def test_complete_manifest_is_returned_resolved(tmp_path: Path) -> None:
    sys.modules["_test_mod_loader"] = type(sys)("_test_mod_loader")
    sys.modules["_test_mod_loader"].Tool = _Tool  # type: ignore[attr-defined]
    ext_dir = tmp_path / "ext"
    directory = _manifest(
        ext_dir,
        "mi_ext",
        """\
        from _test_mod_loader import Tool
        TOOLS = [Tool]
        SKILLS = ["mi_ext.yaml"]
        KNOWLEDGE_SOURCES = [lambda a, g, e: None]
        """,
    )
    (directory / "mi_ext.yaml").write_text("id: x\n", encoding="utf-8")

    [ext] = discover_extensions([str(ext_dir)])

    assert ext == Extension(
        name="mi_ext",
        directory=directory,
        tools=(_Tool,),
        skills=(directory / "mi_ext.yaml",),
        knowledge_sources=ext.knowledge_sources,
    )
    assert len(ext.knowledge_sources) == 1
    del sys.modules["_test_mod_loader"]


def test_empty_or_none_manifest_is_an_extension_with_nothing(tmp_path: Path) -> None:
    """``TOOLS = None`` y ``SKILLS = []`` son manifests reales del árbol."""
    ext_dir = tmp_path / "ext"
    _manifest(ext_dir, "vacia", "")
    _manifest(ext_dir, "nula", "TOOLS = None\nSKILLS = []\n")

    exts = discover_extensions([str(ext_dir)])

    assert [e.name for e in exts] == ["nula", "vacia"]  # orden alfabético estable
    assert all(e.tools == () and e.skills == () and e.knowledge_sources == () for e in exts)


def test_declared_dir_that_does_not_exist_warns_and_continues(tmp_path: Path, caplog) -> None:
    """Un recurso que la config nombra no se saltea en silencio."""
    ext_dir = tmp_path / "ext"
    _manifest(ext_dir, "buena", "TOOLS = []\n")
    absent = tmp_path / "no_existe"

    with caplog.at_level(logging.WARNING):
        exts = discover_extensions([str(absent), str(ext_dir)])

    assert [e.name for e in exts] == ["buena"]
    assert str(absent) in caplog.text and "app.ext_dirs" in caplog.text


def test_broken_manifest_is_skipped_with_warning_and_rest_loads(tmp_path: Path, caplog) -> None:
    ext_dir = tmp_path / "ext"
    _manifest(ext_dir, "rota", "esto no es python !!!")
    _manifest(ext_dir, "sin_dependencia", "from modulo.que.no.existe import X\n")
    _manifest(ext_dir, "sana", "TOOLS = []\n")

    with caplog.at_level(logging.WARNING):
        exts = discover_extensions([str(ext_dir)])

    assert [e.name for e in exts] == ["sana"]
    assert "'rota'" in caplog.text and "'sin_dependencia'" in caplog.text


def test_declared_skill_that_does_not_exist_is_omitted_with_warning(tmp_path: Path, caplog) -> None:
    ext_dir = tmp_path / "ext"
    directory = _manifest(ext_dir, "ext", 'SKILLS = ["existe.yaml", "falta.yaml"]\n')
    (directory / "existe.yaml").write_text("id: x\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        [ext] = discover_extensions([str(ext_dir)])

    assert ext.skills == (directory / "existe.yaml",)
    assert "falta.yaml" in caplog.text


def test_dir_parent_enters_sys_path(tmp_path: Path) -> None:
    """Los imports internos de una extensión (``from ext.x.engine import …``) resuelven."""
    ext_dir = tmp_path / "raiz" / "ext"
    directory = _manifest(
        ext_dir, "con_engine", "from ext.con_engine.engine import VALOR\nTOOLS = []\n"
    )
    (directory / "__init__.py").write_text("", encoding="utf-8")
    (ext_dir / "__init__.py").write_text("", encoding="utf-8")
    (directory / "engine.py").write_text("VALOR = 1\n", encoding="utf-8")
    sys.modules.pop("ext", None)
    try:
        [ext] = discover_extensions([str(ext_dir)])
        assert ext.name == "con_engine"
        assert str(tmp_path / "raiz") in sys.path
    finally:
        sys.path.remove(str(tmp_path / "raiz"))
        sys.modules.pop("ext", None)
        sys.modules.pop("ext.con_engine", None)
        sys.modules.pop("ext.con_engine.engine", None)


# ── reload in-place: el código de las extensiones se re-importa ───────────────


@pytest.fixture
def reloadable_ext(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Extensión con la tool en un submódulo, como las reales (``ext/x/tools/y.py``).

    El paquete se llama ``ext_recarga`` para no chocar con el ``ext/`` real del
    proyecto, que también está en ``sys.path``.
    """
    monkeypatch.setattr(loader_module, "_exposed_dirs", set())
    root = tmp_path / "raiz"
    ext_dir = root / "ext_recarga"
    directory = _manifest(ext_dir, "demo", "from ext_recarga.demo.tools.t import T\nTOOLS = [T]\n")
    (directory / "tools").mkdir()
    (directory / "tools" / "__init__.py").write_text("", encoding="utf-8")
    source = directory / "tools" / "t.py"
    source.write_text('class T:\n    ops = ["viejo"]\n', encoding="utf-8")
    yield ext_dir, source
    if str(root) in sys.path:
        sys.path.remove(str(root))
    for k in [k for k in sys.modules if k == "ext_recarga" or k.startswith("ext_recarga.")]:
        del sys.modules[k]


def _rewrite(source: Path, content: str) -> None:
    source.write_text(content, encoding="utf-8")
    # El .pyc se valida por mtime+tamaño: se fuerza un mtime distinto sin dormir.
    stat = source.stat()
    os.utime(source, (stat.st_atime, stat.st_mtime + 10))


def test_without_purge_a_second_discovery_shares_modules(reloadable_ext) -> None:
    """``discover_extensions`` corre POR AGENTE: todos deben ver la misma clase."""
    ext_dir, _ = reloadable_ext
    [first] = discover_extensions([str(ext_dir)])
    [second] = discover_extensions([str(ext_dir)])
    assert first.tools[0] is second.tools[0]


def test_after_forgetting_modules_reload_sees_new_code(reloadable_ext) -> None:
    """Regresión: un ``/reload`` mezclaba la skill nueva con la clase VIEJA."""
    ext_dir, source = reloadable_ext
    [before] = discover_extensions([str(ext_dir)])
    assert getattr(before.tools[0], "ops") == ["viejo"]

    _rewrite(source, 'class T:\n    ops = ["viejo", "update_issue"]\n')
    assert forget_extension_modules() >= 3  # ext_recarga, .demo(.tools), .tools.t

    [after] = discover_extensions([str(ext_dir)])
    assert getattr(after.tools[0], "ops") == ["viejo", "update_issue"]


def test_forget_does_not_touch_modules_outside_extension_dirs(
    reloadable_ext,
) -> None:
    ext_dir, _ = reloadable_ext
    discover_extensions([str(ext_dir)])
    import json

    forget_extension_modules()

    assert sys.modules["json"] is json
    assert "inaki.extensions.loader" in sys.modules
    assert not any(k.startswith("ext_recarga") for k in sys.modules)


@pytest.mark.skipif(
    not (_PROJECT_ROOT / "ext").is_dir(),
    reason="smoke local: ext/ del proyecto no está en esta máquina (gitignorado)",
)
def test_smoke_real_extensions_on_this_machine_load(caplog) -> None:
    """Cada ``ext/<x>/manifest.py`` del árbol carga y declara tools ``ITool``.

    Es el contrato que 15 extensiones reales dependen de que NO cambie con el
    refactor. Se salta en un clon limpio, donde ``ext/`` no existe.
    """
    ext_dir = _PROJECT_ROOT / "ext"
    expected = sorted(p.parent.name for p in ext_dir.glob("*/manifest.py"))

    with caplog.at_level(logging.WARNING):
        exts = discover_extensions([str(ext_dir)])

    assert [e.name for e in exts] == expected, caplog.text
    for ext in exts:
        assert all(isinstance(t, type) and issubclass(t, ITool) for t in ext.tools), ext.name
        assert all(p.is_file() for p in ext.skills), ext.name
