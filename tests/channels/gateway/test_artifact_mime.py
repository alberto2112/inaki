"""The gateway recognises a .iart artifact by its extension: its own mime, stored as a file."""

from __future__ import annotations

from pathlib import Path

from inaki.channels.gateway.files import FileStore, SqliteFiles, attachment_type, safe_mime
from inaki.shared.artifact import ARTIFACT_MIME


def test_iart_name_resolves_to_the_artifact_mime() -> None:
    assert ARTIFACT_MIME == "application/vnd.inaki.artifact+zip"
    assert safe_mime(None, "grafico.iart") == ARTIFACT_MIME
    assert safe_mime(None, "GRAFICO.IART") == ARTIFACT_MIME


def test_other_names_still_resolve_through_mimetypes() -> None:
    assert safe_mime(None, "informe.pdf") == "application/pdf"
    assert safe_mime(None, "sin_extension") == "application/octet-stream"


def test_artifact_is_a_file_attachment() -> None:
    assert attachment_type(ARTIFACT_MIME) == "file"


async def test_agent_delivery_of_an_iart_keeps_extension_and_mime(tmp_path: Path) -> None:
    store = FileStore(SqliteFiles(tmp_path / "gateway.db"))
    source = tmp_path / "grafico.iart"
    source.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

    file = await store.copy(
        workspace=str(tmp_path / "ws"),
        user_id="marta",
        session_id="s1",
        agent_id="dev",
        source=source,
    )

    assert file.mime == ARTIFACT_MIME
    assert file.name == "grafico.iart"
    assert Path(file.path).suffix == ".iart"
