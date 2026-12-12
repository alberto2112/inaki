"""ManageUsersUseCase — alta, tokens y administración de usuarios.

La capacidad se implementa UNA vez y la exponen la tool ``users`` y el CLI
``inaki users``. Solo toca ``identity.db``: no reetiqueta ni avisa (eso ocurre en el
canje, que corre en el daemon). ``unlink`` borra el vínculo y NO devuelve los
recuerdos a la conversación: ya son de la persona.

Los tokens que emite este use case son de ``invitacion`` (vida larga) salvo que quien
llama pida ``autoservicio`` (el token propio de la tool, vida corta).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta, timezone

from inaki.identity.domain.token import OrigenToken, TokenDeRegistro, TokenGenerado, generar_token
from inaki.identity.domain.usuario import Usuario, Vinculo, validar_slug
from inaki.identity.ports import IIdentityStore
from inaki.identity.rate_limit import Reloj
from inaki.identity.settings import IdentitySettings
from inaki.kernel.domain.identity import Rol
from inaki.shared.errors import UsuarioNoEncontradoError


def normalizar_agentes(valor: str | Iterable[str] | None) -> frozenset[str] | None:
    """La regla ÚNICA de los agentes de un usuario (CLI y tool pasan lo crudo acá).

    ``None``, ``""``, ``"todos"``, ``["todos"]`` o una lista vacía → ``None`` = todos
    los agentes. Un
    string se separa por comas (``"dev,ops"`` son dos agentes, no un set de letras).
    Si quedan solo separadores o blancos (``","``, ``[" "]``) es un error de tipeo:
    ``ValueError``, ni "todos" ni "ninguno" en silencio. Cada nombre es un ``str``.
    """
    if valor is None:
        return None
    crudos: list[object]
    if isinstance(valor, str):
        if valor.strip().lower() in ("", "todos"):
            return None
        crudos = list(valor.split(","))
    else:
        try:
            crudos = list(valor)
        except TypeError:
            raise ValueError("Los agentes van como lista de nombres o 'a,b'.") from None
        if not crudos or (
            len(crudos) == 1 and isinstance(crudos[0], str) and crudos[0].strip().lower() == "todos"
        ):
            return None
    if any(not isinstance(a, str) for a in crudos):
        raise ValueError("Los agentes tienen que ser nombres (texto).")
    nombres = frozenset(a.strip() for a in crudos if isinstance(a, str) and a.strip())
    if not nombres:
        raise ValueError("Lista de agentes vacía: nombrá al menos uno o usá 'todos'.")
    return nombres


def _ahora_utc() -> datetime:
    return datetime.now(timezone.utc)


class ManageUsersUseCase:
    def __init__(
        self, *, store: IIdentityStore, settings: IdentitySettings, reloj: Reloj = _ahora_utc
    ) -> None:
        self._store = store
        self._settings = settings
        self._reloj = reloj

    async def add(
        self,
        usuario_id: str,
        *,
        nombre: str | None = None,
        operador: bool = False,
        agentes: str | Iterable[str] | None = None,
    ) -> tuple[Usuario, TokenGenerado]:
        """Da de alta al usuario y emite su primer token (de invitación).

        ``agentes`` sigue ``normalizar_agentes``. Lanza ``ValueError`` si el slug o los
        agentes no son válidos y ``UsuarioYaExisteError`` si ya existe.
        """
        validar_slug(usuario_id)
        usuario = Usuario(
            id=usuario_id,
            nombre=nombre or usuario_id,
            rol=Rol.OPERADOR if operador else Rol.INVITADO,
            agentes=normalizar_agentes(agentes),
            creado_en=self._reloj(),
        )
        await self._store.crear_usuario(usuario)
        return usuario, await self.token(usuario_id)

    async def token(
        self, usuario_id: str, *, origen: OrigenToken = OrigenToken.INVITACION
    ) -> TokenGenerado:
        """Emite un token nuevo (invalida el pendiente anterior del usuario).

        Lanza ``UsuarioNoEncontradoError`` si no existe o está revocado.
        """
        usuario = await self.show(usuario_id)
        if usuario.revocado_en is not None:
            raise UsuarioNoEncontradoError(f"El usuario '{usuario_id}' está revocado.")
        ahora = self._reloj()
        if origen == OrigenToken.AUTOSERVICIO:
            vida = timedelta(minutes=self._settings.token_ttl_autoservicio_minutes)
        else:
            vida = timedelta(hours=self._settings.token_ttl_invitacion_hours)
        generado = generar_token()
        await self._store.emitir_token(
            TokenDeRegistro(
                sha256=generado.sha256,
                usuario_id=usuario_id,
                origen=origen,
                creado_en=ahora,
                expira=ahora + vida,
            )
        )
        return generado

    async def invalidar(self, token: TokenGenerado) -> None:
        """Invalida un token emitido que no se pudo entregar (nadie lo recibió)."""
        await self._store.invalidar_token(token.sha256, self._reloj())

    async def list(self) -> Sequence[Usuario]:
        return await self._store.listar_usuarios()

    async def show(self, usuario_id: str) -> Usuario:
        usuario = await self._store.obtener_usuario(usuario_id)
        if usuario is None:
            raise UsuarioNoEncontradoError(f"No existe el usuario '{usuario_id}'.")
        return usuario

    async def links(self, usuario_id: str) -> Sequence[Vinculo]:
        await self.show(usuario_id)
        return await self._store.listar_vinculos(usuario_id)

    async def unlink(self, canal: str, id_externo: str) -> bool:
        """Borra el vínculo. ``False`` si esa puerta no estaba vinculada."""
        return await self._store.desvincular(canal, id_externo)

    async def role(self, usuario_id: str, rol: Rol) -> None:
        await self._store.cambiar_rol(usuario_id, rol)

    async def agents(self, usuario_id: str, agentes: str | Iterable[str] | None) -> None:
        """Regla de ``normalizar_agentes`` (``None``/``"todos"`` = todos los agentes)."""
        await self._store.fijar_agentes(usuario_id, normalizar_agentes(agentes))

    async def rename(self, usuario_id: str, nombre: str) -> None:
        await self._store.renombrar_usuario(usuario_id, nombre)

    async def revoke(self, usuario_id: str) -> None:
        """Revoca al usuario: deja de resolver y de ser operador, al instante."""
        await self._store.revocar_usuario(usuario_id, self._reloj())

    async def remove(self, usuario_id: str) -> None:
        """Borra al usuario de ``identity.db`` (fila, tokens y vínculos) y libera su ID.

        No toca ``history`` ni ``memory``: lo ya reetiquetado con esta identidad queda
        con ese ``usuario_id`` y lo recupera quien se dé de alta con el mismo ID.
        Lanza ``UsuarioNoEncontradoError`` si no existe."""
        await self._store.borrar_usuario(usuario_id)

    async def contar_operadores(self) -> int:
        """Operadores activos (los revocados no cuentan); el arranque avisa si es 0."""
        return await self._store.contar_operadores_activos()
