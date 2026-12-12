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

from inaki.config.merge import Layer, merge_layers

if TYPE_CHECKING:
    from inaki.config.ports import IConfigRepository

REDACTED = "********"
"""Marca de un secreto con valor. Nunca se emite el valor real."""

UNCONFIGURED = "(sin configurar)"
"""Marca de un secreto declarado por el schema pero todavía sin valor."""

_SENSITIVE_NAMES = frozenset(
    {"api_key", "token", "auth", "auth_key", "password", "passwd", "secret", "credentials"}
)
_SENSITIVE_SUFFIXES = ("_key", "_token", "_secret", "_password")


@dataclass(frozen=True)
class EffectiveField:
    """Un valor de la config efectiva, con su procedencia."""

    path: str
    """Ruta punteada del campo. Ej: ``llm.model``."""

    value: Any
    """Valor efectivo. Redactado si el campo es secreto."""

    source: str
    """Capa que aportó el valor: ``default`` | ``global`` | ``agent``."""

    is_secret: bool = False
    """Si el schema lo marca como credencial (``json_schema_extra={"secret": True}``)."""

    configured: bool = True
    """Solo informativo para secretos: ``False`` si no tiene valor todavía."""


@dataclass(frozen=True)
class ConfigWithOrigin:
    """La config efectiva completa, campo por campo y ordenada por path."""

    agent_id: str | None
    fields: list[EffectiveField]

    def secrets(self) -> list[EffectiveField]:
        """Solo los campos marcados como credenciales.

        Es la vista transversal "qué tengo configurado y qué me falta" sin
        tener que navegar el árbol entero.
        """
        return [c for c in self.fields if c.is_secret]


def is_secret_path(path: str, secret_paths: frozenset[str]) -> bool:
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
    segments = path.split(".")
    for pattern in secret_paths:
        parts = pattern.split(".")
        if len(parts) != len(segments):
            continue
        if all(p == "*" or p == s for p, s in zip(parts, segments)):
            return True
    leaf = segments[-1].lower()
    return leaf in _SENSITIVE_NAMES or leaf.endswith(_SENSITIVE_SUFFIXES)


def flatten(node: Any, path: tuple[str, ...] = ()) -> dict[str, Any]:
    """Aplana un dict anidado a ``{"a.b.c": valor}``.

    Un dict VACÍO es una hoja: declarar ``groups: {}`` es una decisión del
    operador y tiene que verse en el dump.
    """
    if isinstance(node, dict) and node:
        output: dict[str, Any] = {}
        for key, sub in node.items():
            output.update(flatten(sub, path + (str(key),)))
        return output
    return {".".join(path): node}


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
        secret_paths: frozenset[str] = frozenset(),
    ) -> None:
        self._repo = repo
        self._defaults = defaults or {}
        self._secret_paths = secret_paths

    def execute(self, agent_id: str | None = None) -> ConfigWithOrigin:
        """Arma la config efectiva. ``agent_id=None`` → solo la capa global.

        Raises:
            AgentNotFoundError: si ``agent_id`` no existe ni como agente ni como
                sub-agente. Sin este guard, un id con typo devolvía la vista
                global-only en silencio — un diagnóstico convincente y equivocado.
        """
        from inaki.config.ports import LayerName
        from inaki.shared.errors import AgentNotFoundError

        layers = [Layer("default", self._defaults)]
        layers.append(Layer("global", self._repo.read_layer(LayerName.GLOBAL)))
        if agent_id is not None:
            if self._repo.layer_exists(LayerName.AGENT, agent_id=agent_id):
                layer = LayerName.AGENT
            elif self._repo.layer_exists(LayerName.SUB_AGENT, agent_id=agent_id):
                layer = LayerName.SUB_AGENT
            else:
                raise AgentNotFoundError(
                    f"No existe agents/main/{agent_id}/ ni agents/sub/{agent_id}/."
                )
            layers.append(Layer("agent", self._repo.read_layer(layer, agent_id=agent_id)))

        result = merge_layers(layers)
        flat = flatten(result.data)
        self._add_pending_secrets(flat, result.data)

        fields = [
            self._build_field(path, value, result.provenance.get(path, "default"))
            for path, value in sorted(flat.items())
        ]
        return ConfigWithOrigin(agent_id=agent_id, fields=fields)

    def _add_pending_secrets(self, flat: dict[str, Any], data: dict) -> None:
        """Suma los secretos que el schema declara y el YAML todavía no tiene.

        Sin esto, un ``providers.openai: {}`` sin ``api_key`` no aparecería en
        ningún lado y la pregunta "¿qué credencial me falta?" quedaría sin
        responder — que es justo lo que hacía la ``SecretsPage``.

        Solo se reportan pendientes de secciones que el operador YA declaró:
        listar el ``auth`` de un broadcast que nadie configuró convierte la
        vista en ruido de features no usadas (mismo criterio que tenía la
        ``SecretsPage``).
        """
        for pattern in self._secret_paths:
            if "*" not in pattern:
                if pattern not in flat and self._declared_section(data, pattern):
                    flat[pattern] = None
                continue

            prefix, _, rest = pattern.partition(".*.")
            container = self._navigate(data, prefix.split("."))
            if not isinstance(container, dict):
                continue
            for key in container:
                path = f"{prefix}.{key}.{rest}"
                if path not in flat:
                    flat[path] = None

    @classmethod
    def _declared_section(cls, data: dict, pattern: str) -> bool:
        """``True`` si el bloque que contiene a ``patron`` existe en la config."""
        parent = pattern.split(".")[:-1]
        return not parent or isinstance(cls._navigate(data, parent), dict)

    @staticmethod
    def _navigate(data: dict, segments: list[str]) -> Any:
        node: Any = data
        for seg in segments:
            if not isinstance(node, dict) or seg not in node:
                return None
            node = node[seg]
        return node

    def _build_field(self, path: str, value: Any, source: str) -> EffectiveField:
        if not self._is_secret(path):
            return EffectiveField(path=path, value=value, source=source)

        configured = value not in (None, "", [], {})
        return EffectiveField(
            path=path,
            value=REDACTED if configured else UNCONFIGURED,
            source=source,
            is_secret=True,
            configured=configured,
        )

    def _is_secret(self, path: str) -> bool:
        return is_secret_path(path, self._secret_paths)
