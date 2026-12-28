"""How ``history.db`` and the memories database are cut for a backup.

Both files are shared by every agent (isolation is the ``agent_id`` column), so a
selective export keeps only the selected agents' rows. A full export applies no rule.

Memories: a row with ``agent_id IS NULL`` belongs to no agent and a soft-deleted row
(``deleted = 1``) is a tombstone; neither travels in a cut. The vec0 index is rebuilt from
the ids that stay (its internal rowids never carry over).
"""

from __future__ import annotations

from inaki.shared.attachment import attachment_paths
from inaki.shared.backup_spec import ClosureQuery, DatabaseSpec, TableRule, VecIndex
from inaki.shared.identity import USER_CHANNEL

_AGENT = "agent_id IN (SELECT id FROM sel.agents)"

HISTORY_BACKUP_SPEC = DatabaseSpec(
    kind="history",
    tables=(
        TableRule("history", keep=_AGENT),
        TableRule("agent_state", keep=_AGENT),
        TableRule("conversation_identity", keep=_AGENT),
        TableRule("conversation_instructions", keep=_AGENT),
        TableRule("message_face_metadata", keep=_AGENT),
    ),
    closures=(
        ClosureQuery(
            "users",
            "SELECT identity_chat_id FROM conversation_identity "
            f"WHERE identity_channel = '{USER_CHANNEL}' AND {_AGENT}",
        ),
        # Workspace files the kept rows name through the attachment grammar: with
        # ``workspace: referenced`` only these travel from a shared workspace.
        ClosureQuery(
            "paths",
            f"SELECT content FROM history WHERE {_AGENT} AND content LIKE '%@%'",
            parse=attachment_paths,
        ),
    ),
)

MEMORIES_BACKUP_SPEC = DatabaseSpec(
    kind="memories",
    tables=(
        TableRule("memories", keep=f"{_AGENT} AND deleted = 0"),
        TableRule(
            "memory_embeddings",
            vec=VecIndex(key_column="id", base_table="memories", base_key="id"),
        ),
    ),
    closures=(
        ClosureQuery(
            "users",
            "SELECT chat_id FROM memories "
            f"WHERE channel = '{USER_CHANNEL}' AND deleted = 0 AND {_AGENT}",
        ),
    ),
)
