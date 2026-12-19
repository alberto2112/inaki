"""Declarative description of how a database is cut for a backup.

Each module that owns a SQLite store describes, next to its DDL, which rows are never
exported, which are sensitive, which belong to an agent, and what must be rewritten so a
partial copy stays coherent. The backup engine (``inaki/backup/slicing.py``) reads these
VOs; this file is stdlib-only so modules and the backup package can both import it.

Rule order, per ``TableRule`` (rules run in tuple order, parents before children):

1. ``keep`` (only when cutting): DELETE every row that does NOT match. It runs first, so
   what follows (and its counts) only sees the selected agents' rows; a cut reports no
   count for a rule without ``keep``, since that table spans every agent.
2. ``never``: DELETE the rows. They never travel.
3. ``sensitive``: with the sensitive tier on, the matching rows are first copied to the
   sensitive database, then DELETED from the plain copy.
4. ``rewrite`` (only when cutting): UPDATE/DELETE statements run as written.
5. ``vec`` (only when cutting): the vec0 index is rebuilt with the ids still in its base
   table (vec0 internal rowids never carry over).

SQL fragments are WHERE clauses over ``table``. They may read the attached selection
schema ``sel`` (``sel.agents(id)``, ``sel.users(id)``). User data is never interpolated
into them: agent and user names only reach SQL through the ``sel`` tables.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass


@dataclass(frozen=True)
class VecIndex:
    """A vec0 virtual table (the rule's ``table``) keyed by a TEXT id of a base table."""

    key_column: str
    base_table: str
    base_key: str


@dataclass(frozen=True)
class TableRule:
    """What happens to one table. See the module docstring for the order.

    ``sensitive_label`` / ``never_label`` are note templates (Spanish, user-facing) for the
    removed rows. ``{n}`` is the row count and ``{ids}`` the sorted, comma-separated values
    of ``id_column`` (empty ``id_column`` → no ``{ids}``). An empty label emits no note.
    """

    table: str
    keep: str | None = None
    sensitive: str | None = None
    never: str | None = None
    rewrite: tuple[str, ...] = ()
    vec: VecIndex | None = None
    sensitive_label: str = ""
    never_label: str = ""
    id_column: str = ""


@dataclass(frozen=True)
class ClosureQuery:
    """A one-column SELECT run read-only on the snapshot with ``sel`` attached.

    ``name`` says what the values are: ``users`` (identity ids the data names) and
    ``paths`` (workspace files the kept rows point at) are known.

    ``parse`` turns each selected value into the values it holds (a history row's content
    into the attachment paths its grammar lines name). A ``label`` makes the closure a
    report: the export lists its values as omitted (``{n}`` and ``{ids}`` placeholders),
    for rows a selected agent created that the cut leaves out.
    """

    name: str
    sql: str
    parse: Callable[[str], Iterable[str]] | None = None
    label: str = ""


@dataclass(frozen=True)
class DatabaseSpec:
    """The slicing rules of one kind of database.

    ``cuttable=False`` marks a harness-global store with no agent column: it travels whole
    or not at all, and a cut leaves it untouched.
    """

    kind: str
    tables: tuple[TableRule, ...]
    closures: tuple[ClosureQuery, ...] = ()
    cuttable: bool = True
