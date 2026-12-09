"""Helper de tests: escribe un agente en disco con el layout de carpetas.

Recibe la config del agente como un único bloque (texto YAML o dict, como antes
se escribía ``agents/{id}.yaml``) y la reparte como lo hace un operador:

- ``name`` y ``description`` van al frontmatter de ``SOUL.md``;
- ``system_prompt`` es el cuerpo de ``SOUL.md``;
- ``id`` se descarta (lo da el nombre de la carpeta);
- el resto va a ``config.yaml`` (que no se escribe si queda vacío).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml


def carpeta_de_agente(agents_dir: Path, agent_id: str, *, sub: bool = False) -> Path:
    """Ruta de la carpeta de un agente (``main/<id>`` o ``sub/<id>``)."""
    return agents_dir / ("sub" if sub else "main") / agent_id


def escribir_agente(
    agents_dir: Path,
    agent_id: str,
    contenido: str | dict[str, Any] | None = None,
    *,
    sub: bool = False,
) -> Path:
    """Escribe ``SOUL.md`` (+ ``config.yaml`` si hace falta) y devuelve la carpeta."""
    if isinstance(contenido, str):
        datos = yaml.safe_load(contenido) or {}
    else:
        datos = dict(contenido or {})
    datos.pop("id", None)
    meta = {k: datos.pop(k) for k in ("name", "description") if k in datos}
    prompt = str(datos.pop("system_prompt", "") or "")

    carpeta = carpeta_de_agente(agents_dir, agent_id, sub=sub)
    carpeta.mkdir(parents=True, exist_ok=True)
    soul = ""
    if meta:
        soul = "---\n" + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False) + "---\n"
    (carpeta / "SOUL.md").write_text(soul + prompt + "\n", encoding="utf-8")
    if datos:
        (carpeta / "config.yaml").write_text(
            yaml.safe_dump(datos, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
    return carpeta


def leer_agente(agents_dir: Path, agent_id: str, *, sub: bool = False) -> dict[str, Any]:
    """Lee la carpeta de un agente como un único dict (lo que ve el loader)."""
    from inaki.config.loader import leer_delta_de_agente

    return leer_delta_de_agente(carpeta_de_agente(agents_dir, agent_id, sub=sub), es_sub=sub)
