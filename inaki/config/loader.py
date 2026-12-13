"""Carga y merge de configuración de Inaki.

Lee las 2 capas (``config/global.yaml`` → la carpeta ``agents/{main,sub}/<id>/``), mergea,
valida contra el schema (``config_schema``) y expone ``load_global_config`` /
``load_agent_config`` / ``AgentRegistry`` + el bootstrap del directorio del
usuario. Importá desde ``inaki.config``.

Las credenciales viven en esas mismas capas (los ficheros se protegen con
permisos ``600``). Los ``*.secrets.yaml`` fueron erradicados: ver
``migrate_secrets_into_main_layers``.
"""

from __future__ import annotations

import fcntl
import io
import json
import logging
import os
from pathlib import Path
from typing import Any, Mapping, get_args

import yaml
from pydantic import BaseModel

from inaki.config.channels import registered_channels
from inaki.config.home import get_inaki_home, set_data_dir
from inaki.config.merge import deep_merge, resolver_inherit
from inaki.config.schema import (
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


def read_agent_delta(directory: Path, *, is_sub: bool) -> dict:
    """Arma el delta crudo de un agente desde su carpeta (antes, su ``{id}.yaml``).

    ``id`` es el nombre de la carpeta; ``name`` (por defecto, el ``id``) y
    ``description`` salen del frontmatter de ``SOUL.md`` y ``system_prompt`` de
    su cuerpo; lo demás, de ``config.yaml``. Cada dato tiene UNA fuente: si
    ``config.yaml`` declara identidad o prompt, o el frontmatter otra cosa, es
    error (ver ``config-falla-ruidoso``) en vez de elegir uno en silencio.

    En un sub-agente la ``description`` es obligatoria (es lo que el LLM lee para
    elegir a quién delegar) y un ``ext/`` propio es error: los sub-agentes corren
    con las tools de quien delega y ese ``ext/`` nunca se cargaría.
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
    if extras:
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
    if misplaced:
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
    if is_sub and (directory / EXT_DIRNAME).exists():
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


def _check_old_layout(agents_dir: Path) -> None:
    """Aborta si quedan agentes con el layout de un YAML por agente.

    Sin esto, una instalación sin migrar arrancaría sin agentes y sin pista.
    """
    from inaki.shared.errors import ConfigError

    old = sorted(agents_dir.glob("*.yaml"))
    old_sub = agents_dir / "sub-agents"
    if not old and not old_sub.exists():
        return
    lines = [f"  {p} → {agents_dir / MAIN_DIRNAME / p.name.split('.')[0]}/" for p in old]
    if old_sub.exists():
        lines.append(f"  {old_sub}/<id>.yaml → {agents_dir / SUB_DIRNAME}/<id>/")
    raise ConfigError(
        "Config de agentes con el layout viejo (un YAML por agente):\n"
        + "\n".join(lines)
        + f"\nCada agente es ahora una carpeta con {SOUL_FILENAME} (prompt de sistema; "
        f"`name` y `description` en el frontmatter) y un {CONFIG_FILENAME} opcional con "
        f"el resto. Migrá esos ficheros a la estructura nueva."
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
#   timeout_seconds: 60          # presupuesto de reloj por llamada delegada (asyncio.wait_for)
#   grant_workdir: false         # directorio de trabajo por delegación en background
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
            if isinstance(dumped.get(name), dict) and field.default_factory is annotation:
                dumped[name] = _dump_defaults(annotation)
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

    # El orden importa: la extracción de `tool_config` lee `global.secrets.yaml`,
    # así que tiene que correr ANTES de que el fold lo haga desaparecer.
    migrate_tool_config_to_own_file(config_dir)
    # Migraciones que cada canal registrado declara sobre SU bloque (p. ej. Telegram
    # movió los campos de grupo de broadcast→groups). El loader no sabe cuáles son.
    for channel in registered_channels().values():
        for migration in channel.migrations:
            migration(config_dir, agents_dir)
    migrate_secrets_into_main_layers(config_dir, agents_dir)
    migrate_photos_debug(config_dir)
    migrate_photos_enrollment_chats(config_dir)
    migrate_knowledge_token_budget(config_dir)
    migrate_digest_filename_removed(config_dir, agents_dir)
    migrate_voice_enabled_to_transcription(config_dir, agents_dir)
    # Última: lee los ``db_filename`` tal como quedaron tras las demás (p. ej. el
    # renombre ``listeners.android`` → ``listeners.gateway``).
    migrate_data_dir(config_dir, agents_dir)


_DATA_PATH_KEYS: tuple[tuple[str, ...], ...] = (
    ("memories", "db_filename"),
    ("chat_history", "db_filename"),
    ("identity", "db_filename"),
    ("scheduler", "db_filename"),
    ("listeners", "gateway", "db_filename"),
)
"""Claves cuyo valor relativo cuelga de ``app.data_dir`` (tipo ``DataPath``)."""

_DATA_DIR_JOURNAL = ".data-dir-migration.json"
"""Journal de ``migrate_data_dir``: el contenido final de cada capa, mientras se escriben."""

_DATA_DIR_DEFAULT = "data"
"""Valor que la migración escribe en ``app.data_dir``: el directorio de datos de siempre."""


def migrate_data_dir(config_dir: Path, agents_dir: Path) -> None:
    """Migración one-shot: los ``db_filename`` relativos pasan a colgar de ``app.data_dir``.

    Antes un ``db_filename`` relativo se anclaba en el home (``data/history.db``); ahora
    en ``app.data_dir`` (2026-12, ``data-dir``). Cada valor relativo de ``global.yaml`` y
    de la capa de cada agente se reescribe a su equivalente nuevo, así que sigue
    apuntando al MISMO fichero: ``data/history.db`` → ``history.db``,
    ``mem/context.db`` → ``../mem/context.db``. Absolutos, ``~`` y ``:memory:`` no se
    tocan.

    La marca es ``app.data_dir`` en ``global.yaml``: sin ella los valores tienen el
    significado viejo; con ella, el nuevo. Se escribe en la MISMA pasada y al final. La
    reescritura no es idempotente por fichero (dos pasadas convierten ``x.db`` en
    ``../x.db``), así que antes de tocar ninguna capa se escribe un journal
    (``config/.data-dir-migration.json``) con el contenido final de todas: si el proceso
    muere a mitad, el arranque siguiente lo reaplica en vez de volver a calcular. Las
    capas se escriben in place (conservan permisos y enlaces) y ruamel preserva los
    comentarios.
    """

    global_yaml = config_dir / "global.yaml"
    if not global_yaml.is_file():
        return
    # Dos procesos que arrancan a la vez (daemon y CLI) no migran los dos: el segundo
    # espera y encuentra la marca.
    with global_yaml.open("r", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _migrate_data_dir_locked(config_dir, agents_dir, global_yaml)


def _migrate_data_dir_locked(config_dir: Path, agents_dir: Path, global_yaml: Path) -> None:
    from ruamel.yaml import YAML

    journal = config_dir / _DATA_DIR_JOURNAL
    if journal.is_file():
        logger.warning("Migración app.data_dir interrumpida: se completa desde %s.", journal)
        _apply_data_dir_journal(journal)
        return

    yaml_rt = YAML()
    yaml_rt.preserve_quotes = True
    yaml_rt.width = 4096

    global_data = yaml_rt.load(global_yaml.read_text(encoding="utf-8")) or {}
    app = global_data.get("app") if isinstance(global_data, dict) else None
    if isinstance(app, dict) and "data_dir" in app:
        return

    home = get_inaki_home()
    data_root = home / _DATA_DIR_DEFAULT

    def _rewrite(data: Any) -> list[str]:
        changes: list[str] = []
        for keys in _DATA_PATH_KEYS:
            block = data
            for key in keys[:-1]:
                block = block.get(key) if isinstance(block, dict) else None
            if not isinstance(block, dict):
                continue
            value = block.get(keys[-1])
            if not isinstance(value, str) or value == ":memory:":
                continue
            if Path(value).expanduser().is_absolute():
                continue
            new_value = Path(os.path.relpath(home / value, data_root)).as_posix()
            if new_value != value:
                block[keys[-1]] = new_value
                changes.append(f"{'.'.join(keys)}: {value} → {new_value}")
        return changes

    # Capas de agente primero; ``global.yaml`` (la marca) al final.
    pending: list[tuple[Path, Any, list[str]]] = []
    for directory in (agents_dir / MAIN_DIRNAME, agents_dir / SUB_DIRNAME):
        for agent in list_agent_dirs(directory):
            layer = agent / CONFIG_FILENAME
            if not layer.is_file():
                continue
            data = yaml_rt.load(layer.read_text(encoding="utf-8")) or {}
            changes = _rewrite(data)
            if changes:
                pending.append((layer, data, changes))
    if not isinstance(global_data, dict):
        global_data = {}
    changes = _rewrite(global_data)
    if not isinstance(global_data.get("app"), dict):
        global_data["app"] = {}
    global_data["app"]["data_dir"] = _DATA_DIR_DEFAULT
    pending.append((global_yaml, global_data, changes))

    layers: list[list[str]] = []
    for layer, data, _ in pending:
        buffer = io.StringIO()
        yaml_rt.dump(data, buffer)
        layers.append([str(layer), buffer.getvalue()])
    tmp = journal.with_name(journal.name + ".tmp")
    tmp.write_text(json.dumps({"layers": layers}), encoding="utf-8")
    tmp.chmod(0o600)  # lleva el contenido de las capas: credenciales incluidas
    os.replace(tmp, journal)
    _apply_data_dir_journal(journal)

    for layer, _, layer_changes in pending:
        if layer_changes:
            logger.info(
                "Migración app.data_dir: %s reescrito para seguir apuntando a los mismos "
                "ficheros (%s).",
                layer,
                "; ".join(layer_changes),
            )


def _apply_data_dir_journal(journal: Path) -> None:
    """Escribe cada capa del journal con su contenido FINAL y borra el journal.

    Reaplicarlo es idempotente (escribe el mismo texto), así que un proceso que murió a
    mitad se completa en el arranque siguiente sin reescribir dos veces ningún valor.
    """
    data = json.loads(journal.read_text(encoding="utf-8"))
    for path, text in data["layers"]:
        _write_layer(Path(path), text)
    journal.unlink()


def _write_layer(target: Path, text: str) -> None:
    """Reescribe una capa IN PLACE: conserva sus permisos y, si es un enlace, el enlace."""
    with target.open("w", encoding="utf-8") as fh:
        fh.write(text)


def migrate_voice_enabled_to_transcription(config_dir: Path, agents_dir: Path) -> None:
    """Migración one-shot: ``channels.<canal>.voice_enabled`` → ``transcription.enabled``.

    El interruptor de la transcripción vivía en cada canal y se mudó al bloque
    ``transcription`` (2026-12, ``transcription-enabled``), en línea con
    ``photos.enabled``. Como una clave desconocida aborta el arranque, quita el campo
    de todos los canales de ``global.yaml`` y del ``config.yaml`` de cada carpeta de
    ``agents/main/`` y ``agents/sub/``, y copia su valor explícito (``true`` o
    ``false``) a ``transcription.enabled`` en el MISMO fichero: dentro del bloque si ya
    existe; si no, un bloque solo con eso, que hereda el resto. Las capas se pisan
    igual que se pisaban los canales, así que el resultado efectivo no cambia.

    Valores distintos entre canales del mismo fichero → no adivina: deja el fichero
    intacto y loguea un ERROR (el arranque falla después por la clave desconocida).
    Un fichero sin ``voice_enabled`` no se toca: el default viejo (``true``) no se
    traslada, porque el nuevo es ``false`` (nota ``transcription-enabled``).

    Idempotente: sin el campo no toca el fichero ni loguea. Preserva comentarios.
    """
    from ruamel.yaml import YAML

    yaml_rt = YAML()
    yaml_rt.preserve_quotes = True
    yaml_rt.width = 4096

    layers = [config_dir / "global.yaml"]
    for directory in (agents_dir / MAIN_DIRNAME, agents_dir / SUB_DIRNAME):
        layers.extend(c / CONFIG_FILENAME for c in list_agent_dirs(directory))
    for layer in layers:
        _migrate_voice_enabled(yaml_rt, layer)


def _migrate_voice_enabled(yaml_rt: Any, path: Path) -> None:
    if not path.exists():
        return
    try:
        data = yaml_rt.load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        logger.error("Migración voice_enabled: no se pudo leer %s (%s)", path, exc)
        return
    channels = data.get("channels") if isinstance(data, dict) else None
    if not isinstance(channels, dict):
        return
    values = {
        name: block["voice_enabled"]
        for name, block in channels.items()
        if isinstance(block, dict) and "voice_enabled" in block
    }
    if not values:
        return
    if len({bool(v) for v in values.values()}) > 1:
        logger.error(
            "Migración voice_enabled: %s tiene %s. La transcripción ya no se decide por "
            "canal sino por agente: borrá 'voice_enabled' de los canales y poné "
            "'transcription.enabled' con el valor que corresponda.",
            path,
            ", ".join(f"channels.{n}.voice_enabled={v}" for n, v in values.items()),
        )
        return
    value = bool(next(iter(values.values())))
    for name in values:
        del channels[name]["voice_enabled"]
    transcription = data.get("transcription")
    if isinstance(transcription, dict):
        transcription["enabled"] = value
    else:
        data["transcription"] = {"enabled": value}
    try:
        with path.open("w", encoding="utf-8") as fh:
            yaml_rt.dump(data, fh)
    except OSError as exc:
        logger.error("Migración voice_enabled: no se pudo escribir %s (%s)", path, exc)
        return
    logger.info(
        "Migración voice_enabled: quitado de %s en %s; escrito transcription.enabled: %s.",
        ", ".join(f"channels.{n}" for n in values),
        path,
        str(value).lower(),
    )


def migrate_photos_debug(config_dir: Path) -> None:
    """Migración one-shot: quita ``photos.debug`` de ``global.yaml`` (2026-09, fase 10).

    El fichero ``/tmp/inaki.photo-debug.*.log`` que activaba murió: el análisis
    de cada foto es ahora la traza ``photo.analysis`` del modo debug (``--debug``
    o ``app.debug``), junto al resto del turno. Como una clave desconocida aborta
    el arranque, la clave se elimina del YAML en vez de dejar un knob muerto.
    Idempotente: sin la clave, no hace nada.
    """
    from ruamel.yaml import YAML

    global_yaml = config_dir / "global.yaml"
    if not global_yaml.exists():
        return
    yaml_rt = YAML()
    yaml_rt.preserve_quotes = True
    yaml_rt.width = 4096
    data = yaml_rt.load(global_yaml.read_text(encoding="utf-8")) or {}
    photos = data.get("photos")
    if not isinstance(photos, dict) or "debug" not in photos:
        return
    del photos["debug"]
    with global_yaml.open("w", encoding="utf-8") as fh:
        yaml_rt.dump(data, fh)
    logger.warning(
        "Migración photos.debug: la clave se eliminó de %s. El fichero /tmp/inaki.photo-debug "
        "ya no existe: el análisis de cada foto sale como traza `photo.analysis` en "
        "<home>/debug/turns/ con `inaki --debug daemon` o `app.debug: true`.",
        global_yaml,
    )


def migrate_photos_enrollment_chats(config_dir: Path) -> None:
    """Migración one-shot: ``photos.enrollment_chats`` → ``photos.faces.enrollment_chats``.

    Decide si el agente ofrece enrolar las caras que no reconoce: es reconocimiento
    facial, y vivía suelto en ``photos`` al lado de ``scene`` (2026-10,
    ``photos-scene-por-agente``). Como una clave desconocida aborta el arranque, se
    mueve en el YAML conservando el valor del operador. Si ya están las dos con
    valores distintos, aborta: elegir una en silencio contradiría al YAML. Solo
    ``global.yaml``: hasta este cambio ``photos`` no se podía declarar en un agente.
    Idempotente: sin la clave vieja, no hace nada.
    """
    from ruamel.yaml import YAML

    from inaki.shared.errors import ConfigError

    global_yaml = config_dir / "global.yaml"
    if not global_yaml.exists():
        return
    yaml_rt = YAML()
    yaml_rt.preserve_quotes = True
    yaml_rt.width = 4096
    data = yaml_rt.load(global_yaml.read_text(encoding="utf-8")) or {}
    photos = data.get("photos")
    if not isinstance(photos, dict) or "enrollment_chats" not in photos:
        return
    value = photos["enrollment_chats"]
    faces = photos.get("faces")
    if faces is None:
        photos["faces"] = faces = {}
    if not isinstance(faces, dict):
        raise ConfigError(
            f"{global_yaml}: no se puede migrar photos.enrollment_chats a "
            f"photos.faces.enrollment_chats porque photos.faces no es un bloque."
        )
    if "enrollment_chats" in faces and faces["enrollment_chats"] != value:
        raise ConfigError(
            f"{global_yaml}: photos.enrollment_chats ({value}) y "
            f"photos.faces.enrollment_chats ({faces['enrollment_chats']}) dicen cosas "
            f"distintas. El campo se movió a photos.faces: borrá photos.enrollment_chats "
            f"y dejá en photos.faces.enrollment_chats el valor que querés."
        )
    faces["enrollment_chats"] = value
    del photos["enrollment_chats"]
    with global_yaml.open("w", encoding="utf-8") as fh:
        yaml_rt.dump(data, fh)
    logger.warning(
        "Migración photos.enrollment_chats: se movió a photos.faces.enrollment_chats "
        "en %s (valor conservado: %s).",
        global_yaml,
        value,
    )


def migrate_knowledge_token_budget(config_dir: Path) -> None:
    """Migración one-shot: quita ``knowledge.token_budget_warn_threshold`` de ``global.yaml``.

    El umbral solo logueaba un WARNING estimando con ``len/4`` una parte del
    contexto (chunks + digest + skills, sin tools, historial ni system prompt), y
    nunca recortaba nada: ruido que enseñaba a ignorar los WARNING. Se retiró
    (2026-09, ``knowledge-token-budget-retirado``). Como una clave desconocida
    aborta el arranque, se elimina del YAML en vez de dejar un knob muerto.
    Idempotente: sin la clave, no hace nada.
    """
    from ruamel.yaml import YAML

    global_yaml = config_dir / "global.yaml"
    if not global_yaml.exists():
        return
    yaml_rt = YAML()
    yaml_rt.preserve_quotes = True
    yaml_rt.width = 4096
    data = yaml_rt.load(global_yaml.read_text(encoding="utf-8")) or {}
    knowledge = data.get("knowledge")
    if not isinstance(knowledge, dict) or "token_budget_warn_threshold" not in knowledge:
        return
    del knowledge["token_budget_warn_threshold"]
    with global_yaml.open("w", encoding="utf-8") as fh:
        yaml_rt.dump(data, fh)
    logger.warning(
        "Migración knowledge.token_budget_warn_threshold: la clave se eliminó de %s. "
        "El umbral solo avisaba (nunca recortaba) y estimaba una parte del contexto.",
        global_yaml,
    )


def migrate_digest_filename_removed(config_dir: Path, agents_dir: Path) -> None:
    """Migración one-shot: quita ``memories.digest_filename`` de ``global.yaml`` y de la
    capa de cada agente.

    El digest dejó de ser un template configurable: vive en la carpeta de entidad del
    agente (``people/<slug>/digest.md``, ``groups/<canal>/<chat>/digest.md``), con la
    memoria caliente al lado (2026-12, ``user-data-layout``). Como una clave
    desconocida aborta el arranque, se elimina en vez de dejar un knob muerto. Un
    WARNING por fichero: un template propio deja de aplicarse. Idempotente; ruamel
    preserva los comentarios.
    """
    from ruamel.yaml import YAML

    yaml_rt = YAML()
    yaml_rt.preserve_quotes = True
    yaml_rt.width = 4096

    layers = [config_dir / "global.yaml"]
    for directory in (agents_dir / MAIN_DIRNAME, agents_dir / SUB_DIRNAME):
        layers.extend(c / CONFIG_FILENAME for c in list_agent_dirs(directory))
    for layer in layers:
        if not layer.is_file():
            continue
        data = yaml_rt.load(layer.read_text(encoding="utf-8")) or {}
        memories = data.get("memories") if isinstance(data, dict) else None
        if not isinstance(memories, dict) or "digest_filename" not in memories:
            continue
        old_value = memories.pop("digest_filename")
        with layer.open("w", encoding="utf-8") as fh:
            yaml_rt.dump(data, fh)
        logger.warning(
            "Migración memories.digest_filename: la clave (%s) se eliminó de %s. El digest "
            "vive ahora en la carpeta del agente: people/<slug>/digest.md o "
            "groups/<canal>/<chat>/digest.md, y el arranque regenera los que falten.",
            old_value,
            layer,
        )


def migrate_tool_config_to_own_file(config_dir: Path) -> None:
    """Migración one-shot: mueve el bloque ``tool_config:`` de
    ``global.secrets.yaml`` a su propio ``tool_config.yaml``.

    El store ahora es dueño de su archivo (``tool_config.yaml``) y el operador
    recupera ``global.secrets.yaml`` como archivo de SOLO credenciales que el
    daemon no pisa. Esta función traslada el bloque de instalaciones previas.

    Idempotente: si ``tool_config.yaml`` ya existe, o ``global.secrets.yaml`` no
    tiene el bloque, no hace nada. Orden seguro: escribe el archivo nuevo ANTES
    de limpiar el viejo — en el peor caso quedan duplicados (benigno: el store
    solo lee ``tool_config.yaml``), nunca pérdida de datos. La ``secret.key`` no
    cambia, así que los ``enc:`` siguen descifrándose.
    """
    store_path = config_dir / "tool_config.yaml"
    secrets_path = config_dir / "global.secrets.yaml"

    if store_path.exists() or not secrets_path.exists():
        return

    from ruamel.yaml import YAML

    yaml_rt = YAML()
    yaml_rt.preserve_quotes = True
    try:
        with secrets_path.open("r", encoding="utf-8") as f:
            secrets_doc = yaml_rt.load(f) or {}
    except OSError as exc:
        logger.error("Migración tool_config: no se pudo leer %s (%s)", secrets_path, exc)
        return

    block = secrets_doc.get("tool_config")
    if not block:
        return  # nada que migrar

    # 1) Escribir el archivo nuevo PRIMERO (datos a salvo antes de limpiar).
    try:
        with store_path.open("w", encoding="utf-8") as f:
            yaml_rt.dump({"tool_config": block}, f)
        store_path.chmod(0o600)
    except OSError as exc:
        logger.error(
            "Migración tool_config: no se pudo escribir %s (%s) — abortando, "
            "los datos quedan en global.secrets.yaml",
            store_path,
            exc,
        )
        return

    # 2) Recién ahora, limpiar el bloque de global.secrets.yaml (resto intacto).
    try:
        del secrets_doc["tool_config"]
        with secrets_path.open("w", encoding="utf-8") as f:
            yaml_rt.dump(secrets_doc, f)
    except OSError as exc:
        logger.warning(
            "Migración tool_config: %s creado, pero no se pudo limpiar el bloque "
            "viejo de %s (%s) — duplicado benigno, el store ignora el bloque en secrets",
            store_path,
            secrets_path,
            exc,
        )
        return

    logger.info("Migración tool_config: bloque movido de %s a %s", secrets_path, store_path)


def migrate_secrets_into_main_layers(config_dir: Path, agents_dir: Path) -> None:
    """Migración one-shot: pliega cada ``*.secrets.yaml`` dentro de su capa principal.

    Los ``*.secrets.yaml`` nunca estuvieron cifrados — eran YAML plano con
    permisos 600, igual que su capa principal. Su única ventaja real era poder
    compartir/commitear la config sin credenciales, caso que nadie usa. A cambio
    duplicaban el número de ficheros, de capas del merge y de decisiones
    ("¿dónde escribo este campo?") en toda superficie de edición.

    Tras esta migración las capas son dos: ``config/global.yaml`` y
    ``agents/{id}.yaml`` (más ``agents/sub-agents/{id}.yaml``). La marca de
    "esto es secreto" NO desaparece: vive en el schema (``json_schema_extra={"secret": True}``),
    que es lo que usa ``inaki config show`` para redactar el valor al mostrarlo.

    El contenido del secrets PISA al de la capa principal — mismo orden de
    precedencia que tenía el merge que se elimina. Idempotente: si no hay
    ``*.secrets.yaml``, no hace nada. Orden seguro: escribe la capa principal
    ANTES de borrar el secrets — en el peor caso quedan duplicados (benigno,
    el loader ya no lee secrets), nunca pérdida de datos.

    Los comentarios de la capa principal se preservan (ruamel); los del secrets
    se pierden al plegarse, salvo los que cuelgan de un bloque que se copia entero.
    """
    from ruamel.yaml import YAML

    yaml_rt = YAML()
    yaml_rt.preserve_quotes = True
    yaml_rt.width = 4096

    pairs: list[tuple[Path, Path]] = [
        (config_dir / "global.secrets.yaml", config_dir / "global.yaml")
    ]
    for directory in (agents_dir, agents_dir / "sub-agents"):
        if not directory.is_dir():
            continue
        for secrets_path in sorted(directory.glob("*.secrets.yaml")):
            principal = secrets_path.with_name(secrets_path.name.replace(".secrets.yaml", ".yaml"))
            if not principal.exists():
                # Secrets HUÉRFANO: su agente fue borrado (la TUI vieja eliminaba
                # solo el YAML principal). Plegarlo fundaría un agente sin `id`
                # que abortaría el arranque. Se deja en disco —el loader ya no lo
                # lee— y se avisa: borrarlo o recrear el agente es del operador.
                logger.warning(
                    "Migración secrets: %s no tiene su %s — es el resto de un agente "
                    "borrado. No se pliega (fundaría un agente inválido). Borralo si "
                    "ya no lo necesitás, o recreá el agente para conservar sus "
                    "credenciales.",
                    secrets_path,
                    principal.name,
                )
                continue
            pairs.append((secrets_path, principal))

    tool_config_already_migrated = (config_dir / "tool_config.yaml").exists()

    for secrets_path, principal_path in pairs:
        if not secrets_path.exists():
            continue
        try:
            with secrets_path.open("r", encoding="utf-8") as f:
                secrets_doc = yaml_rt.load(f)
        except OSError as exc:
            logger.error("Migración secrets: no se pudo leer %s (%s)", secrets_path, exc)
            continue

        if not isinstance(secrets_doc, dict):
            secrets_doc = {}

        # El bloque `tool_config` NUNCA se pliega a la capa principal: el store
        # no la lee, y desde el chequeo top-level una clave `tool_config:` en
        # global.yaml abortaría el arranque. Si `tool_config.yaml` ya existe,
        # esta copia es el duplicado benigno de su migración y se descarta; si
        # NO existe, esa migración falló al escribir y los datos se quedan en
        # el secrets (reescrito solo con este bloque) hasta que el operador
        # resuelva — perder credenciales de tools por un OSError no es opción.
        stranded_block = None
        if "tool_config" in secrets_doc:
            block = secrets_doc["tool_config"]
            del secrets_doc["tool_config"]
            if not tool_config_already_migrated:
                stranded_block = block

        if secrets_doc:
            try:
                with principal_path.open("r", encoding="utf-8") as f:
                    principal_doc = yaml_rt.load(f)
            except FileNotFoundError:
                principal_doc = None
            except OSError as exc:
                logger.error(
                    "Migración secrets: no se pudo leer %s (%s) — %s queda intacto",
                    principal_path,
                    exc,
                    secrets_path.name,
                )
                continue
            if not isinstance(principal_doc, dict):
                principal_doc = {}

            _fold_into(principal_doc, secrets_doc)

            try:
                with principal_path.open("w", encoding="utf-8") as f:
                    yaml_rt.dump(principal_doc, f)
                principal_path.chmod(0o600)
            except OSError as exc:
                logger.error(
                    "Migración secrets: no se pudo escribir %s (%s) — abortando, "
                    "los datos quedan en %s",
                    principal_path,
                    exc,
                    secrets_path.name,
                )
                continue

        if stranded_block is not None:
            try:
                with secrets_path.open("w", encoding="utf-8") as f:
                    yaml_rt.dump({"tool_config": stranded_block}, f)
                logger.warning(
                    "Migración secrets: la migración de tool_config no pudo escribir su "
                    "archivo propio, así que %s se conserva SOLO con ese bloque. Revisá "
                    "permisos/disco y reiniciá para que la migración lo reintente.",
                    secrets_path,
                )
            except OSError as exc:
                logger.error(
                    "Migración secrets: no se pudo reescribir %s (%s) — el fichero queda "
                    "como estaba.",
                    secrets_path,
                    exc,
                )
            continue

        # Recién ahora, con los datos ya en la capa principal, borrar el secrets.
        try:
            secrets_path.unlink()
        except OSError as exc:
            logger.warning(
                "Migración secrets: %s actualizado, pero no se pudo borrar %s (%s) — "
                "duplicado benigno, el loader ya no lee ese archivo",
                principal_path,
                secrets_path,
                exc,
            )
            continue

        logger.info(
            "Migración secrets: %s plegado en %s (permisos 600)", secrets_path, principal_path
        )


def _fold_into(target: dict, source: dict) -> None:
    """Deep merge in-place de ``origen`` sobre ``destino`` (``origen`` pisa).

    Muta ``destino`` en vez de construir un dict nuevo para no perder los
    comentarios que ruamel tiene colgados de la estructura original.
    """
    for key, value in source.items():
        actual = target.get(key)
        if isinstance(actual, dict) and isinstance(value, dict):
            _fold_into(actual, value)
        else:
            target[key] = value


# ---------------------------------------------------------------------------
# Legacy shape detection
# ---------------------------------------------------------------------------


_LEGACY_FIELDS: tuple[tuple[str, str], ...] = (
    ("llm", "api_key"),
    ("llm", "base_url"),
    ("embedding", "api_key"),
    ("embedding", "base_url"),
    ("transcription", "api_key"),
    ("transcription", "base_url"),
)


_LEGACY_ERROR_TEMPLATE = """\
Formato legacy detectado en config: '{field}' ya no existe. \
Las credenciales ahora viven en el bloque top-level 'providers:'. Ejemplo:

  providers:
    groq: {{ api_key: TU_API_KEY, base_url: https://api.groq.com/openai/v1 }}
  llm:
    provider: groq
    model: gpt-oss-120b

Ver docs/configuracion.md.\
"""


def _check_legacy_shape(merged: dict) -> None:
    """
    Inspecciona el dict crudo mergeado y rechaza el shape viejo.

    Busca ``llm.api_key``, ``llm.base_url``, ``embedding.{api_key,base_url}``,
    ``transcription.{api_key,base_url}``, ``memory.llm.{api_key,base_url}``.
    Si alguno existe levanta ``ConfigError`` con mensaje accionable en español
    que incluye un ejemplo del shape nuevo.

    DEBE correr ANTES de ``model_validate`` porque pydantic strict rechazaría
    el field desconocido con un mensaje genérico, perdiendo el ejemplo.
    """
    from inaki.shared.errors import ConfigError

    for section, key in _LEGACY_FIELDS:
        node = merged.get(section)
        if isinstance(node, dict) and key in node:
            raise ConfigError(_LEGACY_ERROR_TEMPLATE.format(field=f"{section}.{key}"))

    memories = merged.get("memories")
    if isinstance(memories, dict):
        memories_llm = memories.get("llm")
        if isinstance(memories_llm, dict):
            for key in ("api_key", "base_url"):
                if key in memories_llm:
                    raise ConfigError(_LEGACY_ERROR_TEMPLATE.format(field=f"memories.llm.{key}"))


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


def load_global_config(config_dir: Path, runtime: dict | None = None) -> tuple[GlobalConfig, dict]:
    """
    Carga global.yaml (capa base, credenciales incluidas).
    Retorna (GlobalConfig, raw_dict) — el dict raw se usa para merge con agentes.

    ``runtime`` es la capa de overrides en memoria (``config set``): se apila DESPUÉS
    del YAML y antes de validar, así que el ``raw_dict`` devuelto —la base de los
    agentes— ya la incluye. Ver ``inaki/config/runtime_overrides.py``.
    """
    merged = _apply_runtime(_load_yaml_safe(config_dir / "global.yaml"), runtime, GlobalConfig)

    _check_legacy_shape(merged)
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
        from inaki.shared.errors import ConfigError

        raise ConfigError(f"config/global.yaml: {exc}") from exc
    return global_cfg, merged


def _check_delegation_budgets_in_sub(raw: dict, agent_id: str, path: Path) -> None:
    """Rechaza campos de ``delegation`` declarados en el YAML CRUDO de un sub-agente.

    Los presupuestos (``max_iterations_per_sub``, ``timeout_seconds``) y
    ``grant_workdir`` los fija el agente que DELEGA: el sub-agente nunca delega,
    así que en su fichero no tendrían efecto, y el operador que los escribió cree
    que aplican. Aborta en vez de ignorarlos (ver ``config-falla-ruidoso``). Itera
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
        f"sub-agente — lo que lleva una delegación (presupuestos, directorio de trabajo) "
        f"lo fija el agente que delega. "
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
    levanta ``ConfigError`` y aborta el arranque: ver el comentario en el except.
    """
    directory = agents_dir / (SUB_DIRNAME if is_sub else MAIN_DIRNAME) / agent_id

    if not directory.is_dir():
        logger.warning("Config del agente '%s' no encontrada: %s", agent_id, directory)
        return None

    agent_raw = read_agent_delta(directory, is_sub=is_sub)
    # Avisos de cada canal sobre el YAML CRUDO, ANTES del chequeo de top-level: si
    # este aborta, el operador necesita leer también cuál es el path válido.
    for channel in registered_channels().values():
        if channel.validate_raw is not None:
            channel.validate_raw(agent_id, agent_raw)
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
    merged = _apply_runtime(_deep_merge(global_raw, agent_raw), runtime, AgentConfig)

    _check_legacy_shape(merged)

    try:
        cfg = assemble_agent_config(merged)
    # Ambas ramas ABORTAN, no degradan. Antes esto era un WARNING y el agente
    # simplemente desaparecía del registry: el operador veía el daemon "sano", su
    # bot sin responder, y ninguna relación evidente entre las dos cosas. Un
    # agente que no existe es indistinguible de uno que nunca se configuró.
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


class AgentRegistry:
    """
    Escanea el directorio de agentes al arrancar y construye el registro.

    - ``agents_dir/main/<id>/``  → agentes regulares (instanciados al inicio, con canales)
    - ``agents_dir/sub/<id>/``   → sub-agentes (solo para delegación, sin canales)

    Cada carpeta lleva ``SOUL.md`` (obligatorio) y ``config.yaml`` (opcional): ver
    ``read_agent_delta``. Un mismo id en ``main/`` y ``sub/`` aborta: el registry
    y la delegación resuelven por id, y uno pisaría al otro en silencio.

    Un agente con config inválida **aborta el arranque** con ``ConfigError``
    nombrando el fichero (ver ``config-falla-ruidoso``): omitirlo con WARNING
    dejaba al operador con el bot mudo y el daemon diciéndose sano. Un agente que
    NO EXISTE es otra cosa y sigue devolviendo ``None``.
    """

    def __init__(
        self,
        agents_dir: Path,
        global_raw: dict,
        runtime_per_agent: Mapping[str, dict] | None = None,
    ) -> None:
        # `runtime_per_agent`: capa de overrides en memoria por id, SOLO para los agentes
        # regulares. Los sub-agentes no la reciben: heredan el LLM ya pisado del caller en
        # la delegación (`build_ephemeral_child`).
        runtime_per_agent = runtime_per_agent or {}
        self._agents: dict[str, AgentConfig] = {}
        self._sub_agent_ids: set[str] = set()
        self._sub_agent_raw: dict[str, dict] = {}
        self._private_ext: dict[str, Path] = {}
        self._agent_dirs: dict[str, Path] = {}

        if not agents_dir.exists():
            logger.warning("Directorio de agentes no encontrado: %s", agents_dir)
            return

        _check_old_layout(agents_dir)
        main_agents = list_agent_dirs(agents_dir / MAIN_DIRNAME)
        subs = list_agent_dirs(agents_dir / SUB_DIRNAME)
        _check_unique_ids(main_agents, subs)

        for directory in main_agents:
            agent_id = directory.name
            cfg = load_agent_config(
                agent_id, agents_dir, global_raw, runtime=runtime_per_agent.get(agent_id)
            )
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
            raw_delta = read_agent_delta(directory, is_sub=True)
            _check_delegation_budgets_in_sub(raw_delta, agent_id, directory)
            cfg = load_agent_config(
                agent_id, agents_dir, global_raw, extra_base=extra_base, is_sub=True
            )
            if cfg is not None:
                self._agents[agent_id] = cfg
                self._sub_agent_ids.add(agent_id)
                self._sub_agent_raw[agent_id] = raw_delta
                logger.debug("Sub-agente '%s' cargado: %s", agent_id, cfg.name)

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
        return [
            a
            for id, a in self._agents.items()
            if id not in self._sub_agent_ids and channel_type in a.channels
        ]
