from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from inaki.kernel.domain.conversation_state import ConversationState
from inaki.shared.identity import IdentityScope
from inaki.shared.message import Message, MessageDelivery, Role


@dataclass(frozen=True)
class ToolOutputArchive:
    """Output COMPLETO de un tool result cuyo ``content`` se persiste truncado.

    ``ref`` es la clave con la que la tool ``tool_output`` lo recupera: la genera
    el kernel (el ``tool_call_id`` no sirve, hay providers que lo reutilizan entre
    turnos, p. ej. ``call_dsml_0``) y viaja también en el marcador del ``content``
    truncado. Ver la nota ``tool-output-completo``.
    """

    ref: str
    content: str


@dataclass(frozen=True)
class PendingBatch:
    """Mensajes pendientes de consolidar que comparten una identidad.

    ``ids`` son TODAS las filas pendientes del lote (el rastro ``tool`` incluido);
    ``mensajes`` son esas mismas filas, en el mismo orden.
    """

    identity: IdentityScope
    ids: tuple[int, ...]
    messages: tuple[Message, ...]


class IHistoryStore(ABC):
    @abstractmethod
    async def append(
        self,
        agent_id: str,
        message: Message,
        channel: str = "",
        chat_id: str = "",
        *,
        full_output: ToolOutputArchive | None = None,
    ) -> int | None:
        """
        Persiste un mensaje en el historial del agente.

        Args:
            agent_id: Identificador del agente propietario del historial.
            message: Mensaje a persistir. Se aceptan ``Role.USER``, ``Role.ASSISTANT``
                y ``Role.TOOL`` (este último para el rastro de tool calls del feature
                persist-tool-calls); cualquier otro rol se ignora y retorna ``None``.
            channel: Canal de origen del mensaje (ej: ``"telegram"``, ``"cli"``).
                     Cadena vacía cuando el canal no aplica o no es relevante.
            chat_id: Identificador del chat dentro del canal (ej: ID de grupo Telegram).
                     Cadena vacía para chats privados o canales sin distinción de chat.
            full_output: Solo para un ``Role.TOOL`` cuyo ``content`` llega truncado:
                el output completo se guarda EN LA MISMA FILA, así que vive y muere
                con ella (``trim``/``clear`` lo borran sin purga aparte, y no hay
                referencias colgadas). Ver ``get_tool_output``.

        Returns:
            El ID autoincremental de la fila insertada, o ``None`` si el rol no
            se persiste (p. ej. tool_call). Útil para obtener el ``history_id``
            necesario al vincular metadata de fotos.
        """
        ...

    @abstractmethod
    async def get_tool_output(self, agent_id: str, ref: str) -> str | None:
        """Output completo archivado con ``append(..., full_output=...)``.

        Filtra por ``agent_id`` (un agente nunca lee el rastro de otro). ``None``
        cuando no está: la ref es inválida o su fila ya la borró ``trim``/``clear``
        — "no lo tengo", nunca "no existió".
        """
        ...

    @abstractmethod
    async def update_content(
        self,
        agent_id: str,
        message_id: int,
        new_content: str,
    ) -> bool:
        """Reemplaza el ``content`` de un mensaje existente del historial.

        Pensado para flujos donde un mensaje se persiste primero como placeholder
        (p. ej. el bloque ``@photo`` con un ``history_id`` reservado para asociar
        metadata de caras) y luego se enriquece con el contenido real una vez que el
        procesamiento asíncrono termina. Mantiene el ``id``, el ``created_at`` y
        el orden cronológico intactos — solo cambia el texto.

        Args:
            agent_id: Identificador del agente propietario (defensa en profundidad
                para evitar updates cross-agente).
            message_id: ID autoincremental del row a actualizar.
            new_content: Nuevo contenido a setear.

        Returns:
            ``True`` si se actualizó alguna fila, ``False`` si no se encontró el
            mensaje (por agent_id mismatch o id inexistente).
        """
        ...

    @abstractmethod
    async def load(
        self,
        agent_id: str,
        channel: str | None = None,
        chat_id: str | None = None,
        before_id: int | None = None,
    ) -> list[Message]:
        """
        Retorna los mensajes del historial (ventana en memoria si está configurada).

        Args:
            agent_id: Identificador del agente.
            channel: Si no es ``None``, filtra por canal exacto.
            chat_id: Si no es ``None``, filtra por chat_id exacto.
            before_id: Si no es ``None``, solo las filas ANTERIORES a esa (la ventana
                se cuenta desde ahí hacia atrás).

        Los mensajes ``encolado`` quedan afuera: el agente los lee por el drenaje.
        """
        ...

    @abstractmethod
    async def load_page(
        self,
        agent_id: str,
        channel: str,
        chat_id: str,
        before_id: int | None,
        limit: int,
    ) -> list[tuple[int, Message]]:
        """Una página del historial de UNA conversación, del mensaje más nuevo al más viejo.

        Devuelve ``(id_de_fila, mensaje)`` de hasta ``limit`` filas con id
        ESTRICTAMENTE menor que ``before_id`` (``None`` → desde el final). Consulta por
        rowid, sin la ventana ``max_messages``: es para que un cliente recorra el
        pasado, no para armar el contexto del LLM. Incluye el rastro protocolar
        (``tool`` y assistant con ``tool_calls``) tal cual: quien muestra decide qué ocultar.
        El id de la última fila sirve de ``before_id`` de la página siguiente.
        """
        ...

    @abstractmethod
    async def load_page_after(
        self,
        agent_id: str,
        channel: str,
        chat_id: str,
        after_id: int,
        limit: int,
    ) -> list[tuple[int, Message]]:
        """La página SIGUIENTE (más nueva) a ``after_id`` de UNA conversación.

        Devuelve ``(id_de_fila, mensaje)`` de las hasta ``limit`` filas con id ESTRICTAMENTE
        mayor que ``after_id`` MÁS CERCANAS a él (las que vienen justo después), listadas del
        más nuevo al más viejo —el mismo orden que ``load_page``—. Mismas reglas que
        ``load_page``: por rowid, sin la ventana ``max_messages``, con el rastro protocolar.
        El id de la primera fila sirve de ``after_id`` de la página más nueva siguiente.
        """
        ...

    @abstractmethod
    async def load_full(self, agent_id: str) -> list[Message]:
        """Retorna el historial completo activo."""
        ...

    @abstractmethod
    async def last_row_id(
        self,
        agent_id: str,
        channel: str = "",
        chat_id: str = "",
    ) -> int:
        """ID de la última fila persistida en el scope (0 si no hay ninguna).

        Baseline del cursor de drainage (in-flight-message-injection): el tool
        loop drena las filas ``role=user`` con id MAYOR a este valor. A
        diferencia de contar mensajes sobre ``load()`` (que aplica la ventana
        ``max_messages`` — el conteo dentro de una ventana deslizante LLENA no
        crece cuando entra un mensaje nuevo y expulsa otro), el rowid es
        monotónico e inmune a la ventana.
        """
        ...

    @abstractmethod
    async def load_user_messages_since(
        self,
        agent_id: str,
        after_id: int,
        channel: str = "",
        chat_id: str = "",
    ) -> tuple[int, list[Message]]:
        """Mensajes ``role=user`` del scope con id > ``after_id``, en orden.

        Primitiva del drainage in-flight: devuelve ``(nuevo_cursor, mensajes)``
        donde ``new_cursor`` es el id de la última fila devuelta — o
        ``after_id`` intacto si no hay filas nuevas. Consulta por rowid, NUNCA
        sobre la ventana ``max_messages`` (ver ``last_row_id``).

        Las filas ``encolado`` del scope entran SIEMPRE, también las anteriores al cursor
        (que no retrocede), y quedan leídas en la misma transacción. Cada mensaje trae su
        ``row_id`` y, en ``delivery``, el estado que tenía.
        """
        ...

    @abstractmethod
    async def take_waiting(
        self,
        agent_id: str,
        up_to_id: int,
        channel: str = "",
        chat_id: str = "",
        delivery: MessageDelivery = MessageDelivery.DEPOSITED,
    ) -> list[Message]:
        """Marca leídos los mensajes del scope en ese estado con id <= ``up_to_id``.

        Los devuelve con su ``row_id`` y el ``delivery`` que tenían. Los ``depositado`` ya están
        en el contexto del turno que arranca; los ``encolado`` no: los pone quien los toma.
        """
        ...

    @abstractmethod
    async def withdraw_queued(
        self, agent_id: str, channel: str, chat_id: str, client_message_ids: Sequence[str]
    ) -> list[tuple[int, str]] | None:
        """Borra del scope los mensajes ``encolado`` con esos ids de cliente.

        Devuelve ``(id de fila, client_message_id)`` de los borrados. ``None``, sin borrar
        nada, si el PRIMERO existe y ya no está encolado. Un id que no existe se ignora (el
        reintento es seguro) y uno posterior que ya se leyó se deja como está. Es atómico
        contra ``load_user_messages_since``: cada mensaje se lee o se retira, nunca ambas.
        """
        ...

    @abstractmethod
    async def enrich_queued(self, agent_id: str, message_id: int, content: str) -> bool:
        """Reemplaza el contenido de la fila SOLO si sigue ``encolado``; dice si lo hizo."""
        ...

    @abstractmethod
    async def last_queued_id(self, agent_id: str, channel: str = "", chat_id: str = "") -> int:
        """El id del último mensaje ``encolado`` del scope; ``0`` si no espera ninguno."""
        ...

    @abstractmethod
    async def retention_horizon(
        self,
        agent_id: str,
        channel: str | None = None,
        chat_id: str | None = None,
    ) -> datetime | None:
        """``created_at`` del mensaje MÁS ANTIGUO que sobrevive en el scope.

        ``None`` si el scope no tiene ninguna fila. Los filtros son los mismos
        de ``search`` —``None`` = sin filtrar, no ``""``— para que el horizonte
        acote exactamente lo que se buscó.

        Existe porque el historial NO es un registro completo del pasado: la
        consolidación llama ``trim()``, que **BORRA** filas. Una búsqueda vacía
        por debajo de este horizonte significa "no lo sé", no "no ocurrió" — y
        sin esta primitiva quien consulta el historial no puede notar la
        diferencia. Un agente que la ignora convierte la ausencia de evidencia
        en certeza (ver la nota ``search-history-retention-horizon``).
        """
        ...

    @abstractmethod
    async def search(
        self,
        agent_id: str,
        query: str | None = None,
        role: str | None = None,
        channel: str | None = None,
        chat_id: str | None = None,
        limit: int = 20,
    ) -> list[Message]:
        """Busca mensajes crudos del historial del agente por texto, rol y/o scope.

        Pensado para consultas puntuales ("¿qué se dijo sobre X?", "revisá la
        conversación con el chat Y") que devuelven los mensajes TAL CUAL, sin
        cargar toda la ventana en memoria ni pasar por el extractor de recuerdos.

        Siempre filtra por ``agent_id`` (aislamiento cross-agente, igual que el
        resto del port — un agente nunca ve el historial de otro).

        Args:
            agent_id: Identificador del agente. Filtro obligatorio.
            query: Subcadena a buscar en ``content`` (``LIKE %query%``,
                case-insensitive). ``None`` o vacío → sin filtro de texto.
            role: Si no es ``None``, filtra por rol exacto (``"user"`` / ``"assistant"``).
            channel: Si no es ``None``, filtra por canal exacto.
            chat_id: Si no es ``None``, apunta a UNA conversación. ``None`` →
                busca en todo el historial del agente.
            limit: Máximo de mensajes a devolver.

        Returns:
            Lista de ``Message`` (cada uno con su ``channel``/``chat_id`` de
            origen), ordenada de más reciente a más antiguo.
        """
        ...

    @abstractmethod
    async def load_uninfused_by_identity(
        self,
        agent_id: str,
        channels: list[str] | None = None,
        conversation: IdentityScope | None = None,
    ) -> list[PendingBatch]:
        """
        Retorna los mensajes que aún no han pasado por el extractor de recuerdos
        (flag ``infused=0``), agrupados en lotes por IDENTIDAD efectiva.

        La identidad de una fila es la guardada para su conversación
        (``save_identity``) o, si no hay, la propia conversación
        ``(channel, chat_id)``. Dos conversaciones con la misma identidad caen en
        UN lote. Los lotes salen en orden de aparición (por el primer id) y los
        mensajes de cada lote, por id ascendente.

        ``PendingBatch.ids`` lleva TODAS las filas pendientes del lote (el rastro
        ``tool`` incluido), para marcarlas con ``mark_infused_ids``.

        Args:
            agent_id: Identificador del agente.
            channels: Si es una lista no vacía, solo retorna filas cuyo ``channel``
                (de la conversación) esté en esa lista. ``None`` o vacía → sin filtro.
            conversacion: Si se informa, solo las filas de ESA conversación
                ``(channel, chat_id)``, en un lote con su identidad efectiva. Para
                consolidar una sola conversación antes de borrarla.
        """
        ...

    @abstractmethod
    async def count_uninfused(self, agent_id: str, conversation: IdentityScope) -> int:
        """
        Cuántos mensajes CONVERSACIONALES de ``conversacion`` siguen sin consolidar.

        Cuenta user y assistant de texto (lo que el extractor lee); el rastro
        protocolar (``tool`` y assistant con ``tool_calls``) no cuenta. Es lo que se
        le pregunta al usuario antes de borrar una conversación.
        """
        ...

    @abstractmethod
    async def mark_infused_ids(self, agent_id: str, ids: Sequence[int]) -> int:
        """
        Marca como ``infused=1`` EXACTAMENTE las filas ``ids`` del agente.

        Se marca por id y no por scope: un lote de identidad cruza varias
        conversaciones, y un mensaje que entra entre la lectura del lote y el
        marcado no está en ``ids``, así que queda pendiente. Siempre filtra por
        ``agent_id``. Retorna el número de filas afectadas.
        """
        ...

    @abstractmethod
    async def trim(self, agent_id: str, keep_last: int) -> None:
        """
        Borra todos los mensajes del agente salvo los N más recientes
        POR SCOPE ``(channel, chat_id)``.

        Se llama tras una consolidación exitosa: los recuerdos relevantes ya
        están extraídos al storage vectorial, pero preservamos los últimos N
        mensajes de CADA conversación como contexto inmediato para el próximo turno.

        ``keep_last`` cuenta mensajes **CONVERSACIONALES** (``user`` y
        ``assistant`` de texto), no filas: el rastro protocolar (``tool``
        results y el ``assistant`` que lleva ``tool_calls``) se conserva o se
        borra con el corte pero NUNCA consume el presupuesto. Contar filas
        crudas hacía que un turno con herramientas costara como varios turnos de
        conversación, y con ``chat_history.persist_tool_calls`` activo eso
        colapsaba la memoria de los chats más usados (ver la nota
        ``trim-cuenta-conversacion``).

        Si `keep_last <= 0` no borra nada (no-op defensivo).
        Si un scope tiene menos mensajes que `keep_last`, no borra nada de ese scope.
        """
        ...

    @abstractmethod
    async def is_user_message(
        self, agent_id: str, channel: str, chat_id: str, message_id: int
    ) -> bool:
        """``True`` si ``message_id`` es una fila ``role='user'`` escrita por la persona
        (sin ``origin``) del scope exacto ``(agent_id, channel, chat_id)``; ``False`` si es
        de otro rol o scope, la generó el sistema (scheduler, ``[bg-N]``), o no existe."""
        ...

    @abstractmethod
    async def find_client_message(
        self, agent_id: str, channel: str, chat_id: str, client_message_id: str
    ) -> int | None:
        """El id de la fila del scope exacto ``(agent_id, channel, chat_id)`` guardada con ese
        ``Message.client_message_id``, o ``None`` si no hay ninguna.

        Un scope no guarda dos mensajes con el mismo: ``append`` del repetido falla.
        """
        ...

    @abstractmethod
    async def message_roles(
        self, agent_id: str, channel: str, chat_id: str, message_ids: Sequence[int]
    ) -> dict[int, tuple[Role, str | None]]:
        """``{id_de_fila: (rol, origin)}`` de las filas pedidas del scope exacto
        ``(agent_id, channel, chat_id)``. Los ids que no existen en ese scope no aparecen.

        Es lectura pura (no toca la ventana ni el contenido): sirve para saber quién escribió
        una fila sin cargar el mensaje.
        """
        ...

    @abstractmethod
    async def delete_message(self, agent_id: str, message_id: int) -> None:
        """Borra UNA fila del agente. Sin efecto si ya no está."""
        ...

    @abstractmethod
    async def delete_from(self, agent_id: str, channel: str, chat_id: str, from_id: int) -> int:
        """Borra las filas del scope con ``id >= from_id`` y devuelve cuántas.

        Es el "rebobinar": NO toca el ``agent_state`` del scope ni las filas de otros scopes.
        """
        ...

    @abstractmethod
    async def clear(
        self,
        agent_id: str,
        channel: str | None = None,
        chat_id: str | None = None,
    ) -> None:
        """Elimina historial del agente.

        Si tanto ``channel`` como ``chat_id`` son ``None`` borra TODO el historial
        del agente y también el ``agent_state`` (sticky skills/tools), manteniendo
        ambos en sincronía. Es el modo "limpieza total" (``DELETE /history`` en REST, ``/clear`` en CLI).

        Si se proveen ``channel`` y/o ``chat_id`` borra los mensajes que matchean
        ese filtro Y el ``agent_state`` del mismo scope. Es el modo "limpieza
        scoped" (``/clear`` en Telegram).
        """
        ...

    @abstractmethod
    async def load_state(
        self,
        agent_id: str,
        channel: str = "",
        chat_id: str = "",
    ) -> ConversationState:
        """Retorna el estado conversacional persistido para el scope ``(agent_id, channel, chat_id)``.

        Si no existe estado previo (primer turno o tras ``clear``), devuelve un
        ``ConversationState`` vacío. Nunca retorna ``None``.
        """
        ...

    @abstractmethod
    async def save_state(
        self,
        agent_id: str,
        state: ConversationState,
        channel: str = "",
        chat_id: str = "",
    ) -> None:
        """Persiste el estado conversacional del scope ``(agent_id, channel, chat_id)`` (upsert).

        Actualiza ``updated_at`` con la marca de tiempo UTC del momento del save.
        """
        ...

    @abstractmethod
    async def load_identity(
        self,
        agent_id: str,
        channel: str,
        chat_id: str,
    ) -> IdentityScope | None:
        """Identidad guardada de la conversación ``(agent_id, channel, chat_id)``.

        ``None`` si nunca se guardó una: el llamador cae a la propia conversación.
        La identidad vive por CONVERSACIÓN, no por fila de ``history``.
        """
        ...

    @abstractmethod
    async def save_identity(
        self,
        agent_id: str,
        conversation: IdentityScope,
        identity: IdentityScope,
    ) -> None:
        """Guarda (upsert) la identidad de la conversación ``conversacion``.

        ``conversacion`` es el par ``(channel, chat_id)`` de la conversación.
        ``clear`` NO la borra: es una asociación, no historial.
        """
        ...

    @abstractmethod
    async def load_instructions(self, agent_id: str, conversation: IdentityScope) -> str:
        """Instrucciones propias de la conversación ``(channel, chat_id)``; ``""`` si no tiene.

        Las escribe una persona (app o CLI), no el agente: su memoria caliente va aparte.
        """
        ...

    @abstractmethod
    async def save_instructions(
        self,
        agent_id: str,
        conversation: IdentityScope,
        text: str,
        *,
        only_if_absent: bool = False,
    ) -> None:
        """Fija las instrucciones de la conversación (recortadas); ``""`` las borra.

        ``only_if_absent`` no toca las que ya haya. ``clear`` NO las borra: son
        configuración de la conversación, no historial.

        Raises:
            ValueError: si el texto supera el tope o la conversación no tiene canal y chat.
        """
        ...
