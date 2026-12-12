"""
Tests unitarios para adapters/outbound/knowledge/_chunker.py.

Verifica:
- Ventana deslizante (chunk_size, chunk_overlap)
- Split por headers Markdown + ventana dentro de cada sección
- Texto plano (.txt) → ventana deslizante pura
- PDF via pypdf (mockeado para no depender del archivo real)
- Archivo vacío → lista vacía
- Overlap incorrecto (mayor que chunk_size) → no explota
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from inaki.knowledge.adapters._chunker import (
    _extract_markdown_sections,
    _sliding_window,
    chunk_file,
)

# ---------------------------------------------------------------------------
# Tests de _ventana_deslizante
# ---------------------------------------------------------------------------


class TestSlidingWindow:
    def test_without_words_returns_empty(self) -> None:
        assert _sliding_window([], chunk_size=5, chunk_overlap=1) == []

    def test_chunk_size_greater_than_text(self) -> None:
        """Si hay menos palabras que chunk_size, retorna un solo chunk."""
        words = "uno dos tres".split()
        chunks = _sliding_window(words, chunk_size=10, chunk_overlap=2)
        assert len(chunks) == 1
        assert chunks[0] == "uno dos tres"

    def test_correct_overlap(self) -> None:
        """Verifica que el solapamiento sea correcto entre chunks consecutivos."""
        words = "a b c d e f g h i j".split()
        chunks = _sliding_window(words, chunk_size=4, chunk_overlap=2)
        # stride = 4 - 2 = 2
        # chunk 0: a b c d
        # chunk 1: c d e f
        # chunk 2: e f g h
        # chunk 3: g h i j
        assert chunks[0] == "a b c d"
        assert chunks[1] == "c d e f"
        assert "c" in chunks[1]  # solapamiento con chunk anterior

    def test_overlap_zero(self) -> None:
        """Con overlap 0, los chunks no se solapan."""
        words = "a b c d e f".split()
        chunks = _sliding_window(words, chunk_size=3, chunk_overlap=0)
        assert chunks == ["a b c", "d e f"]

    def test_overlap_greater_than_chunk_size_does_not_explode(self) -> None:
        """stride = max(1, chunk_size - overlap) → no loop infinito."""
        words = "a b c d e".split()
        # overlap=10, chunk_size=3 → stride = max(1, 3-10) = max(1, -7) = 1
        chunks = _sliding_window(words, chunk_size=3, chunk_overlap=10)
        # stride 1: a b c, b c d, c d e, d e, e
        assert len(chunks) >= 3
        assert all(c.strip() for c in chunks)

    def test_chunks_not_empty(self) -> None:
        """No debe haber chunks vacíos en el resultado."""
        words = "x y z w".split()
        chunks = _sliding_window(words, chunk_size=2, chunk_overlap=1)
        assert all(c.strip() for c in chunks)


# ---------------------------------------------------------------------------
# Tests de _extraer_secciones_markdown
# ---------------------------------------------------------------------------


class TestExtractMarkdownSections:
    def test_text_without_headers(self) -> None:
        """Si no hay headers, retorna el texto completo como una sola sección."""
        text = "Esto es un párrafo sin headers."
        sections = _extract_markdown_sections(text)
        assert len(sections) == 1
        assert sections[0] == text

    def test_text_with_headers(self) -> None:
        """Verifica que los headers separen el texto en secciones."""
        text = "intro\n# Header 1\ncontent 1\n## Header 2\ncontent 2"
        sections = _extract_markdown_sections(text)
        # sección 0: intro, sección 1: # Header 1..., sección 2: ## Header 2...
        assert len(sections) == 3
        assert "intro" in sections[0]
        assert "# Header 1" in sections[1]
        assert "## Header 2" in sections[2]

    def test_text_starts_with_header(self) -> None:
        """Si el texto empieza con header, no debe haber sección pre-header."""
        text = "# Header 1\ncontent 1\n## Header 2\ncontent 2"
        sections = _extract_markdown_sections(text)
        assert len(sections) == 2
        assert sections[0].startswith("# Header 1")

    def test_triple_hash_header(self) -> None:
        """Los headers ### también se detectan."""
        text = "### H3\ncontent"
        sections = _extract_markdown_sections(text)
        assert len(sections) == 1
        assert "### H3" in sections[0]


# ---------------------------------------------------------------------------
# Tests de chunkear_archivo
# ---------------------------------------------------------------------------


class TestChunkFile:
    def test_empty_file_returns_empty_list(self, tmp_path: Path) -> None:
        """Un archivo sin contenido útil retorna []."""
        file_path = tmp_path / "vacio.txt"
        file_path.write_text("", encoding="utf-8")
        chunks = chunk_file(file_path)
        assert chunks == []

    def test_whitespace_only_file_returns_empty_list(self, tmp_path: Path) -> None:
        """Un archivo con solo espacios retorna []."""
        file_path = tmp_path / "espacios.txt"
        file_path.write_text("   \n\n  ", encoding="utf-8")
        chunks = chunk_file(file_path)
        assert chunks == []

    def test_txt_file_chunked_correctly(self, tmp_path: Path) -> None:
        """Un archivo .txt largo debe producir múltiples chunks."""
        words = " ".join([f"palabra{i}" for i in range(200)])
        file_path = tmp_path / "largo.txt"
        file_path.write_text(words, encoding="utf-8")
        chunks = chunk_file(file_path, chunk_size=50, chunk_overlap=10)
        assert len(chunks) > 1
        assert all(isinstance(c, str) for c in chunks)
        assert all(c.strip() for c in chunks)

    def test_md_file_uses_headers(self, tmp_path: Path) -> None:
        """Un .md con headers debe usar la estrategia de headers."""
        content = (
            "# Sección 1\n"
            + " ".join([f"p{i}" for i in range(60)])
            + "\n## Sección 2\n"
            + " ".join([f"q{i}" for i in range(60)])
        )
        file_path = tmp_path / "doc.md"
        file_path.write_text(content, encoding="utf-8")
        chunks = chunk_file(file_path, chunk_size=30, chunk_overlap=5)
        # Debe haber chunks de ambas secciones
        everything = " ".join(chunks)
        assert "p0" in everything
        assert "q0" in everything

    def test_empty_md_file_returns_empty_list(self, tmp_path: Path) -> None:
        """Un .md vacío retorna []."""
        file_path = tmp_path / "vacio.md"
        file_path.write_text("", encoding="utf-8")
        assert chunk_file(file_path) == []

    def test_pdf_file_uses_pypdf(self, tmp_path: Path) -> None:
        """Un .pdf debe delegar en PdfReader (mockeado)."""
        file_path = tmp_path / "doc.pdf"
        file_path.write_bytes(b"%PDF-1.4 fake")  # contenido no real, mockeado

        mock_page = MagicMock()
        mock_page.extract_text.return_value = " ".join([f"palabra{i}" for i in range(100)])
        mock_reader = MagicMock()
        mock_reader.pages = [mock_page]

        with patch("pypdf.PdfReader", return_value=mock_reader):
            chunks = chunk_file(file_path, chunk_size=30, chunk_overlap=5)

        assert len(chunks) >= 1
        assert all(isinstance(c, str) for c in chunks)

    def test_overlap_preserved_between_chunks(self, tmp_path: Path) -> None:
        """Las últimas palabras del chunk N deben aparecer al inicio del chunk N+1."""
        words = [f"w{i}" for i in range(20)]
        file_path = tmp_path / "overlap.txt"
        file_path.write_text(" ".join(words), encoding="utf-8")
        chunks = chunk_file(file_path, chunk_size=6, chunk_overlap=2)

        if len(chunks) >= 2:
            # Las últimas 2 palabras del chunk 0 deben estar en chunk 1
            last_of_0 = chunks[0].split()[-2:]
            first_of_1 = chunks[1].split()[:2]
            assert last_of_0 == first_of_1
