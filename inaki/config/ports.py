"""
Port outbound para lectura y escritura de las capas de configuración.

Opera exclusivamente sobre archivos ``~/.inaki/config/*.yaml``.
NO contacta al daemon, NO recarga ``infrastructure/config.py`` en runtime.
Los cambios toman efecto al próximo reinicio del daemon.
"""

from __future__ import annotations

from enum import Enum
from typing import Literal, Protocol, runtime_checkable


class UndeletableLayerError(ValueError):
    """La capa existe pero no se puede borrar desde un editor de config.

    Caso: la carpeta del agente tiene algo más que su config (un ``ext/`` con
    código del operador). El mensaje dice qué hay y qué hacer.
    """


class LayerName(str, Enum):
    """Identifica cada una de las capas de configuración.

    Las capas ``AGENT`` y ``SUB_AGENT`` son la carpeta del agente
    (``agents/main/<id>/`` y ``agents/sub/<id>/``: ``SOUL.md`` + ``config.yaml``
    opcional), pero para los use cases son UN dict (``id``, ``name``,
    ``description``, ``system_prompt`` y el resto): repartirlo en ficheros es
    asunto del adapter.

    No hay capas de secrets: las credenciales viven en estas mismas capas
    (ficheros con permisos 600). Un campo es secreto por su marca en el schema
    (``json_schema_extra={"secret": True}``), no por el archivo donde está escrito.
    """

    GLOBAL = "global"
    AGENT = "agent"
    SUB_AGENT = "sub_agent"


class ILayerReader(Protocol):
    """La parte de lectura de ``IConfigRepository``: lo único que necesita una vista."""

    def read_layer(self, layer: LayerName, agent_id: str | None = None) -> dict: ...

    def layer_exists(self, layer: LayerName, agent_id: str | None = None) -> bool: ...


@runtime_checkable
class IConfigRepository(Protocol):
    """
    Abstracción de R/W de las capas YAML de ``~/.inaki/config/``.

    Cada método trabaja sobre UNA capa a la vez. El merge de las capas
    es responsabilidad de los use cases (``get_effective_config``).
    """

    def read_layer(self, layer: LayerName, agent_id: str | None = None) -> dict:
        """
        Lee la capa indicada y devuelve su contenido como dict.

        Si el archivo no existe devuelve ``{}`` sin error.

        Args:
            layer: Capa a leer.
            agent_id: Requerido para capas de agente (``AGENT``, ``SUB_AGENT``).
        """
        ...

    def write_layer(self, layer: LayerName, data: dict, agent_id: str | None = None) -> None:
        """
        Escribe ``data`` en la capa indicada preservando comentarios y orden.

        Si el archivo no existe lo crea (con header comment apropiado).
        Solo escribe la capa indicada — NUNCA toca otras capas.

        Args:
            layer: Capa de destino.
            data: Contenido completo a escribir (CommentedMap o dict plano).
            agent_id: Requerido para capas de agente (``AGENT``, ``SUB_AGENT``).
        """
        ...

    def list_agents(self) -> list[str]:
        """
        Enumera los ids de agentes regulares disponibles en ``agents_dir``.

        Retorna una lista ordenada de ids (las carpetas de ``agents/main/``).
        Lista vacía si no existe ningún agente.

        NO incluye los sub-agentes (``agents/sub/``) — usar
        ``list_sub_agents`` para esos.
        """
        ...

    def list_sub_agents(self) -> list[str]:
        """
        Enumera los ids de sub-agentes (las carpetas de ``agents/sub/``).

        Mismo contrato que ``list_agents``. Lista vacía si el subdirectorio
        no existe.
        """
        ...

    def layer_exists(self, layer: LayerName, agent_id: str | None = None) -> bool:
        """
        Retorna ``True`` si la capa existe en disco (para un agente: su ``SOUL.md``).

        Args:
            layer: Capa a verificar.
            agent_id: Requerido para capas de agente.
        """
        ...

    def delete_layer(self, layer: LayerName, agent_id: str | None = None) -> None:
        """
        Elimina la capa indicada si existe.

        Si no existe es no-op (idempotente). Para un agente quita su carpeta;
        si la carpeta tiene algo más que su config, levanta
        ``UndeletableLayerError`` sin borrar nada.

        Args:
            layer: Capa a eliminar.
            agent_id: Requerido para capas de agente (``AGENT``, ``SUB_AGENT``).
        """
        ...

    def render_yaml(self, data: dict) -> str:
        """
        Serializa ``data`` a string YAML sin escribirlo a disco.

        Útil para generar el diff preview antes de confirmar un guardado.
        """
        ...


ReloadMode = Literal["aplicar", "descartar"]
"""Qué hace el reload pedido: ``aplicar`` conserva los overrides de runtime (lo pidió
``config set``); ``descartar`` los tira (reload manual: gana siempre)."""


@runtime_checkable
class IReloadRequester(Protocol):
    """Lo que el use case de overrides necesita del reloader del daemon.

    Lo implementa ``DaemonReloader`` (composition root) sin que ``config`` importe
    ``app``. El use case LEE el estado (para rechazar un ``set`` cuando ya hay un
    reload manual pendiente, que descarta todo) y pide el reload que aplica.
    """

    @property
    def mode(self) -> ReloadMode | None:
        """``None`` mientras nadie pidió un reload."""
        ...

    def was_triggered(self) -> bool: ...

    def request_reload_to_apply(self) -> None:
        """Pide el reload que CONSERVA los overrides. Idempotente; no pisa un manual."""
        ...
