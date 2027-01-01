"""Fixtures compartidas para todos los tests."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.kernel.domain.conversation_state import ConversationState
from inaki.kernel.domain.identity import ResolvedUser
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.shared.errors import RedemptionsExhaustedError, InvalidTokenError
from inaki.channels import register_installed_channels
from inaki.config.home import set_data_dir
from inaki.config import (
    AgentConfig,
    ChatHistoryConfig,
    EmbeddingConfig,
    LLMConfig,
    MemoriesConfig,
    ProviderConfig,
)
from inaki.perception.domain.face import (
    BBox,
    FaceDetection,
    Person,
)


@pytest.fixture(autouse=True)
def _isolated_instance_home(tmp_path_factory, monkeypatch):
    """Ningún test ve el home REAL de la instancia (``~/.inaki``).

    Todo lo que resuelve rutas de runtime (migraciones de config y de datos, defaults
    ``RuntimePath``, el arranque del daemon) lee ``get_inaki_home()``. Sin este
    aislamiento, un test que no fija el home escribe en la instancia del desarrollador
    (pasó dos veces: una migración de config y otra de datos). Va por env y no por
    ``set_inaki_home``: un test que limpia el override con ``set_inaki_home(None)`` sigue
    aislado. Un test que necesita el default real hace ``monkeypatch.delenv``.
    """
    monkeypatch.setenv("INAKI_HOME", str(tmp_path_factory.mktemp("inaki_home")))
    # El loader fija ``app.data_dir`` como estado de proceso: no se filtra entre tests.
    set_data_dir(None)
    yield
    set_data_dir(None)


def _build_providers() -> dict[str, ProviderConfig]:
    """Registro mínimo de providers compartido por fixtures de test."""
    return {
        "openrouter": ProviderConfig(api_key="test-key"),
        "openai": ProviderConfig(api_key="test-openai"),
        "groq": ProviderConfig(api_key="test-groq"),
        "e5_onnx": ProviderConfig(),
        "ollama": ProviderConfig(),
    }


# Igual que el composition root: los canales instalados se registran ANTES de que
# cualquier test construya un AgentConfig con ``channels``.
register_installed_channels()


@pytest.fixture
def agent_config() -> AgentConfig:
    return AgentConfig(
        id="test",
        name="Test Agent",
        description="Agente de test",
        system_prompt="Eres un asistente de test.",
        llm=LLMConfig(provider="openrouter", model="test-model"),
        embedding=EmbeddingConfig(provider="e5_onnx", model_dirname="models/test"),
        memories=MemoriesConfig(db_filename=":memory:"),
        chat_history=ChatHistoryConfig(db_filename="/tmp/inaki_test/history.db"),
        providers=_build_providers(),
    )


@pytest.fixture
def mock_llm() -> AsyncMock:
    llm = AsyncMock()
    llm.complete.return_value = LLMResponse.of_text("Respuesta de test")
    # AsyncMock auto-genera atributos truthy: forzamos el default explícito
    # para que el tool loop no emita "Thinking..." en tests que no lo esperan.
    llm.thinking_active = False
    return llm


@pytest.fixture
def mock_memory() -> AsyncMock:
    memory = AsyncMock()
    memory.search.return_value = []
    memory.search_with_scores.return_value = []
    memory.store.return_value = None
    memory.get_by_id.return_value = None
    return memory


@pytest.fixture
def mock_embedder() -> AsyncMock:
    embedder = AsyncMock()
    embedder.embed_query.return_value = [0.1] * 384
    embedder.embed_passage.return_value = [0.1] * 384
    return embedder


@pytest.fixture
def mock_skills() -> AsyncMock:
    skills = AsyncMock()
    skills.retrieve.return_value = []
    skills.retrieve_with_scores.return_value = []
    return skills


class FakeIdentityGate:
    """``IIdentityGate`` en memoria: ``register`` vincula una puerta a un usuario.

    Sin registro devuelve ``None`` (no vinculado); ``consultas`` guarda cada ``resolver``.
    ``register_token`` deja un token canjeable (de un solo uso), ``block`` agota una
    puerta y ``canjes`` guarda cada intento de ``redeem``."""

    def __init__(self) -> None:
        self._gates: dict[tuple[str, str], ResolvedUser] = {}
        self._tokens: dict[str, ResolvedUser] = {}
        self._blocked: set[tuple[str, str]] = set()
        self.queries: list[tuple[str, str]] = []
        self.redemptions: list[tuple[str, str, str, str, str]] = []

    def register(self, channel: str, external_id: str, user: ResolvedUser) -> None:
        self._gates[(channel, external_id)] = user

    def forget(self, channel: str, external_id: str) -> None:
        del self._gates[(channel, external_id)]

    async def unlink(self, channel: str, external_id: str) -> bool:
        return self._gates.pop((channel, external_id), None) is not None

    def register_token(self, token: str, user: ResolvedUser) -> None:
        self._tokens[token] = user

    def block(self, channel: str, external_id: str) -> None:
        self._blocked.add((channel, external_id))

    async def resolver(self, channel: str, external_id: str) -> ResolvedUser | None:
        self.queries.append((channel, external_id))
        return self._gates.get((channel, external_id))

    async def is_blocked(self, channel: str, external_id: str) -> bool:
        return (channel, external_id) in self._blocked

    async def redeem(
        self, token: str, channel: str, external_id: str, label: str, *, agent_id: str
    ) -> ResolvedUser:
        self.redemptions.append((token, channel, external_id, label, agent_id))
        if (channel, external_id) in self._blocked:
            raise RedemptionsExhaustedError("Demasiados intentos fallidos: probá más tarde.")
        user = self._tokens.pop(token, None)
        if user is None:
            raise InvalidTokenError("Token inválido o vencido.")
        self._gates[(channel, external_id)] = user
        return user


@pytest.fixture
def fake_identity_gate() -> FakeIdentityGate:
    return FakeIdentityGate()


@pytest.fixture
def mock_history() -> AsyncMock:
    history = AsyncMock()
    history.load.return_value = []
    history.load_full.return_value = []
    history.load_uninfused_by_identity.return_value = []
    history.append.return_value = None
    history.mark_infused_ids.return_value = 0
    history.trim.return_value = None
    history.clear.return_value = None
    history.load_state.return_value = ConversationState()
    history.save_state.return_value = None
    # Sin esto un AsyncMock devuelve un MagicMock truthy como "identidad guardada".
    history.load_identity.return_value = None
    history.save_identity.return_value = None
    history.load_instructions.return_value = ""
    # Cursor de drainage in-flight: sin filas nuevas por default.
    history.last_row_id.return_value = 0
    history.load_user_messages_since.return_value = (0, [])
    history.load_page.return_value = []
    history.take_waiting.return_value = []
    history.last_queued_id.return_value = 0
    return history


@pytest.fixture
def mock_tools() -> MagicMock:
    tools = MagicMock()
    tools.get_schemas.return_value = []
    # Sin esto `tools.requires_operator(x)` devuelve un MagicMock (truthy) y el
    # tool loop rechazaría TODAS las tools en turnos sin operador.
    tools.requires_operator.return_value = False
    # Ídem `leaves_trace`: truthy por default rechazaría todo en un turno efímero.
    tools.leaves_trace.return_value = False
    tools.interruptible.return_value = False
    tools.unavailable_names.return_value = frozenset()
    tools.get_schemas_relevant = AsyncMock(return_value=[])
    tools.get_schemas_relevant_with_scores = AsyncMock(return_value=[])
    return tools


@pytest.fixture
def mock_embedding_cache() -> AsyncMock:
    cache = AsyncMock()
    cache.get.return_value = None
    cache.put.return_value = None
    return cache


@pytest.fixture
def mock_transcription() -> AsyncMock:
    """Mock de ITranscriptionProvider — devuelve texto fake por defecto."""
    transcription = AsyncMock()
    transcription.transcribe.return_value = "transcripción de prueba"
    return transcription


# ---------------------------------------------------------------------------
# Fixtures de reconocimiento facial (Phase 1.4)
# ---------------------------------------------------------------------------


@pytest.fixture
def sample_face_detection() -> FaceDetection:
    """FaceDetection de ejemplo con un embedding de 512 floats."""
    return FaceDetection(
        bbox=BBox(x=10, y=20, w=100, h=150),
        embedding=[0.1] * 512,
        detection_score=0.95,
    )


@pytest.fixture
def sample_person() -> Person:
    """Persona de ejemplo (conocida, sin categoría especial)."""
    return Person(
        name="Alberto",
        last_name="García",
        relationship="dueño",
        embeddings_count=3,
    )


@pytest.fixture
def sample_ignored_person() -> Person:
    """Persona ignorada (registrada via skip_face). nombre=None, categoria='ignorada'."""
    return Person(
        name=None,
        category="ignorada",
        embeddings_count=1,
    )


@pytest.fixture
def mock_vision() -> AsyncMock:
    """Mock de IVisionPort. Por defecto devuelve una sola FaceDetection."""
    vision = AsyncMock()
    vision.detect_and_embed.return_value = [
        FaceDetection(
            bbox=BBox(x=10, y=20, w=100, h=150),
            embedding=[0.1] * 512,
            detection_score=0.95,
        )
    ]
    return vision


@pytest.fixture
def mock_face_registry() -> AsyncMock:
    """Mock de IFaceRegistryPort. Por defecto find_matches devuelve lista vacía."""
    registry = AsyncMock()
    registry.find_matches.return_value = []
    registry.list_persons.return_value = []
    registry.get_person.return_value = None
    registry.get_centroid.return_value = None
    return registry


@pytest.fixture
def mock_scene_describer() -> AsyncMock:
    """Mock de ISceneDescriberPort. Por defecto devuelve descripción genérica."""
    describer = AsyncMock()
    describer.describe_image.return_value = "Dos personas en un café tomando mate."
    return describer


@pytest.fixture
def mock_annotator() -> MagicMock:
    """Mock del PillowAnnotator. Por defecto devuelve bytes fake."""
    annotator = MagicMock()
    annotator.draw_numbered.return_value = b"\xff\xd8\xff"  # JPEG magic bytes fake
    return annotator


@pytest.fixture
def mock_metadata_repo() -> AsyncMock:
    """Mock de IMessageFaceMetadataRepo."""
    repo = AsyncMock()
    repo.save.return_value = None
    repo.get_by_history_id.return_value = None
    repo.find_recent_for_thread.return_value = []
    repo.resolve_face_ref.return_value = None
    return repo
