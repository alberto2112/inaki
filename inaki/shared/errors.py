class InakiError(Exception):
    """Base exception para todos los errores del dominio."""


class AgentNotFoundError(InakiError):
    """El agente solicitado no existe en el registry."""


class LLMError(InakiError):
    """Error al llamar al proveedor LLM.

    ``status_code`` es el HTTP que devolvió (``None`` si no hubo respuesta) y ``retry_after``
    los segundos que pidió esperar: quien reintenta o le explica el fallo a una persona no
    tiene que leerlos del mensaje.
    """

    def __init__(
        self,
        *args: object,
        status_code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(*args)
        self.status_code = status_code
        self.retry_after = retry_after


class ConfigError(InakiError):
    """Error de configuración detectado al cargar o resolver config."""


class ConsolidationError(InakiError):
    """Error durante la consolidación de memoria."""


class EmbeddingError(InakiError):
    """Error al generar embeddings."""


class TranscriptionError(InakiError):
    """Error al transcribir audio (provider remoto, timeout, formato, etc.)."""


class TranscriptionFileTooLargeError(TranscriptionError):
    """El audio supera el límite del provider de transcripción."""

    def __init__(self, size_bytes: int, limit_bytes: int) -> None:
        super().__init__(f"Audio demasiado grande: {size_bytes} bytes > límite {limit_bytes} bytes")
        self.size_bytes = size_bytes
        self.limit_bytes = limit_bytes


class UnknownTranscriptionProviderError(TranscriptionError):
    """El provider de transcripción solicitado no está registrado en la factory."""


class KnowledgeConfigError(InakiError):
    """Error de configuración de una fuente de conocimiento.

    Se lanza al validar la DB de usuario: dimensión de embeddings incorrecta,
    tablas requeridas ausentes, o path inaccesible.
    """


class KnowledgeError(InakiError):
    """Error en una operación de gestión de knowledge (ingest/reindex/delete).

    A diferencia de KnowledgeConfigError (problema de configuración), esto cubre
    fallos de runtime al gestionar el índice: fuente indexable inexistente,
    source_id ambiguo, archivo no encontrado al ingerir, etc.
    """


class ToolError(InakiError):
    """Error al ejecutar una tool."""


class HistoryError(InakiError):
    """Error al leer o escribir el historial."""


class SchedulerError(InakiError):
    """Base para errores del scheduler."""


class BuiltinTaskProtectedError(SchedulerError):
    """Intento de modificar o eliminar una tarea builtin protegida."""


class InvalidTriggerTypeError(SchedulerError):
    """Tipo de trigger no soportado."""


class InvalidScheduleError(SchedulerError):
    """Schedule inválido: cron malformado o datetime ISO no parseable."""


class TaskNotFoundError(SchedulerError):
    """La tarea solicitada no existe."""


class TooManyActiveTasksError(SchedulerError):
    """El agente alcanzó el límite máximo de tareas activas."""

    def __init__(self, agent_id: str, limit: int) -> None:
        super().__init__(f"Agent {agent_id} has reached the maximum of {limit} active tasks")
        self.agent_id = agent_id
        self.limit = limit


class ToolLoopMaxIterationsError(InakiError):
    """El tool-loop alcanzó el límite de iteraciones sin completar la tarea.

    ``last_response`` es lo último que dijo el modelo, que puede ser solo narración ("voy a
    buscar X"). ``closing_report`` es el informe que se le pidió al llegar al límite; vacío si
    el turno no lo pide (``close_at_limit``) o si esa llamada falló.
    """

    def __init__(self, last_response: str, *, closing_report: str = "") -> None:
        super().__init__(f"Max iterations reached. Last response: {last_response!r}")
        self.last_response = last_response
        self.closing_report = closing_report


# ---------------------------------------------------------------------------
# Vision / Reconocimiento facial
# ---------------------------------------------------------------------------


class VisionError(InakiError):
    """Error al procesar una imagen con el proveedor de visión (InsightFace, etc.)."""


class SceneDescriptionError(InakiError):
    """Error al describir la escena de una imagen con el proveedor LLM multimodal."""


class FaceRegistryError(InakiError):
    """Error al leer o escribir el registro de personas en faces.db."""


class EmbeddingDimensionMismatchError(FaceRegistryError):
    """El modelo configurado produce embeddings de dimensión distinta a la registrada en faces.db.

    Al arrancar, el adaptador compara la dimensión del modelo cargado contra
    el valor de `schema_meta.embedding_dim` en faces.db. Si no coinciden,
    se lanza este error con un mensaje claro indicando la acción requerida:
    borrar faces.db y re-enrolar todas las personas.
    """

    def __init__(self, expected: int, found: int, model: str) -> None:
        super().__init__(
            f"Dimensión de embedding incompatible: la base de datos faces.db espera "
            f"{expected} dimensiones (modelo '{model}' del schema guardado), "
            f"pero el modelo configurado produce {found}. "
            f"Para resolver: detener el daemon, borrar ~/.inaki/data/faces.db y "
            f"reiniciar. Se perderán todas las caras registradas — volver a enrolar."
        )
        self.expected = expected
        self.found = found
        self.model = model


class UnknownVisionProviderError(VisionError):
    """El proveedor de visión solicitado no está registrado en la factory."""

    def __init__(self, provider: str, available: list[str]) -> None:
        super().__init__(f"Proveedor de visión desconocido: '{provider}'. Disponibles: {available}")
        self.provider = provider
        self.available = available


class UnknownSceneProviderError(SceneDescriptionError):
    """El proveedor de descripción de escena solicitado no está registrado en la factory."""

    def __init__(self, provider: str, available: list[str]) -> None:
        super().__init__(
            f"Proveedor de descripción de escena desconocido: '{provider}'. "
            f"Disponibles: {available}"
        )
        self.provider = provider
        self.available = available


# ---------------------------------------------------------------------------
# Daemon client
# ---------------------------------------------------------------------------


class DaemonError(InakiError):
    """Base para errores de comunicación con el daemon."""


class DaemonNotRunningError(DaemonError):
    """El daemon no está corriendo o no es alcanzable."""

    def __init__(self, message: str | None = None) -> None:
        super().__init__(
            message
            or "El daemon no está corriendo. Iniciá con `inaki daemon` o `systemctl start inaki`."
        )


class DaemonTimeoutError(DaemonError):
    """Timeout al comunicarse con el daemon."""

    def __init__(self, message: str | None = None) -> None:
        super().__init__(
            message or "Timeout esperando respuesta del daemon. Verificá que esté funcionando."
        )


class DaemonClientError(DaemonError):
    """Error HTTP del daemon (status code != 2xx)."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(f"Error del daemon (HTTP {status_code}): {detail}")
        self.status_code = status_code
        self.detail = detail


class UnknownAgentError(DaemonClientError):
    """El agent_id solicitado no existe en el daemon (HTTP 404)."""

    def __init__(self, agent_id: str) -> None:
        super().__init__(
            status_code=404,
            detail=f"Agente '{agent_id}' no existe en el daemon.",
        )
        self.agent_id = agent_id


class DaemonAuthError(DaemonClientError):
    """Autenticación rechazada por el daemon (HTTP 401/403)."""

    def __init__(self, status_code: int = 401) -> None:
        super().__init__(
            status_code=status_code,
            detail="Auth inválida. Verificá la X-Admin-Key en ~/.inaki/config/global.yaml.",
        )


# ---------------------------------------------------------------------------
# Config repository (setup TUI)
# ---------------------------------------------------------------------------


class AgentAlreadyExistsError(InakiError):
    """El id de agente ya está ocupado — no se puede crear un agente con ese id."""

    def __init__(self, agent_id: str) -> None:
        super().__init__(f"El agente '{agent_id}' ya existe. Elegí un id distinto.")
        self.agent_id = agent_id


class InvalidReferenceError(InakiError):
    """Una referencia cruzada en la config apunta a un recurso inexistente."""

    def __init__(self, field: str, value: str, available: list[str]) -> None:
        super().__init__(
            f"Referencia inválida: '{field}' apunta a '{value}', "
            f"que no existe. Disponibles: {available}"
        )
        self.field = field
        self.value = value
        self.available = available


class IdentityError(InakiError):
    """Base de los errores de identidad de usuario."""


class InvalidTokenError(IdentityError):
    """El token de registro no existe, venció, ya se usó o no es canjeable."""


class RedemptionsExhaustedError(IdentityError):
    """Se superó el límite de canjes fallidos por hora."""


class UserAlreadyExistsError(IdentityError):
    """Ya existe un usuario con ese slug."""


class UserNotFoundError(IdentityError):
    """El usuario pedido no existe."""


class BackupError(InakiError):
    """Base de los errores de exportación/importación de datos de la instancia."""


class BackupInProgressError(BackupError):
    """Ya hay otra exportación o importación en curso sobre este home."""


class BackupCancelledError(BackupError):
    """La exportación se canceló a pedido antes de terminar; no quedó ningún ZIP."""


class AvatarError(InakiError):
    """Error al guardar el avatar de un agente."""


class InvalidAvatarImageError(AvatarError):
    """El cuerpo no es una imagen que se pueda decodificar (o es demasiado grande en píxeles)."""


class AvatarTooLargeError(AvatarError):
    """El cuerpo del avatar supera el límite de bytes."""

    def __init__(self, size_bytes: int, limit_bytes: int) -> None:
        super().__init__(
            f"Avatar demasiado grande: {size_bytes} bytes > límite {limit_bytes} bytes"
        )
        self.size_bytes = size_bytes
        self.limit_bytes = limit_bytes
