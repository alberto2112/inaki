"""Turns the effective config of an instance into an ``ExportPlan``.

Composition root on purpose: knowing where every piece of data lives means knowing every
module (the config keys, the keyless databases, the gateway listener, the extension
folders), and handing each database the scrubber its owning module wrote. The backup
module only receives absolute paths.

Paths always come from the EFFECTIVE config (validated with the startup loader), never
from assumptions: a real home names its databases ``context.db`` or ``../mem/x.db``.
"""

from __future__ import annotations

import os
import socket
from collections.abc import Callable, Iterable
from pathlib import Path

from inaki import __version__
from inaki.app.instance_files import (
    BACKGROUND_TASKS_DB,
    FACES_DB,
    TELEGRAM_FILES_DB,
    data_db_path,
)
from inaki.backup.domain import (
    DatabaseSource,
    ExportPlan,
    FileSource,
    Omission,
    TreeSource,
)
from inaki.backup.files import is_junk
from inaki.channels.gateway.backup import scrub_gateway_for_backup
from inaki.channels.gateway.config import GatewayListenerConfig
from inaki.channels.gateway.files import THUMBS_DIRNAME
from inaki.config import AgentConfig, AgentRegistry, GlobalConfig
from inaki.config.loader import EXT_DIRNAME, MAIN_DIRNAME, SUB_DIRNAME, list_agent_dirs
from inaki.extensions.loader import extensions_in
from inaki.identity.adapters.backup import scrub_identity_for_backup
from inaki.kernel._turn_pipeline import include_targets
from inaki.scheduler.adapters.backup import scrub_scheduler_for_backup

BACKUPS_DIRNAME = "backups"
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


def _under_any(path: Path, roots: Iterable[Path]) -> bool:
    """``True`` if ``path`` is one of ``roots`` or lies below one.

    Compared by FILE IDENTITY, not by spelling: on a case-insensitive filesystem (macOS)
    ``Secret.key`` and ``CONFIG/`` open ``secret.key`` and ``config/``, and ``resolve()``
    keeps the case as written. An include must not get past the rules by changing case.
    """
    existing = [r for r in roots if r.exists()]
    for candidate in (path, *path.parents):
        for root in existing:
            if candidate == root:
                return True
            try:
                if os.path.samefile(candidate, root):
                    return True
            except OSError:
                continue
    return False


def _per_agent_files(
    kind: str,
    global_path: str,
    agents: Iterable[AgentConfig],
    path_of: Callable[[AgentConfig], str],
    tier: str = "data",
) -> list[DatabaseSource]:
    """One source per distinct file of a per-agent kind.

    The global value is ``data/<kind>.db``; a file only some agent uses (physical
    isolation via its own ``db_filename``) is ``data/<kind>.<agent>.db``.
    """
    sources: dict[Path, DatabaseSource] = {}
    main = _resolved(global_path)
    if main.is_file():
        sources[main] = DatabaseSource(kind, main, f"data/{kind}.db", tier=tier)
    for cfg in agents:
        path = _resolved(path_of(cfg))
        if path in sources or not path.is_file():
            continue
        sources[path] = DatabaseSource(kind, path, f"data/{kind}.{cfg.id}.db", tier=tier)
    return list(sources.values())


def build_export_plan(
    home: Path,
    global_cfg: GlobalConfig,
    registry: AgentRegistry,
    *,
    include_caches: bool = False,
    output_dir: Path | None = None,
) -> ExportPlan:
    """The full-instance export plan (PR1: everything except the sensitive tier)."""
    home = home.resolve()
    output_dir = (output_dir or home / BACKUPS_DIRNAME).resolve()
    data_dir = _resolved(global_cfg.app.data_dir)
    agents = registry.list_all()
    omissions: list[Omission] = []
    warnings: list[str] = []

    # -- databases -------------------------------------------------------------
    databases: list[DatabaseSource] = []
    databases += _per_agent_files(
        "memories", global_cfg.memories.db_filename, agents, lambda c: c.memories.db_filename
    )
    databases += _per_agent_files(
        "history",
        global_cfg.chat_history.db_filename,
        agents,
        lambda c: c.chat_history.db_filename,
    )
    gateway_cfg = global_cfg.listener("gateway", GatewayListenerConfig) or GatewayListenerConfig()
    singles = [
        ("identity", global_cfg.identity.db_filename, scrub_identity_for_backup),
        ("scheduler", global_cfg.scheduler.db_filename, scrub_scheduler_for_backup),
        ("gateway", gateway_cfg.db_filename, scrub_gateway_for_backup),
        ("faces", data_db_path(global_cfg, FACES_DB), None),
        ("telegram_files", data_db_path(global_cfg, TELEGRAM_FILES_DB), None),
    ]
    for kind, raw_path, scrub in singles:
        path = _resolved(raw_path)
        if path.is_file():
            databases.append(DatabaseSource(kind, path, f"data/{kind}.db", scrub=scrub))
    if _resolved(data_db_path(global_cfg, BACKGROUND_TASKS_DB)).is_file():
        omissions.append(
            Omission(BACKGROUND_TASKS_DB, "transitorio: delegaciones en curso de esta máquina")
        )

    # -- caches (opt-in) -------------------------------------------------------
    databases += _per_agent_files(
        "embedding_cache",
        global_cfg.embedding.cache_filename,
        agents,
        lambda c: c.embedding.cache_filename,
        tier="cache",
    )
    knowledge_dir = _resolved(global_cfg.knowledge.db_dirname)
    if knowledge_dir.is_dir():
        for db in sorted(knowledge_dir.glob("*.db")):
            databases.append(
                DatabaseSource("knowledge", db.resolve(), f"knowledge/{db.name}", tier="cache")
            )
    trees: list[TreeSource] = []
    models_dir = _resolved(global_cfg.embedding.model_dirname)
    if models_dir.is_dir():
        trees.append(TreeSource("models", models_dir, f"models/{models_dir.name}", tier="cache"))
    thumbs = _resolved(gateway_cfg.db_filename).parent / THUMBS_DIRNAME
    if thumbs.is_dir():
        trees.append(TreeSource("gateway_thumbs", thumbs, f"data/{THUMBS_DIRNAME}", tier="cache"))

    # -- agents ----------------------------------------------------------------
    agents_dir = home / "agents"
    agent_dirs: list[Path] = []
    for subdir in (MAIN_DIRNAME, SUB_DIRNAME):
        for directory in list_agent_dirs(agents_dir / subdir):
            agent_dirs.append(directory.resolve())
            trees.append(
                TreeSource(
                    "agent" if subdir == MAIN_DIRNAME else "sub_agent",
                    directory,
                    f"agents/{subdir}/{directory.name}",
                    redact_yaml=frozenset({"config.yaml"}),
                )
            )

    # -- shared extensions (private ones travel inside their agent folder) -------
    ext_roots = [_resolved(d) for d in global_cfg.app.ext_dirs]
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
            trees.append(TreeSource("extension", folder, f"ext/{name}"))
    if seen_ext:
        warnings.append(
            "Las extensiones viajan sin sus dependencias de Python: instalalas en el destino."
        )

    # -- workspaces -----------------------------------------------------------
    workspaces: dict[str, str] = {}
    for label, raw in [("workspace", global_cfg.workspace.path)] + [
        (f"workspace.{cfg.id}", cfg.workspace.path) for cfg in agents
    ]:
        path = _resolved(raw)
        if str(path) in workspaces.values() or not path.is_dir():
            continue
        workspaces[label] = str(path)
        trees.append(TreeSource("workspace", path, label))
    workspace_roots = [Path(p) for p in workspaces.values()]

    # -- what never travels inside a tree -------------------------------------------
    # A workspace may contain the home (``workspace.path: ~`` with ``--home ~/inaki2``) or
    # be the home itself: its walk must not pack the raw config, keys and databases next
    # to their redacted and scrubbed copies. ``walk`` applies each path only below a
    # tree's root, so an agent tree still packs although ``agents/`` is listed here.
    tls_dir = _resolved(gateway_cfg.tls_dir)
    background = _resolved(data_db_path(global_cfg, BACKGROUND_TASKS_DB))
    protected: list[Path] = [home / name for name in sorted(_KNOWN_HOME_ENTRIES)]
    protected += [data_dir, tls_dir, knowledge_dir, models_dir, thumbs, output_dir, *ext_roots]
    for db_path in [db.path for db in databases] + [background]:
        protected.append(db_path)
        protected += [db_path.with_name(db_path.name + s) for s in _SQLITE_SIDECARS]

    # -- config layers and @include targets --------------------------------------
    files: list[FileSource] = []
    global_yaml = home / "config" / "global.yaml"
    if global_yaml.is_file():
        files.append(FileSource("config", global_yaml, "config/global.yaml", redact_yaml=True))
    tree_roots = [tree.root.resolve() for tree in trees]
    seen_includes: set[Path] = set()
    for directory in agent_dirs:
        for md in _expanded_files(directory):
            for target in _include_targets_of(md, home, warnings):
                target = target.expanduser().resolve()
                if target in seen_includes:
                    continue
                seen_includes.add(target)
                if not target.is_file() or _under_any(target, tree_roots):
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
                    or _under_any(target, protected)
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
    if (home / _SECRET_KEY).is_file():
        omissions.append(Omission(_SECRET_KEY, "sensible"))
    if (home / "config" / _TOOL_CONFIG).is_file():
        omissions.append(Omission(f"config/{_TOOL_CONFIG}", "sensible"))
    if tls_dir.is_dir():
        omissions.append(Omission(str(tls_dir), "sensible: los dispositivos se re-emparejan"))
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
    packed = {db.path for db in databases}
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
            omissions.append(
                Omission(f"data/{entry.name}", "sensible: estado de extensiones u otros ficheros")
            )
    for entry in sorted(home.iterdir()):
        if entry.name in _KNOWN_HOME_ENTRIES or is_junk(entry.name):
            continue
        resolved = entry.resolve()
        if resolved == data_dir or resolved in packed:
            continue
        if any(_is_within(resolved, w) for w in workspace_roots):
            continue  # travels with its workspace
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
    )
