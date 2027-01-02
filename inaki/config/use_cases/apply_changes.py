"""ApplyConfigChangesUseCase — editar una capa y dejar en disco SOLO lo que arranca.

Es el carril de escritura de cualquier UI de config: recibe la capa (global,
agente o sub-agente), cambios por path punteado y paths a HEREDAR (tri-estado
``INHERIT``: borra la clave para que la capa previa vuelva a mandar), aplica
con los mismos use cases de edición por capa, y **valida con un callable
inyectado** que el composition root arma con el loader del arranque. Si el
loader rechaza, restaura el snapshot de la capa y devuelve el mensaje
accionable: nunca queda escrito un YAML que el daemon no pueda cargar.

El use case no conoce el loader ni el schema (regla hexagonal): solo sabe que
``validate()`` levanta cuando la config no carga.

La política "escribir, validar, deshacer" vive UNA vez, en ``validated_write``:
la comparten este use case y los que crean o borran agentes y providers
(``manage_agents``, ``manage_providers``). Un carril de escritura sin ella es
un carril que puede dejar en disco algo que no arranca.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Hashable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from inaki.config.ports import LayerName
from inaki.config.use_cases.intent import TristateField, TristateValue
from inaki.config.use_cases.update_agent_layer import UpdateAgentLayerUseCase
from inaki.config.use_cases.update_global_layer import UpdateGlobalLayerUseCase

if TYPE_CHECKING:
    from inaki.config.ports import IConfigRepository


class InvalidConfigError(Exception):
    """La edición se deshizo porque el loader rechazó el resultado. ``str(exc)`` es el mensaje."""


@contextmanager
def validated_write(
    repo: IConfigRepository,
    validate: Callable[[], Collection[Hashable] | None],
    layer: LayerName,
    agent_id: str | None = None,
) -> Iterator[None]:
    """Snapshot de la capa → mutación → ``validate()``; si rechaza, la capa vuelve a como estaba.

    Si la capa NO existía antes (crear un agente), deshacer es borrarla: no
    queda ni el fichero recién nacido. Si existía, se reescribe el snapshot.

    ``validate()`` levanta si la config no carga y devuelve lo que el arranque ignoraría
    (``carga-tolerante``). Un aviso NUEVO también se rechaza: acá el operador está delante.
    Uno que ya estaba en disco no impide guardar otra cosa.
    """
    existed = repo.layer_exists(layer, agent_id=agent_id)
    snapshot = repo.read_layer(layer, agent_id=agent_id) if existed else None
    try:
        before: set[Hashable] | None = set(validate() or ())
    except Exception:  # noqa: BLE001 — ya estaba roto: lo que se edita puede ser el arreglo
        before = None
    yield
    try:
        after = validate() or ()
        fresh = [] if before is None else [issue for issue in after if issue not in before]
        if fresh:
            raise InvalidConfigError("\n".join(map(str, fresh)))
    except Exception as exc:
        if existed:
            repo.write_layer(layer, snapshot or {}, agent_id=agent_id)
        else:
            repo.delete_layer(layer, agent_id=agent_id)
        raise InvalidConfigError(str(exc)) from exc


@dataclass(frozen=True)
class ApplyResult:
    layer: LayerName
    agent_id: str | None
    changed: list[str]
    inherited_fields: list[str]


def _nest(changes: dict[str, Any], inherit: list[str]) -> dict[str, Any]:
    """``{"llm.model": "x"}`` + ``["llm.temperature"]`` → dict anidado con tri-estados."""
    root: dict[str, Any] = {}
    for path, value in changes.items():
        _put(root, path, value)
    for path in inherit:
        _put(root, path, TristateField(TristateValue.INHERIT))
    return root


def _put(node: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    for part in parts[:-1]:
        following = node.get(part)
        if not isinstance(following, dict):
            following = {}
            node[part] = following
        node = following
    node[parts[-1]] = value


class ApplyConfigChangesUseCase:
    def __init__(
        self, repo: IConfigRepository, validate: Callable[[], Collection[Hashable] | None]
    ) -> None:
        self._repo = repo
        self._validate = validate

    def execute(
        self,
        *,
        layer: LayerName,
        changes: dict[str, Any],
        inherit: list[str] | None = None,
        agent_id: str | None = None,
    ) -> ApplyResult:
        """Aplica y valida; ante rechazo del loader, restaura la capa y lanza ``InvalidConfigError``.

        En la capa global "heredar" significa volver al default del schema: borrar
        la clave lo consigue, así que el verbo es el mismo a propósito.

        Raises:
            ValueError: capa de agente sin ``agent_id``, o nada que aplicar.
            ConfigInvalidaError: el loader rechazó el resultado (la capa quedó como estaba).
        """
        inherit = list(inherit or [])
        if not changes and not inherit:
            raise ValueError("Nada que aplicar: ni cambios ni paths a heredar.")
        if layer is not LayerName.GLOBAL and not agent_id:
            raise ValueError(f"La capa {layer.value} requiere agent_id.")
        nested = _nest(changes, inherit)
        with validated_write(self._repo, self._validate, layer, agent_id):
            if layer is LayerName.GLOBAL:
                UpdateGlobalLayerUseCase(self._repo).execute(nested)
            else:
                assert agent_id is not None
                UpdateAgentLayerUseCase(self._repo).execute(agent_id, nested, layer=layer)

        return ApplyResult(
            layer=layer,
            agent_id=agent_id,
            changed=sorted(changes),
            inherited_fields=sorted(inherit),
        )
