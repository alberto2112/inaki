"""IdentificarUseCase — quién es el remitente de una puerta y el canje de tokens.

Es lo que consume la compuerta de un canal: ``resolver`` (¿quién es?),
``is_blocked`` (¿callarse?), ``redeem`` (vincular la puerta con un token) y ``unlink``.

``redeem`` encadena: limitador → canje atómico en ``identity.db`` → reetiquetado →
aviso por las demás puertas. Los dos últimos pasos corren FUERA de la transacción
del canje: si fallan se loguean y el vínculo sigue vigente (el reetiquetado se
reintenta al arrancar; ver ``RelabelLinkUseCase.retry_pending``).

El texto del token NUNCA se loguea ni viaja en una excepción.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from inaki.identity.domain.token import hash_token
from inaki.identity.domain.user import User, Link
from inaki.identity.ports import IMessageDelivery, IIdentityStore, ILinkRelabeler
from inaki.identity.rate_limit import RedemptionLimiter, Clock
from inaki.kernel.domain.identity import ResolvedUser
from inaki.shared.errors import RedemptionsExhaustedError, InvalidTokenError
from inaki.shared.identity import looks_like_token

logger = logging.getLogger(__name__)

_INVALID_TOKEN_MESSAGE = "Token inválido o vencido."


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _resolved(user: User) -> ResolvedUser:
    return ResolvedUser(
        user_id=user.id,
        name=user.name,
        role=user.role,
        agents=tuple(sorted(user.agents)) if user.agents is not None else None,
    )


class IdentifyUseCase:
    def __init__(
        self,
        *,
        store: IIdentityStore,
        limiter: RedemptionLimiter,
        relabeler: ILinkRelabeler,
        delivery: IMessageDelivery,
        clock: Clock = _now_utc,
    ) -> None:
        self._store = store
        self._limiter = limiter
        self._relabeler = relabeler
        self._delivery = delivery
        self._clock = clock

    async def resolver(self, channel: str, external_id: str) -> ResolvedUser | None:
        """El usuario dueño de la puerta, o ``None`` si no hay vínculo o está revocado."""
        return await self._store.resolver(channel, external_id)

    async def is_blocked(self, channel: str, external_id: str) -> bool:
        """``True`` si la puerta agotó sus canjes fallidos: el canal debe callarse."""
        return self._limiter.is_blocked(channel, external_id)

    async def redeem(
        self, token: str, channel: str, external_id: str, label: str, *, agent_id: str
    ) -> ResolvedUser:
        """Vincula la puerta al dueño del token.

        Lanza ``RedemptionsExhaustedError`` (sin validar el token) si la puerta ya agotó sus
        intentos, y ``InvalidTokenError`` si el token no sirve; solo esto último suma
        un fallo.
        """
        # Reservar ANTES del await: el intento cuenta como fallo mientras se valida, así
        # una ráfaga concurrente desde la misma puerta no supera el tope.
        mark = self._limiter.reserve(channel, external_id)
        if mark is None:
            raise RedemptionsExhaustedError("Demasiados intentos fallidos: probá más tarde.")
        if not looks_like_token(token):
            raise InvalidTokenError(_INVALID_TOKEN_MESSAGE)
        try:
            user, link = await self._store.redeem_atomic(
                hash_token(token), channel, external_id, label, self._clock()
            )
        except InvalidTokenError:
            raise
        except BaseException:
            # Un fallo del almacén (no del token) no se le cobra a la puerta.
            self._limiter.release(channel, external_id, mark)
            raise
        self._limiter.release(channel, external_id, mark)
        await self._relabel(link)
        await self._warn(user, link, agent_id)
        return _resolved(user)

    async def unlink(self, channel: str, external_id: str) -> bool:
        """Borra el vínculo de la puerta. ``False`` si no existía."""
        return await self._store.unlink(channel, external_id)

    async def _relabel(self, link: Link) -> None:
        try:
            full = await self._relabeler.execute(link)
        except Exception:
            logger.exception(
                "Falló el reetiquetado del vínculo %s:%s; el vínculo sigue vigente y "
                "se reintentará al arrancar.",
                link.channel,
                link.external_id,
            )
            return
        if not full:
            logger.warning(
                "Reetiquetado incompleto del vínculo %s:%s; se reintentará al arrancar.",
                link.channel,
                link.external_id,
            )

    async def _warn(self, user: User, new_value: Link, agent_id: str) -> None:
        """Avisa por cada OTRA puerta del usuario: es la alarma ante un token robado."""
        try:
            links = await self._store.list_links(user.id)
        except Exception:
            logger.warning(
                "No se pudieron listar las puertas de '%s' para avisar.", user.id, exc_info=True
            )
            return
        label = f" ({new_value.label})" if new_value.label else ""
        text = (
            f"Se vinculó una puerta nueva a tu usuario: {new_value.channel}{label}. "
            "Si no fuiste vos, pedile a un operador que la desvincule."
        )
        for other in links:
            if (other.channel, other.external_id) == (new_value.channel, new_value.external_id):
                continue
            target = f"{other.channel}:{other.external_id}"
            try:
                await self._delivery.send(target, text, agent_id=agent_id)
            except Exception as exc:
                logger.warning(
                    "No se pudo avisar de la puerta nueva por %s (el vínculo sigue vigente): %s",
                    target,
                    exc,
                )
