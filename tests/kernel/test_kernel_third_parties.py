"""El kernel solo usa terceros del allowlist — la regla que ``lint-imports`` no expresa.

La ley entre paquetes (qué módulo puede importar a cuál) vive en ``pyproject.toml``
→ ``[tool.importlinter]``. Lo que import-linter no puede decir es "solo ESTOS
terceros": el kernel (``inaki/kernel``) se limita a ``pydantic``, ``croniter`` y
``numpy`` para que el turno no arrastre clientes HTTP, SDKs ni drivers.

Cubre imports top-level, locales (dentro de funciones) y TYPE_CHECKING — la regla
aplica a TODOS: un import "solo de tipos" también acopla al detalle de
implementación.

Es tipo *ratchet*: las violaciones preexistentes a la auditoría del 2026-06-11 están
declaradas en ``KERNEL_THIRD_PARTY_DEBT`` y no fallan, pero (a) cualquier violación
NUEVA falla al instante, y (b) saldar una entrada sin borrarla de la lista también
falla — la deuda solo puede achicarse, nunca crecer. Quedó vacía el 2026-06-11.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
KERNEL_DIR = REPO_ROOT / "inaki" / "kernel"


# Paquetes first-party del repo — no son "terceros" para la regla 2 (los cruces
# entre capas locales ya los cubren las reglas 1 y 3).
LOCAL_PACKAGES = frozenset({"inaki", "ext", "tests"})

KERNEL_THIRD_PARTY_ALLOWLIST = frozenset(
    {
        "pydantic",
        "croniter",
        # Oficializado en la auditoría 2026-06-11: embeddings faciales de 512
        # floats + cosine similarity en Pi 5 — en Python puro sería inviable.
        "numpy",
    }
)

# ---------------------------------------------------------------------------
# Deuda conocida (auditoría 2026-06-11) — ratchet: solo puede achicarse.
# Cada entrada es (path relativo al repo, módulo importado).
# ---------------------------------------------------------------------------

# Regla 2 — deuda saldada el 2026-06-11 (CryptoService eliminado; la api_key de
# web_search vive en config/tool_config.yaml). Mantener vacío.
KERNEL_THIRD_PARTY_DEBT: frozenset[tuple[str, str]] = frozenset()


def _imports_of(file_path: Path) -> list[str]:
    """Extrae todos los módulos importados en el archivo (ast — inmune a comentarios)."""
    tree = ast.parse(file_path.read_text(encoding="utf-8"))
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules.append(node.module)
    return modules


def _assert_ratchet(
    current: set[tuple[str, str]], debt: frozenset[tuple[str, str]], rule: str
) -> None:
    """Falla si hay violaciones nuevas O entradas de deuda ya saldadas sin borrar."""
    new_ones = current - debt
    settled = debt - current

    messages: list[str] = []
    if new_ones:
        messages.append(
            f"Violaciones NUEVAS de la regla [{rule}] — no agregues entradas a la "
            "deuda, resolvé el acoplamiento (ver docstring del módulo):\n  "
            + "\n  ".join(
                f"{file_path} importa '{modulo}'" for file_path, modulo in sorted(new_ones)
            )
        )
    if settled:
        messages.append(
            f"Deuda SALDADA de la regla [{rule}] — buenísimo, ahora borrá estas "
            "entradas de la lista DEUDA_* para que el ratchet no retroceda:\n  "
            + "\n  ".join(f"({file_path!r}, {modulo!r})" for file_path, modulo in sorted(settled))
        )
    assert not messages, "\n\n".join(messages)


def test_kernel_only_uses_third_parties_from_allowlist() -> None:
    """Regla 2: terceros en core/ limitados a ALLOWLIST_TERCEROS_KERNEL.

    Sumar una librería al allowlist es una decisión de arquitectura: el dominio
    entero queda acoplado a ella. Si de verdad hace falta, agregala con un
    comentario que justifique el porqué (como numpy) y documentala en CLAUDE.md.
    """
    assert KERNEL_DIR.is_dir(), f"No se encontró el directorio core/ en {KERNEL_DIR}"

    current: set[tuple[str, str]] = set()
    for file_path in sorted(KERNEL_DIR.rglob("*.py")):
        rel = file_path.relative_to(REPO_ROOT).as_posix()
        for modulo in _imports_of(file_path):
            root = modulo.split(".")[0]
            if root in sys.stdlib_module_names or root in LOCAL_PACKAGES:
                continue
            if root not in KERNEL_THIRD_PARTY_ALLOWLIST:
                current.add((rel, root))

    _assert_ratchet(current, KERNEL_THIRD_PARTY_DEBT, "core solo terceros del allowlist")
