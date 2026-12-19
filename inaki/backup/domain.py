"""What an export is made of: the sources the composition root collects and the manifest.

The backup module never decides WHERE an instance keeps its data: the composition root
reads the effective config and hands over an ``ExportPlan`` with absolute source paths and
the path each one takes inside the ZIP (its ``arcname``). Table knowledge stays in the
module that owns the table: a database arrives with an optional ``DatabaseSpec`` written
by that module (``inaki.shared.backup_spec``) and the slicing engine applies it.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from inaki.backup.selection import Selection
from inaki.shared.backup_spec import DatabaseSpec

FORMAT_VERSION = 1
"""Version of the ZIP layout and ``manifest.json``. An importer refuses a newer one."""

MANIFEST_NAME = "manifest.json"
BACKUPS_DIRNAME = "backups"
"""Default output folder, under the home: excluded from every export, and the only folder
the daemon's retention cleans."""

Scrubber = Callable[[sqlite3.Connection], list[tuple[str, str]]]
"""Runs on a private snapshot of a database and removes what must not travel.

Returns one ``(what, reason)`` per thing it removed — never row contents, only what and
why (``reason`` is ``sensible`` or ``nunca``). Written by the module that owns the tables,
with plain types so it does not import this module; the backup module only calls it.
"""


@dataclass(frozen=True)
class DatabaseSource:
    """One SQLite file to snapshot.

    Attributes:
        kind: Data type (``memories``, ``history``, ``identity``…). Several files can share
            a kind when an agent isolates its data in its own file.
        path: Absolute path of the live database.
        arcname: Path inside the ZIP (``data/history.db``).
        spec: How the module cuts this database (never/sensitive/per-agent rules); ``None``
            packs the snapshot as is.
        tier: ``data`` (always) or ``cache`` (only with ``include_caches``).
    """

    kind: str
    path: Path
    arcname: str
    spec: DatabaseSpec | None = None
    tier: str = "data"


@dataclass(frozen=True)
class TreeSource:
    """A folder copied recursively under ``arcname`` (excluding junk, see ``files.py``).

    ``redact_yaml`` names files (relative to ``root``) that are YAML config layers: they are
    packed with every secret field removed instead of byte by byte.
    """

    kind: str
    root: Path
    arcname: str
    tier: str = "data"
    redact_yaml: frozenset[str] = frozenset()


@dataclass(frozen=True)
class FileSource:
    """A single file. ``redact_yaml`` marks it as a YAML config layer."""

    kind: str
    path: Path
    arcname: str
    tier: str = "data"
    redact_yaml: bool = False


@dataclass(frozen=True)
class Omission:
    """Something that exists but deliberately does not travel."""

    what: str
    reason: str


@dataclass(frozen=True)
class SensitiveSource:
    """A file or folder that only travels inside the encrypted vault (``secrets.enc``).

    Without the sensitive tier it is reported as ``Omission(what, reason)``, exactly as a
    plain omission; with it, its files go into the vault under ``arcname``.
    """

    what: str
    reason: str
    path: Path
    arcname: str


@dataclass(frozen=True)
class ReferencedRoot:
    """A workspace whose files travel only if a kept row names them (``referenced``)."""

    label: str
    root: Path


@dataclass(frozen=True)
class ExportPlan:
    """Everything one export packs, already resolved to absolute paths.

    ``protected`` lists paths that never travel inside a tree, whatever tree contains them:
    the instance's config, databases (and their sidecars), keys and the folders other
    sources already pack. It matters when a workspace contains the home.
    """

    home: Path
    output_dir: Path
    host: str
    inaki_version: str
    roots: dict[str, object]
    databases: list[DatabaseSource] = field(default_factory=list)
    trees: list[TreeSource] = field(default_factory=list)
    files: list[FileSource] = field(default_factory=list)
    omissions: list[Omission] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    include_caches: bool = False
    protected: tuple[Path, ...] = ()
    selection: Selection = field(default_factory=Selection)
    """What the user chose. A subset of main agents makes the export cut every database."""
    agents: tuple[str, ...] = ()
    """The selected main agents, resolved (every one when the selection names none)."""
    known_users: tuple[str, ...] = ()
    """Identity users the plan already knows the selected agents name (``people/<slug>``,
    ``channels.cli.user``); the databases' closures add the rest."""
    referenced_roots: tuple[ReferencedRoot, ...] = ()
    sensitive: tuple[SensitiveSource, ...] = ()
    closure_sources: tuple[DatabaseSource, ...] = ()
    """Every database with a spec that holds the selected agents' rows, exported or not:
    a cut reads their closures (users, paths) before cutting any file."""

    @property
    def cutting(self) -> bool:
        return self.selection.cuts_agents


@dataclass(frozen=True)
class ExportResult:
    """What the export produced."""

    path: Path
    size: int
    entries: int
    omissions: list[Omission]
    warnings: list[str]
