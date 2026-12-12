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


def agent_dir(agents_dir: Path, agent_id: str, *, sub: bool = False) -> Path:
    """Ruta de la carpeta de un agente (``main/<id>`` o ``sub/<id>``)."""
    return agents_dir / ("sub" if sub else "main") / agent_id


def write_agent(
    agents_dir: Path,
    agent_id: str,
    content: str | dict[str, Any] | None = None,
    *,
    sub: bool = False,
) -> Path:
    """Escribe ``SOUL.md`` (+ ``config.yaml`` si hace falta) y devuelve la carpeta."""
    if isinstance(content, str):
        data = yaml.safe_load(content) or {}
    else:
        data = dict(content or {})
    data.pop("id", None)
    meta = {k: data.pop(k) for k in ("name", "description") if k in data}
    prompt = str(data.pop("system_prompt", "") or "")

    directory = agent_dir(agents_dir, agent_id, sub=sub)
    directory.mkdir(parents=True, exist_ok=True)
    soul = ""
    if meta:
        soul = "---\n" + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False) + "---\n"
    (directory / "SOUL.md").write_text(soul + prompt + "\n", encoding="utf-8")
    if data:
        (directory / "config.yaml").write_text(
            yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
    return directory


def read_agent(agents_dir: Path, agent_id: str, *, sub: bool = False) -> dict[str, Any]:
    """Lee la carpeta de un agente como un único dict (lo que ve el loader)."""
    from inaki.config.loader import read_agent_delta

    return read_agent_delta(agent_dir(agents_dir, agent_id, sub=sub), is_sub=sub)
