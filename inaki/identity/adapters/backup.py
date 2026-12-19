"""How ``identity.db`` is cut for a backup.

- ``tokens`` (registration tokens) are credentials: a pending one, restored elsewhere,
  would still let someone link an account. Sensitive.
- When cutting, ``usuarios`` keeps only the users in ``sel.users`` (the ones the selected
  agents' data names; the caller fills it from the other stores' closures) and their
  ``agentes`` access list (JSON array; ``NULL`` = all agents) is narrowed to the selected
  agents, so the package never grants access to an agent it does not hold. ``NULL`` becomes
  the explicit selected list; a list with none of them becomes ``[]`` (no access).
- ``vinculos`` of those users travel, except the ``gateway`` ones: paired devices do not
  travel.
"""

from __future__ import annotations

from inaki.shared.backup_spec import DatabaseSpec, TableRule

_USER_IN_SEL = "usuario_id IN (SELECT id FROM sel.users)"

_NARROW_NULL = (
    "UPDATE usuarios SET agentes = (SELECT json_group_array(id) FROM sel.agents) "
    "WHERE agentes IS NULL"
)
_NARROW_LIST = (
    "UPDATE usuarios SET agentes = ("
    "SELECT json_group_array(value) FROM ("
    "SELECT j.value AS value FROM json_each(usuarios.agentes) AS j "
    "WHERE j.value IN (SELECT id FROM sel.agents) ORDER BY j.key)) "
    "WHERE agentes IS NOT NULL"
)

IDENTITY_BACKUP_SPEC = DatabaseSpec(
    kind="identity",
    tables=(
        TableRule(
            "usuarios",
            keep="id IN (SELECT id FROM sel.users)",
            rewrite=(_NARROW_NULL, _NARROW_LIST),
        ),
        TableRule("vinculos", keep=f"{_USER_IN_SEL} AND canal != 'gateway'"),
        TableRule(
            "tokens",
            keep=_USER_IN_SEL,
            sensitive="1",
            sensitive_label="{n} token(s) de registro",
        ),
    ),
)
