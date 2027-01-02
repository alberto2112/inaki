"""Turns the effective config of an instance into an ``ExportPlan``.

Composition root on purpose: knowing where every piece of data lives means knowing every
module (the config keys, the keyless databases, the gateway listener, the extension
folders), and handing each database the spec its owning module wrote. The backup
module only receives absolute paths.

Paths always come from the EFFECTIVE config (validated with the startup loader), never
from assumptions: a real home names its databases ``context.db`` or ``../mem/x.db``.
"""

from __future__ import annotations

import socket
from collections.abc import Callable, Iterable
from dataclasses import replace
from pathlib import Path

from inaki import __version__
from inaki.app.instance_files import (
    BACKGROUND_TASKS_DB,
    FACES_DB,
    TELEGRAM_FILES_DB,
    data_db_path,
)
from inaki.backup.domain import (
    BACKUPS_DIRNAME,
    DatabaseSource,
    ExportPlan,
    FileSource,
    Omission,
    ReferencedRoot,
    SensitiveSource,
    TreeSource,
)
from inaki.backup.selection import DATABASE_KINDS, GLOBAL_KINDS, Selection
from inaki.backup.files import is_junk, under_any
from inaki.channels.cli.config import CliChannelConfig
from inaki.channels.gateway.backup import GATEWAY_BACKUP_SPEC
from inaki.channels.gateway.config import GatewayListenerConfig
from inaki.channels.gateway.files import THUMBS_DIRNAME
from inaki.channels.telegram.files.backup import TELEGRAM_FILES_BACKUP_SPEC
from inaki.config import AgentConfig, AgentRegistry, GlobalConfig
from inaki.shared.backup_spec import DatabaseSpec
from inaki.config.loader import EXT_DIRNAME, MAIN_DIRNAME, SUB_DIRNAME, list_agent_dirs
from inaki.extensions.loader import extensions_in
from inaki.identity.adapters.backup import IDENTITY_BACKUP_SPEC
from inaki.kernel._turn_pipeline import include_targets
from inaki.memory.adapters.backup import HISTORY_BACKUP_SPEC, MEMORIES_BACKUP_SPEC
from inaki.perception.adapters.faces.backup import FACES_BACKUP_SPEC
from inaki.scheduler.adapters.backup import SCHEDULER_BACKUP_SPEC
from inaki.shared.errors import BackupError

# Workspace folders that never travel, in any mode: chat attachments with a TTL (another
# user's files) and the workdirs of background delegations (swept at startup).
_TRANSIENT_WORKSPACE_DIRS = ("gateway/efimeras", "dwss")
_NO_AGENTS = "sin agentes elegidos: no hay filas que exportar"
_NOT_CHOSEN = "no elegida"
_SHARED_CACHE = (
    "caché compartida entre agentes: no se puede recortar a los elegidos; el destino la reconstruye"
)
_SQLITE_SIDECARS = ("-wal", "-shm", "-journal")
_TOOL_CONFIG = "tool_config.yaml"
_SECRET_KEY = "secret.key"
# Top-level entries of the home the plan accounts for; anything else is reported.
_KNOWN_HOME_ENTRIES = frozenset(
    {
        "config",
        "agents",
        "data",
        "ext",
        "knowledge",
        "models",
        BACKUPS_DIRNAME,
        "debug",
        _SECRET_KEY,
    }
)


def _resolved(path: str | Path) -> Path:
    return Path(path).expanduser().resolve()


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


# Arcname prefixes the plan uses for its own trees: an include can never land there.
_RESERVED_ARC_PREFIXES = ("workspace", "manifest.json")


def _expanded_files(agent_dir: Path) -> list[Path]:
    """The files whose text the runtime passes through ``expand_includes``.

    ``SOUL.md`` (the system prompt), ``channels/<type>.md`` and every ``hot.md`` of the
    entity folders — see ``RunAgentUseCase._read_entity_context``. Other ``.md`` (a digest,
    notes) are never expanded, so their ``@include`` lines mean nothing.
    """
    candidates = [agent_dir / "SOUL.md", *sorted((agent_dir / "channels").glob("*.md"))]
    for entity_root in ("people", "groups"):
        candidates += sorted((agent_dir / entity_root).rglob("hot.md"))
    return [p for p in candidates if p.is_file() and not p.is_symlink()]


def _include_targets_of(md: Path, home: Path, warnings: list[str]) -> list[Path]:
    """The clean ``@include`` targets of ``md``; an unreadable file is a warning."""
    try:
        # ``errors="replace"``: a stray non-UTF-8 byte must not abort the export; the
        # include lines themselves are ASCII.
        text = md.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        warnings.append(f"No pude leer {md}: {exc.strerror or exc}")
        return []
    return include_targets(text, str(home))


def _per_agent_files(
    kind: str,
    global_path: str,
    agents: Iterable[AgentConfig],
    path_of: Callable[[AgentConfig], str],
    tier: str = "data",
    spec: DatabaseSpec | None = None,
) -> list[DatabaseSource]:
    """One source per distinct file of a per-agent kind.

    The global value is ``data/<kind>.db``; a file only some agent uses (physical
    isolation via its own ``db_filename``) is ``data/<kind>.<agent>.db``.
    """
    sources: dict[Path, DatabaseSource] = {}
    main = _resolved(global_path)
    if main.is_file():
        sources[main] = DatabaseSource(kind, main, f"data/{kind}.db", spec=spec, tier=tier)
    for cfg in agents:
        path = _resolved(path_of(cfg))
        if path in sources or not path.is_file():
            continue
        sources[path] = DatabaseSource(kind, path, f"data/{kind}.{cfg.id}.db", spec=spec, tier=tier)
    return list(sources.values())


def _memories_file(cfg: AgentConfig) -> str:
    return cfg.memories.db_filename


def _history_file(cfg: AgentConfig) -> str:
    return cfg.chat_history.db_filename


def _embedding_cache_file(cfg: AgentConfig) -> str:
    return cfg.embedding.cache_filename


def _check_names(what: str, flag: str, chosen: frozenset[str] | None, known: set[str]) -> None:
    unknown = sorted((chosen or frozenset()) - known)
    if unknown:
        listed = ", ".join(sorted(known)) or "ninguno"
        raise BackupError(
            f"{what} inexistente: {', '.join(unknown)} ({flag}). Los que hay: {listed}."
        )


def _validate(selection: Selection, registry: AgentRegistry, extensions: set[str]) -> None:
    mains = {cfg.id for cfg in registry.list_regular()}
    subs = {cfg.id for cfg in registry.list_sub_agents()}
    for name in sorted((selection.agents or frozenset()) & subs):
        raise BackupError(f"'{name}' es un subagente: elegilo con --sub-agent, no con --agent.")
    for name in sorted((selection.sub_agents or frozenset()) & mains):
        raise BackupError(f"'{name}' es un agente principal: elegilo con --agent.")
    _check_names("Agente", "--agent", selection.agents, mains)
    _check_names("Subagente", "--sub-agent", selection.sub_agents, subs)
    _check_names("Base de datos", "--db", selection.databases, set(DATABASE_KINDS))
    _check_names("Extensión", "--ext", selection.extensions, extensions)


def agent_known_users(agent_dir: Path, cfg: AgentConfig) -> set[str]:
    """Users a selected agent names outside its databases: its ``people/<slug>`` folders
    and the identity of its CLI channel."""
    users = {
        entry.name
        for entry in (agent_dir / "people").glob("*")
        if entry.is_dir() and not entry.is_symlink() and not is_junk(entry.name)
    }
    cli = cfg.channel("cli", CliChannelConfig)
    if cli is not None and cli.user:
        users.add(cli.user)
    return users


def build_export_plan(
    home: Path,
    global_cfg: GlobalConfig,
    registry: AgentRegistry,
    *,
    include_caches: bool = False,
    output_dir: Path | None = None,
    selection: Selection | None = None,
) -> ExportPlan:
    """The export plan for ``selection`` (default: the whole instance).

    A subset of main agents makes the export cut every shared database to them; the
    other selectors only leave folders, files and databases out. Every name is checked
    against the instance first: an unknown one is a ``BackupError`` that lists the valid
    ones, never a silent empty export.
    """
    if registry.skipped:
        # Un agente que no cargó no se puede clasificar: saldría un backup incompleto que
        # parece entero.
        raise BackupError(
            f"No se exporta: la config de {', '.join(registry.skipped)} no carga y quedaría "
            "fuera del backup. Corregila y repetí (`inaki status` dice qué falla)."
        )
    selection = selection or Selection(caches=include_caches)
    include_caches = include_caches or selection.caches
    home = home.resolve()
    output_dir = (output_dir or home / BACKUPS_DIRNAME).resolve()
    data_dir = _resolved(global_cfg.app.data_dir)
    ext_roots = [_resolved(d) for d in global_cfg.app.ext_dirs]
    shared_ext: dict[str, Path] = {}
    for ext_dir in ext_roots:
        if ext_dir.is_dir():
            for name, folder in extensions_in(ext_dir).items():
                shared_ext.setdefault(name, folder)
    _validate(selection, registry, set(shared_ext))
    all_mains = {cfg.id for cfg in registry.list_regular()}
    if selection.agents is not None and selection.agents == all_mains and all_mains:
        # Naming every main agent is the same as naming none: nothing to cut.
        selection = replace(selection, agents=None)
    mains = [
        cfg
        for cfg in registry.list_regular()
        if selection.agents is None or cfg.id in selection.agents
    ]
    subs = [
        cfg
        for cfg in registry.list_sub_agents()
        if selection.sub_agents is None or cfg.id in selection.sub_agents
    ]
    chosen_ids = {cfg.id for cfg in mains} | {cfg.id for cfg in subs}
    cutting = selection.cuts_agents
    # Per-agent database files: a cut keeps the shared file and the selected agents' own.
    # Every agent's files are still KNOWN (``known_databases``): a database the selection
    # leaves out is protected and accounted for, never swept up as a loose file.
    every_agent = registry.list_all()
    agents = mains if cutting else every_agent
    kinds = selection.database_kinds()
    omissions: list[Omission] = []
    warnings: list[str] = []

    # -- databases -------------------------------------------------------------
    databases: list[DatabaseSource] = []
    data_databases: list[DatabaseSource] = []
    known_databases: list[DatabaseSource] = []
    for kind, global_path, path_of, db_spec in (
        ("memories", global_cfg.memories.db_filename, _memories_file, MEMORIES_BACKUP_SPEC),
        ("history", global_cfg.chat_history.db_filename, _history_file, HISTORY_BACKUP_SPEC),
    ):
        data_databases += _per_agent_files(kind, global_path, agents, path_of, spec=db_spec)
        known_databases += _per_agent_files(kind, global_path, every_agent, path_of)
    gateway_cfg = global_cfg.listener("gateway", GatewayListenerConfig) or GatewayListenerConfig()
    singles = [
        ("identity", global_cfg.identity.db_filename, IDENTITY_BACKUP_SPEC),
        ("scheduler", global_cfg.scheduler.db_filename, SCHEDULER_BACKUP_SPEC),
        ("gateway", gateway_cfg.db_filename, GATEWAY_BACKUP_SPEC),
        ("faces", data_db_path(global_cfg, FACES_DB), FACES_BACKUP_SPEC),
        ("telegram_files", data_db_path(global_cfg, TELEGRAM_FILES_DB), TELEGRAM_FILES_BACKUP_SPEC),
    ]
    for kind, raw_path, db_spec in singles:
        path = _resolved(raw_path)
        if path.is_file():
            data_databases.append(DatabaseSource(kind, path, f"data/{kind}.db", spec=db_spec))
    known_databases += data_databases
    no_rows: set[str] = set()
    not_chosen: set[str] = set()
    for db in data_databases:
        if db.kind not in kinds:
            not_chosen.add(db.kind)
            continue
        if cutting and not mains and db.spec is not None and db.spec.cuttable:
            no_rows.add(db.kind)
            continue
        databases.append(db)
    omissions += [Omission(kind, _NO_AGENTS) for kind in sorted(no_rows)]
    omissions += [Omission(kind, _NOT_CHOSEN) for kind in sorted(not_chosen)]
    # What the cut keeps in one file depends on rows of others (the users an agent's
    # history and memories name decide which identity users travel), so every store with
    # a spec is read for its closures, exported or not.
    closure_sources = tuple(db for db in data_databases if db.spec is not None)
    if cutting and any(db.kind in GLOBAL_KINDS for db in databases):
        warnings.append(
            "faces viaja entera: no se puede recortar por agente y nombra a todas las "
            "personas que reconoce, de todos los agentes."
        )
    if _resolved(data_db_path(global_cfg, BACKGROUND_TASKS_DB)).is_file():
        omissions.append(
            Omission(BACKGROUND_TASKS_DB, "transitorio: delegaciones en curso de esta máquina")
        )

    # -- caches (opt-in) -------------------------------------------------------
    embedding_caches = _per_agent_files(
        "embedding_cache",
        global_cfg.embedding.cache_filename,
        every_agent,
        _embedding_cache_file,
        tier="cache",
    )
    known_databases += embedding_caches
    if cutting:
        # Shared by agents and keyed by a hash of the text: no rows to cut by agent.
        omissions += [Omission(db.arcname, _SHARED_CACHE) for db in embedding_caches]
    else:
        databases += embedding_caches
    knowledge_dir = _resolved(global_cfg.knowledge.db_dirname)
    if knowledge_dir.is_dir():
        for index in sorted(knowledge_dir.glob("*.db")):
            databases.append(
                DatabaseSource(
                    "knowledge", index.resolve(), f"knowledge/{index.name}", tier="cache"
                )
            )
    trees: list[TreeSource] = []
    models_dir = _resolved(global_cfg.embedding.model_dirname)
    if models_dir.is_dir():
        trees.append(TreeSource("models", models_dir, f"models/{models_dir.name}", tier="cache"))
    thumbs = _resolved(gateway_cfg.db_filename).parent / THUMBS_DIRNAME
    if thumbs.is_dir():
        if cutting:
            # Thumbnails of every agent's gateway files: the destination rebuilds them.
            omissions.append(Omission(f"data/{THUMBS_DIRNAME}", _SHARED_CACHE))
        else:
            trees.append(
                TreeSource("gateway_thumbs", thumbs, f"data/{THUMBS_DIRNAME}", tier="cache")
            )

    # -- agents ----------------------------------------------------------------
    agents_dir = home / "agents"
    # Only a main agent's prompt files expand @include (a sub-agent's prompt is used as
    # written): those are the only ones scanned for include targets.
    main_dirs: list[Path] = []
    known_users: set[str] = set()
    by_id = {cfg.id: cfg for cfg in mains}
    for subdir in (MAIN_DIRNAME, SUB_DIRNAME):
        for directory in list_agent_dirs(agents_dir / subdir):
            if directory.name not in chosen_ids:
                continue
            if subdir == MAIN_DIRNAME:
                main_dirs.append(directory.resolve())
                if directory.name in by_id:
                    known_users |= agent_known_users(directory, by_id[directory.name])
            trees.append(
                TreeSource(
                    "agent" if subdir == MAIN_DIRNAME else "sub_agent",
                    directory,
                    f"agents/{subdir}/{directory.name}",
                    redact_yaml=frozenset({"config.yaml"}),
                )
            )

    # -- shared extensions (private ones travel inside their agent folder) -------
    seen_ext: dict[str, Path] = {}
    for ext_dir in ext_roots:
        if not ext_dir.is_dir():
            # The runtime already warns at startup; the default ``ext`` is often absent.
            continue
        for name, folder in extensions_in(ext_dir).items():
            if name in seen_ext:
                warnings.append(
                    f"Extensión '{name}' repetida en {folder.parent}: se exporta la de "
                    f"{seen_ext[name].parent} (la primera de app.ext_dirs)"
                )
                continue
            seen_ext[name] = folder
            if selection.extensions is None or name in selection.extensions:
                trees.append(TreeSource("extension", folder, f"ext/{name}"))
    if any(tree.kind == "extension" for tree in trees):
        warnings.append(
            "Las extensiones viajan sin sus dependencias de Python: instalalas en el destino."
        )

    # -- workspaces -----------------------------------------------------------
    # ``all`` packs each workspace whole; ``referenced`` packs a selected agent's own
    # workspace whole (only it writes there) and, from the shared one, only the files the
    # kept rows name (the export resolves them after cutting); ``none`` packs nothing.
    mode = selection.workspace_mode()
    workspaces: dict[str, str] = {}
    referenced: list[ReferencedRoot] = []
    candidates = [("workspace", global_cfg.workspace.path, True)] + [
        (f"workspace.{cfg.id}", cfg.workspace.path, False) for cfg in [*mains, *subs]
    ]
    for label, raw, shared in candidates if mode != "none" else []:
        path = _resolved(raw)
        if str(path) in workspaces.values() or not path.is_dir():
            continue
        workspaces[label] = str(path)
        if shared and mode == "referenced":
            referenced.append(ReferencedRoot(label, path))
        else:
            trees.append(TreeSource("workspace", path, label))
    all_workspace_roots = [Path(p) for p in workspaces.values()]
    workspace_roots = [t.root for t in trees if t.kind == "workspace"]

    # -- what never travels inside a tree -------------------------------------------
    # A workspace may contain the home (``workspace.path: ~`` with ``--home ~/inaki2``) or
    # be the home itself: its walk must not pack the raw config, keys and databases next
    # to their redacted and scrubbed copies. ``walk`` applies each path only below a
    # tree's root, so an agent tree still packs although ``agents/`` is listed here.
    tls_dir = _resolved(gateway_cfg.tls_dir)
    background = _resolved(data_db_path(global_cfg, BACKGROUND_TASKS_DB))
    protected: list[Path] = [home / name for name in sorted(_KNOWN_HOME_ENTRIES)]
    protected += [data_dir, tls_dir, knowledge_dir, models_dir, thumbs, output_dir, *ext_roots]
    protected += [root / sub for root in all_workspace_roots for sub in _TRANSIENT_WORKSPACE_DIRS]
    knowledge_indexes = [db.path for db in databases if db.kind == "knowledge"]
    for db_path in [db.path for db in known_databases] + knowledge_indexes + [background]:
        protected.append(db_path)
        protected += [db_path.with_name(db_path.name + s) for s in _SQLITE_SIDECARS]

    # -- config layers and @include targets --------------------------------------
    files: list[FileSource] = []
    global_yaml = home / "config" / "global.yaml"
    if selection.config and global_yaml.is_file():
        files.append(FileSource("config", global_yaml, "config/global.yaml", redact_yaml=True))
    tree_roots = [tree.root.resolve() for tree in trees]
    seen_includes: set[Path] = set()
    # The prompt files' @include targets are part of the configuration (S1): no config,
    # no includes.
    for directory in main_dirs if selection.config else []:
        for md in _expanded_files(directory):
            for target in _include_targets_of(md, home, warnings):
                target = target.expanduser().resolve()
                if target in seen_includes:
                    continue
                seen_includes.add(target)
                if not target.is_file() or under_any(target, tree_roots):
                    continue  # missing (the runtime skips it too) or already packed
                where = md.relative_to(home).as_posix()
                if not _is_within(target, home):
                    warnings.append(f"{where} incluye {target}, fuera del home: no se exporta")
                    continue
                rel = target.relative_to(home)
                top = rel.parts[0]
                if (
                    top.lower() in _KNOWN_HOME_ENTRIES
                    or top.lower().startswith(_RESERVED_ARC_PREFIXES)
                    or any(is_junk(part) for part in rel.parts)
                    or under_any(target, protected)
                ):
                    warnings.append(
                        f"{where} incluye {rel.as_posix()}: es parte de la instancia que no "
                        "viaja por un include (config, datos o claves); no se exporta así"
                    )
                    continue
                files.append(
                    FileSource(
                        "include",
                        target,
                        rel.as_posix(),
                        redact_yaml=target.suffix.lower() in (".yaml", ".yml"),
                    )
                )

    # -- what exists but does not travel -----------------------------------------
    sensitive: list[SensitiveSource] = []
    if (home / _SECRET_KEY).is_file():
        sensitive.append(SensitiveSource(_SECRET_KEY, "sensible", home / _SECRET_KEY, _SECRET_KEY))
    tool_config = home / "config" / _TOOL_CONFIG
    if tool_config.is_file():
        arc = f"config/{_TOOL_CONFIG}"
        sensitive.append(SensitiveSource(arc, "sensible", tool_config, arc))
    if tls_dir.is_dir():
        sensitive.append(
            SensitiveSource(
                str(tls_dir), "sensible: los dispositivos se re-emparejan", tls_dir, "gateway_tls"
            )
        )
    if (home / "debug").is_dir():
        omissions.append(Omission("debug", "nunca: trazas de diagnóstico de esta máquina"))
    source_paths: list[Path] = []
    for source in global_cfg.knowledge.sources:
        if source.path is None:
            continue
        source_path = _resolved(source.path)
        source_paths.append(source_path)
        if any(_is_within(source_path, w) for w in workspace_roots):
            continue  # travels with its workspace
        omissions.append(
            Omission(
                f"knowledge.sources[{source.id}]: {source_path}",
                "externo: son tus documentos; en el destino, copialos a la misma ruta o "
                "reapuntá la fuente",
            )
        )
    packed = {db.path for db in known_databases} | set(knowledge_indexes)
    if data_dir.is_dir():
        for entry in sorted(data_dir.iterdir()):
            resolved = entry.resolve()
            base = entry.name
            for suffix in _SQLITE_SIDECARS:
                base = base.removesuffix(suffix)
            if resolved in packed or (data_dir / base).resolve() in packed:
                continue
            if resolved in (background, tls_dir, thumbs, output_dir):
                continue
            if (data_dir / base).resolve() == background:
                continue
            arc = f"data/{entry.name}"
            sensitive.append(
                SensitiveSource(arc, "sensible: estado de extensiones u otros ficheros", entry, arc)
            )
    for entry in sorted(home.iterdir()):
        if entry.name in _KNOWN_HOME_ENTRIES or is_junk(entry.name):
            continue
        resolved = entry.resolve()
        if resolved == data_dir or resolved in packed:
            continue
        if any(_is_within(resolved, w) for w in all_workspace_roots):
            continue  # part of a workspace
        if any(_is_within(f.path.resolve(), resolved) for f in files):
            continue
        if any(_is_within(p, resolved) for p in source_paths):
            continue  # reported as a knowledge source
        omissions.append(Omission(entry.name, "no reconocido: Inaki no lo usa"))
    if any(db.kind == "history" for db in databases):
        warnings.append("El historial puede contener credenciales que alguien escribió en un chat.")

    return ExportPlan(
        home=home,
        output_dir=output_dir,
        host=socket.gethostname().split(".")[0] or "inaki",
        inaki_version=__version__,
        roots={
            "home": str(home),
            "data_dir": str(data_dir),
            "workspaces": workspaces,
            "ext_dirs": [str(d) for d in ext_roots],
            "knowledge_sources": {
                s.id: str(_resolved(s.path)) for s in global_cfg.knowledge.sources if s.path
            },
            "private_ext_dirname": EXT_DIRNAME,
        },
        databases=databases,
        trees=trees,
        files=files,
        omissions=omissions,
        warnings=warnings,
        include_caches=include_caches,
        protected=tuple(protected),
        selection=selection,
        agents=tuple(cfg.id for cfg in mains),
        known_users=tuple(sorted(known_users)),
        referenced_roots=tuple(referenced),
        sensitive=tuple(sensitive),
        closure_sources=closure_sources,
    )
