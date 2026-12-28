"""RuntimeConfigUseCase — la config que el proceso tiene CARGADA, no la escrita.

Hermano de ``ShowEffectiveConfigUseCase``, y la diferencia entre los dos es el
punto entero de este módulo:

- ``ShowEffectiveConfigUseCase`` mergea los YAML **desde disco**. Responde
  "¿qué dice mi configuración?". Es la vista de la CLI, donde el operador
  acaba de editar un fichero y quiere ver el resultado del merge.
- ``RuntimeConfigUseCase`` sirve el snapshot **ya validado que el proceso
  usa**. Responde "¿con qué estoy corriendo AHORA?". Es la vista del agente,
  que no puede contestar por un fichero que quizá nadie recargó.

Las dos divergen en cuanto alguien edita un YAML sin recargar el daemon, y
también —siempre— en los campos que el schema COERCE al validar: un
``~/.inaki/ext`` escrito se carga como ruta absoluta, un ``timezone`` vacío se
resuelve a la zona del sistema. Por eso el valor sale del snapshot en memoria y
no del merge de disco: es el único que no puede mentirle al agente sobre sí
mismo.

El origen de cada valor (``default`` / ``global`` / ``agent``) sí viene de la
vista de disco, capturado en el MISMO instante del arranque en que se construyó
el snapshot — momento en el que disco y memoria coinciden por construcción.
Los valores pisados por ``config set`` (la capa de overrides en memoria) llevan
el origen ``runtime``, que gana sobre el de disco: es un overlay de una línea
sobre ese mapa, no un segundo merge.

**Los secretos se redactan al construir, no al consultar.** El snapshot que
guarda esta clase ya no contiene ninguna credencial en claro: no hay bandera
que las revele porque no están. Es deliberado — lo que una tool devuelve viaja
al contexto del LLM, al historial y al chat, y eso vale también en un turno de
operador: ni el operador ve una credencial por chat.
"""

from __future__ import annotations

from dataclasses import dataclass
from difflib import get_close_matches
from typing import Any

from inaki.config.use_cases.show_effective import (
    REDACTED,
    UNCONFIGURED,
    flatten,
    is_secret_path,
)

ORIGIN_RUNTIME = "runtime"
"""Origen de un valor pisado en memoria por ``config set``. Se pierde en un
``/reload`` manual, un reinicio del servicio o un reload fallido."""

ORIGIN_UNKNOWN = "desconocido"
"""Origen de un valor cuyo mapa de capas no se pudo construir.

Preferimos decir "no sé de dónde sale" antes que afirmar ``default``: un origen
inventado es indistinguible de uno real justo cuando se está diagnosticando.
"""


@dataclass(frozen=True)
class RuntimeField:
    """Un parámetro tal como el proceso lo tiene cargado."""

    path: str
    """Ruta punteada. Ej: ``llm.model``."""

    value: Any
    """Valor en memoria. Redactado si el campo es una credencial."""

    source: str
    """Capa que aportó el valor: ``default`` | ``global`` | ``agent`` | ``runtime`` | ``desconocido``."""

    is_secret: bool = False
    """Si el schema lo marca como credencial."""


class RuntimeConfigUseCase:
    """Consulta el snapshot de config del proceso: un parámetro o un subárbol.

    Args:
        config_en_memoria: Config efectiva YA VALIDADA del agente, anidada
            (típicamente ``global_config`` ⊕ ``agent_config`` dumpeados). Es la
            fuente de los VALORES.
        origenes: Mapa ``path -> capa`` de la vista de disco al arrancar. Los
            paths ausentes quedan en ``ORIGIN_UNKNOWN``.
        paths_secretos: Rutas marcadas como credenciales en el schema, con
            comodín ``*`` por segmento (``providers.*.api_key``).
        paths_runtime: Hojas pisadas por ``config set`` (la capa de overrides en
            memoria). Un path igual a uno de ellos, o debajo de uno, lleva
            ``origen="runtime"``, que pisa el de disco. El VALOR no cambia de
            fuente: ``in_memory_config`` ya trae los overrides aplicados.
    """

    def __init__(
        self,
        in_memory_config: dict[str, Any],
        sources: dict[str, str] | None = None,
        secret_paths: frozenset[str] = frozenset(),
        paths_runtime: frozenset[str] = frozenset(),
    ) -> None:
        sources = sources or {}
        self._fields: dict[str, RuntimeField] = {}
        for path, value in sorted(flatten(in_memory_config).items()):
            source = (
                ORIGIN_RUNTIME
                if _is_runtime(path, paths_runtime)
                else sources.get(path, ORIGIN_UNKNOWN)
            )
            self._fields[path] = self._build(path, value, source, secret_paths)

    @staticmethod
    def _build(path: str, value: Any, source: str, secret_paths: frozenset[str]) -> RuntimeField:
        if not is_secret_path(path, secret_paths):
            return RuntimeField(path=path, value=value, source=source)

        # El valor real se descarta acá y nunca entra al snapshot. Lo que sí se
        # conserva es lo único que se puede contestar sin filtrar: si está
        # puesto o si falta.
        configured = value not in (None, "", [], {})
        return RuntimeField(
            path=path,
            value=REDACTED if configured else UNCONFIGURED,
            source=source,
            is_secret=True,
        )

    def get(self, path: str) -> RuntimeField | None:
        """El parámetro en ``path``, o ``None`` si no existe en la config.

        ``None`` significa "ese parámetro no existe", no "no lo encontré": el
        snapshot incluye los defaults del schema, así que todo campo declarado
        está presente aunque nadie lo haya escrito en un YAML.
        """
        return self._fields.get(path)

    def list_items(self, prefix: str | None = None) -> list[RuntimeField]:
        """Los parámetros bajo ``prefix`` (o todos si es ``None``), ordenados.

        Un ``prefix`` que nombra una hoja (``llm.model``) devuelve ese único
        campo: pedir un subárbol de algo que no lo es no es un error.
        """
        if not prefix:
            return list(self._fields.values())
        return [
            field
            for path, field in self._fields.items()
            if path == prefix or path.startswith(f"{prefix}.")
        ]

    def suggestions(self, path: str, limit: int = 5) -> list[str]:
        """Paths parecidos a ``path``. Para que un fallo diga por dónde seguir."""
        return suggest_paths(list(self._fields), path, limit)


def suggest_paths(known: list[str], path: str, limit: int = 5) -> list[str]:
    """Los de ``known`` parecidos a ``path``.

    Primero los que comparten prefijo (el caso real: se pidió ``llm.modelo`` o
    ``llm``), y si no hay, los tipográficamente cercanos.
    """
    prefix = path.rsplit(".", 1)[0] if "." in path else path
    siblings = [p for p in known if p.startswith(f"{prefix}.")]
    if siblings:
        return sorted(siblings)[:limit]
    return get_close_matches(path, known, n=limit, cutoff=0.5)


def _is_runtime(path: str, paths_runtime: frozenset[str]) -> bool:
    """``path`` es una hoja pisada en runtime, o cuelga de una (``a.b`` bajo ``a.b``)."""
    return any(path == p or path.startswith(f"{p}.") for p in paths_runtime)
