"""Dónde vive, dentro de la carpeta de un agente, lo que sabe de cada interlocutor.

Lo que un agente sabe de una persona o de un grupo es DE ESE AGENTE y es el
mismo desde cualquier canal: se indexa por identidad, nunca por conversación
(``user-data-layout`` en ``docs/migraciones.md``)::

    agents/main/<id>/
    ├── channels/<canal>.md                  instrucciones del canal (operador)
    ├── people/<slug>/{hot.md,digest.md}     identidad ("user", slug)
    └── groups/<canal>/<chat>/{hot.md,...}   cualquier otra identidad (grupos)

Estas funciones son la ÚNICA fuente de esas rutas: las usan el lector de la
memoria caliente, ``{{MEMORY.HOT_FILE}}``, el digest, su regenerador y el
reetiquetado. Un segundo cálculo de la misma ruta diverge en silencio — así se
perdió la memoria caliente que el prompt mandaba escribir donde nadie leía.
"""

from __future__ import annotations

from pathlib import Path

from inaki.shared.identity import USER_CHANNEL, IdentityScope

PEOPLE_DIRNAME = "people"
GROUPS_DIRNAME = "groups"
CHANNELS_DIRNAME = "channels"
HOT_FILENAME = "hot.md"
DIGEST_FILENAME = "digest.md"


def _is_safe_component(value: str | None) -> bool:
    """Un segmento de ruta no vacío que no puede salir de su carpeta."""
    if not value or value in (".", ".."):
        return False
    return not any(sep in value for sep in ("/", "\\"))


def entity_dir(agent_dir: str | Path, scope: IdentityScope | None) -> Path | None:
    """Carpeta de la entidad ``scope`` dentro de la carpeta del agente.

    ``("user", slug)`` → ``people/<slug>``; cualquier otra identidad →
    ``groups/<canal>/<chat>``. ``None`` cuando no hay carpeta de agente (un
    sub-agente), cuando el scope no nombra canal y chat (``("", "")``, un
    recuerdo global) o cuando un componente podría escapar de la carpeta.
    """
    if not agent_dir or scope is None:
        return None
    channel, chat_id = scope
    if not _is_safe_component(channel) or not _is_safe_component(chat_id):
        return None
    base = Path(agent_dir)
    if channel == USER_CHANNEL:
        return base / PEOPLE_DIRNAME / chat_id
    return base / GROUPS_DIRNAME / channel / chat_id


def hot_file_path(agent_dir: str | Path, scope: IdentityScope | None) -> Path | None:
    """Memoria caliente de la entidad: la escribe el agente, la inyecta el turno."""
    folder = entity_dir(agent_dir, scope)
    return folder / HOT_FILENAME if folder is not None else None


def digest_path(agent_dir: str | Path, scope: IdentityScope | None) -> Path | None:
    """Digest de recuerdos de la entidad: lo regenera el ``DigestWriter``."""
    folder = entity_dir(agent_dir, scope)
    return folder / DIGEST_FILENAME if folder is not None else None


def channel_instructions_path(agent_dir: str | Path, channel_type: str | None) -> Path | None:
    """Instrucciones del operador para un tipo de canal (``cli``, ``telegram``, ``gateway``)."""
    if not agent_dir or not _is_safe_component(channel_type):
        return None
    assert channel_type is not None
    return Path(agent_dir) / CHANNELS_DIRNAME / f"{channel_type}.md"
