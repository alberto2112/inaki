"""Marcas de "no se cambia en runtime" del schema y su lectura por introspección.

Cubre las tareas 1 a 3 de ``config-set-efimero``: la marca ``FIXED_AT_RUNTIME`` de
los tipos de ruta, las marcas ``fijo_en_runtime`` de los campos y
``paths_fixed_at_runtime()``, que las junta con los secretos.
"""

from __future__ import annotations

from typing import Annotated, get_args

import pytest

import inaki.channels  # noqa: F401 — registra los canales: sus campos entran al schema
from inaki.config.schema._base import (
    FIXED_AT_RUNTIME,
    ExpandedPath,
    ExpandedPathList,
    RuntimePath,
)
from inaki.config import AgentConfig, GlobalConfig
from inaki.config.introspection import schema_fields, paths_fixed_at_runtime, secret_paths
from inaki.config.schema.app import AppConfig
from inaki.config.schema.knowledge import KnowledgeConfig
from inaki.config.schema.workspace import WorkspaceConfig


class TestMarkOnPathTypes:
    def test_the_three_path_types_carry_mark_in_their_annotated(self):
        for kind in (RuntimePath, ExpandedPath, ExpandedPathList):
            assert FIXED_AT_RUNTIME in get_args(kind), kind

    def test_direct_path_field_keeps_mark_in_field_metadata(self):
        runtime = KnowledgeConfig.model_fields["db_dirname"]  # RuntimePath
        expanded = WorkspaceConfig.model_fields["path"]  # ExpandedPath

        assert FIXED_AT_RUNTIME in runtime.metadata
        assert FIXED_AT_RUNTIME in expanded.metadata

    def test_path_list_carries_mark_in_item_type(self):
        # list[RuntimePath]: pydantic no la sube a field.metadata, queda en get_args.
        ext_dirs = AppConfig.model_fields["ext_dirs"]
        item = get_args(ext_dirs.annotation)[0]

        assert ext_dirs.metadata == []
        assert FIXED_AT_RUNTIME in get_args(item)

    def test_mark_does_not_alter_path_validation(self):
        # Un tipo marcado sigue anclando contra el home y expandiendo `~`.
        assert KnowledgeConfig(db_dirname="/abs/k").db_dirname == "/abs/k"
        assert WorkspaceConfig(path="/abs/ws").path == "/abs/ws"

    def test_annotated_without_mark_does_not_carry_it(self):
        # Control negativo: la marca no se cuela en cualquier Annotated.
        assert FIXED_AT_RUNTIME not in get_args(Annotated[str, "otra-cosa"])


def _marked(model, field: str) -> bool:
    extra = model.model_fields[field].json_schema_extra or {}
    return isinstance(extra, dict) and extra.get("fijo_en_runtime") is True


class TestMarksOnFields:
    def test_agent_config_fields_marked(self):
        for field in ("id", "system_prompt", "embedding", "providers", "channels"):
            assert _marked(AgentConfig, field), field

    def test_global_config_fields_marked(self):
        for field in ("embedding", "providers", "channels", "admin"):
            assert _marked(GlobalConfig, field), field

    def test_workspace_containment_marked(self):
        assert _marked(WorkspaceConfig, "containment")

    def test_changeable_fields_do_not_carry_the_mark(self):
        # Control negativo: la marca no es global ni se aplica por bloque entero.
        assert not _marked(AgentConfig, "llm")
        assert not _marked(AgentConfig, "name")
        assert not _marked(GlobalConfig, "user")
        assert not _marked(WorkspaceConfig, "path")  # fijo por TIPO, no por campo

    def test_mark_does_not_change_required_or_default(self):
        assert AgentConfig.model_fields["id"].is_required()
        assert AgentConfig.model_fields["system_prompt"].default == ""
        assert GlobalConfig.model_fields["providers"].default == {}
        assert WorkspaceConfig().containment == "strict"

    def test_reason_for_each_mark_reaches_description(self):
        # La docstring es la ayuda de config-reference.md: la marca sin motivo no sirve.
        assert "runtime" in (GlobalConfig.model_fields["admin"].description or "").lower()
        assert "runtime" in (WorkspaceConfig.model_fields["containment"].description or "").lower()


class TestFixedPathsInRuntime:
    @pytest.fixture(scope="class")
    def fixed(self) -> frozenset[str]:
        return paths_fixed_at_runtime()

    def test_every_secret_is_fixed(self, fixed):
        secrets = secret_paths()

        # Sanidad: el conjunto de secretos no está vacío, así que el loop corre de verdad.
        assert "providers.*.api_key" in secrets
        assert secrets <= fixed

    def test_channel_secrets_too(self, fixed):
        # `channels.telegram.token` sale de un modelo registrado por el canal.
        assert "channels.telegram.token" in secret_paths()
        assert "channels.telegram.token" in fixed

    @pytest.mark.parametrize(
        "path",
        [
            "app.ext_dirs",  # list[RuntimePath]: la marca está en el tipo del ítem
            "workspace.path",  # ExpandedPath
            "memories.db_filename",  # RuntimePath
            "scheduler.db_filename",
            "knowledge.db_dirname",
            "knowledge.sources.path",  # ExpandedPath | None dentro de list[modelo]
            "embedding.model_dirname",
        ],
    )
    def test_path_type_fields_are_fixed(self, fixed, path):
        assert path in fixed

    @pytest.mark.parametrize(
        "path",
        [
            "id",
            "system_prompt",
            "workspace.containment",
            "embedding",
            "embedding.model",  # hijo de un campo marcado, sin marca propia
            "providers",
            "providers.*",
            "providers.*.base_url",
            "channels",
            "channels.*",
            "admin",
            "admin.host",
            "admin.port",
        ],
    )
    def test_marked_fields_and_their_children_are_fixed(self, fixed, path):
        assert path in fixed

    @pytest.mark.parametrize(
        "path",
        [
            "llm.model",
            "llm.temperature",
            "user.timezone",
            "memories.consolidation.enabled",
            "tools.pinned",
            "scheduler.enabled",
            "name",
            "workspace",  # el bloque entero NO es fijo: solo `path` y `containment`
        ],
    )
    def test_changeable_fields_are_not_fixed(self, fixed, path):
        # El path existe en el schema: la ausencia se debe a la regla, no a un typo.
        assert path in {c.path for c in schema_fields()}
        assert path not in fixed

    def test_ratchet_by_name_path_field_is_never_left_unfixed(self, fixed):
        # Caza el campo de ruta tipado como `str` pelado: no lleva la marca del tipo,
        # pero por su NOMBRE es una ruta y tiene que estar en la denylist.
        suspects = [
            c.path
            for c in schema_fields()
            if (leaf := c.path.rsplit(".", 1)[-1]).endswith(("_filename", "_dirname", "_dirs"))
            or leaf == "path"
        ]

        # Sanidad: hay rutas que revisar (si el filtro no matchea nada, el test no prueba nada).
        assert len(suspects) >= 8
        unfixed = [p for p in suspects if p not in fixed]
        assert unfixed == []
