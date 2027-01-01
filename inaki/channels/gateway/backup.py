"""How ``gateway.db`` is cut for a backup.

Always (sensitive tier off or on):

- ``dispositivos``: the token hashes of paired phones. Sensitive, and useless without the
  TLS key the pairing pinned (which does not travel either): the phones pair again.
- ``eventos`` / ``meta`` / ``leidos``: the SSE replay buffer (short retention), its
  sequence counter and the read marks that point into it. Never travel: after a move the
  buffer is meaningless and a stale ``ultimo_seq`` would hide new messages.
- ``herramientas_dispositivo`` / ``dispositivos_sesion``: what each device announced and the
  devices of each chat. Useless without the devices, which announce again when they connect.

When cutting, sessions belong to their agent and everything else follows the kept
sessions. Sessions, session instructions, unread marks, folders and the file index travel;
a cut leaves out the folders with no kept session (their names would tell what was there).
"""

from __future__ import annotations

from inaki.shared.backup_spec import ClosureQuery, DatabaseSpec, TableRule

_AGENT = "agent_id IN (SELECT id FROM sel.agents)"
_KEPT_SESSION = "session_id IN (SELECT session_id FROM sesiones)"
# Closures run on the UNCUT snapshot, so "kept" is spelled out against the agents.
_OWN_SESSION = f"session_id IN (SELECT session_id FROM sesiones WHERE {_AGENT})"
_OWN_FILE = f"{_AGENT} AND (session_id IS NULL OR {_OWN_SESSION})"
# Runs after ``carpeta_sesiones`` is cut, so only kept sessions count.
_HOLDS_KEPT_SESSION = (
    "EXISTS (SELECT 1 FROM carpeta_sesiones c "
    "WHERE c.usuario_id = carpetas.usuario_id AND c.carpeta_id = carpetas.carpeta_id)"
)
_ALL = "1"

GATEWAY_BACKUP_SPEC = DatabaseSpec(
    kind="gateway",
    tables=(
        TableRule("sesiones", keep=_AGENT),
        TableRule("marcas_no_leido", keep=_KEPT_SESSION),
        TableRule("instrucciones_sesion", keep=_KEPT_SESSION),
        TableRule("carpeta_sesiones", keep=_KEPT_SESSION),
        TableRule("carpetas", keep=_HOLDS_KEPT_SESSION),
        TableRule("ficheros", keep=f"{_AGENT} AND (session_id IS NULL OR {_KEPT_SESSION})"),
        # A device pairs with the instance through a gateway vinculo, and those never
        # travel in a cut: its devices would pair with nobody, so a cut keeps none.
        TableRule(
            "dispositivos",
            keep="0",
            sensitive=_ALL,
            sensitive_label="{n} fila(s) de dispositivos",
        ),
        # What a device announced and which ones a chat uses: both name devices that do not
        # travel. The apps announce again when they connect.
        TableRule(
            "herramientas_dispositivo",
            never=_ALL,
            never_label="{n} fila(s) de herramientas_dispositivo",
        ),
        TableRule(
            "dispositivos_sesion", never=_ALL, never_label="{n} fila(s) de dispositivos_sesion"
        ),
        TableRule("eventos", never=_ALL, never_label="{n} fila(s) de eventos"),
        TableRule("meta", never=_ALL, never_label="{n} fila(s) de meta"),
        TableRule("leidos", never=_ALL, never_label="{n} fila(s) de leidos"),
    ),
    closures=(
        ClosureQuery("users", f"SELECT usuario_id FROM sesiones WHERE {_AGENT}"),
        ClosureQuery("users", f"SELECT usuario_id FROM ficheros WHERE {_OWN_FILE}"),
        ClosureQuery("paths", f"SELECT ruta FROM ficheros WHERE {_OWN_FILE}"),
    ),
)
