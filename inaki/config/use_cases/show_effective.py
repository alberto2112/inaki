"""ShowEffectiveConfigUseCase — la config que el runtime realmente ve, con su origen.

Responde la pregunta que hasta ahora obligaba a abrir varios ficheros y hacer el
merge mentalmente: *¿de dónde sale este valor?* Es también la base sobre la que
puede apoyarse cualquier interfaz de configuración: una UI sobre config efectiva
con origen es un problema simple; sobre N ficheros crudos más la semántica de
merge, es el problema que el setup TUI lleva años peleando.

Tres capas, en el orden del sistema:

1. ``default``  — lo que declara el schema (nunca está escrito en un YAML).
2. ``global``   — ``config/global.yaml``.
3. ``agent``    — la carpeta ``agents/main/<id>/`` (o ``agents/sub/<id>/``).

Los valores marcados como secretos en el schema **se redactan**: el dump sirve
para diagnosticar y para pegar en un issue, así que nunca debe filtrar una
credencial. A cambio informa lo que sí importa de un secreto sin revelarlo:
si está configurado o sigue pendiente — la vista transversal de credenciales
que se perdió al erradicar la ``SecretsPage``.

El use case no conoce el schema (regla hexagonal): el composition root le pasa
los defaults y el set de paths secretos ya resueltos.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from inaki.config.merge import Capa, merge_capas

if TYPE_CHECKING:
    from inaki.config.ports import IConfigRepository

REDACTADO = "********"
"""Marca de un secreto con valor. Nunca se emite el valor real."""

SIN_CONFIGURAR = "(sin configurar)"
"""Marca de un secreto declarado por el schema pero todavía sin valor."""

_NOMBRES_SENSIBLES = frozenset(
    {"api_key", "token", "auth", "auth_key", "password", "passwd", "secret", "credentials"}
)
_SUFIJOS_SENSIBLES = ("_key", "_token", "_secret", "_password")


@dataclass(frozen=True)
class CampoEfectivo:
    """Un valor de la config efectiva, con su procedencia."""

    path: str
    """Ruta punteada del campo. Ej: ``llm.model``."""

    valor: Any
    """Valor efectivo. Redactado si el campo es secreto."""

    origen: str
    """Capa que aportó el valor: ``default`` | ``global`` | ``agent``."""

    es_secreto: bool = False
    """Si el schema lo marca como credencial (``json_schema_extra={"secret": True}``)."""

    configurado: bool = True
    """Solo informativo para secretos: ``False`` si no tiene valor todavía."""


@dataclass(frozen=True)
class ConfigConOrigen:
    """La config efectiva completa, campo por campo y ordenada por path."""

    agent_id: str | None
    campos: list[CampoEfectivo]

    def secretos(self) -> list[CampoEfectivo]:
        """Solo los campos marcados como credenciales.

        Es la vista transversal "qué tengo configurado y qué me falta" sin
        tener que navegar el árbol entero.
        """
        return [c for c in self.campos if c.es_secreto]


def es_path_secreto(path: str, paths_secretos: frozenset[str]) -> bool:
    """``True`` si ``path`` matchea una ruta secreta declarada O huele a credencial.

    La segunda red importa: los paths del schema solo cubren la config VÁLIDA,
    pero esta clasificación se usa en el momento del diagnóstico — cuando la
    config trae shapes viejos (``llm.api_key``), bloques varados
    (``tool_config``) o claves en niveles equivocados. Sin la red por nombre,
    exactamente esas credenciales saldrían en claro justo cuando el operador va
    a pegar el output en un issue. (Un typo en el nombre mismo de la clave
    — ``api_ky`` — sigue escapando: no hay red posible para eso.)

    Es función de módulo, no método: la redacción es una POLÍTICA, y la aplican
    tanto la vista de disco (``ShowEffectiveConfigUseCase``) como la de runtime
    (``RuntimeConfigUseCase``). Dos implementaciones sería una de las dos
    filtrando credenciales el día que alguien toque solo la otra.
    """
    segmentos = path.split(".")
    for patron in paths_secretos:
        partes = patron.split(".")
        if len(partes) != len(segmentos):
            continue
        if all(p == "*" or p == s for p, s in zip(partes, segmentos)):
            return True
    hoja = segmentos[-1].lower()
    return hoja in _NOMBRES_SENSIBLES or hoja.endswith(_SUFIJOS_SENSIBLES)


def aplanar(nodo: Any, path: tuple[str, ...] = ()) -> dict[str, Any]:
    """Aplana un dict anidado a ``{"a.b.c": valor}``.

    Un dict VACÍO es una hoja: declarar ``groups: {}`` es una decisión del
    operador y tiene que verse en el dump.
    """
    if isinstance(nodo, dict) and nodo:
        salida: dict[str, Any] = {}
        for clave, sub in nodo.items():
            salida.update(aplanar(sub, path + (str(clave),)))
        return salida
    return {".".join(path): nodo}


class ShowEffectiveConfigUseCase:
    """Devuelve la config efectiva de un agente con el origen de cada valor.

    Args:
        repo: Repositorio de capas YAML.
        defaults: Config que el schema aplica cuando nadie declara nada. La
            resuelve el composition root — el core no conoce el schema.
        paths_secretos: Rutas punteadas marcadas como credenciales. Soporta
            comodín por segmento con ``*`` para los dicts indexados por nombre
            (``providers.*.api_key``, ``channels.*.token``).
    """

    def __init__(
        self,
        repo: "IConfigRepository",
        defaults: dict[str, Any] | None = None,
        paths_secretos: frozenset[str] = frozenset(),
    ) -> None:
        self._repo = repo
        self._defaults = defaults or {}
        self._paths_secretos = paths_secretos

    def execute(self, agent_id: str | None = None) -> ConfigConOrigen:
        """Arma la config efectiva. ``agent_id=None`` → solo la capa global.

        Raises:
            AgentNotFoundError: si ``agent_id`` no existe ni como agente ni como
                sub-agente. Sin este guard, un id con typo devolvía la vista
                global-only en silencio — un diagnóstico convincente y equivocado.
        """
        from inaki.config.ports import LayerName
        from inaki.shared.errors import AgentNotFoundError

        capas = [Capa("default", self._defaults)]
        capas.append(Capa("global", self._repo.read_layer(LayerName.GLOBAL)))
        if agent_id is not None:
            if self._repo.layer_exists(LayerName.AGENT, agent_id=agent_id):
                layer = LayerName.AGENT
            elif self._repo.layer_exists(LayerName.SUB_AGENT, agent_id=agent_id):
                layer = LayerName.SUB_AGENT
            else:
                raise AgentNotFoundError(
                    f"No existe agents/main/{agent_id}/ ni agents/sub/{agent_id}/."
                )
            capas.append(Capa("agent", self._repo.read_layer(layer, agent_id=agent_id)))

        resultado = merge_capas(capas)
        plano = aplanar(resultado.datos)
        self._agregar_secretos_pendientes(plano, resultado.datos)

        campos = [
            self._construir_campo(path, valor, resultado.procedencia.get(path, "default"))
            for path, valor in sorted(plano.items())
        ]
        return ConfigConOrigen(agent_id=agent_id, campos=campos)

    def _agregar_secretos_pendientes(self, plano: dict[str, Any], datos: dict) -> None:
        """Suma los secretos que el schema declara y el YAML todavía no tiene.

        Sin esto, un ``providers.openai: {}`` sin ``api_key`` no aparecería en
        ningún lado y la pregunta "¿qué credencial me falta?" quedaría sin
        responder — que es justo lo que hacía la ``SecretsPage``.

        Solo se reportan pendientes de secciones que el operador YA declaró:
        listar el ``auth`` de un broadcast que nadie configuró convierte la
        vista en ruido de features no usadas (mismo criterio que tenía la
        ``SecretsPage``).
        """
        for patron in self._paths_secretos:
            if "*" not in patron:
                if patron not in plano and self._seccion_declarada(datos, patron):
                    plano[patron] = None
                continue

            prefijo, _, resto = patron.partition(".*.")
            contenedor = self._navegar(datos, prefijo.split("."))
            if not isinstance(contenedor, dict):
                continue
            for clave in contenedor:
                path = f"{prefijo}.{clave}.{resto}"
                if path not in plano:
                    plano[path] = None

    @classmethod
    def _seccion_declarada(cls, datos: dict, patron: str) -> bool:
        """``True`` si el bloque que contiene a ``patron`` existe en la config."""
        padre = patron.split(".")[:-1]
        return not padre or isinstance(cls._navegar(datos, padre), dict)

    @staticmethod
    def _navegar(datos: dict, segmentos: list[str]) -> Any:
        nodo: Any = datos
        for seg in segmentos:
            if not isinstance(nodo, dict) or seg not in nodo:
                return None
            nodo = nodo[seg]
        return nodo

    def _construir_campo(self, path: str, valor: Any, origen: str) -> CampoEfectivo:
        if not self._es_secreto(path):
            return CampoEfectivo(path=path, valor=valor, origen=origen)

        configurado = valor not in (None, "", [], {})
        return CampoEfectivo(
            path=path,
            valor=REDACTADO if configurado else SIN_CONFIGURAR,
            origen=origen,
            es_secreto=True,
            configurado=configurado,
        )

    def _es_secreto(self, path: str) -> bool:
        return es_path_secreto(path, self._paths_secretos)
