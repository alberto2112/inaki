from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from typing import Any

from pydantic import BaseModel


class ToolResult(BaseModel):
    tool_name: str
    output: str
    success: bool
    error: str | None = None
    retryable: bool = True


class ITool(ABC):
    name: str
    description: str
    parameters_schema: dict  # JSON Schema

    # Disparadores adicionales SOLO para el embedding del semantic routing.
    # NO se muestran al LLM (no van al schema): el LLM recibe únicamente
    # `description`. Su único propósito es enriquecer el texto que se embebe
    # para el matching coseno, mejorando el retrieval cross-lingual.
    #
    # Patrón recomendado: `description` en inglés (comprensión óptima del LLM)
    # y `routing_keywords` con disparadores MULTILINGÜES (es/en/fr) que reflejen
    # cómo un humano expresa la intención de usar la tool. multilingual-e5-small
    # matchea mucho mejor query↔texto dentro del mismo idioma que cruzando idiomas.
    #
    # Default "" → tools que no lo definan se comportan como antes (solo
    # `description` se embebe). 100% backward-compat.
    routing_keywords: str = ""

    # Otros nombres con los que un modelo suele llamar a esta tool por costumbre ("bash",
    # "run_command"). NO se muestran al LLM: el tool loop los cambia por ``name`` antes de
    # persistir y autorizar la llamada, así el nombre inventado no queda en el historial.
    # Un nombre real siempre gana sobre un alias. Default vacío → sin alias.
    aliases: frozenset[str] = frozenset()

    # Tool Config Protocol (ver inaki/kernel/ports/tool_config_port.py).
    # Namespace del bloque tool_config.{namespace} en config/tool_config.yaml.
    # Si una tool lo declara (no-vacío), el container la instancia con el
    # kwarg `config_store` (IToolConfigStore) — incluidas las tools de ext/.
    # Default "" → la tool no usa el protocolo y se instancia sin args.
    config_namespace: str = ""

    # Tool privilegiada: solo se ejecuta cuando la pide el operador. La tool
    # DECLARA, el canal DECIDE (`is_operator` por `execute()`) y el kernel HACE
    # CUMPLIR (`run_tool_loop`, justo antes de ejecutar). NUNCA una tool decide
    # su propio privilegio leyendo `ChannelContext` o un ContextVar: la delegación
    # sync corre dentro del turno del padre y lo heredaría.
    # Default False → el resto de las tools no cambia.
    requires_operator: bool = False

    # Privilegio POR OPERACIÓN: operaciones que corren sin operador aunque la tool sea
    # `requires_operator`. Vacía + `requires_operator=True` = la tool entera protegida
    # (el comportamiento histórico). Una tool que la declara TIENE que despachar con
    # `self.operation_of(kwargs)`: despacho y autorización salen de la MISMA función, así
    # no pueden divergir. `ToolRegistry.register` valida la declaración (no vacía exige
    # `requires_operator`, `operation_param` y que cada operación esté en el `enum` del
    # parámetro). Puede fijarse por instancia en `__init__` (una tool que solo expone
    # lectura cuando le faltan las dependencias de escritura).
    unlocked_operations: frozenset[str] = frozenset()

    def is_privileged(self, kwargs: Mapping[str, Any]) -> bool:
        """``True`` si ESTA llamada necesita al operador; lo hace cumplir el executor.

        Una operación ausente (``None``) no está desbloqueada: falla cerrado. La sobrescribe la
        tool cuyo privilegio depende de otro parámetro, sin una operación que lo nombre.
        """
        return self.requires_operator and self.operation_of(kwargs) not in self.unlocked_operations

    def spends_user_message(self, kwargs: Mapping[str, Any]) -> bool:
        """``True`` si ESTA llamada vale UNA sola vez por cada mensaje que escribe el operador.

        Para lo que la persona tiene que pedir cada vez. Solo se mira en llamadas privilegiadas.
        """
        return False

    # Nombre del parámetro que despacha la operación (casi siempre "operation").
    operation_param: str | None = None

    # Operaciones que dejan RASTRO fuera de la conversación (escribir memoria,
    # agendar, delegar en background). Gemelo de `requires_operator`: la tool DECLARA,
    # el canal DECIDE si el turno puede dejar rastro (un turno efímero no) y el kernel
    # HACE CUMPLIR en `run_tool_loop(sin_rastro=True)`. Exige `operation_param` y que
    # cada operación esté en el `enum` del parámetro (`ToolRegistry.register` lo
    # valida). Una tool cuya operación no sale de un parámetro sobrescribe
    # `leaves_trace`. Vacía (default) → la tool nunca deja rastro.
    trace_operations: frozenset[str] = frozenset()

    def leaves_trace(self, kwargs: Mapping[str, Any]) -> bool:
        """``True`` si ESTA llamada deja rastro fuera de la conversación.

        Con ``trace_operations`` declarada, una operación ausente cuenta como que deja
        rastro: falla cerrado, igual que el privilegio.
        """
        if not self.trace_operations:
            return False
        operation = self.operation_of(kwargs)
        return operation is None or operation in self.trace_operations

    # Un /stop puede cortarla a mitad: recibe ``CancelledError`` en el ``await`` donde
    # esté y tiene unos segundos para limpiar (matar su proceso, cerrar conexiones).
    # Declararla SOLO en tools que tardan y aguantan el corte. Default False → el /stop
    # espera a que termine: una escritura corta no queda a medias.
    interruptible: bool = False

    def can_interrupt(self, kwargs: Mapping[str, Any]) -> bool:
        """``True`` si un /stop puede cortar ESTA llamada a mitad (ver ``interruptible``).

        La sobrescribe la tool que solo lo aguanta en algunas de sus llamadas.
        """
        return self.interruptible

    def operation_of(self, kwargs: Mapping[str, Any]) -> str | None:
        """La operación que piden estos kwargs, normalizada; ``None`` si no hay.

        ``None`` (parámetro ausente, vacío o tool sin ``operation_param``) NUNCA está
        desbloqueado: falla cerrado.
        """
        if self.operation_param is None:
            return None
        return str(kwargs.get(self.operation_param) or "").strip().lower() or None

    def available(self) -> bool:
        """``False`` si la tool no puede servir en ESTE turno: el kernel la deja fuera de
        los schemas del turno (routing, pinneadas, override, page-in y subagentes).

        Se consulta una vez por turno, con el scope del turno ya puesto. NO es un control
        de acceso: el page-in deja llamar cualquier tool registrada por nombre, así que la
        tool tiene que rechazar la llamada al ejecutar igual. Default ``True``.
        """
        return True

    @abstractmethod
    async def execute(self, **kwargs) -> ToolResult: ...


def compose_routing_text(description: str, keywords: str) -> str:
    """Lo que se embebe para el semantic routing: la descripción (lo que ve el LLM) y los
    ``routing_keywords`` (disparadores multilingües, solo para el retrieval). Sin keywords,
    la descripción tal cual."""
    return f"{description}\n\n{keywords}".strip() if keywords else description


def routing_text(tool: ITool) -> str:
    """``compose_routing_text`` de una tool ya construida."""
    return compose_routing_text(tool.description, getattr(tool, "routing_keywords", "") or "")


class ITurnToolSource(ABC):
    """Tools que no son del agente sino de UN turno: dependen de quién habla y desde dónde.

    El registro de un agente es el mismo para todos sus usuarios; las que declara un
    dispositivo solo pueden existir en los turnos de su dueño.
    """

    @abstractmethod
    async def turn_tools(self) -> Sequence[ITool]:
        """Las tools del turno en curso. Se llama UNA vez, con el scope del turno ya puesto."""
        ...


class IToolExecutor(ABC):
    @abstractmethod
    def register(self, tool: ITool) -> None: ...

    @abstractmethod
    async def execute(
        self, tool_name: str, args: Mapping[str, Any], *, operator: bool
    ) -> ToolResult:
        """Run ``tool_name`` with ``args``. ``operator`` says whether the CALLER is the
        operator; it has no default, so a caller cannot forget to decide it.

        A privileged call (``requires_operator(tool_name, args)``) from a non-operator
        returns the privilege rejection without running the tool. Who is operator is the
        caller's decision (the channel, the admin key); enforcing it is this method's.
        """

    @abstractmethod
    def requires_operator(self, tool_name: str, kwargs: Mapping[str, Any]) -> bool:
        """True si ESTA llamada es privilegiada (solo corre a pedido del operador).

        Es privilegiada si la tool es ``requires_operator`` y su operación (según
        ``kwargs``) no está en ``unlocked_operations``. Una operación ausente cuenta
        como protegida.

        ABSTRACTO a propósito: un default ``False`` haría que un executor que no
        lo implemente ejecute privilegiadas sin chequeo (falla abierto). Una tool
        inexistente devuelve ``False``: el rechazo de "no encontrada" ya la corta.
        """
        ...

    def spends_user_message(self, tool_name: str, kwargs: Mapping[str, Any]) -> bool:
        """True si ESTA llamada gasta un mensaje del operador (ver ``ITool``)."""
        return False

    def leaves_trace(self, tool_name: str, kwargs: Mapping[str, Any]) -> bool:
        """True si ESTA llamada deja rastro fuera de la conversación (ver ``ITool``).

        El default es ``True``: un executor que no lo implemente no puede dejar que un
        turno efímero escriba memoria o agende (falla cerrado). Solo se consulta con
        ``run_tool_loop(sin_rastro=True)``.
        """
        return True

    def open_turn(self) -> AbstractAsyncContextManager[None]:
        """Suma las tools de este turno (``ITurnToolSource``) mientras dure el contexto.

        Las ve todo lo que corra dentro, subagentes incluidos. Default: no suma ninguna.
        """
        return nullcontext()

    async def warm(self, texts: Iterable[str]) -> None:
        """Calcula por adelantado los embeddings de unos ``routing_text``, para que no
        los pague el primer turno que use esas tools. Default: nada."""

    def reserves(self, name: str) -> bool:
        """Si ``name`` ya es de una tool del agente, o un alias suyo: ninguna tool de turno
        puede llamarse así. Default ``True``: un executor que no lo sepa no acepta ninguna."""
        return True

    def resolve_name(self, tool_name: str) -> str:
        """El nombre real si ``tool_name`` es un alias (``ITool.aliases``); si no, el mismo.

        No autoriza nada: quien lo usa decide si la tool real está a su alcance.
        """
        return tool_name

    def interruptible(self, tool_name: str, kwargs: Mapping[str, Any]) -> bool:
        """True si un /stop puede cortar ESTA llamada a mitad (ver ``ITool``).

        Default ``False``: un executor que no lo implemente deja terminar sus tools.
        """
        return False

    def unavailable_names(self) -> frozenset[str]:
        """Las tools registradas que no sirven en ESTE turno (``ITool.available``).

        Default vacío: ocultar no es un control de acceso (la ejecución decide), así que
        un executor que no lo implemente solo muestra de más.
        """
        return frozenset()

    def operation_of(self, tool_name: str, kwargs: Mapping[str, Any]) -> str | None:
        """La operación que piden estos kwargs, o ``None``. SOLO para redactar el rechazo.

        No autoriza nada (eso es ``requires_operator``, abstracto), por eso tiene default.
        """
        return None

    @abstractmethod
    def get_schemas(self) -> list[dict]:
        """Retorna los schemas de todas las tools registradas para el LLM."""
        ...

    @abstractmethod
    async def get_schemas_relevant(
        self,
        query_embedding: list[float],
        top_k: int = 5,
        min_score: float = 0.0,
    ) -> list[dict]:
        """Retorna los schemas de las tools más relevantes para el query via cosine similarity."""
        ...

    @abstractmethod
    async def get_schemas_relevant_with_scores(
        self,
        query_embedding: list[float],
        top_k: int = 5,
        min_score: float = 0.0,
    ) -> list[tuple[dict, float]]:
        """Schemas seleccionados por RAG con score de similitud coseno (orden descendente por score)."""
        ...
