"""Tests unitarios para ``expand_includes`` (``core/use_cases/_turn_pipeline.py``).

Cubre la directiva ``@include(<archivo>)`` que se expande en el ``system_prompt`` del
operador y en el contexto per-user, ANTES de la sustitución de variables ``{{...}}``.

Reglas verificadas:
  - Include limpio (solo en su línea, tolera indentación) → reemplazo por contenido.
  - Path absoluto vs relativo (relativo se ancla contra ``base_dir`` = home).
  - Profundidad 1: un ``@include`` dentro de un archivo incluido NO se expande.
  - Archivo faltante / error de lectura → se suprime la línea entera (+ warning).
  - Include sucio (no aislado en su línea) → se borra solo el token, sobrevive la prosa.
  - Sin directivas → texto intacto (no-op).
"""

from __future__ import annotations

import logging

from inaki.kernel._turn_pipeline import expand_includes


def test_without_directive_is_noop():
    text = "Línea uno\nLínea dos sin includes."
    assert expand_includes(text, "/cualquier/base") == text


def test_relative_include_anchors_to_base_dir(tmp_path):
    (tmp_path / "intro.md").write_text("CONTENIDO INTRO", encoding="utf-8")
    text = "Antes\n@include(intro.md)\nDespués"
    assert expand_includes(text, str(tmp_path)) == "Antes\nCONTENIDO INTRO\nDespués"


def test_absolute_include_ignores_base_dir(tmp_path):
    file_path = tmp_path / "abs.md"
    file_path.write_text("ABSOLUTO", encoding="utf-8")
    text = f"@include({file_path})"
    # base_dir distinto: el path absoluto no lo usa.
    assert expand_includes(text, "/otra/base") == "ABSOLUTO"


def test_tolerates_indentation_spaces(tmp_path):
    (tmp_path / "x.md").write_text("OK", encoding="utf-8")
    assert expand_includes("    @include(x.md)", str(tmp_path)) == "OK"
    assert expand_includes("@include(  x.md  )", str(tmp_path)) == "OK"  # espacios internos


def test_depth_one_does_not_reexpand(tmp_path):
    # El archivo incluido trae a su vez un @include: NO debe expandirse.
    (tmp_path / "nivel1.md").write_text("L1\n@include(nivel2.md)", encoding="utf-8")
    (tmp_path / "nivel2.md").write_text("NO_DEBERIA_APARECER", encoding="utf-8")
    result = expand_includes("@include(nivel1.md)", str(tmp_path))
    assert result == "L1\n@include(nivel2.md)"
    assert "NO_DEBERIA_APARECER" not in result


def test_missing_file_suppresses_line(tmp_path, caplog):
    text = "Antes\n@include(no_existe.md)\nDespués"
    with caplog.at_level(logging.WARNING):
        result = expand_includes(text, str(tmp_path))
    assert result == "Antes\nDespués"
    assert "no resuelto" in caplog.text


def test_dirty_include_deletes_only_token(tmp_path, caplog):
    # El archivo existe, pero el include no está aislado en su línea → no se expande,
    # se limpia el token y sobrevive la prosa.
    (tmp_path / "mi_archivo.md").write_text("NO_USAR", encoding="utf-8")
    text = "Lorem ipsum dolor @include(mi_archivo.md)"
    with caplog.at_level(logging.WARNING):
        result = expand_includes(text, str(tmp_path))
    assert result == "Lorem ipsum dolor "
    assert "NO_USAR" not in result
    assert "sucio" in caplog.text


def test_variables_inside_include_left_to_resolve_later(tmp_path):
    # expand_includes corre ANTES de _resolve_vars: deja los {{...}} intactos.
    (tmp_path / "fecha.md").write_text("Hoy es {{DATE}}", encoding="utf-8")
    assert expand_includes("@include(fecha.md)", str(tmp_path)) == "Hoy es {{DATE}}"


def test_multiple_includes_in_one_text(tmp_path):
    (tmp_path / "a.md").write_text("AAA", encoding="utf-8")
    (tmp_path / "b.md").write_text("BBB", encoding="utf-8")
    text = "@include(a.md)\nmedio\n@include(b.md)"
    assert expand_includes(text, str(tmp_path)) == "AAA\nmedio\nBBB"
