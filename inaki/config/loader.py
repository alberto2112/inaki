"""Carga y merge de configuración de Inaki.

Lee las 2 capas (``config/global.yaml`` → la carpeta ``agents/{main,sub}/<id>/``), mergea,
valida contra el schema (``config_schema``) y expone ``load_global_config`` /
``load_agent_config`` / ``AgentRegistry`` + el bootstrap del directorio del
usuario. Importá desde ``inaki.config``.

Las credenciales viven en esas mismas capas (los ficheros se protegen con
permisos ``600``). Los ``*.secrets.yaml`` fueron erradicados (nota
``secrets-layer-eradication`` de ``docs/migraciones.md``).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Mapping, get_args

import yaml
from pydantic import BaseModel

from inaki.config.channels import registered_channels
from inaki.config.home import set_data_dir
from inaki.config.merge import deep_merge, resolver_inherit
from inaki.config.schema import (
    BackupConfig,
    AdminConfig,
    AgentConfig,
    AgentDelegationConfig,
    AgentPhotosConfig,
    AppConfig,
    ChannelsGlobalConfig,
    ChatHistoryConfig,
    DedupConfig,
    DelegationConfig,
    EmbeddingConfig,
    FacesConfig,
    GlobalConfig,
    IdentityConfig,
    KnowledgeConfig,
    KnowledgeSourceConfig,
    LLMConfig,
    MemoriesConfig,
    PhotosConfig,
    ProviderConfig,
    SceneConfig,
    SchedulerConfig,
    SemanticRoutingConfig,
    SkillsConfig,
    ToolsConfig,
    TranscriptionConfig,
    UserConfig,
    WorkspaceConfig,
)
from inaki.config.tolerance import (
    ConfigIssues,
    UnsafeDefaultError,
    repair_agent,
    repair_global,
    repair_merged_agent,
)

if TYPE_CHECKING:
    from inaki.shared.errors import ConfigError

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Utilidades de merge
# ---------------------------------------------------------------------------


# El merge y la herencia los define UN solo motor (``inaki/config/merge``).
# Estos alias preservan los nombres históricos que importan los tests.
_deep_merge = deep_merge
resolve_inherit = resolver_inherit


SUBAGENT_DEFAULTS: dict = {
    "llm": {"inherit": True},
    "memories": {
        "consolidation": {"enabled": False},
        "reconciliation": {"enabled": False},
        "capture": {"enabled": False},
    },
    "channels": {},
}
"""
Defaults de rol para sub-agentes (one-shot, sin canales propios).

- `llm.inherit: True` — único bloque heredado por default; se resuelve contra el padre
  (registry build time: contra `global_raw`; flujo delegate: contra el caller, vía T4).
- `memories.consolidation/reconciliation/capture.enabled = False` — los sub-agentes no corren jobs
  que persistan/muten memoria por su cuenta, ni capturan recuerdos en vivo (`memory create`):
  el sub-agente extractor, sin `tools.allowed`, ve todas sus tools y no debe tener un `create`
  a mano cuando se le pide JSON (guardaría bajo su propio `agent_id`).
- `channels = {}` — sin canales propios (solo invocables por delegación).

Resto de bloques: SIN `inherit` — el YAML del sub-agente opta in por bloque con `inherit: true`.
"""


def _load_yaml_safe(path: Path) -> dict:
    """Carga un YAML. Retorna dict vacío si el archivo no existe."""
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return data


# ---------------------------------------------------------------------------
# El agente como carpeta: agents/{main,sub}/<id>/{SOUL.md, config.yaml, ext/}
# ---------------------------------------------------------------------------

MAIN_DIRNAME = "main"
"""Subdirectorio de ``agents_dir`` con los agentes principales."""
SUB_DIRNAME = "sub"
"""Subdirectorio de ``agents_dir`` con los sub-agentes (solo delegación)."""
SOUL_FILENAME = "SOUL.md"
"""Obligatorio: el cuerpo es el ``system_prompt``; el frontmatter, ``name``/``description``."""
CONFIG_FILENAME = "config.yaml"
"""Opcional: el resto del delta del agente sobre ``global.yaml``."""
EXT_DIRNAME = "ext"
"""Opcional, solo en ``main/``: extensiones privadas del agente."""

FRONTMATTER_FIELDS = ("name", "description")
"""Lo único que admite el frontmatter de ``SOUL.md``."""
_FIELDS_OUTSIDE_CONFIG = ("id", "name", "description", "system_prompt")
"""Lo que NO va en ``config.yaml``: identidad y prompt tienen UNA sola fuente."""


def list_agent_dirs(directory: Path) -> list[Path]:
    """Carpetas de agente bajo ``main/`` o ``sub/``, ordenadas; ignora las ocultas."""
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.iterdir() if p.is_dir() and not p.name.startswith("."))


def read_soul(path: Path) -> tuple[dict, str]:
    """Separa el frontmatter YAML (entre ``---``) del cuerpo de un ``SOUL.md``.

    Sin frontmatter, todo el texto es el cuerpo. El cuerpo se devuelve sin
    espacios en los bordes: las líneas en blanco alrededor del ``---`` son
    formato del fichero, no parte del prompt.
    """
    from inaki.shared.errors import ConfigError

    # utf-8-sig: un BOM al principio (editores de Windows) escondería el `---`.
    text = path.read_text(encoding="utf-8-sig")
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return {}, text.strip()
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            try:
                meta = yaml.safe_load("".join(lines[1:i])) or {}
            except yaml.YAMLError as exc:
                raise ConfigError(f"Frontmatter inválido en {path}: {exc}") from exc
            if not isinstance(meta, dict):
                raise ConfigError(
                    f"Frontmatter inválido en {path}: tiene que ser un mapa "
                    f"(`name: ...`, `description: ...`)."
                )
            return meta, "".join(lines[i + 1 :]).strip()
    raise ConfigError(
        f"Frontmatter sin cierre en {path}: abre con `---` en la primera línea y "
        f"falta el `---` que lo cierra."
    )


def read_agent_delta(directory: Path, *, is_sub: bool, issues: ConfigIssues | None = None) -> dict:
    """Arma el delta crudo de un agente desde su carpeta (antes, su ``{id}.yaml``).

    ``id`` es el nombre de la carpeta; ``name`` (por defecto, el ``id``) y
    ``description`` salen del frontmatter de ``SOUL.md`` y ``system_prompt`` de
    su cuerpo; lo demás, de ``config.yaml``. Cada dato tiene UNA fuente: si
    ``config.yaml`` declara identidad o prompt, o el frontmatter otra cosa, es
    error (ver ``config-falla-ruidoso``) en vez de elegir uno en silencio.

    En un sub-agente la ``description`` es obligatoria (es lo que el LLM lee para
    elegir a quién delegar) y un ``ext/`` propio es error: los sub-agentes corren
    con las tools de quien delega y ese ``ext/`` nunca se cargaría.

    Con ``issues``, lo que está en el fichero equivocado se ignora y queda anotado; que
    falte ``SOUL.md`` o no se pueda leer un fichero sigue siendo error.
    """
    from inaki.shared.errors import ConfigError

    agent_id = directory.name
    soul = directory / SOUL_FILENAME
    if not soul.is_file():
        raise ConfigError(
            f"Falta {soul}: es obligatorio en la carpeta de un agente (lleva el prompt de "
            f"sistema y, en el frontmatter, `name` y `description`)."
        )
    meta, body = read_soul(soul)
    extras = sorted(str(k) for k in meta if k not in FRONTMATTER_FIELDS)
    if extras and issues is not None:
        for key in extras:
            issues.add(
                str(soul),
                key,
                f"el frontmatter solo lleva `name` y `description`; lo demás va en "
                f"{CONFIG_FILENAME}. Se ignora.",
            )
    elif extras:
        raise ConfigError(
            f"Claves no admitidas en el frontmatter de {soul}: {', '.join(extras)}. "
            f"El frontmatter solo lleva `name` y `description`; "
            f"el resto de la config va en {directory / CONFIG_FILENAME}."
        )

    config_yaml = directory / CONFIG_FILENAME
    try:
        config_raw = _load_yaml_safe(config_yaml)
    except yaml.YAMLError as exc:
        raise ConfigError(f"YAML inválido en {config_yaml}: {exc}") from exc
    if not isinstance(config_raw, dict):
        raise ConfigError(f"{config_yaml} tiene que ser un mapa de claves.")
    misplaced = [k for k in _FIELDS_OUTSIDE_CONFIG if k in config_raw]
    if misplaced and issues is not None:
        for key in misplaced:
            issues.add(
                str(config_yaml),
                key,
                f"va en {SOUL_FILENAME} (el id es el nombre de la carpeta). Se ignora.",
            )
        config_raw = {k: v for k, v in config_raw.items() if k not in misplaced}
    elif misplaced:
        raise ConfigError(
            f"{config_yaml} declara {', '.join(misplaced)}: el id es el nombre de la "
            f"carpeta, `name` y `description` van en el frontmatter de {soul} y el prompt "
            f"es su cuerpo."
        )

    description = meta.get("description")
    if is_sub and not str(description or "").strip():
        raise ConfigError(
            f"Al sub-agente '{agent_id}' le falta `description` en el frontmatter de {soul}: "
            f"es obligatoria en un sub-agente (es lo que lee el modelo para decidir a quién "
            f"delegar)."
        )
    if is_sub and (directory / EXT_DIRNAME).exists() and issues is not None:
        issues.add(
            str(directory / EXT_DIRNAME),
            "",
            "un sub-agente no tiene extensiones propias (corre con las tools del agente que "
            "delega). Se ignora.",
        )
    elif is_sub and (directory / EXT_DIRNAME).exists():
        raise ConfigError(
            f"{directory / EXT_DIRNAME}: un sub-agente no tiene extensiones propias (corre con "
            f"las tools del agente que delega). Movelas a la carpeta ext/ de ese agente o a "
            f"las compartidas (`app.ext_dirs`)."
        )

    delta: dict = {
        "id": agent_id,
        "name": meta.get("name") or agent_id,
        "description": "" if description is None else description,
        "system_prompt": body,
    }
    delta.update(config_raw)
    return delta


def _check_unique_ids(main_agents: list[Path], subs: list[Path]) -> None:
    """Aborta si un id existe a la vez en ``main/`` y en ``sub/``.

    El registry y la delegación resuelven agentes por id: con dos carpetas del
    mismo nombre, una pisaría a la otra sin aviso.
    """
    from inaki.shared.errors import ConfigError

    by_id = {p.name: p for p in main_agents}
    duplicates = [(by_id[s.name], s) for s in subs if s.name in by_id]
    if not duplicates:
        return
    lines = "\n".join(f"  {a}\n  {b}" for a, b in duplicates)
    raise ConfigError(
        "Hay agentes y sub-agentes con el mismo id (el id tiene que ser único):\n"
        f"{lines}\nRenombrá una de las dos carpetas."
    )


# ---------------------------------------------------------------------------
# Bootstrap del directorio del usuario (~/.inaki)
# ---------------------------------------------------------------------------

_GLOBAL_YAML_HEADER = """\
# =============================================================================
# Inaki — Configuración global
# =============================================================================
#
# Este archivo fue generado automáticamente en el primer arranque con los
# valores por defecto del sistema. Podés editarlo a mano.
#
# Referencia completa de todos los parámetros disponibles:
#   config/global.example.yaml (en el repo) — autogenerado desde el schema
#   docs/config-reference.md   (ídem)
#   inaki config show --origin  — la config EFECTIVA de esta instancia
#
# Layout:
#   ~/.inaki/config/global.yaml  ← este archivo (config base + credenciales)
#   ~/.inaki/agents/main/<id>/   ← cada agente: SOUL.md (prompt, name, description)
#                                  + config.yaml opcional (+ sus credenciales)
#   ~/.inaki/agents/sub/<id>/    ← cada sub-agente, mismo formato
#
# Las credenciales van en el bloque top-level `providers:` y se referencian
# desde cada feature (`llm`, `embedding`, `transcription`, `memories.llm`) por
# el campo `provider: <key>`. Esto evita duplicar api_key cuando varias
# features comparten vendor. Ejemplo:
#
#   providers:
#     openrouter:
#       api_key: "sk-or-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
#     groq:
#       api_key: "gsk_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
#       base_url: "https://api.groq.com/openai/v1"
#
# Este archivo contiene credenciales: se crea con permisos 600 y NUNCA debe
# commitearse a un repositorio.
# =============================================================================

"""


_DELEGATION_SECTION_COMMENT = """\

# -----------------------------------------------------------------------------
# [delegation] — Delegación agente-a-agente (defaults globales)
# -----------------------------------------------------------------------------
#
# Valores POR DEFECTO de una llamada delegada (presupuestos y directorio de trabajo).
# Cada agents/main/<id>/config.yaml los pisa en su bloque `delegation` (manda el del
# agente que delega).
# `delegation.enabled: true` y `allowed_targets: [...]` van solo per-agente:
# habilitan la delegación en ese agente y acá no se aceptan.
#
# Nota: NO existe campo `max_depth` — la prevención de recursión es estructural
# (el tool `delegate` se filtra automáticamente de los schemas del sub-agente).
#
# delegation:
#   max_iterations_per_sub: 10   # máx. iteraciones del tool-loop por llamada delegada
#   timeout_seconds: 300         # presupuesto de reloj por llamada delegada (asyncio.wait_for)
"""


def _dump_defaults(model: type[BaseModel]) -> dict:
    """Defaults de ``model`` para el YAML inicial, con las rutas SIN resolver.

    ``model_dump()`` devuelve los campos de ruta ya anclados (absolutos): escritos así,
    el ``global.yaml`` dejaría de reanclarse con ``--home`` y ``app.data_dir`` no
    movería ninguna base. Un campo de ruta (``RuntimePath``/``DataPath``/``ExpandedPath``)
    se escribe con su default literal (``"data"``, ``"history.db"``).
    """
    from pydantic_core import PydanticUndefined

    from inaki.config.introspection import _contains_marker
    from inaki.config.schema._base import FIXED_AT_RUNTIME

    dumped = model().model_dump()
    for name, field in model.model_fields.items():
        annotation = field.annotation
        if FIXED_AT_RUNTIME in field.metadata or _contains_marker(annotation, FIXED_AT_RUNTIME):
            if field.default is not PydanticUndefined:
                dumped[name] = field.default
        elif isinstance(annotation, type) and issubclass(annotation, BaseModel):
            submodel: type[BaseModel] = annotation
            if isinstance(dumped.get(name), dict) and field.default_factory is annotation:
                dumped[name] = _dump_defaults(submodel)
    return dumped


def _render_default_global_yaml() -> str:
    """Serializa los defaults de las clases Pydantic como YAML con header."""
    defaults = {
        "app": _dump_defaults(AppConfig),
        "llm": _dump_defaults(LLMConfig),
        "embedding": _dump_defaults(EmbeddingConfig),
        "memories": _dump_defaults(MemoriesConfig),
        "chat_history": _dump_defaults(ChatHistoryConfig),
        "channels": _dump_defaults(ChannelsGlobalConfig),
        "skills": _dump_defaults(SkillsConfig),
        "tools": _dump_defaults(ToolsConfig),
        "scheduler": _dump_defaults(SchedulerConfig),
        "identity": _dump_defaults(IdentityConfig),
        "backup": _dump_defaults(BackupConfig),
        "workspace": _dump_defaults(WorkspaceConfig),
        "transcription": _dump_defaults(TranscriptionConfig),
        "user": _dump_defaults(UserConfig),
    }
    body = yaml.safe_dump(defaults, sort_keys=False, default_flow_style=False)
    return _GLOBAL_YAML_HEADER + body + _DELEGATION_SECTION_COMMENT


def ensure_user_config(config_dir: Path, agents_dir: Path) -> None:
    """
    Bootstrap idempotente del layout ~/.inaki/.

    Crea `config_dir`, `agents_dir/{main,sub}` y `global.yaml` si no existen (el archivo
    con permisos 600: contiene credenciales). No toca archivos ya presentes.
    """
    try:
        config_dir.mkdir(parents=True, exist_ok=True)
        (agents_dir / MAIN_DIRNAME).mkdir(parents=True, exist_ok=True)
        (agents_dir / SUB_DIRNAME).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.error("No se pudo crear el directorio de configuración: %s", exc)
        raise

    global_yaml = config_dir / "global.yaml"
    if not global_yaml.exists():
        try:
            global_yaml.write_text(_render_default_global_yaml(), encoding="utf-8")
            global_yaml.chmod(0o600)
        except OSError as exc:
            logger.error("No se pudo escribir %s: %s", global_yaml, exc)
            raise
        logger.info("Config creada: %s", global_yaml)


def _block_model(model: type[BaseModel], root: str) -> type[BaseModel] | None:
    """El modelo Pydantic del bloque ``raiz`` (desenvolviendo ``X | None``), o ``None``."""
    field = model.model_fields.get(root)
    if field is None:
        return None
    candidates = get_args(field.annotation) or (field.annotation,)
    for kind in candidates:
        if isinstance(kind, type) and issubclass(kind, BaseModel):
            return kind
    return None


def global_only_fields(root: str) -> frozenset[str]:
    """Campos del bloque ``raiz`` que existen en ``GlobalConfig`` y NO en su vista del agente.

    Un bloque que el agente declara con un modelo propio más chico que el global
    (``photos`` → ``AgentPhotosConfig``, solo ``scene``) es MIXTO: lo que falta en la
    vista del agente es del tier harness-global. Se deriva del schema, no de una
    lista, así que un campo nuevo queda clasificado solo. Vacío para los bloques en
    que el agente cubre todo el global (``llm``, ``delegation``) o que no son modelos.
    """
    from_agent = _block_model(AgentConfig, root)
    from_global = _block_model(GlobalConfig, root)
    if from_agent is None or from_global is None:
        return frozenset()
    return frozenset(from_global.model_fields) - frozenset(from_agent.model_fields)


def is_global_only_path(path: str) -> bool:
    """``True`` si ``path`` solo se escribe en ``global.yaml``: ningún agente lo puede pisar.

    Misma derivación del schema que usan los chequeos de abajo para rechazar esas
    claves en una capa de agente; una UI la consulta para no ofrecer editarlas ahí.
    """
    root, _, rest = path.partition(".")
    if root in GlobalConfig.model_fields and root not in AgentConfig.model_fields:
        return True
    return rest.partition(".")[0] in global_only_fields(root)


def _check_global_only_fields(raw: dict, context: str) -> None:
    """Rechaza, en una capa de agente, los campos del arnés de un bloque mixto.

    Va sobre la capa CRUDA (el fichero del agente o su override de runtime): tras el
    merge, el agente hereda esos campos del global y ya no se distingue lo declarado
    de lo heredado. Sin este chequeo, ``assemble_agent_config`` los filtraría en
    silencio y el operador creería que su ``photos.faces`` aplica.
    """
    from inaki.shared.errors import ConfigError

    details = []
    for root in sorted(k for k in raw if isinstance(k, str)):
        block = raw[root]
        global_only = global_only_fields(root)
        if not global_only or not isinstance(block, dict):
            continue
        declared = sorted(k for k in block if k in global_only)
        if not declared:
            continue
        view = _block_model(AgentConfig, root)
        overridable = sorted(view.model_fields) if view else []
        details.append(
            f"{', '.join(f'{root}.{k}' for k in declared)} es config de nivel GLOBAL "
            f"(harness): va en config/global.yaml, acá no tiene efecto. Por agente solo "
            f"se pisa {', '.join(f'{root}.{k}' for k in overridable)}"
        )
    if details:
        raise ConfigError(f"{context}: {'; '.join(details)}.")


def _check_top_level(
    raw: dict, model: type[AgentConfig] | type[GlobalConfig], context: str
) -> None:
    """Rechaza claves top-level que el schema no declara.

    El ``extra="forbid"`` de los modelos nunca ve este nivel: el loader arma
    ``GlobalConfig``/``AgentConfig`` sección por sección con ``merged.get(...)``,
    así que una sección con typo (``schedulr:``) o un bloque entero en el nivel
    equivocado se ignoraban en silencio — el mismo fallo que la Fase 4 cerró
    para los niveles anidados.

    Para un agente, además, distingue el caso "bloque de nivel global": un
    ``scheduler:`` en el ``config.yaml`` de un agente no es un typo, es config del tier
    harness-global escrita donde ningún override es posible (ver "Tiers de
    recursos" en CLAUDE.md) — y el operador que la escribió cree que aplica.
    """
    from difflib import get_close_matches

    from inaki.shared.errors import ConfigError

    known = set(model.model_fields)
    unknown = [k for k in raw if isinstance(k, str) and k not in known]
    if not unknown:
        return

    global_items = set(GlobalConfig.model_fields) - known
    details = []
    for key in sorted(unknown):
        if key in global_items:
            details.append(
                f"'{key}' es config de nivel GLOBAL (harness): va en config/global.yaml, "
                f"acá no tiene efecto"
            )
            continue
        similar = get_close_matches(key, known, n=1, cutoff=0.6)
        if similar:
            details.append(f"'{key}' no existe ¿Quisiste decir '{similar[0]}'?")
            continue
        # Segunda pasada contra los campos del tier GLOBAL. La rama de arriba
        # exige match EXACTO, y `conocidas` son los campos del agente: un typo
        # sobre un bloque global (`schedulr:` en el config.yaml de un agente) no matcheaba
        # en ninguna de las dos y salía como "no existe" a secas — sin la
        # corrección Y sin el aviso de que, bien escrito, tampoco iría acá.
        similar_global = get_close_matches(key, sorted(global_items), n=1, cutoff=0.6)
        if similar_global:
            details.append(
                f"'{key}' no existe ¿Quisiste decir '{similar_global[0]}'? "
                f"— que además es config de nivel GLOBAL (harness): va en "
                f"config/global.yaml, acá no tiene efecto"
            )
            continue
        details.append(f"'{key}' no existe")
    raise ConfigError(f"{context}: {'; '.join(details)}.")


def _parse_providers(merged: dict) -> dict[str, ProviderConfig]:
    """Construye el dict ``{key: ProviderConfig}`` desde el merged raw."""
    providers_raw = merged.get("providers") or {}
    if not isinstance(providers_raw, dict):
        from inaki.shared.errors import ConfigError

        raise ConfigError("El bloque 'providers:' debe ser un diccionario de entradas por vendor.")
    return {key: ProviderConfig(**(entry or {})) for key, entry in providers_raw.items()}


def _apply_runtime(
    base: dict, runtime: dict | None, model: type[AgentConfig] | type[GlobalConfig]
) -> dict:
    """Apila la capa de overrides de runtime sobre ``base`` (la última, la que gana).

    Misma validación que un YAML: las claves top-level se chequean contra el
    schema de ``modelo`` y el resto lo valida el modelo al construirse. Mismo
    motor de merge que las capas de disco (``deep_merge``): no hay un segundo.
    Sin ``runtime`` (``None`` o vacío) devuelve ``base`` sin tocar.
    """
    if not runtime:
        return base
    from inaki.shared.errors import ConfigError

    _check_top_level(runtime, model, "override de runtime")
    if model is AgentConfig:
        _check_global_only_fields(runtime, "override de runtime")
    try:
        return _deep_merge(base, runtime)
    except ConfigError as exc:
        raise ConfigError(f"{exc} (al aplicar los overrides de runtime)") from exc


# ---------------------------------------------------------------------------
# Carga de configuración
# ---------------------------------------------------------------------------


def global_only_by_block() -> dict[str, frozenset[str]]:
    return {name: global_only_fields(name) for name in AgentConfig.model_fields}


def load_global_config(
    config_dir: Path, runtime: dict | None = None, *, issues: ConfigIssues | None = None
) -> tuple[GlobalConfig, dict]:
    """
    Carga global.yaml (capa base, credenciales incluidas).
    Retorna (GlobalConfig, raw_dict) — el dict raw se usa para merge con agentes.

    ``runtime`` es la capa de overrides en memoria (``config set``): se apila DESPUÉS
    del YAML y antes de validar, así que el ``raw_dict`` devuelto —la base de los
    agentes— ya la incluye. Ver ``inaki/config/runtime_overrides.py``.

    Con ``issues`` la carga es TOLERANTE: lo que no valida del YAML se ignora y queda
    anotado ahí (ver ``inaki/config/tolerance.py``), y el dict devuelto viene sin eso. Sin
    ``issues`` cualquier error aborta. Los overrides de ``runtime`` son siempre estrictos.
    """
    from inaki.shared.errors import ConfigError

    raw = _load_yaml_safe(config_dir / "global.yaml")
    if not isinstance(raw, dict):
        raise ConfigError("config/global.yaml tiene que ser un mapa de claves.")
    if issues is not None:
        raw = repair_global(raw, "config/global.yaml", issues)
    merged = _apply_runtime(raw, runtime, GlobalConfig)

    _check_top_level(merged, GlobalConfig, "config/global.yaml")
    providers = _parse_providers(merged)

    app = AppConfig(**merged.get("app", {}))
    # ANTES de validar cualquier bloque con un ``db_filename``: ``DataPath`` ancla
    # contra este directorio en tiempo de validación.
    set_data_dir(app.data_dir)
    llm = LLMConfig(**merged.get("llm", {}))
    embedding = EmbeddingConfig(**merged.get("embedding", {}))
    memories = MemoriesConfig(**merged.get("memories", {}))
    chat_history = ChatHistoryConfig(**merged.get("chat_history", {}))

    skills = SkillsConfig(**merged.get("skills", {}))
    tools = ToolsConfig(**merged.get("tools", {}))
    semantic_routing = SemanticRoutingConfig(**merged.get("semantic_routing", {}))
    scheduler = SchedulerConfig(**merged.get("scheduler", {}))
    identity = IdentityConfig(**merged.get("identity", {}))
    backup_raw = merged.get("backup")
    if backup_raw is not None and not isinstance(backup_raw, dict):
        raise ConfigError(
            "config/global.yaml: 'backup' es un bloque (por ejemplo `backup:` con "
            "`retention_days: 0` debajo para no borrar copias)."
        )
    backup = BackupConfig(**(backup_raw or {}))
    workspace = WorkspaceConfig(**merged.get("workspace", {}))
    delegation = DelegationConfig(**merged.get("delegation", {}))
    admin = AdminConfig(**merged.get("admin", {}))
    user = UserConfig(**merged.get("user", {}))
    # Solo los flags escalares: el bloque `channels` del global es dual en la
    # práctica (flags transversales + defaults de adapters que los agentes
    # heredan por el merge). Los sub-dicts son adapters y NO validan acá — el
    # espejo exacto de `_filter_channel_adapters`, que en el lado del agente
    # descarta los escalares. Sin este filtro pasaban dos cosas: el bloque
    # entero se ignoraba (thinking_indicator: true no hacía NADA, knob muerto
    # desde siempre) o, validado ingenuo, un `channels.telegram` global
    # legítimo abortaría el arranque.
    channels_global = ChannelsGlobalConfig(
        **{k: v for k, v in (merged.get("channels") or {}).items() if not isinstance(v, dict)}
    )
    transcription = (
        TranscriptionConfig(**merged["transcription"])
        if merged.get("transcription") is not None
        else None
    )

    # Copias antes de cada `pop`: `merged` es el `global_raw` que se devuelve, la BASE
    # del merge de cada agente. Mutarlo le borraba al agente lo que hereda del global
    # (con `photos.scene` per-agente, el agente perdía la escena del global entera).
    knowledge_raw = merged.get("knowledge")
    if knowledge_raw is not None:
        knowledge_raw = dict(knowledge_raw)
        sources_raw = knowledge_raw.pop("sources", []) or []
        sources = [KnowledgeSourceConfig(**s) for s in sources_raw]
        knowledge = KnowledgeConfig(**knowledge_raw, sources=sources)
    else:
        knowledge = KnowledgeConfig()

    photos_raw = merged.get("photos")
    if photos_raw is not None:
        photos_raw = dict(photos_raw)
        faces_raw = photos_raw.pop("faces", {}) or {}
        scene_raw = photos_raw.pop("scene", {}) or {}
        dedup_raw = photos_raw.pop("dedup", {}) or {}
        photos = PhotosConfig(
            **photos_raw,
            faces=FacesConfig(**faces_raw),
            scene=SceneConfig(**scene_raw),
            dedup=DedupConfig(**dedup_raw),
        )
    else:
        photos = None

    # `listeners` va entero al validador del schema (valida cada bloque contra el
    # `global_model` que registró su canal). No pasa por `_filter_channel_adapters`
    # ni llega a los agentes: `assemble_agent_config` no lo lee.
    try:
        global_cfg = GlobalConfig(
            listeners={} if merged.get("listeners") is None else merged["listeners"],
            channels=channels_global,
            app=app,
            llm=llm,
            embedding=embedding,
            memories=memories,
            chat_history=chat_history,
            skills=skills,
            tools=tools,
            semantic_routing=semantic_routing,
            scheduler=scheduler,
            identity=identity,
            backup=backup,
            workspace=workspace,
            delegation=delegation,
            admin=admin,
            user=user,
            transcription=transcription,
            knowledge=knowledge,
            photos=photos,
            providers=providers,
        )
    except ValueError as exc:
        raise ConfigError(f"config/global.yaml: {exc}") from exc
    return global_cfg, merged


def _check_delegation_budgets_in_sub(raw: dict, agent_id: str, path: Path) -> None:
    """Rechaza campos de ``delegation`` declarados en el YAML CRUDO de un sub-agente.

    Los presupuestos (``max_iterations_per_sub``, ``timeout_seconds``) los fija el
    agente que DELEGA: el sub-agente nunca delega, así que en su fichero no tendrían
    efecto, y el operador que los escribió cree que aplican. Aborta en vez de ignorarlos (ver ``config-falla-ruidoso``). Itera
    ``DelegationConfig.model_fields``, así que un campo nuevo de ese bloque queda
    cubierto solo. Va sobre el fichero crudo porque tras el merge el sub HEREDA los
    defaults del global y ya no se distingue lo declarado de lo heredado.
    """
    from inaki.shared.errors import ConfigError

    block = raw.get("delegation")
    if not isinstance(block, dict):
        return
    declared = sorted(k for k in DelegationConfig.model_fields if k in block)
    if not declared:
        return
    raise ConfigError(
        f"Config inválida para el sub-agente '{agent_id}' ({path}): "
        f"{', '.join(f'delegation.{k}' for k in declared)} no tiene efecto en un "
        f"sub-agente — el presupuesto de una delegación lo fija el agente que delega. "
        f"Va en agents/main/{{caller}}/config.yaml (o como default en config/global.yaml)."
    )


def _filter_channel_adapters(raw: dict) -> dict:
    """Filtra el campo ``channels`` heredado del global para excluir flags transversales.

    ``GlobalConfig.channels`` (``ChannelsGlobalConfig``) y ``AgentConfig.channels``
    (dict de adapters) comparten clave de YAML pero significan cosas distintas. El
    deep-merge propaga los flags globales al merged del agente; este filtro deja
    solo los valores que son dicts (los adapters como ``telegram`` o ``cli``) y
    descarta scalars.

    Sigue siendo necesario, y ahora es CRÍTICO: desde que ``AgentConfig`` valida
    cada bloque contra ``CHANNEL_SCHEMAS``, un flag global colado acá (p. ej.
    ``thinking_indicator``) ya no sería ruido inerte — abortaría el arranque como
    "canal desconocido". La colisión de nombre entre los dos bloques se salda en
    la Fase 7 del refactor de config; hasta entonces, este filtro la contiene.
    """
    return {k: v for k, v in raw.items() if isinstance(v, dict)}


def _agent_view(merged: dict, root: str) -> dict:
    """El bloque ``raiz`` mergeado, sin los campos del arnés que el agente heredó del global.

    Quita SOLO ``campos_solo_globales(raiz)``: un typo sigue llegando al modelo, que
    tiene ``extra="forbid"`` y lo rechaza. Filtrar por "lo que el modelo conoce"
    tragaría el typo en silencio. Que el agente no los DECLARE lo garantiza
    ``_check_global_only_fields`` antes del merge.
    """
    block = merged.get(root) or {}
    global_only = global_only_fields(root)
    return {k: v for k, v in block.items() if k not in global_only}


def assemble_agent_config(merged: dict) -> AgentConfig:
    """Ensambla un ``AgentConfig`` desde un dict YA mergeado y resuelto.

    Asume que ``merged`` pasó por los merges de capas (``load_agent_config``) o por
    el builder efímero del flujo delegate (``inaki.agents.wiring.build_ephemeral_child``)
    y por la resolución de ``inherit``. Es el ÚNICO punto donde el mapeo
    dict → ``AgentConfig`` vive: lo comparten ambos callers.

    Lanza ``KeyError`` si falta un campo requerido (``id``/``name``/``description``)
    o ``ValueError`` si un sub-modelo es inválido. El caller decide la política:
    ``load_agent_config`` lo envuelve en ``ConfigError`` nombrando el fichero; el
    builder efímero propaga tal cual.
    """
    providers = _parse_providers(merged)
    transcription_raw = merged.get("transcription")
    transcription = (
        TranscriptionConfig(**transcription_raw) if transcription_raw is not None else None
    )
    return AgentConfig(
        id=merged["id"],
        name=merged["name"],
        description=merged["description"],
        system_prompt=merged.get("system_prompt", ""),
        llm=LLMConfig(**merged.get("llm", {})),
        embedding=EmbeddingConfig(**merged.get("embedding", {})),
        memories=MemoriesConfig(**merged.get("memories", {})),
        chat_history=ChatHistoryConfig(**merged.get("chat_history", {})),
        skills=SkillsConfig(**merged.get("skills", {})),
        tools=ToolsConfig(**merged.get("tools", {})),
        semantic_routing=SemanticRoutingConfig(**merged.get("semantic_routing", {})),
        workspace=WorkspaceConfig(**merged.get("workspace", {})),
        delegation=AgentDelegationConfig(**merged.get("delegation", {})),
        transcription=transcription,
        photos=(
            AgentPhotosConfig(**_agent_view(merged, "photos"))
            if merged.get("photos") is not None
            else None
        ),
        channels=_filter_channel_adapters(merged.get("channels", {})),
        providers=providers,
    )


def load_agent_config(
    agent_id: str,
    agents_dir: Path,
    global_raw: dict,
    extra_base: dict | None = None,
    runtime: dict | None = None,
    *,
    is_sub: bool = False,
    issues: ConfigIssues | None = None,
) -> AgentConfig | None:
    """
    Carga y mergea la config de un agente:
      global_raw → extra_base → agents/{main,sub}/{id}/ → runtime

    ``agents_dir`` es la raíz de agentes; ``is_sub`` elige entre ``main/`` y
    ``sub/``. El delta del agente lo arma ``read_agent_delta`` desde su
    carpeta (``SOUL.md`` + ``config.yaml``).

    ``extra_base`` son los defaults de rol (ej. sub-agentes, ver ``SUBAGENT_DEFAULTS``):
    pisan a ``global_raw`` pero el YAML explícito del agente sigue pisando por encima.

    ``runtime`` es la capa de overrides en memoria de ESTE agente (``config set``):
    gana sobre todo lo demás. La capa runtime-global ya viene dentro de ``global_raw``.

    Retorna ``None`` solo si la carpeta NO EXISTE (caso legítimo: el caller
    pregunta por un agente que no está). Una config presente pero inválida
    levanta ``ConfigError``: ver el comentario en el except.

    Con ``issues``, lo que no valida del YAML se ignora y queda anotado (el gemelo de
    ``load_global_config``); ``ConfigError`` queda para lo que no tiene arreglo.
    """
    directory = agents_dir / (SUB_DIRNAME if is_sub else MAIN_DIRNAME) / agent_id

    if not directory.is_dir():
        logger.warning("Config del agente '%s' no encontrada: %s", agent_id, directory)
        return None

    agent_raw = read_agent_delta(directory, is_sub=is_sub, issues=issues)
    # Avisos de cada canal sobre el YAML CRUDO, ANTES del chequeo de top-level: si
    # este aborta, el operador necesita leer también cuál es el path válido.
    for channel in registered_channels().values():
        if channel.validate_raw is not None:
            channel.validate_raw(agent_id, agent_raw)
    if issues is not None:
        agent_raw = repair_agent(
            agent_raw,
            str(directory),
            issues,
            base=global_raw,
            global_only=global_only_by_block(),
            is_sub=is_sub,
        )
    if is_sub:
        # Acá contra el global; al delegar, `build_ephemeral_child` lo resuelve contra el caller.
        agent_raw = resolver_inherit(agent_raw, global_raw)
    # Sobre el fichero CRUDO del agente, antes del merge: tras mergear ya no se
    # puede distinguir lo que el agente declaró de lo que heredó del global.
    _check_top_level(agent_raw, AgentConfig, str(directory))
    _check_global_only_fields(agent_raw, str(directory))

    # El agente resuelve sus ``db_filename`` contra el ``data_dir`` del global que
    # recibe, no contra el de la última config cargada en el proceso.
    set_data_dir(AppConfig(**(global_raw.get("app") or {})).data_dir)

    if extra_base is not None:
        global_raw = _deep_merge(global_raw, extra_base)

    # Merge: global como base, agente como override
    merged = _deep_merge(global_raw, agent_raw)
    if issues is not None:
        merged = repair_merged_agent(
            merged, str(directory), issues, global_only=global_only_by_block()
        )
    merged = _apply_runtime(merged, runtime, AgentConfig)

    try:
        cfg = assemble_agent_config(merged)
    # Ambas ramas levantan: un agente que no carga nunca vuelve como ``None``, que
    # significa "no existe". Qué hacer con eso lo decide ``AgentRegistry``.
    except KeyError as exc:
        # Un KeyError stringifica a la clave PELADA (`'description'`), que leído
        # detrás de dos puntos no dice si sobra, falta o está mal escrita. La
        # clave obligatoria que falta hay que NOMBRARLA como tal.
        from inaki.shared.errors import ConfigError

        raise ConfigError(
            f"Config inválida para el agente '{agent_id}' ({directory}): "
            f"falta la clave obligatoria {exc}"
        ) from exc
    except ValueError as exc:
        from inaki.shared.errors import ConfigError

        raise ConfigError(
            f"Config inválida para el agente '{agent_id}' ({directory}): {exc}"
        ) from exc

    return cfg


# ---------------------------------------------------------------------------
# AgentRegistry
# ---------------------------------------------------------------------------


def _inherits(name: str, block: object) -> bool:
    """Si un bloque del delta de un sub-agente se resuelve contra el caller."""
    default = SUBAGENT_DEFAULTS.get(name, {}).get("inherit", False)
    return bool(block.get("inherit", default)) if isinstance(block, dict) else False


class AgentRegistry:
    """
    Escanea el directorio de agentes al arrancar y construye el registro.

    - ``agents_dir/main/<id>/``  → agentes regulares (instanciados al inicio, con canales)
    - ``agents_dir/sub/<id>/``   → sub-agentes (solo para delegación, sin canales)

    Cada carpeta lleva ``SOUL.md`` (obligatorio) y ``config.yaml`` (opcional): ver
    ``read_agent_delta``. Un mismo id en ``main/`` y ``sub/`` aborta: el registry
    y la delegación resuelven por id, y uno pisaría al otro en silencio.

    Sin ``issues``, un agente con config inválida aborta con ``ConfigError`` nombrando
    el fichero. Con ``issues`` (``carga-tolerante``) se ignora lo que no valida; el agente
    que ni así carga no arranca, queda en ``skipped`` y anotado, y los demás siguen. Si no
    carga NINGUNO es error: un daemon vacío que se dice sano no avisa de nada.
    """

    def __init__(
        self,
        agents_dir: Path,
        global_raw: dict,
        runtime_per_agent: Mapping[str, dict] | None = None,
        *,
        issues: ConfigIssues | None = None,
    ) -> None:
        # `runtime_per_agent`: capa de overrides en memoria por id, SOLO para los agentes
        # regulares. Los sub-agentes no la reciben: heredan el LLM ya pisado del caller en
        # la delegación (`build_ephemeral_child`).
        from inaki.shared.errors import ConfigError

        runtime_per_agent = runtime_per_agent or {}
        self._agents: dict[str, AgentConfig] = {}
        self._sub_agent_ids: set[str] = set()
        self._sub_agent_raw: dict[str, dict] = {}
        self._private_ext: dict[str, Path] = {}
        self._agent_dirs: dict[str, Path] = {}
        self._issues = issues
        self._skipped: dict[str, str] = {}

        if not agents_dir.exists():
            logger.warning("Directorio de agentes no encontrado: %s", agents_dir)
            return

        main_agents = list_agent_dirs(agents_dir / MAIN_DIRNAME)
        subs = list_agent_dirs(agents_dir / SUB_DIRNAME)
        _check_unique_ids(main_agents, subs)

        for directory in main_agents:
            agent_id = directory.name
            try:
                cfg = load_agent_config(
                    agent_id,
                    agents_dir,
                    global_raw,
                    runtime=runtime_per_agent.get(agent_id),
                    issues=issues,
                )
            except ConfigError as exc:
                self._skip(directory, exc, overridden=agent_id in runtime_per_agent)
                continue
            if cfg is not None:
                self._agents[agent_id] = cfg
                self._agent_dirs[agent_id] = directory.resolve()
                if (directory / EXT_DIRNAME).is_dir():
                    self._private_ext[agent_id] = directory / EXT_DIRNAME
                logger.debug("Agente '%s' cargado: %s", agent_id, cfg.name)

        # Defaults de rol (SUBAGENT_DEFAULTS) inyectados como capa de prioridad
        # más baja: la carpeta del sub-agente (explícita) y global_raw siguen
        # pisando por encima — ver `load_agent_config(extra_base=...)`.
        extra_base = resolve_inherit(SUBAGENT_DEFAULTS, global_raw)
        for directory in subs:
            agent_id = directory.name
            try:
                raw_delta = self._read_sub_delta(directory, global_raw)
                cfg = load_agent_config(
                    agent_id,
                    agents_dir,
                    global_raw,
                    extra_base=extra_base,
                    is_sub=True,
                    issues=issues,
                )
            except ConfigError as exc:
                self._skip(directory, exc)
                continue
            if cfg is not None:
                self._agents[agent_id] = cfg
                self._sub_agent_ids.add(agent_id)
                self._sub_agent_raw[agent_id] = raw_delta
                logger.debug("Sub-agente '%s' cargado: %s", agent_id, cfg.name)

        if self._skipped and not self.list_regular():
            raise ConfigError("Ningún agente carga. " + " ".join(self._skipped.values()))

        regular_count = len(self._agents) - len(self._sub_agent_ids)
        logger.info(
            "AgentRegistry: %d agente(s) + %d sub-agente(s) cargado(s): %s",
            regular_count,
            len(self._sub_agent_ids),
            list(self._agents),
        )

        regular_agents = {k: v for k, v in self._agents.items() if k not in self._sub_agent_ids}
        # Validaciones cruzadas entre agentes que cada canal registra (p. ej. dos
        # agentes con el mismo token de Telegram).
        for channel in registered_channels().values():
            if channel.validate_agents is not None:
                channel.validate_agents(regular_agents)

    def _skip(self, directory: Path, exc: ConfigError, *, overridden: bool = False) -> None:
        """Deja fuera un agente que no carga, o relanza si eso no corresponde.

        Un campo peligroso para todo, y un ``config set`` que rompe a su agente se rechaza
        en vez de apagarlo.
        """
        if self._issues is None or isinstance(exc, UnsafeDefaultError) or overridden:
            raise exc
        self._skipped[directory.name] = str(exc)
        self._issues.add(str(directory), "", f"este agente no arranca. {exc}")

    def _read_sub_delta(self, directory: Path, global_raw: dict) -> dict:
        """El delta de un sub-agente, ya reparado: la delegación lo vuelve a validar entero."""
        raw = read_agent_delta(directory, is_sub=True, issues=self._issues)
        if self._issues is None:
            _check_delegation_budgets_in_sub(raw, directory.name, directory)
            return raw
        block = raw.get("delegation")
        block = block if isinstance(block, dict) else {}
        declared = DelegationConfig.model_fields.keys() & block.keys()
        for key in sorted(declared):
            self._issues.add(
                str(directory),
                f"delegation.{key}",
                "no tiene efecto en un sub-agente: lo fija el agente que delega. Se ignora.",
            )
        if declared:
            raw = {**raw, "delegation": {k: v for k, v in block.items() if k not in declared}}
        where, global_only = str(directory), global_only_by_block()
        raw = repair_agent(
            raw, where, self._issues, base=global_raw, global_only=global_only, is_sub=True
        )
        # Lo que no se hereda ya está completo: una contradicción fallaría recién al delegar.
        own = {k: v for k, v in raw.items() if not _inherits(k, v)}
        inherited = {k: v for k, v in raw.items() if k not in own}
        # `inherit: false` no es del schema: se aparta para validar y vuelve, porque sin él la
        # delegación heredaría igual los bloques que heredan por defecto.
        refuses = {k for k, v in own.items() if isinstance(v, dict) and "inherit" in v}
        plain = {
            k: {f: x for f, x in v.items() if f != "inherit"} if k in refuses else v
            for k, v in own.items()
        }
        fixed = repair_merged_agent(plain, where, self._issues, global_only=global_only)
        for name in refuses:
            fixed[name] = {"inherit": False, **(fixed.get(name) or {})}
        return {**fixed, **inherited}

    @property
    def skipped(self) -> tuple[str, ...]:
        """Ids de los agentes que existen en disco pero no cargaron."""
        return tuple(self._skipped)

    def get(self, agent_id: str) -> AgentConfig:
        if agent_id not in self._agents:
            from inaki.shared.errors import AgentNotFoundError

            raise AgentNotFoundError(
                f"Agente '{agent_id}' no encontrado. Disponibles: {list(self._agents)}"
            )
        return self._agents[agent_id]

    def is_sub_agent(self, agent_id: str) -> bool:
        return agent_id in self._sub_agent_ids

    def list_all(self) -> list[AgentConfig]:
        return list(self._agents.values())

    def list_regular(self) -> list[AgentConfig]:
        return [cfg for id, cfg in self._agents.items() if id not in self._sub_agent_ids]

    def list_sub_agents(self) -> list[AgentConfig]:
        return [cfg for id, cfg in self._agents.items() if id in self._sub_agent_ids]

    def get_sub_agent_raw(self, agent_id: str) -> dict | None:
        """
        Delta crudo (SIN global_raw ni SUBAGENT_DEFAULTS) de un sub-agente. Lo usa
        el builder efímero (`build_ephemeral_child`) para resolver `inherit` contra
        el caller en tiempo de delegación — no contra `global_raw`.
        """
        return self._sub_agent_raw.get(agent_id)

    def private_ext(self, agent_id: str) -> Path | None:
        """El ``ext/`` privado de un agente principal, o ``None`` si no tiene."""
        return self._private_ext.get(agent_id)

    def agent_dir(self, agent_id: str) -> Path | None:
        """La carpeta (absoluta) de un agente principal, o ``None`` para un sub-agente.

        Ahí viven, además de su config, lo que sabe de cada interlocutor
        (``people/``, ``groups/``) y las instrucciones por canal (``channels/``):
        ver ``inaki/kernel/domain/entity_paths.py``. Un sub-agente no conversa, así
        que no tiene carpeta de entidades."""
        return self._agent_dirs.get(agent_id)

    def agents_with_channel(self, channel_type: str) -> list[AgentConfig]:
        """Los agentes regulares con el canal ACTIVO (``channels.<canal>.enabled``)."""
        return [
            a
            for id, a in self._agents.items()
            if id not in self._sub_agent_ids and a.is_channel_active(channel_type)
        ]
