"""Tests de la gramática canónica de attachments (attachment.py).

La gramática es la fuente ÚNICA del formato que los canales persisten en
history.db — estos tests fijan el contrato textual que el LLM aprende vía
ATTACHMENTS_SECTION.
"""

from __future__ import annotations

from inaki.shared.attachment import (
    IncomingAttachment,
    format_album,
    format_analysis_delta,
    format_attachment,
)

# ---------------------------------------------------------------------------
# header_line
# ---------------------------------------------------------------------------


def test_photo_only_path():
    att = IncomingAttachment(type="photo", path="/ws/telegram/abc.jpg")
    assert att.header_line() == "@photo at /ws/telegram/abc.jpg"


def test_file_with_name_and_mime():
    att = IncomingAttachment(
        type="file",
        name="informe.pdf",
        mime="application/pdf",
        path="/ws/telegram/xyz.pdf",
    )
    assert att.header_line() == "@file informe.pdf (application/pdf) at /ws/telegram/xyz.pdf"


def test_audio_degraded_without_path_uses_pending_with_id():
    att = IncomingAttachment(type="audio", mime="audio/ogg", file_ref="AUD-uniq")
    line = att.header_line()
    assert line.startswith("@audio (audio/ogg) pending (id: AUD-uniq)")
    assert "download_from_telegram" in line


def test_degraded_without_file_ref_omits_id():
    att = IncomingAttachment(type="video")
    line = att.header_line()
    assert "pending — retrieve with download_from_telegram" in line
    assert "(id:" not in line


# ---------------------------------------------------------------------------
# format_attachment — líneas auxiliares
# ---------------------------------------------------------------------------


def test_order_fixed_auxiliaries_transcription_analysis_caption():
    att = IncomingAttachment(type="audio", path="/a.ogg")
    block = format_attachment(
        att, transcription="hola", analysis="una escena", caption="procesá esto"
    )
    lines = block.split("\n")
    assert lines[0] == "@audio at /a.ogg"
    assert lines[1] == "@transcription: hola"
    assert lines[2] == "@analysis: una escena"
    assert lines[3] == "@caption: procesá esto"


def test_auxiliaries_empty_blank_are_omitted():
    att = IncomingAttachment(type="photo", path="/p.jpg")
    block = format_attachment(att, transcription="", analysis="   ", caption=None)
    assert block == "@photo at /p.jpg"


def test_caption_strips():
    att = IncomingAttachment(type="photo", path="/p.jpg")
    block = format_attachment(att, caption="  mirá esto  ")
    assert block.endswith("@caption: mirá esto")


# ---------------------------------------------------------------------------
# format_album
# ---------------------------------------------------------------------------


def test_album_with_members_and_caption():
    members = [
        IncomingAttachment(type="photo", path="/1.jpg"),
        IncomingAttachment(type="photo", path="/2.jpg"),
        IncomingAttachment(type="file", name="doc.pdf", mime="application/pdf", path="/3.pdf"),
    ]
    block = format_album(members, caption="guardalas en /fotos")
    lines = block.split("\n")
    assert lines[0] == "@album (3 items):"
    assert lines[1] == "@photo at /1.jpg"
    assert lines[2] == "@photo at /2.jpg"
    assert lines[3] == "@file doc.pdf (application/pdf) at /3.pdf"
    assert lines[4] == "@caption: guardalas en /fotos"


def test_album_empty_degrades_pending():
    block = format_album([], caption="mandalas por mail")
    lines = block.split("\n")
    assert lines[0] == "@album pending — retrieve with download_from_telegram"
    assert lines[1] == "@caption: mandalas por mail"


def test_album_member_degraded_keeps_pending():
    members = [
        IncomingAttachment(type="photo", path="/1.jpg"),
        IncomingAttachment(type="photo", file_ref="ph-2"),
    ]
    block = format_album(members)
    assert "@photo at /1.jpg" in block
    assert "@photo pending (id: ph-2)" in block


# ---------------------------------------------------------------------------
# format_analysis_delta — análisis tardío de un attachment ya persistido
# ---------------------------------------------------------------------------


def test_analysis_delta_reference_path_and_no_repeat_header():
    """La razón de existir de esta forma: NO repetir la línea @photo.

    Si el delta trajera el header, el LLM vería la misma foto dos veces (una
    sin análisis y otra con) y ese duplicado quedaría en history.db para
    siempre.
    """
    att = IncomingAttachment(type="photo", path="/cache/foto.jpg")
    block = format_analysis_delta(att, "se ve a Alberto en una terraza")

    assert block == "@analysis (for /cache/foto.jpg): se ve a Alberto en una terraza"
    assert "@photo" not in block


def test_analysis_delta_degrades_file_ref_without_path():
    """Sin path (pre-descarga fallida) referencia por id, igual que header_line."""
    att = IncomingAttachment(type="photo", file_ref="ph-9")
    block = format_analysis_delta(att, "dos personas")

    assert block == "@analysis (for id: ph-9): dos personas"


def test_analysis_delta_no_carries_caption():
    """El caption ya viaja en el bloque original — duplicarlo reintroduce el bug."""
    att = IncomingAttachment(type="photo", path="/cache/foto.jpg")
    block = format_analysis_delta(att, "  una terraza  ")

    assert "@caption" not in block
    assert block.endswith("una terraza"), "el análisis se normaliza con strip()"
