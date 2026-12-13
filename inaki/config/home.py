"""
Home de la instancia Inaki — la raíz ÚNICA que ancla config, data, ``secret.key``,
``tool_config``, ``users`` y knowledge para UN proceso.

Invariante: **1 proceso = 1 home** (ver "Tiers de recursos" en ``CLAUDE.md``). El
home se resuelve en este orden de precedencia:

  1. Override explícito vía :func:`set_inaki_home` — lo setea el flag ``--home``.
  2. Variable de entorno ``INAKI_HOME``.
  3. Default ``~/.inaki`` (backward-compat — el deploy de siempre, sin migración).

Este módulo vive en ``infrastructure/`` a propósito: ``core/`` y ``adapters/`` NO lo
importan (ratchet hexagonal de ``test_architecture.py``). Esas capas reciben los paths
ya resueltos por inyección (Settings VO) o por campos ``RuntimePath`` de config.

Secuencia obligatoria: :func:`set_inaki_home` debe correr en el bootstrap ANTES de
cargar cualquier config, porque el validador ``RuntimePath`` ancla contra
:func:`get_inaki_home` en tiempo de validación.
"""

from __future__ import annotations

import os
from pathlib import Path

# Default computado al importar (el home del SO no cambia durante un proceso).
_DEFAULT_HOME = Path.home() / ".inaki"

# Override de proceso seteado por el bootstrap (flag --home). ``None`` = sin override.
_override: Path | None = None

# Raíz de las bases de datos (``app.data_dir`` ya resuelto). La fija el loader al leer
# el ``global.yaml``. ``None`` = el default, ``<home>/data``.
_data_dir: Path | None = None


def set_inaki_home(path: Path | str | None) -> None:
    """Fija el home de la instancia para ESTE proceso.

    Llamar UNA sola vez en el bootstrap, ANTES de cargar config. Pasar ``None``
    limpia el override (vuelve a env/default) — pensado para aislar tests.
    """
    global _override, _data_dir
    _override = None if path is None else Path(path).expanduser()
    # El ``data_dir`` resuelto pertenece al home anterior.
    _data_dir = None


def get_inaki_home() -> Path:
    """Devuelve la raíz del home de la instancia.

    Resuelve en orden: override explícito → env ``INAKI_HOME`` → default ``~/.inaki``.
    """
    if _override is not None:
        return _override
    env = os.environ.get("INAKI_HOME")
    if env:
        return Path(env).expanduser()
    return _DEFAULT_HOME


def home_is_default() -> bool:
    """``True`` si nadie eligió el home (ni ``--home`` ni ``INAKI_HOME``): salió de ``~``.

    Lo necesita quien corre bajo ``sudo``, donde ``~`` es el de root y no el del operador.
    """
    return _override is None and not os.environ.get("INAKI_HOME")


def set_data_dir(path: Path | str | None) -> None:
    """Fija la raíz de las bases de datos (``app.data_dir`` ya resuelto contra el home).

    La llama el loader al leer el ``global.yaml``, ANTES de validar los bloques con un
    ``db_filename``: el validador ``DataPath`` ancla contra :func:`get_data_dir` en
    tiempo de validación, igual que ``RuntimePath`` contra el home. ``None`` vuelve al
    default.
    """
    global _data_dir
    _data_dir = None if path is None else Path(path).expanduser()


def get_data_dir() -> Path:
    """Raíz de las bases de datos de la instancia: ``app.data_dir`` o ``<home>/data``."""
    if _data_dir is not None:
        return _data_dir
    return get_inaki_home() / "data"
