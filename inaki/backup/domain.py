"""What an export is made of: the sources the composition root collects and the manifest.

The backup module never decides WHERE an instance keeps its data: the composition root
reads the effective config and hands over an ``ExportPlan`` with absolute source paths and
the path each one takes inside the ZIP (its ``arcname``). Table knowledge stays in the
module that owns the table: a database arrives with an optional ``scrub`` callable written
by that module.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

FORMAT_VERSION = 1
"""Version of the ZIP layout and ``manifest.json``. An importer refuses a newer one."""

MANIFEST_NAME = "manifest.json"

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
        scrub: Optional cleanup applied to the snapshot before it is packed.
        tier: ``data`` (always) or ``cache`` (only with ``include_caches``).
    """

    kind: str
    path: Path
    arcname: str
    scrub: Scrubber | None = None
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


@dataclass(frozen=True)
class ExportResult:
    """What the export produced."""

    path: Path
    size: int
    entries: int
    omissions: list[Omission]
    warnings: list[str]
