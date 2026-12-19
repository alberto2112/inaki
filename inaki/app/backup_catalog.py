"""What an instance holds, for choosing what to export (``inaki backup inspect``).

A view over the full export plan (``build_export_plan``), so the catalog and the export
agree on where every piece lives: the plan says which databases, folders and files exist,
the catalog adds sizes, per-agent row counts and the dependencies a partial choice should
consider, each with its reason.

Read-only: databases are opened with ``mode=ro`` and nothing is written. Extensions are
NOT imported (that runs user code): which extension provides a tool is known only when the
caller passes ``tool_owner`` (the daemon has its extensions loaded; the CLI does not).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path

from inaki.app.backup_plan import agent_known_users, build_export_plan
from inaki.backup.files import walk
from inaki.backup.selection import DATABASE_KINDS, GLOBAL_KINDS
from inaki.config import AgentRegistry, GlobalConfig
from inaki.shared.identity import USER_CHANNEL


@dataclass(frozen=True)
class Suggestion:
    """An item a choice probably needs, and why (``category``: sub_agent, database…)."""

    category: str
    id: str
    reason: str


@dataclass(frozen=True)
class CatalogItem:
    id: str
    size: int
    counts: dict[str, int] = field(default_factory=dict)
    suggests: tuple[Suggestion, ...] = ()


@dataclass(frozen=True)
class Catalog:
    agents: list[CatalogItem]
    sub_agents: list[CatalogItem]
    databases: list[CatalogItem]
    extensions: list[CatalogItem]
    workspaces: list[CatalogItem]
    config_size: int
    caches_size: int
    warnings: list[str]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _tree_size(root: Path, excluded: tuple[Path, ...], warnings: list[str]) -> int:
    unreadable: list[Path] = []
    total = sum(
        _size(path) for path, _ in walk(root, excluded, unreadable=unreadable) if path is not None
    )
    warnings += [f"No pude leer {entry}: su tamaño no se cuenta" for entry in unreadable]
    return total


def _db_size(path: Path) -> int:
    return _size(path) + _size(path.with_name(path.name + "-wal"))


def _grouped_counts(
    path: Path, sql: str, warnings: list[str], what: str, params: tuple[str, ...] = ()
) -> dict[str, int]:
    """``agent_id -> rows`` from a read-only query; an unreadable file is a warning."""
    try:
        conn = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        warnings.append(f"No pude abrir {what} para contar filas")
        return {}
    try:
        return {str(agent): int(n) for agent, n in conn.execute(sql, params) if agent is not None}
    except sqlite3.Error:
        warnings.append(f"No pude contar las filas de {what}")
        return {}
    finally:
        conn.close()


def build_catalog(
    home: Path,
    global_cfg: GlobalConfig,
    registry: AgentRegistry,
    *,
    tool_owner: Mapping[str, str] | None = None,
) -> Catalog:
    """Sizes, counts and dependency suggestions of everything a selection can name."""
    plan = build_export_plan(home, global_cfg, registry, include_caches=True)
    excluded = (*plan.protected, plan.output_dir)
    warnings: list[str] = []

    # -- per-agent rows in the shared files ------------------------------------------
    counts: dict[str, dict[str, int]] = {}
    users: dict[str, set[str]] = {}
    queries = {
        "history": "SELECT agent_id, COUNT(*) FROM history GROUP BY agent_id",
        "memories": "SELECT agent_id, COUNT(*) FROM memories WHERE deleted = 0 GROUP BY agent_id",
    }
    for db in plan.databases:
        sql = queries.get(db.kind)
        if sql is None or not db.path.is_file():
            continue
        for agent, n in _grouped_counts(db.path, sql, warnings, db.arcname).items():
            bucket = counts.setdefault(agent, {})
            bucket[db.kind] = bucket.get(db.kind, 0) + n
        if db.kind == "history":
            user_sql = (
                "SELECT agent_id, COUNT(DISTINCT identity_chat_id) FROM conversation_identity "
                "WHERE identity_channel = ? GROUP BY agent_id"
            )
            found = _grouped_counts(db.path, user_sql, warnings, db.arcname, (USER_CHANNEL,))
            for agent, n in found.items():
                if n:
                    users.setdefault(agent, set()).add("conversation_identity")
        if db.kind == "memories":
            user_sql = (
                "SELECT agent_id, COUNT(*) FROM memories WHERE channel = ? AND deleted = 0 "
                "GROUP BY agent_id"
            )
            found = _grouped_counts(db.path, user_sql, warnings, db.arcname, (USER_CHANNEL,))
            for agent, n in found.items():
                if n:
                    users.setdefault(agent, set()).add("memories")

    # -- agents and sub-agents ------------------------------------------------------
    subs = {cfg.id for cfg in registry.list_sub_agents()}
    trees = {tree.arcname: tree for tree in plan.trees}
    agents: list[CatalogItem] = []
    for cfg in registry.list_regular():
        tree = trees.get(f"agents/main/{cfg.id}")
        suggests: list[Suggestion] = []
        if cfg.delegation.enabled:
            targets = cfg.delegation.allowed_targets or sorted(subs)
            reason = (
                "delegation.allowed_targets"
                if cfg.delegation.allowed_targets
                else "delegation sin allowed_targets: puede delegar en todos"
            )
            suggests += [Suggestion("sub_agent", t, reason) for t in targets if t in subs]
        for job in ("consolidation", "reconciliation"):
            sub = getattr(cfg.memories, job).agent_id
            if sub and sub in subs:
                suggests.append(Suggestion("sub_agent", sub, f"memories.{job}.agent_id"))
        try:
            # Same rule the export uses to keep identity users: people/<user> folders and
            # the CLI user, then the users its conversations and memories name.
            named = agent_known_users(tree.root, cfg) if tree else set()
        except OSError:
            named = set()
            warnings.append(f"No pude leer la carpeta de {cfg.id}: sus usuarios no se cuentan")
        if named:
            suggests.append(
                Suggestion("database", "identity", "nombra usuarios (people/<usuario> o cli.user)")
            )
        elif cfg.id in users:
            suggests.append(
                Suggestion("database", "identity", "sus conversaciones tienen usuarios vinculados")
            )
        if tool_owner:
            for tool in [*cfg.tools.pinned, *(cfg.tools.allowed or [])]:
                if owner := tool_owner.get(tool):
                    suggests.append(Suggestion("extension", owner, f"provee la tool {tool}"))
        agents.append(
            CatalogItem(
                cfg.id,
                _tree_size(tree.root, excluded, warnings) if tree else 0,
                counts.get(cfg.id, {}),
                tuple(dict.fromkeys(suggests)),
            )
        )
    sub_agents = [
        CatalogItem(sub, _tree_size(tree.root, excluded, warnings) if tree else 0)
        for sub in sorted(subs)
        for tree in [trees.get(f"agents/sub/{sub}")]
    ]

    # -- databases, extensions, workspaces -------------------------------------------
    sizes: dict[str, int] = {}
    caches_size = 0
    for db in plan.databases:
        if db.tier == "cache":
            caches_size += _db_size(db.path)
        else:
            sizes[db.kind] = sizes.get(db.kind, 0) + _db_size(db.path)
    databases = [
        CatalogItem(
            kind,
            sizes[kind],
            suggests=(
                (Suggestion("database", kind, "global: viaja entera, con todas las personas"),)
                if kind in GLOBAL_KINDS
                else ()
            ),
        )
        for kind in DATABASE_KINDS
        if kind in sizes
    ]
    extensions = [
        CatalogItem(tree.arcname.removeprefix("ext/"), _tree_size(tree.root, excluded, warnings))
        for tree in plan.trees
        if tree.kind == "extension"
    ]
    workspaces = [
        CatalogItem(tree.arcname, _tree_size(tree.root, excluded, warnings))
        for tree in plan.trees
        if tree.kind == "workspace"
    ]
    caches_size += sum(
        _tree_size(tree.root, excluded, warnings) for tree in plan.trees if tree.tier == "cache"
    )
    config_size = sum(_size(f.path) for f in plan.files if f.kind == "config")
    return Catalog(
        agents,
        sub_agents,
        databases,
        extensions,
        workspaces,
        config_size,
        caches_size,
        [*plan.warnings, *warnings],
    )
