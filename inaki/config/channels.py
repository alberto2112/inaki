"""Registro de canales — el CONTRATO que ``inaki.config`` conoce de un canal, sin conocer ninguno.

Un canal aporta: su **modelo** Pydantic (la sección ``channels.<nombre>``), opcionalmente
su **modelo global** (la sección ``listeners.<nombre>`` de ``global.yaml``, para los
canales que escuchan en el proceso y no son per-agente), sus **migraciones** automáticas sobre los YAML del operador, un **aviso sobre el YAML
crudo** de cada agente (paths equivocados) y una **validación cruzada** entre
agentes (identidades de canal repetidas). Lo registra el composition root con los
canales INSTALADOS (``inaki.channels.register_installed_channels``); con cien
canales publicados y dos instalados, el schema conoce dos.

Consumidores: ``AgentConfig._validate_channels`` y ``GlobalConfig._validate_listeners``
(validación), ``loader`` (migraciones y hooks), ``introspection`` (secretos) y ``docs``
(``config-reference.md``).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from inaki.shared.identity import USER_CHANNEL

Migration = Callable[[Path, Path], None]
"""``(config_dir, agents_dir) -> None``; idempotente; corre en ``ensure_user_config``."""
RawValidation = Callable[[str, dict], None]
"""``(agent_id, yaml_crudo_del_agente) -> None``; avisa o lanza ``ConfigError``."""
AgentsValidation = Callable[[dict[str, Any]], None]
"""``({agent_id: AgentConfig}) -> None``; lanza ``ConfigError`` ante conflictos entre agentes."""


@dataclass(frozen=True)
class RegisteredChannel:
    name: str
    model: type[BaseModel]
    global_model: type[BaseModel] | None = None
    migrations: tuple[Migration, ...] = ()
    validate_raw: RawValidation | None = None
    validate_agents: AgentsValidation | None = None


_registry: dict[str, RegisteredChannel] = {}


def register_channel(
    name: str,
    model: type[BaseModel],
    *,
    global_model: type[BaseModel] | None = None,
    migrations: tuple[Migration, ...] = (),
    validate_raw: RawValidation | None = None,
    validate_agents: AgentsValidation | None = None,
) -> None:
    """Registra (o reemplaza) el canal ``nombre``. Idempotente.

    ``global_model`` es opcional: lo declaran solo los canales con un recurso de
    nivel proceso (un listener HTTP) cuya config vive en ``listeners.<nombre>`` de
    ``global.yaml``. Sin él, ``listeners.<nombre>`` se rechaza.
    """
    if name == USER_CHANNEL:
        raise ValueError(
            f"El nombre de canal '{USER_CHANNEL}' está reservado para la identidad de usuario."
        )
    _registry[name] = RegisteredChannel(
        name, model, global_model, migrations, validate_raw, validate_agents
    )


def registered_channel(name: str) -> RegisteredChannel | None:
    return _registry.get(name)


def registered_channels() -> dict[str, RegisteredChannel]:
    """Copia ordenada por nombre del registro actual."""
    return {k: _registry[k] for k in sorted(_registry)}


def clear_registry() -> None:
    """Vacía el registro. Solo para tests que prueban el registro en sí."""
    _registry.clear()
