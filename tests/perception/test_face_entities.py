"""Tests para las entidades de dominio del reconocimiento facial.

Cubre: Person, BBox, FaceDetection, MatchStatus, FaceMatch, MessageFaceMetadata.
"""

from __future__ import annotations

import uuid
from datetime import datetime

import pytest

from inaki.perception.domain.face import (
    BBox,
    FaceDetection,
    FaceMatch,
    MatchStatus,
    MessageFaceMetadata,
    Person,
)

# ---------------------------------------------------------------------------
# Person
# ---------------------------------------------------------------------------


class TestPerson:
    def test_person_with_all_fields(self) -> None:
        persona = Person(
            name="Alberto",
            last_name="García",
            birth_date="1990-05-15",
            relationship="dueño",
            notes="Persona de prueba",
        )
        assert persona.name == "Alberto"
        assert persona.last_name == "García"
        assert persona.relationship == "dueño"

    def test_person_name_nullable(self) -> None:
        """nombre=None es válido — se usa para personas ignoradas."""
        persona = Person(name=None)
        assert persona.name is None

    def test_person_ignored_with_category(self) -> None:
        """Persona ignorada tiene categoria='ignorada' y nombre=None."""
        persona = Person(name=None, category="ignorada")
        assert persona.name is None
        assert persona.category == "ignorada"

    def test_person_normal_category_none(self) -> None:
        """Persona normal tiene categoria=None por defecto."""
        persona = Person(name="Inaki")
        assert persona.category is None

    def test_person_id_generated_automatically(self) -> None:
        persona = Person(name="Test")
        assert persona.id is not None
        # Debe ser un UUID válido
        uuid.UUID(persona.id)

    def test_person_ids_unique(self) -> None:
        p1 = Person(name="A")
        p2 = Person(name="B")
        assert p1.id != p2.id

    def test_person_embeddings_count_default_zero(self) -> None:
        persona = Person(name="Test")
        assert persona.embeddings_count == 0

    def test_person_created_at_is_generated(self) -> None:
        persona = Person(name="Test")
        assert isinstance(persona.created_at, datetime)

    def test_person_serializable_json(self) -> None:
        """Round-trip JSON sin pérdida de campos."""
        persona = Person(name="Alberto", category=None)
        json_str = persona.model_dump_json()
        persona2 = Person.model_validate_json(json_str)
        assert persona2.name == persona.name
        assert persona2.id == persona.id
        assert persona2.category == persona.category

    def test_person_ignored_serializable_json(self) -> None:
        """Persona ignorada sobrevive round-trip JSON."""
        persona = Person(name=None, category="ignorada")
        json_str = persona.model_dump_json()
        persona2 = Person.model_validate_json(json_str)
        assert persona2.name is None
        assert persona2.category == "ignorada"


# ---------------------------------------------------------------------------
# BBox
# ---------------------------------------------------------------------------


class TestBBox:
    def test_bbox_fields_correct(self) -> None:
        bbox = BBox(x=10, y=20, w=100, h=150)
        assert bbox.x == 10
        assert bbox.y == 20
        assert bbox.w == 100
        assert bbox.h == 150

    def test_bbox_serializable(self) -> None:
        bbox = BBox(x=0, y=0, w=50, h=50)
        data = bbox.model_dump()
        assert data == {"x": 0, "y": 0, "w": 50, "h": 50}


# ---------------------------------------------------------------------------
# FaceDetection
# ---------------------------------------------------------------------------


class TestFaceDetection:
    def test_face_detection_fields_correct(self) -> None:
        emb = [0.1] * 512
        bbox = BBox(x=10, y=20, w=100, h=150)
        det = FaceDetection(bbox=bbox, embedding=emb, detection_score=0.95)
        assert det.embedding == emb
        assert det.detection_score == 0.95
        assert det.bbox == bbox

    def test_face_detection_embedding_is_list_of_floats(self) -> None:
        emb = [float(i) for i in range(512)]
        det = FaceDetection(
            bbox=BBox(x=0, y=0, w=1, h=1),
            embedding=emb,
            detection_score=0.8,
        )
        assert len(det.embedding) == 512
        assert all(isinstance(v, float) for v in det.embedding)


# ---------------------------------------------------------------------------
# MatchStatus
# ---------------------------------------------------------------------------


class TestMatchStatus:
    def test_match_status_values(self) -> None:
        assert MatchStatus.MATCHED == "matched"
        assert MatchStatus.AMBIGUOUS == "ambiguous"
        assert MatchStatus.UNKNOWN == "unknown"

    def test_match_status_is_str(self) -> None:
        assert isinstance(MatchStatus.MATCHED, str)


# ---------------------------------------------------------------------------
# FaceMatch
# ---------------------------------------------------------------------------


class TestFaceMatch:
    def _persona(self, name: str | None = "Test", category: str | None = None) -> Person:
        return Person(name=name, category=category)

    def _bbox(self) -> BBox:
        return BBox(x=10, y=20, w=100, h=150)

    def test_face_match_matched(self) -> None:
        persona = self._persona("Alberto")
        fm = FaceMatch(
            face_ref="4231#0",
            bbox=self._bbox(),
            candidates=[(persona, 0.82)],
            status=MatchStatus.MATCHED,
            category=None,
        )
        assert fm.status == MatchStatus.MATCHED
        assert fm.candidates[0][0].name == "Alberto"

    def test_face_ref_format_history_id_hash_idx(self) -> None:
        """face_ref debe tener formato '{history_id}#{idx}'."""
        fm = FaceMatch(
            face_ref="4231#0",
            bbox=self._bbox(),
            candidates=[],
            status=MatchStatus.UNKNOWN,
        )
        parts = fm.face_ref.split("#")
        assert len(parts) == 2
        assert parts[0] == "4231"
        assert parts[1] == "0"

    def test_face_match_with_person_ignored(self) -> None:
        """FaceMatch puede tener categoria='ignorada' cuando el mejor candidato es ignorado."""
        ignored_person = self._persona(name=None, category="ignorada")
        fm = FaceMatch(
            face_ref="100#1",
            bbox=self._bbox(),
            candidates=[(ignored_person, 0.75)],
            status=MatchStatus.MATCHED,
            category="ignorada",
        )
        assert fm.category == "ignorada"
        assert fm.candidates[0][0].name is None

    def test_face_match_category_none_by_default(self) -> None:
        fm = FaceMatch(
            face_ref="1#0",
            bbox=self._bbox(),
            candidates=[],
            status=MatchStatus.UNKNOWN,
        )
        assert fm.category is None

    def test_face_match_multiple_candidates(self) -> None:
        p1 = self._persona("Alberto")
        p2 = self._persona("Inaki")
        fm = FaceMatch(
            face_ref="99#0",
            bbox=self._bbox(),
            candidates=[(p1, 0.82), (p2, 0.45)],
            status=MatchStatus.MATCHED,
        )
        assert len(fm.candidates) == 2
        assert fm.candidates[0][1] > fm.candidates[1][1]  # ordenados desc

    def test_face_match_serializable_json(self) -> None:
        """FaceMatch sobrevive round-trip JSON."""
        persona = self._persona("Alberto")
        fm = FaceMatch(
            face_ref="4231#0",
            bbox=self._bbox(),
            candidates=[(persona, 0.82)],
            status=MatchStatus.MATCHED,
        )
        json_str = fm.model_dump_json()
        fm2 = FaceMatch.model_validate_json(json_str)
        assert fm2.face_ref == "4231#0"
        assert fm2.status == MatchStatus.MATCHED
        assert fm2.candidates[0][1] == pytest.approx(0.82)


# ---------------------------------------------------------------------------
# MessageFaceMetadata
# ---------------------------------------------------------------------------


class TestMessageFaceMetadata:
    def _face_match(self, face_ref: str = "1#0") -> FaceMatch:
        return FaceMatch(
            face_ref=face_ref,
            bbox=BBox(x=0, y=0, w=50, h=50),
            candidates=[],
            status=MatchStatus.UNKNOWN,
        )

    def test_message_face_metadata_construction(self) -> None:
        metadata = MessageFaceMetadata(
            history_id=42,
            agent_id="general",
            channel="telegram",
            chat_id="12345",
            faces=[self._face_match("42#0"), self._face_match("42#1")],
            embeddings_blob=b"\x00\x01\x02",
            created_at=datetime.utcnow(),
        )
        assert metadata.history_id == 42
        assert metadata.agent_id == "general"
        assert len(metadata.faces) == 2

    def test_message_face_metadata_round_trip_dict(self) -> None:
        """MessageFaceMetadata sobrevive round-trip dict (para almacenamiento en DB)."""
        blob = b"\xde\xad\xbe\xef"
        metadata = MessageFaceMetadata(
            history_id=100,
            agent_id="test",
            channel="telegram",
            chat_id="999",
            faces=[self._face_match("100#0")],
            embeddings_blob=blob,
            created_at=datetime.utcnow(),
        )
        data = metadata.model_dump()
        metadata2 = MessageFaceMetadata.model_validate(data)
        assert metadata2.history_id == 100
        assert metadata2.agent_id == "test"
        assert len(metadata2.faces) == 1
        assert metadata2.faces[0].face_ref == "100#0"
        # embeddings_blob sobrevive como bytes
        assert metadata2.embeddings_blob == blob

    def test_message_face_metadata_empty_faces(self) -> None:
        """faces=[] es válido (foto sin caras detectadas)."""
        metadata = MessageFaceMetadata(
            history_id=1,
            agent_id="test",
            channel="telegram",
            chat_id="0",
            faces=[],
            embeddings_blob=b"",
            created_at=datetime.utcnow(),
        )
        assert metadata.faces == []
