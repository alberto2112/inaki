"""
Chunker de documentos para DocumentKnowledgeSource.

Estrategia:
- Markdown (.md): split en headers (#, ##, ###) y luego ventana deslizante dentro de cada sección.
- PDF (.pdf): extrae texto por página con pypdf.PdfReader y aplica ventana deslizante sobre el total.
- Cualquier otro archivo (txt, etc.): ventana deslizante pura.

Retorna una lista de strings (chunks).
"""

from __future__ import annotations

import re
from pathlib import Path


def _sliding_window(words: list[str], chunk_size: int, chunk_overlap: int) -> list[str]:
    """Genera chunks de `chunk_size` palabras con solapamiento de `chunk_overlap`."""
    if not words:
        return []

    stride = max(1, chunk_size - chunk_overlap)
    chunks: list[str] = []
    start = 0

    while start < len(words):
        fin = start + chunk_size
        chunk = " ".join(words[start:fin])
        if chunk.strip():
            chunks.append(chunk)
        start += stride

    return chunks


def _extract_markdown_sections(text: str) -> list[str]:
    """
    Divide un texto Markdown en secciones por headers (# / ## / ###).
    El texto antes del primer header se trata como sección anónima.
    """
    header_pattern = re.compile(r"^#{1,3} .+", re.MULTILINE)
    sections: list[str] = []

    positions = [m.start() for m in header_pattern.finditer(text)]

    if not positions:
        return [text]

    # Texto antes del primer header
    if positions[0] > 0:
        prefix = text[: positions[0]].strip()
        if prefix:
            sections.append(prefix)

    for i, start in enumerate(positions):
        fin = positions[i + 1] if i + 1 < len(positions) else len(text)
        section = text[start:fin].strip()
        if section:
            sections.append(section)

    return sections


def _extract_pdf_text(path: Path) -> str:
    """
    Extrae el texto completo de un PDF usando pypdf.PdfReader.
    Las páginas se concatenan con un salto de línea.
    """
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ImportError(
            "pypdf es requerido para procesar archivos PDF. Instalá con: pip install pypdf"
        ) from exc

    reader = PdfReader(str(path))
    pages: list[str] = []
    for page in reader.pages:
        text = page.extract_text() or ""
        if text.strip():
            pages.append(text)

    return "\n".join(pages)


def chunk_file(
    path: Path,
    chunk_size: int = 500,
    chunk_overlap: int = 80,
) -> list[str]:
    """
    Lee un archivo y lo divide en chunks de `chunk_size` palabras con `chunk_overlap` de solapamiento.

    Args:
        path: Ruta al archivo a procesar.
        chunk_size: Tamaño de cada chunk en palabras.
        chunk_overlap: Número de palabras de solapamiento entre chunks consecutivos.

    Returns:
        Lista de strings (chunks). Vacío si el archivo no tiene contenido útil.

    Raises:
        OSError: Si el archivo no se puede leer.
        ImportError: Si se necesita pypdf y no está instalado.
    """
    suffix = path.suffix.lower()

    if suffix == ".pdf":
        text = _extract_pdf_text(path)
        words = text.split()
        return _sliding_window(words, chunk_size, chunk_overlap)

    # Markdown y texto plano
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        raise

    if not text.strip():
        return []

    if suffix == ".md":
        sections = _extract_markdown_sections(text)
        chunks: list[str] = []
        for section in sections:
            words = section.split()
            chunks.extend(_sliding_window(words, chunk_size, chunk_overlap))
        return chunks

    # Texto plano y cualquier otro formato
    words = text.split()
    return _sliding_window(words, chunk_size, chunk_overlap)
