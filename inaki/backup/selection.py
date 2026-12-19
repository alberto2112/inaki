"""What a selective export carries: the user's choice, before it meets the instance.

Every selector defaults to "everything", so ``Selection()`` is the full export of PR1. A
subset only narrows: the composition root checks each name against the instance
(``inaki.app.backup_plan``) and the slicing engine cuts every shared database to the
selected agents.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

WorkspaceMode = Literal["all", "referenced", "none"]

#: Database kinds a user can name. Caches (embedding cache, knowledge indexes) are not
#: here: they follow ``caches``. ``background_tasks`` never travels.
DATABASE_KINDS: tuple[str, ...] = (
    "memories",
    "history",
    "identity",
    "scheduler",
    "gateway",
    "faces",
    "telegram_files",
)

#: Kinds that hold rows of every agent and no agent column: whole or nothing. With a
#: subset of agents they stay out unless named explicitly.
GLOBAL_KINDS: frozenset[str] = frozenset({"faces"})


@dataclass(frozen=True)
class Selection:
    """The user's choice. ``None`` in a set selector means "all of them"."""

    agents: frozenset[str] | None = None
    sub_agents: frozenset[str] | None = None
    config: bool = True
    databases: frozenset[str] | None = None
    workspace: WorkspaceMode | None = None
    extensions: frozenset[str] | None = None
    caches: bool = False
    sensitive: bool = False

    @property
    def is_full(self) -> bool:
        """True when nothing is narrowed: the export is the whole instance."""
        return (
            self.agents is None
            and self.sub_agents is None
            and self.config
            and self.databases is None
            and self.workspace in (None, "all")
            and self.extensions is None
        )

    @property
    def cuts_agents(self) -> bool:
        """True when the shared databases must be cut to a subset of main agents."""
        return self.agents is not None

    def workspace_mode(self) -> WorkspaceMode:
        """The explicit mode, or the default: everything with all agents, else referenced."""
        if self.workspace is not None:
            return self.workspace
        return "all" if self.agents is None else "referenced"

    def database_kinds(self) -> frozenset[str]:
        """Kinds that travel: the named ones, or the default set for this selection."""
        if self.databases is not None:
            return self.databases
        if self.agents is None:
            return frozenset(DATABASE_KINDS)
        return frozenset(DATABASE_KINDS) - GLOBAL_KINDS

    def to_manifest(self) -> dict[str, object]:
        """The ``selection`` block of the manifest (names only, never data)."""

        def names(value: frozenset[str] | None) -> list[str] | str:
            return "all" if value is None else sorted(value)

        return {
            "scope": "full" if self.is_full else "partial",
            "agents": names(self.agents),
            "sub_agents": names(self.sub_agents),
            "config": self.config,
            "databases": sorted(self.database_kinds()),
            "workspace": self.workspace_mode(),
            "extensions": names(self.extensions),
            "caches": self.caches,
            "sensitive": self.sensitive,
        }
