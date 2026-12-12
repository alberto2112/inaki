"""Ports del módulo de identidad."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from inaki.identity.domain.token import TokenDeRegistro
from inaki.identity.domain.usuario import Usuario, Vinculo
from inaki.kernel.domain.identity import Rol, UsuarioResuelto


@runtime_checkable
class IIdentityStore(Protocol):
    """Almacén de usuarios, tokens y vínculos. Sin caché: cada lectura va a disco."""

    async def crear_usuario(self, usuario: Usuario) -> None:
        """Alta. Lanza ``UsuarioYaExisteError`` si el slug ya existe."""
        ...

    async def obtener_usuario(self, usuario_id: str) -> Usuario | None: ...

    async def listar_usuarios(self) -> list[Usuario]: ...

    async def revocar_usuario(self, usuario_id: str, ahora: datetime) -> None:
        """Marca al usuario como revocado. Lanza ``UsuarioNoEncontradoError`` si no existe."""
        ...

    async def borrar_usuario(self, usuario_id: str) -> None:
        """Borra al usuario con sus tokens y vínculos, en una transacción.

        Lanza ``UsuarioNoEncontradoError`` si no existe."""
        ...

    async def renombrar_usuario(self, usuario_id: str, nombre: str) -> None:
        """Lanza ``UsuarioNoEncontradoError`` si no existe."""
        ...

    async def cambiar_rol(self, usuario_id: str, rol: Rol) -> None:
        """Lanza ``UsuarioNoEncontradoError`` si no existe."""
        ...

    async def fijar_agentes(self, usuario_id: str, agentes: frozenset[str] | None) -> None:
        """``None`` = todos los agentes. Lanza ``UsuarioNoEncontradoError`` si no existe."""
        ...

    async def contar_operadores_activos(self) -> int:
        """Operadores no revocados."""
        ...

    async def emitir_token(self, token: TokenDeRegistro) -> None:
        """Guarda el token e invalida el pendiente anterior de ese usuario, atómicamente.

        Lanza ``UsuarioNoEncontradoError`` si el usuario no existe."""
        ...

    async def invalidar_token(self, sha256: str, ahora: datetime) -> None:
        """Marca el token como invalidado si seguía pendiente. Idempotente; no falla si no existe."""
        ...

    async def canjear_atomico(
        self, sha256: str, canal: str, id_externo: str, etiqueta: str, ahora: datetime
    ) -> tuple[Usuario, Vinculo]:
        """Consume el token y crea el vínculo en UNA transacción.

        Lanza ``TokenInvalidoError`` si el token no existe, venció, ya se usó, fue
        invalidado, su usuario está revocado o ``(canal, id_externo)`` ya tiene dueño;
        en todos esos casos el token NO se consume."""
        ...

    async def resolver(self, canal: str, id_externo: str) -> UsuarioResuelto | None:
        """Usuario dueño de la puerta, o ``None`` si no hay vínculo o está revocado."""
        ...

    async def listar_vinculos(self, usuario_id: str) -> list[Vinculo]: ...

    async def marcar_reetiquetado(self, canal: str, id_externo: str, ahora: datetime) -> None: ...

    async def desvincular(self, canal: str, id_externo: str) -> bool:
        """Borra el vínculo. ``False`` si no existía."""
        ...

    async def listar_pendientes_reetiquetado(self) -> list[Vinculo]:
        """Vínculos sin ``reetiquetado_en`` de usuarios no revocados."""
        ...


@runtime_checkable
class IReetiquetadorDeVinculo(Protocol):
    """Completa el reetiquetado de un vínculo recién creado."""

    async def execute(self, vinculo: Vinculo) -> bool:
        """``True`` si el reetiquetado quedó completo (y marcado en el almacén)."""
        ...


@runtime_checkable
class IEntregaDeMensajes(Protocol):
    """Entrega un texto por una puerta de un usuario (el aviso de vínculo nuevo)."""

    async def enviar(self, destino: str, texto: str, *, agent_id: str) -> None:
        """``destino`` es ``"<canal>:<id_externo>"``. No debe persistir en el historial."""
        ...
