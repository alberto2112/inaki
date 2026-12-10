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

import logging
from pathlib import Path
from typing import Any, Iterable, Mapping, Protocol, get_args

import yaml
from pydantic import BaseModel

from inaki.config.channels import canales_registrados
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

CAMPOS_DEL_FRONTMATTER = ("name", "description")
"""Lo único que admite el frontmatter de ``SOUL.md``."""
_CAMPOS_FUERA_DE_CONFIG = ("id", "name", "description", "system_prompt")
"""Lo que NO va en ``config.yaml``: identidad y prompt tienen UNA sola fuente."""


def listar_carpetas_de_agente(directorio: Path) -> list[Path]:
    """Carpetas de agente bajo ``main/`` o ``sub/``, ordenadas; ignora las ocultas."""
    if not directorio.is_dir():
        return []
    return sorted(p for p in directorio.iterdir() if p.is_dir() and not p.name.startswith("."))


def leer_soul(path: Path) -> tuple[dict, str]:
    """Separa el frontmatter YAML (entre ``---``) del cuerpo de un ``SOUL.md``.

    Sin frontmatter, todo el texto es el cuerpo. El cuerpo se devuelve sin
    espacios en los bordes: las líneas en blanco alrededor del ``---`` son
    formato del fichero, no parte del prompt.
    """
    from inaki.shared.errors import ConfigError

    # utf-8-sig: un BOM al principio (editores de Windows) escondería el `---`.
    texto = path.read_text(encoding="utf-8-sig")
    lineas = texto.splitlines(keepends=True)
    if not lineas or lineas[0].strip() != "---":
        return {}, texto.strip()
    for i in range(1, len(lineas)):
        if lineas[i].strip() == "---":
            try:
                meta = yaml.safe_load("".join(lineas[1:i])) or {}
            except yaml.YAMLError as exc:
                raise ConfigError(f"Frontmatter inválido en {path}: {exc}") from exc
            if not isinstance(meta, dict):
                raise ConfigError(
                    f"Frontmatter inválido en {path}: tiene que ser un mapa "
                    f"(`name: ...`, `description: ...`)."
                )
            return meta, "".join(lineas[i + 1 :]).strip()
    raise ConfigError(
        f"Frontmatter sin cierre en {path}: abre con `---` en la primera línea y "
        f"falta el `---` que lo cierra."
    )


def leer_delta_de_agente(carpeta: Path, *, es_sub: bool) -> dict:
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

    agent_id = carpeta.name
    soul = carpeta / SOUL_FILENAME
    if not soul.is_file():
        raise ConfigError(
            f"Falta {soul}: es obligatorio en la carpeta de un agente (lleva el prompt de "
            f"sistema y, en el frontmatter, `name` y `description`)."
        )
    meta, cuerpo = leer_soul(soul)
    sobrantes = sorted(str(k) for k in meta if k not in CAMPOS_DEL_FRONTMATTER)
    if sobrantes:
        raise ConfigError(
            f"Claves no admitidas en el frontmatter de {soul}: {', '.join(sobrantes)}. "
            f"El frontmatter solo lleva `name` y `description`; "
            f"el resto de la config va en {carpeta / CONFIG_FILENAME}."
        )

    config_yaml = carpeta / CONFIG_FILENAME
    try:
        config_raw = _load_yaml_safe(config_yaml)
    except yaml.YAMLError as exc:
        raise ConfigError(f"YAML inválido en {config_yaml}: {exc}") from exc
    if not isinstance(config_raw, dict):
        raise ConfigError(f"{config_yaml} tiene que ser un mapa de claves.")
    fuera_de_lugar = [k for k in _CAMPOS_FUERA_DE_CONFIG if k in config_raw]
    if fuera_de_lugar:
        raise ConfigError(
            f"{config_yaml} declara {', '.join(fuera_de_lugar)}: el id es el nombre de la "
            f"carpeta, `name` y `description` van en el frontmatter de {soul} y el prompt "
            f"es su cuerpo."
        )

    descripcion = meta.get("description")
    if es_sub and not str(descripcion or "").strip():
        raise ConfigError(
            f"Al sub-agente '{agent_id}' le falta `description` en el frontmatter de {soul}: "
            f"es obligatoria en un sub-agente (es lo que lee el modelo para decidir a quién "
            f"delegar)."
        )
    if es_sub and (carpeta / EXT_DIRNAME).exists():
        raise ConfigError(
            f"{carpeta / EXT_DIRNAME}: un sub-agente no tiene extensiones propias (corre con "
            f"las tools del agente que delega). Movelas a la carpeta ext/ de ese agente o a "
            f"las compartidas (`app.ext_dirs`)."
        )

    delta: dict = {
        "id": agent_id,
        "name": meta.get("name") or agent_id,
        "description": "" if descripcion is None else descripcion,
        "system_prompt": cuerpo,
    }
    delta.update(config_raw)
    return delta


def _check_ids_unicos(principales: list[Path], subs: list[Path]) -> None:
    """Aborta si un id existe a la vez en ``main/`` y en ``sub/``.

    El registry y la delegación resuelven agentes por id: con dos carpetas del
    mismo nombre, una pisaría a la otra sin aviso.
    """
    from inaki.shared.errors import ConfigError

    por_id = {p.name: p for p in principales}
    repetidos = [(por_id[s.name], s) for s in subs if s.name in por_id]
    if not repetidos:
        return
    lineas = "\n".join(f"  {a}\n  {b}" for a, b in repetidos)
    raise ConfigError(
        "Hay agentes y sub-agentes con el mismo id (el id tiene que ser único):\n"
        f"{lineas}\nRenombrá una de las dos carpetas."
    )


def _check_layout_viejo(agents_dir: Path) -> None:
    """Aborta si quedan agentes con el layout de un YAML por agente.

    Sin esto, una instalación sin migrar arrancaría sin agentes y sin pista.
    """
    from inaki.shared.errors import ConfigError

    viejos = sorted(agents_dir.glob("*.yaml"))
    sub_viejo = agents_dir / "sub-agents"
    if not viejos and not sub_viejo.exists():
        return
    lineas = [f"  {p} → {agents_dir / MAIN_DIRNAME / p.name.split('.')[0]}/" for p in viejos]
    if sub_viejo.exists():
        lineas.append(f"  {sub_viejo}/<id>.yaml → {agents_dir / SUB_DIRNAME}/<id>/")
    raise ConfigError(
        "Config de agentes con el layout viejo (un YAML por agente):\n"
        + "\n".join(lineas)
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


def _render_default_global_yaml() -> str:
    """Serializa los defaults de las clases Pydantic como YAML con header."""
    defaults = {
        "app": AppConfig().model_dump(),
        "llm": LLMConfig().model_dump(),
        "embedding": EmbeddingConfig().model_dump(),
        "memories": MemoriesConfig().model_dump(),
        "chat_history": ChatHistoryConfig().model_dump(),
        "channels": ChannelsGlobalConfig().model_dump(),
        "skills": SkillsConfig().model_dump(),
        "tools": ToolsConfig().model_dump(),
        "scheduler": SchedulerConfig().model_dump(),
        "identity": IdentityConfig().model_dump(),
        "workspace": WorkspaceConfig().model_dump(),
        "transcription": TranscriptionConfig().model_dump(),
        "user": UserConfig().model_dump(),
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
    for canal in canales_registrados().values():
        for migracion in canal.migraciones:
            migracion(config_dir, agents_dir)
    migrate_secrets_into_main_layers(config_dir, agents_dir)
    migrate_photos_debug(config_dir)
    migrate_photos_enrollment_chats(config_dir)
    migrate_knowledge_token_budget(config_dir)
    migrate_digest_filename_agent_id(config_dir, agents_dir)
    migrate_voice_enabled_to_transcription(config_dir, agents_dir)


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

    capas = [config_dir / "global.yaml"]
    for directorio in (agents_dir / MAIN_DIRNAME, agents_dir / SUB_DIRNAME):
        capas.extend(c / CONFIG_FILENAME for c in listar_carpetas_de_agente(directorio))
    for capa in capas:
        _migrar_voice_enabled(yaml_rt, capa)


def _migrar_voice_enabled(yaml_rt: Any, path: Path) -> None:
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
    valores = {
        nombre: bloque["voice_enabled"]
        for nombre, bloque in channels.items()
        if isinstance(bloque, dict) and "voice_enabled" in bloque
    }
    if not valores:
        return
    if len({bool(v) for v in valores.values()}) > 1:
        logger.error(
            "Migración voice_enabled: %s tiene %s. La transcripción ya no se decide por "
            "canal sino por agente: borrá 'voice_enabled' de los canales y poné "
            "'transcription.enabled' con el valor que corresponda.",
            path,
            ", ".join(f"channels.{n}.voice_enabled={v}" for n, v in valores.items()),
        )
        return
    valor = bool(next(iter(valores.values())))
    for nombre in valores:
        del channels[nombre]["voice_enabled"]
    transcription = data.get("transcription")
    if isinstance(transcription, dict):
        transcription["enabled"] = valor
    else:
        data["transcription"] = {"enabled": valor}
    try:
        with path.open("w", encoding="utf-8") as fh:
            yaml_rt.dump(data, fh)
    except OSError as exc:
        logger.error("Migración voice_enabled: no se pudo escribir %s (%s)", path, exc)
        return
    logger.info(
        "Migración voice_enabled: quitado de %s en %s; escrito transcription.enabled: %s.",
        ", ".join(f"channels.{n}" for n in valores),
        path,
        str(valor).lower(),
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
    valor = photos["enrollment_chats"]
    faces = photos.get("faces")
    if faces is None:
        photos["faces"] = faces = {}
    if not isinstance(faces, dict):
        raise ConfigError(
            f"{global_yaml}: no se puede migrar photos.enrollment_chats a "
            f"photos.faces.enrollment_chats porque photos.faces no es un bloque."
        )
    if "enrollment_chats" in faces and faces["enrollment_chats"] != valor:
        raise ConfigError(
            f"{global_yaml}: photos.enrollment_chats ({valor}) y "
            f"photos.faces.enrollment_chats ({faces['enrollment_chats']}) dicen cosas "
            f"distintas. El campo se movió a photos.faces: borrá photos.enrollment_chats "
            f"y dejá en photos.faces.enrollment_chats el valor que querés."
        )
    faces["enrollment_chats"] = valor
    del photos["enrollment_chats"]
    with global_yaml.open("w", encoding="utf-8") as fh:
        yaml_rt.dump(data, fh)
    logger.warning(
        "Migración photos.enrollment_chats: se movió a photos.faces.enrollment_chats "
        "en %s (valor conservado: %s).",
        global_yaml,
        valor,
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


_DIGEST_FILENAME_VIEJO = "mem/digest_{channel}_{chat_id}.md"
_DIGEST_FILENAME_NUEVO = "mem/digest_{agent_id}_{channel}_{chat_id}.md"


def migrate_digest_filename_agent_id(config_dir: Path, agents_dir: Path) -> None:
    """Migración one-shot: el default de ``memories.digest_filename`` ganó ``{agent_id}``.

    Los agentes comparten fichero de memoria y template global, así que dos agentes con
    el mismo scope (el mismo chat privado, o la identidad de usuario) se pisaban el
    digest y uno leía recuerdos del otro (2026-11, ``digest-por-agente``). Solo se
    reescribe un valor IGUAL al literal del viejo default, en ``global.yaml`` y en cada
    capa de agente (incluidos los sub-agentes): un template propio puede ser deliberado
    y no se toca (el arranque avisa si carece de ``{agent_id}``). Un INFO por fichero.
    Idempotente; ruamel preserva los comentarios.
    """
    from ruamel.yaml import YAML

    yaml_rt = YAML()
    yaml_rt.preserve_quotes = True
    yaml_rt.width = 4096

    capas: list[Path] = [config_dir / "global.yaml"]
    for directorio in (agents_dir, agents_dir / "sub-agents"):
        if directorio.is_dir():
            capas.extend(
                p for p in sorted(directorio.glob("*.yaml")) if not p.name.endswith(".secrets.yaml")
            )
    for capa in capas:
        if not capa.is_file():
            continue
        data = yaml_rt.load(capa.read_text(encoding="utf-8")) or {}
        memories = data.get("memories") if isinstance(data, dict) else None
        if (
            not isinstance(memories, dict)
            or memories.get("digest_filename") != _DIGEST_FILENAME_VIEJO
        ):
            continue
        memories["digest_filename"] = _DIGEST_FILENAME_NUEVO
        with capa.open("w", encoding="utf-8") as fh:
            yaml_rt.dump(data, fh)
        logger.info(
            "Migración memories.digest_filename: %s → %s en %s (el digest ahora es por agente).",
            _DIGEST_FILENAME_VIEJO,
            _DIGEST_FILENAME_NUEVO,
            capa,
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

    bloque = secrets_doc.get("tool_config")
    if not bloque:
        return  # nada que migrar

    # 1) Escribir el archivo nuevo PRIMERO (datos a salvo antes de limpiar).
    try:
        with store_path.open("w", encoding="utf-8") as f:
            yaml_rt.dump({"tool_config": bloque}, f)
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

    pares: list[tuple[Path, Path]] = [
        (config_dir / "global.secrets.yaml", config_dir / "global.yaml")
    ]
    for directorio in (agents_dir, agents_dir / "sub-agents"):
        if not directorio.is_dir():
            continue
        for secrets_path in sorted(directorio.glob("*.secrets.yaml")):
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
            pares.append((secrets_path, principal))

    tool_config_ya_migrado = (config_dir / "tool_config.yaml").exists()

    for secrets_path, principal_path in pares:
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
        bloque_varado = None
        if "tool_config" in secrets_doc:
            bloque = secrets_doc["tool_config"]
            del secrets_doc["tool_config"]
            if not tool_config_ya_migrado:
                bloque_varado = bloque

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

            _plegar_en(principal_doc, secrets_doc)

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

        if bloque_varado is not None:
            try:
                with secrets_path.open("w", encoding="utf-8") as f:
                    yaml_rt.dump({"tool_config": bloque_varado}, f)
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


def _plegar_en(destino: dict, origen: dict) -> None:
    """Deep merge in-place de ``origen`` sobre ``destino`` (``origen`` pisa).

    Muta ``destino`` en vez de construir un dict nuevo para no perder los
    comentarios que ruamel tiene colgados de la estructura original.
    """
    for key, value in origen.items():
        actual = destino.get(key)
        if isinstance(actual, dict) and isinstance(value, dict):
            _plegar_en(actual, value)
        else:
            destino[key] = value


class _HasChannels(Protocol):
    """Subset estructural de ``AgentConfig`` que ``ensure_user_channel_dirs``
    necesita. Declarado como Protocol para que tests puedan pasar stubs sin
    construir un ``AgentConfig`` completo."""

    channels: dict[str, dict[str, Any]]


def ensure_user_channel_dirs(inaki_home: Path, agent_configs: Iterable[_HasChannels]) -> None:
    """Crea ``<inaki_home>/users/{channel}/`` por cada canal configurado en cualquier agente.

    Soporta la convención de archivos per-user (ver ``RunAgentUseCase._read_user_context``).
    El operador no tiene que hacer ``mkdir`` manual: la primera vez que un agente
    declara, por ejemplo, ``channels.telegram``, se crea ``~/.inaki/users/telegram/``
    vacío. La discoverability sale gratis: ``ls ~/.inaki/users/`` muestra dónde van
    los archivos.

    Idempotente — se ejecuta en cada arranque del daemon (y en reloads). Errores
    de permisos no abortan el arranque: log warning y seguir. Si el canal no
    tiene humanos detrás (ej. broadcast interno) igual se crea el dir; aceptable
    porque el costo es nulo y evita lógica de "qué canal merece subdir".
    """
    base = inaki_home / "users"
    canales: set[str] = set()
    for cfg in agent_configs:
        canales.update(cfg.channels.keys())

    for canal in sorted(canales):
        path = base / canal
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning("No se pudo crear %s: %s", path, exc)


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


def _modelo_del_bloque(modelo: type[BaseModel], raiz: str) -> type[BaseModel] | None:
    """El modelo Pydantic del bloque ``raiz`` (desenvolviendo ``X | None``), o ``None``."""
    campo = modelo.model_fields.get(raiz)
    if campo is None:
        return None
    candidatos = get_args(campo.annotation) or (campo.annotation,)
    for tipo in candidatos:
        if isinstance(tipo, type) and issubclass(tipo, BaseModel):
            return tipo
    return None


def campos_solo_globales(raiz: str) -> frozenset[str]:
    """Campos del bloque ``raiz`` que existen en ``GlobalConfig`` y NO en su vista del agente.

    Un bloque que el agente declara con un modelo propio más chico que el global
    (``photos`` → ``AgentPhotosConfig``, solo ``scene``) es MIXTO: lo que falta en la
    vista del agente es del tier harness-global. Se deriva del schema, no de una
    lista, así que un campo nuevo queda clasificado solo. Vacío para los bloques en
    que el agente cubre todo el global (``llm``, ``delegation``) o que no son modelos.
    """
    del_agente = _modelo_del_bloque(AgentConfig, raiz)
    del_global = _modelo_del_bloque(GlobalConfig, raiz)
    if del_agente is None or del_global is None:
        return frozenset()
    return frozenset(del_global.model_fields) - frozenset(del_agente.model_fields)


def _check_campos_solo_globales(raw: dict, contexto: str) -> None:
    """Rechaza, en una capa de agente, los campos del arnés de un bloque mixto.

    Va sobre la capa CRUDA (el fichero del agente o su override de runtime): tras el
    merge, el agente hereda esos campos del global y ya no se distingue lo declarado
    de lo heredado. Sin este chequeo, ``assemble_agent_config`` los filtraría en
    silencio y el operador creería que su ``photos.faces`` aplica.
    """
    from inaki.shared.errors import ConfigError

    detalles = []
    for raiz in sorted(k for k in raw if isinstance(k, str)):
        bloque = raw[raiz]
        solo_globales = campos_solo_globales(raiz)
        if not solo_globales or not isinstance(bloque, dict):
            continue
        declarados = sorted(k for k in bloque if k in solo_globales)
        if not declarados:
            continue
        vista = _modelo_del_bloque(AgentConfig, raiz)
        pisables = sorted(vista.model_fields) if vista else []
        detalles.append(
            f"{', '.join(f'{raiz}.{k}' for k in declarados)} es config de nivel GLOBAL "
            f"(harness): va en config/global.yaml, acá no tiene efecto. Por agente solo "
            f"se pisa {', '.join(f'{raiz}.{k}' for k in pisables)}"
        )
    if detalles:
        raise ConfigError(f"{contexto}: {'; '.join(detalles)}.")


def _check_top_level(
    raw: dict, modelo: type[AgentConfig] | type[GlobalConfig], contexto: str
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

    conocidas = set(modelo.model_fields)
    desconocidas = [k for k in raw if isinstance(k, str) and k not in conocidas]
    if not desconocidas:
        return

    globales = set(GlobalConfig.model_fields) - conocidas
    detalles = []
    for clave in sorted(desconocidas):
        if clave in globales:
            detalles.append(
                f"'{clave}' es config de nivel GLOBAL (harness): va en config/global.yaml, "
                f"acá no tiene efecto"
            )
            continue
        parecidas = get_close_matches(clave, conocidas, n=1, cutoff=0.6)
        if parecidas:
            detalles.append(f"'{clave}' no existe ¿Quisiste decir '{parecidas[0]}'?")
            continue
        # Segunda pasada contra los campos del tier GLOBAL. La rama de arriba
        # exige match EXACTO, y `conocidas` son los campos del agente: un typo
        # sobre un bloque global (`schedulr:` en el config.yaml de un agente) no matcheaba
        # en ninguna de las dos y salía como "no existe" a secas — sin la
        # corrección Y sin el aviso de que, bien escrito, tampoco iría acá.
        parecidas_globales = get_close_matches(clave, sorted(globales), n=1, cutoff=0.6)
        if parecidas_globales:
            detalles.append(
                f"'{clave}' no existe ¿Quisiste decir '{parecidas_globales[0]}'? "
                f"— que además es config de nivel GLOBAL (harness): va en "
                f"config/global.yaml, acá no tiene efecto"
            )
            continue
        detalles.append(f"'{clave}' no existe")
    raise ConfigError(f"{contexto}: {'; '.join(detalles)}.")


def _parse_providers(merged: dict) -> dict[str, ProviderConfig]:
    """Construye el dict ``{key: ProviderConfig}`` desde el merged raw."""
    providers_raw = merged.get("providers") or {}
    if not isinstance(providers_raw, dict):
        from inaki.shared.errors import ConfigError

        raise ConfigError("El bloque 'providers:' debe ser un diccionario de entradas por vendor.")
    return {key: ProviderConfig(**(entry or {})) for key, entry in providers_raw.items()}


def _aplicar_runtime(
    base: dict, runtime: dict | None, modelo: type[AgentConfig] | type[GlobalConfig]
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

    _check_top_level(runtime, modelo, "override de runtime")
    if modelo is AgentConfig:
        _check_campos_solo_globales(runtime, "override de runtime")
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
    merged = _aplicar_runtime(_load_yaml_safe(config_dir / "global.yaml"), runtime, GlobalConfig)

    _check_legacy_shape(merged)
    _check_top_level(merged, GlobalConfig, "config/global.yaml")
    providers = _parse_providers(merged)

    app = AppConfig(**merged.get("app", {}))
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
    # `modelo_global` que registró su canal). No pasa por `_filter_channel_adapters`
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


def _check_presupuestos_de_delegacion_en_sub(raw: dict, agent_id: str, path: Path) -> None:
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

    bloque = raw.get("delegation")
    if not isinstance(bloque, dict):
        return
    declarados = sorted(k for k in DelegationConfig.model_fields if k in bloque)
    if not declarados:
        return
    raise ConfigError(
        f"Config inválida para el sub-agente '{agent_id}' ({path}): "
        f"{', '.join(f'delegation.{k}' for k in declarados)} no tiene efecto en un "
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


def _vista_del_agente(merged: dict, raiz: str) -> dict:
    """El bloque ``raiz`` mergeado, sin los campos del arnés que el agente heredó del global.

    Quita SOLO ``campos_solo_globales(raiz)``: un typo sigue llegando al modelo, que
    tiene ``extra="forbid"`` y lo rechaza. Filtrar por "lo que el modelo conoce"
    tragaría el typo en silencio. Que el agente no los DECLARE lo garantiza
    ``_check_campos_solo_globales`` antes del merge.
    """
    bloque = merged.get(raiz) or {}
    solo_globales = campos_solo_globales(raiz)
    return {k: v for k, v in bloque.items() if k not in solo_globales}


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
            AgentPhotosConfig(**_vista_del_agente(merged, "photos"))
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
    es_sub: bool = False,
) -> AgentConfig | None:
    """
    Carga y mergea la config de un agente:
      global_raw → extra_base → agents/{main,sub}/{id}/ → runtime

    ``agents_dir`` es la raíz de agentes; ``es_sub`` elige entre ``main/`` y
    ``sub/``. El delta del agente lo arma ``leer_delta_de_agente`` desde su
    carpeta (``SOUL.md`` + ``config.yaml``).

    ``extra_base`` son los defaults de rol (ej. sub-agentes, ver ``SUBAGENT_DEFAULTS``):
    pisan a ``global_raw`` pero el YAML explícito del agente sigue pisando por encima.

    ``runtime`` es la capa de overrides en memoria de ESTE agente (``config set``):
    gana sobre todo lo demás. La capa runtime-global ya viene dentro de ``global_raw``.

    Retorna ``None`` solo si la carpeta NO EXISTE (caso legítimo: el caller
    pregunta por un agente que no está). Una config presente pero inválida
    levanta ``ConfigError`` y aborta el arranque: ver el comentario en el except.
    """
    carpeta = agents_dir / (SUB_DIRNAME if es_sub else MAIN_DIRNAME) / agent_id

    if not carpeta.is_dir():
        logger.warning("Config del agente '%s' no encontrada: %s", agent_id, carpeta)
        return None

    agent_raw = leer_delta_de_agente(carpeta, es_sub=es_sub)
    # Avisos de cada canal sobre el YAML CRUDO, ANTES del chequeo de top-level: si
    # este aborta, el operador necesita leer también cuál es el path válido.
    for canal in canales_registrados().values():
        if canal.validar_raw is not None:
            canal.validar_raw(agent_id, agent_raw)
    # Sobre el fichero CRUDO del agente, antes del merge: tras mergear ya no se
    # puede distinguir lo que el agente declaró de lo que heredó del global.
    _check_top_level(agent_raw, AgentConfig, str(carpeta))
    _check_campos_solo_globales(agent_raw, str(carpeta))

    if extra_base is not None:
        global_raw = _deep_merge(global_raw, extra_base)

    # Merge: global como base, agente como override
    merged = _aplicar_runtime(_deep_merge(global_raw, agent_raw), runtime, AgentConfig)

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
            f"Config inválida para el agente '{agent_id}' ({carpeta}): "
            f"falta la clave obligatoria {exc}"
        ) from exc
    except ValueError as exc:
        from inaki.shared.errors import ConfigError

        raise ConfigError(
            f"Config inválida para el agente '{agent_id}' ({carpeta}): {exc}"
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
    ``leer_delta_de_agente``. Un mismo id en ``main/`` y ``sub/`` aborta: el registry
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
        runtime_por_agente: Mapping[str, dict] | None = None,
    ) -> None:
        # `runtime_por_agente`: capa de overrides en memoria por id, SOLO para los agentes
        # regulares. Los sub-agentes no la reciben: heredan el LLM ya pisado del caller en
        # la delegación (`build_ephemeral_child`).
        runtime_por_agente = runtime_por_agente or {}
        self._agents: dict[str, AgentConfig] = {}
        self._sub_agent_ids: set[str] = set()
        self._sub_agent_raw: dict[str, dict] = {}
        self._ext_privados: dict[str, Path] = {}

        if not agents_dir.exists():
            logger.warning("Directorio de agentes no encontrado: %s", agents_dir)
            return

        _check_layout_viejo(agents_dir)
        principales = listar_carpetas_de_agente(agents_dir / MAIN_DIRNAME)
        subs = listar_carpetas_de_agente(agents_dir / SUB_DIRNAME)
        _check_ids_unicos(principales, subs)

        for carpeta in principales:
            agent_id = carpeta.name
            cfg = load_agent_config(
                agent_id, agents_dir, global_raw, runtime=runtime_por_agente.get(agent_id)
            )
            if cfg is not None:
                self._agents[agent_id] = cfg
                if (carpeta / EXT_DIRNAME).is_dir():
                    self._ext_privados[agent_id] = carpeta / EXT_DIRNAME
                logger.debug("Agente '%s' cargado: %s", agent_id, cfg.name)

        # Defaults de rol (SUBAGENT_DEFAULTS) inyectados como capa de prioridad
        # más baja: la carpeta del sub-agente (explícita) y global_raw siguen
        # pisando por encima — ver `load_agent_config(extra_base=...)`.
        extra_base = resolve_inherit(SUBAGENT_DEFAULTS, global_raw)
        for carpeta in subs:
            agent_id = carpeta.name
            raw_delta = leer_delta_de_agente(carpeta, es_sub=True)
            _check_presupuestos_de_delegacion_en_sub(raw_delta, agent_id, carpeta)
            cfg = load_agent_config(
                agent_id, agents_dir, global_raw, extra_base=extra_base, es_sub=True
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
        for canal in canales_registrados().values():
            if canal.validar_agentes is not None:
                canal.validar_agentes(regular_agents)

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

    def ext_privado(self, agent_id: str) -> Path | None:
        """El ``ext/`` privado de un agente principal, o ``None`` si no tiene."""
        return self._ext_privados.get(agent_id)

    def agents_with_channel(self, channel_type: str) -> list[AgentConfig]:
        return [
            a
            for id, a in self._agents.items()
            if id not in self._sub_agent_ids and channel_type in a.channels
        ]
