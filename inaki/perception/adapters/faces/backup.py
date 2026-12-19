"""How ``faces.db`` travels in a backup: whole or not at all.

The registry has no agent column (people are harness-global), so it cannot be cut: the
caller includes it or leaves it out, and a cut applies no rule to it.
"""

from __future__ import annotations

from inaki.shared.backup_spec import DatabaseSpec

FACES_BACKUP_SPEC = DatabaseSpec(kind="faces", tables=(), cuttable=False)
