"""ManageProvidersUseCase — el registry ``providers:`` desde una UI, validado y sin huérfanos.

Envuelve ``UpsertProviderUseCase`` y ``DeleteProviderUseCase`` en
``validated_write`` (capa global). Guard propio, porque el loader NO lo
vigila: no se borra un provider al que apunte ``llm.provider``,
``embedding.provider``, ``transcription.provider`` o ``memories.llm.provider``
en global NI en ninguna capa de agente. Sin él, el borrado pasa la validación
y el daemon muere al ensamblar ese agente.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Hashable
from typing import TYPE_CHECKING, Any

from inaki.config.ports import LayerName
from inaki.config.use_cases.apply_changes import validated_write
from inaki.config.use_cases.delete_provider import DeleteProviderUseCase
from inaki.config.use_cases.list_providers import ListProvidersUseCase, ProviderInfo
from inaki.config.use_cases.manage_agents import EntityInUseError
from inaki.config.use_cases.upsert_provider import UpsertProviderUseCase

if TYPE_CHECKING:
    from inaki.config.ports import IConfigRepository

# Paths (punteados) que referencian una entrada del registry por su key.
REFERENCING_PATHS = (
    "llm.provider",
    "embedding.provider",
    "transcription.provider",
    "memories.llm.provider",
)


def _read(data: dict[str, Any], path: str) -> Any:
    node: Any = data
    for seg in path.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(seg)
    return node


class ManageProvidersUseCase:
    def __init__(
        self, repo: IConfigRepository, validate: Callable[[], Collection[Hashable] | None]
    ) -> None:
        self._repo = repo
        self._validate = validate

    def list_items(self) -> list[ProviderInfo]:
        return ListProvidersUseCase(self._repo).execute()

    def save(
        self,
        key: str,
        *,
        type: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
    ) -> None:
        """Crea o edita ``providers.<key>``; ``api_key`` vacía o ``None`` no toca la existente."""
        if not key or "." in key or "/" in key:
            raise ValueError(f"Key de provider inválida: {key!r}")
        with validated_write(self._repo, self._validate, LayerName.GLOBAL):
            UpsertProviderUseCase(self._repo).execute(
                key, type=type, base_url=base_url, api_key=api_key or None
            )

    def delete(self, key: str) -> None:
        """Borra ``providers.<key>`` (credencial incluida) salvo que alguien lo referencie.

        Raises:
            EntidadEnUsoError: alguna capa lo referencia; el mensaje dice cuál y por qué path.
            ConfigInvalidaError: el loader rechazó el resultado (capa restaurada).
        """
        usages = self.references(key)
        if usages:
            detail = ", ".join(f"{layer}:{path}" for layer, path in usages)
            raise EntityInUseError(
                f"El provider '{key}' está en uso ({detail}). Cambiá esas referencias antes."
            )
        with validated_write(self._repo, self._validate, LayerName.GLOBAL):
            DeleteProviderUseCase(self._repo).execute(key)

    def references(self, key: str) -> list[tuple[str, str]]:
        """``[(capa, path)]`` de todo lo que apunta a ``key``, en global y en cada agente."""
        layers: list[tuple[str, dict[str, Any]]] = [
            ("global", self._repo.read_layer(LayerName.GLOBAL))
        ]
        layers += [
            (a, self._repo.read_layer(LayerName.AGENT, agent_id=a))
            for a in self._repo.list_agents()
        ]
        layers += [
            (s, self._repo.read_layer(LayerName.SUB_AGENT, agent_id=s))
            for s in self._repo.list_sub_agents()
        ]
        return [
            (name, path)
            for name, data in layers
            for path in REFERENCING_PATHS
            if _read(data, path) == key
        ]
