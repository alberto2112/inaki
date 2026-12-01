"""Wiring del módulo identity: config → almacén, use cases y tool ``users``.

Único fichero del módulo con permiso para importar ``inaki.config``: acá se mapea
``IdentityConfig`` a ``IdentitySettings``. Identidad es harness-global: el composition
root llama a ``build_identity`` UNA vez y reparte el resultado; la tool ``users`` se
construye por agente (``build_users_tool``) sobre el MISMO ``ManageUsersUseCase``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from pathlib import Path

from inaki.config import IdentityConfig
from inaki.identity.adapters.entrega_por_canal import EntregaPorCanal
from inaki.identity.adapters.sqlite_identity_store import SqliteIdentityStore
from inaki.identity.ports import IEntregaDeMensajes, IIdentityStore, IReetiquetadorDeVinculo
from inaki.identity.rate_limit import LimitadorDeCanjes
from inaki.identity.settings import IdentitySettings
from inaki.identity.tools.users_tool import UsersTool
from inaki.identity.use_cases.identificar import IdentificarUseCase
from inaki.identity.use_cases.manage_users import ManageUsersUseCase
from inaki.identity.use_cases.reetiquetar import ReetiquetarVinculoUseCase
from inaki.kernel.ports.channel_port import IChannelSender
from inaki.kernel.ports.identity_port import IReetiquetadorDeIdentidad


def build_identity_settings(cfg: IdentityConfig) -> IdentitySettings:
    return IdentitySettings(
        db_filename=cfg.db_filename,
        token_ttl_invitacion_hours=cfg.token_ttl_invitacion_hours,
        token_ttl_autoservicio_minutes=cfg.token_ttl_autoservicio_minutes,
        canjes_fallidos_por_hora=cfg.canjes_fallidos_por_hora,
    )


@dataclass(frozen=True)
class Identity:
    """Las piezas harness-globales de la identidad, sobre un único ``identity.db``."""

    settings: IdentitySettings
    store: IIdentityStore
    manage: ManageUsersUseCase
    identificar: IdentificarUseCase
    limitador: LimitadorDeCanjes


def build_identity(
    cfg: IdentityConfig,
    *,
    reetiquetador: IReetiquetadorDeVinculo,
    entrega: IEntregaDeMensajes,
) -> Identity:
    """Identidad completa del daemon: gestión, identificación y canje con su limitador."""
    settings = build_identity_settings(cfg)
    store = SqliteIdentityStore(settings)
    limitador = LimitadorDeCanjes(
        maximo_fallidos=settings.canjes_fallidos_por_hora, ventana=timedelta(hours=1)
    )
    return Identity(
        settings=settings,
        store=store,
        manage=ManageUsersUseCase(store=store, settings=settings),
        identificar=IdentificarUseCase(
            store=store, limitador=limitador, reetiquetador=reetiquetador, entrega=entrega
        ),
        limitador=limitador,
    )


def build_identity_cli(cfg: IdentityConfig) -> ManageUsersUseCase:
    """Gestión de usuarios para ``inaki users``: solo ``identity.db``, sin daemon.

    No reetiqueta ni avisa (eso ocurre en el canje, que corre en el daemon), así que el
    alta funciona con el daemon parado."""
    settings = build_identity_settings(cfg)
    return ManageUsersUseCase(store=SqliteIdentityStore(settings), settings=settings)


def build_users_tool(
    manage: ManageUsersUseCase, *, sender: IChannelSender, agent_id: str
) -> UsersTool:
    """La tool ``users`` de UN agente, sobre el use case global compartido."""
    return UsersTool(manage=manage, sender=sender, agent_id=agent_id)


def build_entrega(sender: IChannelSender) -> IEntregaDeMensajes:
    """La entrega de avisos de identidad sobre el sender de canales (el router)."""
    return EntregaPorCanal(sender)


def build_reetiquetar_vinculo(
    identity: Identity,
    *,
    reetiquetadores: dict[str, IReetiquetadorDeIdentidad],
    users_dir: str | Path,
) -> ReetiquetarVinculoUseCase:
    """El reetiquetado de vínculos, sobre el almacén de ``identity`` y un reetiquetador por agente."""
    return ReetiquetarVinculoUseCase(
        reetiquetadores=reetiquetadores, users_dir=users_dir, store=identity.store
    )
