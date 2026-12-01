"""IdentificarUseCase — quién es el remitente de una puerta y el canje de tokens.

Es lo que consume la compuerta de un canal: ``resolver`` (¿quién es?),
``esta_bloqueado`` (¿callarse?) y ``canjear`` (vincular la puerta con un token).

``canjear`` encadena: limitador → canje atómico en ``identity.db`` → reetiquetado →
aviso por las demás puertas. Los dos últimos pasos corren FUERA de la transacción
del canje: si fallan se loguean y el vínculo sigue vigente (el reetiquetado se
reintenta al arrancar; ver ``ReetiquetarVinculoUseCase.reintentar_pendientes``).

El texto del token NUNCA se loguea ni viaja en una excepción.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from inaki.identity.domain.token import hashear_token
from inaki.identity.domain.usuario import Usuario, Vinculo
from inaki.identity.ports import IEntregaDeMensajes, IIdentityStore, IReetiquetadorDeVinculo
from inaki.identity.rate_limit import LimitadorDeCanjes, Reloj
from inaki.kernel.domain.identity import UsuarioResuelto
from inaki.shared.errors import CanjesAgotadosError, TokenInvalidoError
from inaki.shared.identity import parece_token

logger = logging.getLogger(__name__)

_MENSAJE_TOKEN_INVALIDO = "Token inválido o vencido."


def _ahora_utc() -> datetime:
    return datetime.now(timezone.utc)


def _resuelto(usuario: Usuario) -> UsuarioResuelto:
    return UsuarioResuelto(
        usuario_id=usuario.id,
        nombre=usuario.nombre,
        rol=usuario.rol,
        agentes=tuple(sorted(usuario.agentes)) if usuario.agentes is not None else None,
    )


class IdentificarUseCase:
    def __init__(
        self,
        *,
        store: IIdentityStore,
        limitador: LimitadorDeCanjes,
        reetiquetador: IReetiquetadorDeVinculo,
        entrega: IEntregaDeMensajes,
        reloj: Reloj = _ahora_utc,
    ) -> None:
        self._store = store
        self._limitador = limitador
        self._reetiquetador = reetiquetador
        self._entrega = entrega
        self._reloj = reloj

    async def resolver(self, canal: str, id_externo: str) -> UsuarioResuelto | None:
        """El usuario dueño de la puerta, o ``None`` si no hay vínculo o está revocado."""
        return await self._store.resolver(canal, id_externo)

    async def esta_bloqueado(self, canal: str, id_externo: str) -> bool:
        """``True`` si la puerta agotó sus canjes fallidos: el canal debe callarse."""
        return self._limitador.esta_bloqueado(canal, id_externo)

    async def canjear(
        self, token: str, canal: str, id_externo: str, etiqueta: str, *, agent_id: str
    ) -> UsuarioResuelto:
        """Vincula la puerta al dueño del token.

        Lanza ``CanjesAgotadosError`` (sin validar el token) si la puerta ya agotó sus
        intentos, y ``TokenInvalidoError`` si el token no sirve; solo esto último suma
        un fallo.
        """
        # Reservar ANTES del await: el intento cuenta como fallo mientras se valida, así
        # una ráfaga concurrente desde la misma puerta no supera el tope.
        marca = self._limitador.reservar(canal, id_externo)
        if marca is None:
            raise CanjesAgotadosError("Demasiados intentos fallidos: probá más tarde.")
        if not parece_token(token):
            raise TokenInvalidoError(_MENSAJE_TOKEN_INVALIDO)
        try:
            usuario, vinculo = await self._store.canjear_atomico(
                hashear_token(token), canal, id_externo, etiqueta, self._reloj()
            )
        except TokenInvalidoError:
            raise
        except BaseException:
            # Un fallo del almacén (no del token) no se le cobra a la puerta.
            self._limitador.liberar(canal, id_externo, marca)
            raise
        self._limitador.liberar(canal, id_externo, marca)
        await self._reetiquetar(vinculo)
        await self._avisar(usuario, vinculo, agent_id)
        return _resuelto(usuario)

    async def _reetiquetar(self, vinculo: Vinculo) -> None:
        try:
            completo = await self._reetiquetador.execute(vinculo)
        except Exception:
            logger.exception(
                "Falló el reetiquetado del vínculo %s:%s; el vínculo sigue vigente y "
                "se reintentará al arrancar.",
                vinculo.canal,
                vinculo.id_externo,
            )
            return
        if not completo:
            logger.warning(
                "Reetiquetado incompleto del vínculo %s:%s; se reintentará al arrancar.",
                vinculo.canal,
                vinculo.id_externo,
            )

    async def _avisar(self, usuario: Usuario, nuevo: Vinculo, agent_id: str) -> None:
        """Avisa por cada OTRA puerta del usuario: es la alarma ante un token robado."""
        try:
            vinculos = await self._store.listar_vinculos(usuario.id)
        except Exception:
            logger.warning(
                "No se pudieron listar las puertas de '%s' para avisar.", usuario.id, exc_info=True
            )
            return
        etiqueta = f" ({nuevo.etiqueta})" if nuevo.etiqueta else ""
        texto = (
            f"Se vinculó una puerta nueva a tu usuario: {nuevo.canal}{etiqueta}. "
            "Si no fuiste vos, pedile a un operador que la desvincule."
        )
        for otro in vinculos:
            if (otro.canal, otro.id_externo) == (nuevo.canal, nuevo.id_externo):
                continue
            destino = f"{otro.canal}:{otro.id_externo}"
            try:
                await self._entrega.enviar(destino, texto, agent_id=agent_id)
            except Exception as exc:
                logger.warning(
                    "No se pudo avisar de la puerta nueva por %s (el vínculo sigue vigente): %s",
                    destino,
                    exc,
                )
