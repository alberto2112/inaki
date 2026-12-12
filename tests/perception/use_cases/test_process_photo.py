"""Tests del caso de uso ProcessPhotoUseCase.

Cubre los 6 escenarios críticos:
1. disabled — photos.enabled=False bypass
2. no_faces — solo descripción de escena
3. single_match_private — cara conocida en chat privado
4. single_unknown_private — cara desconocida en chat privado (anotada)
5. unknown_in_group — cara desconocida en grupo (sin anotación)
6. ignored_filtered — cara ignorada filtrada silenciosamente
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from inaki.perception.domain.face import (
    BBox,
    FaceDetection,
    FaceMatch,
    MatchStatus,
    Person,
)
from inaki.perception.settings import PhotosSettings
from inaki.perception.use_cases.process_photo import ProcessPhotoUseCase

# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------


def _detection(score: float = 0.95) -> FaceDetection:
    return FaceDetection(
        bbox=BBox(x=10, y=20, w=100, h=150),
        embedding=[0.1] * 512,
        detection_score=score,
    )


def _candidate_match(persona: Person, score: float) -> FaceMatch:
    """Simula el output del registry: un FaceMatch placeholder por candidato."""
    return FaceMatch(
        face_ref="",
        bbox=BBox(x=0, y=0, w=0, h=0),
        candidates=[(persona, score)],
        status=MatchStatus.UNKNOWN,
        category=persona.category,
    )


def _build_use_case(
    *,
    photos_config: PhotosSettings | None = None,
    scene_describer: AsyncMock | None = None,
) -> tuple[ProcessPhotoUseCase, dict]:
    """Construye el use case con todos los mocks. Devuelve (uc, mocks_dict)."""
    vision = AsyncMock()
    vision.detect_and_embed.return_value = []

    face_registry = AsyncMock()
    face_registry.find_matches.return_value = []

    annotator = MagicMock()
    annotator.draw_numbered.return_value = b"\xff\xd8\xff_anotada"

    metadata_repo = AsyncMock()
    metadata_repo.save.return_value = None

    if scene_describer is None:
        scene_describer = AsyncMock()
        scene_describer.describe_image.return_value = "Una persona en un café."

    config = photos_config or PhotosSettings()

    uc = ProcessPhotoUseCase(
        vision=vision,
        face_registry=face_registry,
        scene_describer=scene_describer,
        annotator=annotator,
        metadata_repo=metadata_repo,
        config=config,
    )
    mocks = {
        "vision": vision,
        "face_registry": face_registry,
        "annotator": annotator,
        "metadata_repo": metadata_repo,
        "scene_describer": scene_describer,
    }
    return uc, mocks


# ----------------------------------------------------------------------
# 1. disabled
# ----------------------------------------------------------------------


async def test_disabled_returns_skip_and_no_call_nothing():
    config = PhotosSettings(enabled=False)
    uc, mocks = _build_use_case(photos_config=config)

    result = await uc.execute(
        image_bytes=b"\xff\xd8\xff",
        history_id=1,
        agent_id="test",
        channel="telegram",
        chat_id="chat-1",
        chat_type="private",
    )

    assert result.should_skip_run_agent is True
    assert result.text_context == ""
    assert result.annotated_image is None
    mocks["vision"].detect_and_embed.assert_not_called()
    mocks["face_registry"].find_matches.assert_not_called()
    mocks["scene_describer"].describe_image.assert_not_called()
    mocks["annotator"].draw_numbered.assert_not_called()
    mocks["metadata_repo"].save.assert_not_called()


# ----------------------------------------------------------------------
# 2. no_faces
# ----------------------------------------------------------------------


async def test_no_faces_returns_only_description_scene():
    uc, mocks = _build_use_case()
    mocks["vision"].detect_and_embed.return_value = []
    mocks["scene_describer"].describe_image.return_value = "Un paisaje al atardecer."

    result = await uc.execute(
        image_bytes=b"\xff\xd8\xff",
        history_id=10,
        agent_id="test",
        channel="telegram",
        chat_id="chat-1",
        chat_type="private",
    )

    assert result.should_skip_run_agent is False
    assert result.annotated_image is None
    assert "Un paisaje al atardecer." in result.text_context
    assert "Personas reconocidas" not in result.text_context
    assert "Caras desconocidas" not in result.text_context
    # No se persiste metadata porque no hay caras
    mocks["metadata_repo"].save.assert_not_called()


# ----------------------------------------------------------------------
# 3. single_match_private
# ----------------------------------------------------------------------


async def test_single_match_private_mentions_person_and_no_annotates():
    uc, mocks = _build_use_case()
    alberto = Person(
        name="Alberto", last_name="Hernández", relationship="dueño", embeddings_count=3
    )
    mocks["vision"].detect_and_embed.return_value = [_detection()]
    mocks["face_registry"].find_matches.return_value = [_candidate_match(alberto, 0.91)]

    result = await uc.execute(
        image_bytes=b"\xff\xd8\xff",
        history_id=42,
        agent_id="test",
        channel="telegram",
        chat_id="chat-1",
        chat_type="private",
    )

    assert result.should_skip_run_agent is False
    assert result.annotated_image is None
    assert "Alberto Hernández" in result.text_context
    assert "0.91" in result.text_context
    assert "Caras desconocidas" not in result.text_context
    mocks["annotator"].draw_numbered.assert_not_called()
    mocks["metadata_repo"].save.assert_called_once()


# ----------------------------------------------------------------------
# 4. single_unknown_private
# ----------------------------------------------------------------------


async def test_single_unknown_private_returns_image_annotated():
    uc, mocks = _build_use_case()
    mocks["vision"].detect_and_embed.return_value = [_detection()]
    mocks["face_registry"].find_matches.return_value = []  # sin candidatos

    result = await uc.execute(
        image_bytes=b"\xff\xd8\xff_original",
        history_id=99,
        agent_id="test",
        channel="telegram",
        chat_id="chat-1",
        chat_type="private",
    )

    assert result.annotated_image == b"\xff\xd8\xff_anotada"
    assert "numeradas en la imagen anotada" in result.text_context
    # El face_ref concreto debe aparecer para que el agente no tenga que adivinarlo
    assert "face_ref: 99#0" in result.text_context
    assert "Cara [0]" in result.text_context
    # Cara UNKNOWN no tiene candidato → etiqueta "desconocida"
    assert "desconocida" in result.text_context
    mocks["annotator"].draw_numbered.assert_called_once()
    # Verificar que solo pasó las desconocidas al anotador
    args, _ = mocks["annotator"].draw_numbered.call_args
    assert args[0] == b"\xff\xd8\xff_original"
    unknown_passed = args[1]
    assert len(unknown_passed) == 1
    assert unknown_passed[0].status == MatchStatus.UNKNOWN
    mocks["metadata_repo"].save.assert_called_once()


# ----------------------------------------------------------------------
# 5. unknown_in_group
# ----------------------------------------------------------------------


async def test_unknown_group_no_annotates_but_describe_scene():
    uc, mocks = _build_use_case()
    mocks["vision"].detect_and_embed.return_value = [_detection()]
    mocks["face_registry"].find_matches.return_value = []

    result = await uc.execute(
        image_bytes=b"\xff\xd8\xff",
        history_id=100,
        agent_id="test",
        channel="telegram",
        chat_id="grupo-1",
        chat_type="group",
    )

    assert result.annotated_image is None
    assert "desconocida" in result.text_context
    assert "chat privado" in result.text_context
    mocks["annotator"].draw_numbered.assert_not_called()
    # Sigue persistiendo metadata para auditoría
    mocks["metadata_repo"].save.assert_called_once()


# ----------------------------------------------------------------------
# 6. ignored_filtered
# ----------------------------------------------------------------------


async def test_ignored_filters_silently_but_persists_metadata():
    uc, mocks = _build_use_case()
    ignored = Person(name=None, category="ignorada", embeddings_count=1)
    mocks["vision"].detect_and_embed.return_value = [_detection()]
    mocks["face_registry"].find_matches.return_value = [
        _candidate_match(ignored, 0.92)  # Match alto
    ]

    result = await uc.execute(
        image_bytes=b"\xff\xd8\xff",
        history_id=200,
        agent_id="test",
        channel="telegram",
        chat_id="chat-1",
        chat_type="private",
    )

    # NO aparece en el texto
    assert "ignorada" not in result.text_context.lower()
    assert "Personas reconocidas" not in result.text_context
    assert "Caras desconocidas" not in result.text_context
    # No anota imagen (no hay desconocidas/ambiguas reales)
    assert result.annotated_image is None
    mocks["annotator"].draw_numbered.assert_not_called()
    # PERO persiste metadata para auditoría
    mocks["metadata_repo"].save.assert_called_once()
    # Verificamos que la metadata incluye la cara ignorada
    args, _ = mocks["metadata_repo"].save.call_args
    metadata = args[0]
    assert len(metadata.faces) == 1
    assert metadata.faces[0].category == "ignorada"


# ----------------------------------------------------------------------
# Bonus: thresholds - ambiguous case
# ----------------------------------------------------------------------


async def test_ambiguous_score_generates_annotation_in_private():
    """Score entre ambiguous_threshold (0.40) y match_threshold (0.55) → ambiguous."""
    config = PhotosSettings(match_threshold=0.55, ambiguous_threshold=0.40)
    uc, mocks = _build_use_case(photos_config=config)
    persona = Person(name="Quizás Alberto", embeddings_count=1)
    mocks["vision"].detect_and_embed.return_value = [_detection()]
    mocks["face_registry"].find_matches.return_value = [
        _candidate_match(persona, 0.45)  # ambiguo
    ]

    result = await uc.execute(
        image_bytes=b"\xff\xd8\xff",
        history_id=500,
        agent_id="test",
        channel="telegram",
        chat_id="chat-1",
        chat_type="private",
    )

    # Ambiguo se anota y el contexto expone el candidato con su score
    assert result.annotated_image is not None
    assert "numeradas en la imagen anotada" in result.text_context
    assert "Quizás Alberto" in result.text_context
    assert "0.45" in result.text_context
    assert "posible match" in result.text_context
    mocks["annotator"].draw_numbered.assert_called_once()


# ----------------------------------------------------------------------
# analysis_only: foto con caption suprime enrollment
# ----------------------------------------------------------------------


async def test_analysis_only_suppresses_image_annotated():
    """Con analysis_only=True no se genera imagen anotada aunque haya caras desconocidas."""
    uc, mocks = _build_use_case()
    mocks["vision"].detect_and_embed.return_value = [_detection()]
    mocks["face_registry"].find_matches.return_value = []

    result = await uc.execute(
        image_bytes=b"\xff\xd8\xff",
        history_id=99,
        agent_id="test",
        channel="telegram",
        chat_id="chat-1",
        chat_type="private",
        analysis_only=True,
    )

    assert result.annotated_image is None
    mocks["annotator"].draw_numbered.assert_not_called()


async def test_analysis_only_suppresses_face_refs_and_enrollment():
    """Con analysis_only=True el contexto no incluye face_ref ni sugerencias de registro."""
    uc, mocks = _build_use_case()
    mocks["vision"].detect_and_embed.return_value = [_detection()]
    mocks["face_registry"].find_matches.return_value = []

    result = await uc.execute(
        image_bytes=b"\xff\xd8\xff",
        history_id=99,
        agent_id="test",
        channel="telegram",
        chat_id="chat-1",
        chat_type="private",
        analysis_only=True,
    )

    assert "face_ref" not in result.text_context
    assert "add_photo_to_person" not in result.text_context
    assert "register_face" not in result.text_context


async def test_analysis_only_ambiguous_shows_candidate_without_enrollment():
    """Con analysis_only=True, una cara ambigua muestra el candidato pero sin face_ref."""
    config = PhotosSettings(match_threshold=0.55, ambiguous_threshold=0.40)
    uc, mocks = _build_use_case(photos_config=config)
    persona = Person(name="Alberto", embeddings_count=1)
    mocks["vision"].detect_and_embed.return_value = [_detection()]
    mocks["face_registry"].find_matches.return_value = [_candidate_match(persona, 0.47)]

    result = await uc.execute(
        image_bytes=b"\xff\xd8\xff",
        history_id=99,
        agent_id="test",
        channel="telegram",
        chat_id="chat-1",
        chat_type="private",
        analysis_only=True,
    )

    assert "Alberto" in result.text_context
    assert "0.47" in result.text_context
    assert "face_ref" not in result.text_context
    assert result.annotated_image is None


# ----------------------------------------------------------------------
# Bonus: scene_describer is None → graceful
# ----------------------------------------------------------------------


async def test_without_scene_describer_has_no_section_scene():
    uc, mocks = _build_use_case(scene_describer=None)
    # Pasamos un scene_describer None explícito
    uc._scene_describer = None
    mocks["vision"].detect_and_embed.return_value = []

    result = await uc.execute(
        image_bytes=b"\xff\xd8\xff",
        history_id=600,
        agent_id="test",
        channel="telegram",
        chat_id="chat-1",
        chat_type="private",
    )

    assert "Descripción de la escena" not in result.text_context
    assert "No se pudo" not in result.text_context
