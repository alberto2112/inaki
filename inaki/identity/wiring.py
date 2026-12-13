"""Wiring del módulo identity: config → almacén, use cases y tool ``users``.

Único fichero del módulo con permiso para importar ``inaki.config``: acá se mapea
``IdentityConfig`` a ``IdentitySettings``. Identidad es harness-global: el composition
root llama a ``build_identity`` UNA vez y reparte el resultado; la tool ``users`` se
construye por agente (``build_users_tool``) sobre el MISMO ``ManageUsersUseCase``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Callable


from inaki.config import IdentityConfig
from inaki.identity.adapters.delivery_by_channel import ChannelDelivery
from inaki.identity.adapters.sqlite_identity_store import SqliteIdentityStore
from inaki.identity.ports import IMessageDelivery, IIdentityStore, ILinkRelabeler
from inaki.identity.rate_limit import RedemptionLimiter
from inaki.identity.settings import IdentitySettings
from inaki.identity.tools.users_tool import UsersTool
from inaki.identity.use_cases.identify import IdentifyUseCase
from inaki.identity.use_cases.manage_users import ManageUsersUseCase
from inaki.identity.use_cases.relabel import RelabelLinkUseCase
from inaki.kernel.ports.channel_port import IChannelSender
from inaki.kernel.ports.identity_port import IIdentityRelabeler


def build_identity_settings(cfg: IdentityConfig) -> IdentitySettings:
    return IdentitySettings(
        db_filename=cfg.db_filename,
        token_ttl_invitation_hours=cfg.token_ttl_invitacion_hours,
        token_ttl_self_service_minutes=cfg.token_ttl_autoservicio_minutes,
        failed_redemptions_per_hour=cfg.canjes_fallidos_por_hora,
    )


@dataclass(frozen=True)
class Identity:
    """Las piezas harness-globales de la identidad, sobre un único ``identity.db``."""

    settings: IdentitySettings
    store: IIdentityStore
    manage: ManageUsersUseCase
    identify: IdentifyUseCase
    limiter: RedemptionLimiter


def build_identity(
    cfg: IdentityConfig,
    *,
    relabeler: ILinkRelabeler,
    delivery: IMessageDelivery,
) -> Identity:
    """Identidad completa del daemon: gestión, identificación y canje con su limitador."""
    settings = build_identity_settings(cfg)
    store = SqliteIdentityStore(settings)
    limiter = RedemptionLimiter(
        max_failed=settings.failed_redemptions_per_hour, window=timedelta(hours=1)
    )
    return Identity(
        settings=settings,
        store=store,
        manage=ManageUsersUseCase(store=store, settings=settings),
        identify=IdentifyUseCase(
            store=store, limiter=limiter, relabeler=relabeler, delivery=delivery
        ),
        limiter=limiter,
    )


def build_identity_cli(cfg: IdentityConfig) -> ManageUsersUseCase:
    """Gestión de usuarios para ``inaki users``: solo ``identity.db``, sin daemon.

    No reetiqueta ni avisa (eso ocurre en el canje, que corre en el daemon), así que el
    alta funciona con el daemon parado."""
    settings = build_identity_settings(cfg)
    return ManageUsersUseCase(store=SqliteIdentityStore(settings), settings=settings)


def build_users_tool(
    manage: ManageUsersUseCase,
    *,
    sender: IChannelSender,
    agent_id: str,
    server_fingerprint: Callable[[], str | None],
) -> UsersTool:
    """La tool ``users`` de UN agente, sobre el use case global compartido."""
    return UsersTool(
        manage=manage, sender=sender, agent_id=agent_id, server_fingerprint=server_fingerprint
    )


def build_delivery(sender: IChannelSender) -> IMessageDelivery:
    """La entrega de avisos de identidad sobre el sender de canales (el router)."""
    return ChannelDelivery(sender)


def build_relabel_link(
    identity: Identity,
    *,
    relabelers: dict[str, IIdentityRelabeler],
) -> RelabelLinkUseCase:
    """El reetiquetado de vínculos, sobre el almacén de ``identity`` y un reetiquetador por agente."""
    return RelabelLinkUseCase(relabelers=relabelers, store=identity.store)
