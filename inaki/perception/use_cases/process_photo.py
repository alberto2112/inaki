"""Caso de uso para procesar una foto entrante via Telegram.

Orquesta visión + registro facial + descripción de escena + anotación + metadata.
Produce un texto contextual en español que el agente principal recibe como
``user_input`` adicional, y opcionalmente una imagen anotada para enviar al usuario.

Solo conoce sus ports, su dominio y el tracer del kernel; nunca un adapter.
"""

from __future__ import annotations

import io
import logging
from datetime import datetime
from typing import Protocol

import numpy as np

from inaki.perception.domain.face import (
    FaceDetection,
    FaceMatch,
    MatchStatus,
    MessageFaceMetadata,
    Person,
    ProcessPhotoResult,
)
from inaki.perception.ports.face_metadata import IMessageFaceMetadataRepo
from inaki.perception.ports.face_registry import IFaceRegistryPort
from inaki.perception.ports.scene import ISceneDescriberPort
from inaki.perception.ports.vision import IVisionPort
from inaki.kernel.ports.turn_tracer_port import ITurnTracer, NullTurnTracer
from inaki.perception.settings import PhotosSettings

logger = logging.getLogger(__name__)


class IPhotoAnnotator(Protocol):
    """Protocolo duck-typed para el anotador. Lo implementa PillowPhotoAnnotator."""

    def draw_numbered(
        self, image_bytes: bytes, faces: list[FaceMatch]
    ) -> bytes:  # pragma: no cover
        ...


class ProcessPhotoUseCase:
    """Procesa una foto entrante: detecta caras, identifica personas, describe escena.

    Devuelve un texto en español que se inyecta como contexto al agente principal,
    más opcionalmente una imagen anotada para enviar al usuario cuando hay caras
    desconocidas en chat privado.

    Se llama desde el adaptador inbound de Telegram (``filters.PHOTO`` handler).
    El adaptador, después de recibir el resultado, llama a ``run_agent.execute()``
    con ``user_input=text_context``.
    """

    def __init__(
        self,
        vision: IVisionPort,
        face_registry: IFaceRegistryPort,
        scene_describer: ISceneDescriberPort | None,
        annotator: IPhotoAnnotator,
        metadata_repo: IMessageFaceMetadataRepo,
        config: PhotosSettings,
        tracer: ITurnTracer | None = None,
    ) -> None:
        self._vision = vision
        self._face_registry = face_registry
        self._scene_describer = scene_describer
        self._annotator = annotator
        self._metadata_repo = metadata_repo
        self._config = config
        # Trazas del modo debug (``--debug`` / ``app.debug``): la traza
        # ``photo.analysis`` reemplaza al viejo fichero /tmp/inaki.photo-debug.
        self._tracer: ITurnTracer = tracer or NullTurnTracer()

    async def execute(
        self,
        image_bytes: bytes,
        history_id: int,
        agent_id: str,
        channel: str,
        chat_id: str,
        chat_type: str,
        analysis_only: bool = False,
        scene_prompt: str | None = None,
    ) -> ProcessPhotoResult:
        """Procesa una foto entrante y devuelve contexto para el agente.

        Args:
            image_bytes: Bytes de la foto descargada (JPEG/PNG).
            history_id: ID del mensaje de la foto en history.db (ya persistido).
            agent_id: ID del agente que recibe la foto.
            channel: Canal del mensaje (ej: 'telegram').
            chat_id: ID del chat dentro del canal.
            chat_type: Tipo de chat: 'private', 'group', 'supergroup', 'channel'.
            analysis_only: Si True (foto con caption), suprime la imagen anotada y
                las sugerencias de enrollment. El agente recibe reconocimiento de
                personas y escena, pero sin face_refs ni prompts de registro.

        Returns:
            ProcessPhotoResult con texto contextual, imagen anotada opcional, y
            flag ``should_skip_run_agent`` para indicar al adapter que omita el
            ciclo del agente (ej: cuando photos.enabled=False).
        """
        # 1. Feature deshabilitada
        if not self._config.enabled:
            return ProcessPhotoResult(
                text_context="",
                annotated_image=None,
                should_skip_run_agent=True,
            )

        # 2. Detectar caras + embeddings
        detections = await self._vision.detect_and_embed(image_bytes)

        # 3. Construir FaceMatch por cara con status según thresholds
        face_matches = await self._build_face_matches(detections, history_id)

        # 4. Filtrar y categorizar para output
        is_private = chat_type == "private" and self._config.enrollment_chats == "private"
        unknown = [
            fm for fm in face_matches if fm.status in (MatchStatus.UNKNOWN, MatchStatus.AMBIGUOUS)
        ]

        # 5. Imagen anotada (solo en chat privado con caras desconocidas/ambiguas,
        #    y solo cuando el usuario NO mandó caption — analysis_only suprime el enrollment).
        annotated_image: bytes | None = None
        if is_private and unknown and not analysis_only:
            annotated_image = self._annotator.draw_numbered(image_bytes, unknown)

        # 6. Descripción de escena (siempre que haya describer; degrade graceful)
        scene_description = await self.describe_scene(image_bytes, prompt=scene_prompt)

        # 7. Construir contexto textual en español
        text_context = self._build_context(
            face_matches=face_matches,
            scene_description=scene_description,
            is_private=is_private,
            analysis_only=analysis_only,
        )

        # 8. Persistir metadata (incluye ignoradas para auditoría)
        if face_matches:
            await self._persist_metadata(
                detections=detections,
                face_matches=face_matches,
                history_id=history_id,
                agent_id=agent_id,
                channel=channel,
                chat_id=chat_id,
            )

        self._tracer.trace(
            "photo.analysis",
            agent_id=agent_id,
            channel=channel,
            chat_id=chat_id,
            chat_type=chat_type,
            image_bytes=len(image_bytes),
            detections=len(detections),
            matches=[self._match_summary(fm) for fm in face_matches],
            scene=scene_description,
            text_context=text_context,
        )

        return ProcessPhotoResult(
            text_context=text_context,
            annotated_image=annotated_image,
            should_skip_run_agent=False,
        )

    # ------------------------------------------------------------------
    # Helpers privados
    # ------------------------------------------------------------------

    def _match_summary(self, fm: FaceMatch) -> dict[str, object]:
        """Lo que la traza ``photo.analysis`` dice de cada cara, sin embeddings."""
        top: dict[str, object] | None = None
        if fm.candidates:
            persona, score = fm.candidates[0]
            top = {"persona": self._format_name(persona), "score": round(score, 3)}
        return {
            "face_ref": fm.face_ref,
            "status": fm.status.value,
            "categoria": fm.category,
            "top": top,
        }

    async def _build_face_matches(
        self,
        detections: list[FaceDetection],
        history_id: int,
    ) -> list[FaceMatch]:
        """Construye un FaceMatch por cara detectada, aplicando thresholds del config.

        ``find_matches`` del registro devuelve un FaceMatch por candidato KNN
        (placeholder face_ref/bbox). Acá los consolidamos en un FaceMatch por
        cara con todos los candidatos juntos y status calculado.
        """
        match_threshold = self._config.match_threshold
        ambiguous_threshold = self._config.ambiguous_threshold

        face_matches: list[FaceMatch] = []
        for idx, detection in enumerate(detections):
            face_ref = f"{history_id}#{idx}"
            embedding_np = np.asarray(detection.embedding, dtype=np.float32)

            raw_candidates = await self._face_registry.find_matches(embedding=embedding_np, k=3)
            candidates: list[tuple[Person, float]] = []
            for fm in raw_candidates:
                if fm.candidates:
                    candidates.append(fm.candidates[0])

            # Status según top candidato
            if candidates:
                top_persona, top_score = candidates[0]
                top_category = top_persona.category
                if top_score >= match_threshold:
                    status = MatchStatus.MATCHED
                elif top_score >= ambiguous_threshold:
                    status = MatchStatus.AMBIGUOUS
                else:
                    status = MatchStatus.UNKNOWN
            else:
                top_category = None
                status = MatchStatus.UNKNOWN

            face_matches.append(
                FaceMatch(
                    face_ref=face_ref,
                    bbox=detection.bbox,
                    candidates=candidates,
                    status=status,
                    category=top_category,
                )
            )
        return face_matches

    async def describe_scene(self, image_bytes: bytes, prompt: str | None = None) -> str | None:
        """Llama al describer si está configurado. Degrade graceful en error."""
        if self._scene_describer is None:
            return None
        try:
            return await self._scene_describer.describe_image(image_bytes, prompt=prompt)
        except Exception as exc:  # noqa: BLE001 — degrade graceful intencional
            logger.warning("Falló la descripción de escena (%s)", type(exc).__name__)
            logger.debug("Falló la descripción de escena: %s", exc)
            return None

    def _build_context(
        self,
        *,
        face_matches: list[FaceMatch],
        scene_description: str | None,
        is_private: bool,
        analysis_only: bool = False,
    ) -> str:
        """Construye el texto contextual en español para el agente.

        Lista unificada de caras ordenada por idx (igual que la imagen anotada)
        para que el agente nunca confunda qué número corresponde a qué persona.
        El sender se antepone en el adapter de Telegram con el prefijo
        ``{sender} (foto): ...`` en grupos — acá no se incluye encabezado.
        """
        sections: list[str] = []

        visible = [fm for fm in face_matches if fm.category != "ignorada"]
        visible.sort(key=lambda fm: self._idx_from_face_ref(fm.face_ref))

        if visible:
            has_unidentified = any(
                fm.status in (MatchStatus.UNKNOWN, MatchStatus.AMBIGUOUS) for fm in visible
            )
            lines = [f"Caras detectadas ({len(visible)}):"]
            for fm in visible:
                idx_str = fm.face_ref.split("#")[-1] if "#" in fm.face_ref else fm.face_ref
                if fm.status == MatchStatus.MATCHED and fm.candidates:
                    top_persona, top_score = fm.candidates[0]
                    name = self._format_name(top_persona)
                    lines.append(
                        f"- Cara [{idx_str}]: {name} — reconocida (similitud {top_score:.2f})"
                    )
                elif fm.status == MatchStatus.AMBIGUOUS and fm.candidates:
                    top_persona, top_score = fm.candidates[0]
                    name = self._format_name(top_persona)
                    if is_private and not analysis_only:
                        lines.append(
                            f"- Cara [{idx_str}]: posible match {name} (similitud {top_score:.2f}, no confirmado)"
                            f" — face_ref: {fm.face_ref}. Podés usar add_photo_to_person para reforzar."
                        )
                    else:
                        lines.append(
                            f"- Cara [{idx_str}]: posible match {name} (similitud {top_score:.2f}, no confirmado)"
                        )
                else:
                    if is_private and not analysis_only:
                        lines.append(f"- Cara [{idx_str}]: desconocida — face_ref: {fm.face_ref}")
                    else:
                        lines.append(f"- Cara [{idx_str}]: desconocida")

            if has_unidentified and not is_private:
                lines.append(
                    "(El registro de nuevas personas solo está disponible en chat privado.)"
                )
            elif has_unidentified and is_private and not analysis_only:
                lines.append("Las caras no identificadas están numeradas en la imagen anotada.")

            sections.append("\n".join(lines))

        if scene_description is not None:
            sections.append(f"Descripción de la escena:\n{scene_description}")
        elif self._scene_describer is not None:
            sections.append("No se pudo obtener descripción de escena.")
        elif not visible:
            sections.append("(Sin descripción de escena configurada y sin caras detectadas.)")

        return "\n\n".join(sections)

    @staticmethod
    def _idx_from_face_ref(face_ref: str) -> int:
        try:
            return int(face_ref.split("#")[-1])
        except (ValueError, IndexError):
            return 0

    @staticmethod
    def _format_name(persona: Person) -> str:
        """Formatea el nombre completo de una persona para mostrar al usuario."""
        parts: list[str] = []
        if persona.name:
            parts.append(persona.name)
        if persona.last_name:
            parts.append(persona.last_name)
        return " ".join(parts) if parts else "(sin nombre)"

    async def _persist_metadata(
        self,
        *,
        detections: list[FaceDetection],
        face_matches: list[FaceMatch],
        history_id: int,
        agent_id: str,
        channel: str,
        chat_id: str,
    ) -> None:
        """Serializa embeddings y guarda metadata para resolver face_ref después."""
        embeddings_blob = self._serialize_embeddings(detections)
        await self._metadata_repo.save(
            MessageFaceMetadata(
                history_id=history_id,
                agent_id=agent_id,
                channel=channel,
                chat_id=chat_id,
                faces=face_matches,
                embeddings_blob=embeddings_blob,
                created_at=datetime.utcnow(),
            )
        )

    @staticmethod
    def _serialize_embeddings(detections: list[FaceDetection]) -> bytes:
        """Serializa todos los embeddings como numpy savez_compressed."""
        if not detections:
            return b""
        arrays = {
            str(idx): np.asarray(d.embedding, dtype=np.float32) for idx, d in enumerate(detections)
        }
        buffer = io.BytesIO()
        np.savez_compressed(buffer, **arrays)  # type: ignore[arg-type]  # el stub lo confunde con allow_pickle
        return buffer.getvalue()
