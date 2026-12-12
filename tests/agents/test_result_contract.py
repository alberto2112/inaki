"""Tests de ``result_contract``: footer de formato y render del resultado async.

REQ-BGD-5 / REQ-DG-11: el hijo async recibe el MISMO footer JSON que el sync y su
respuesta se parsea con ``parse_delegation_result``; el padre recibe el resultado
estructurado como ``[bg-N] ...`` o, si el hijo no respetó el formato, el texto crudo
marcado ``result_parse_error``.
"""

from __future__ import annotations

import pytest

from inaki.agents.delegation.result_contract import (
    RESULT_FORMAT_FOOTER,
    RenderedResult,
    with_footer,
    render_non_resumable_question,
    render_result,
)

_BLOCK_OK = """\
Armé el informe completo arriba.

```json
{"status": "success", "summary": "Investigué X", "details": "El detalle íntegro", "reason": null}
```"""


class TestWithFooter:
    def test_adds_footer_at_end_of_base_prompt(self) -> None:
        assert with_footer("Sos un investigador.") == (
            "Sos un investigador.\n\n" + RESULT_FORMAT_FOOTER
        )

    def test_footer_requires_json_block_with_four_fields(self) -> None:
        for field in ('"status"', '"summary"', '"details"', '"reason"'):
            assert field in RESULT_FORMAT_FOOTER
        assert "MUST end your response with a fenced JSON block" in RESULT_FORMAT_FOOTER

    def test_with_default_prompt_when_caller_passes_none(self) -> None:
        """REQ-BGD-5 S3: ``system_prompt=None`` del caller → el footer se agrega
        igual, sobre el prompt por defecto del hijo."""
        default_value = "Prompt base del sub-agente."

        effective = with_footer(None, default_value=default_value)

        assert effective.startswith(default_value + "\n\n")
        assert effective.endswith(RESULT_FORMAT_FOOTER)

    def test_caller_prompt_overrides_default_verbatim(self) -> None:
        effective = with_footer("Prompt del caller", default_value="Prompt base")

        assert effective == "Prompt del caller\n\n" + RESULT_FORMAT_FOOTER
        assert "Prompt base" not in effective

    def test_empty_caller_prompt_is_a_prompt_and_does_not_fall_back_to_default(self) -> None:
        """Misma semántica que REQ-OS-2 / el path sync: solo ``None`` cae al default."""
        effective = with_footer("", default_value="Prompt base")

        assert "Prompt base" not in effective


class TestRenderResult:
    def test_success_delivers_structured_summary_and_detail(self) -> None:
        r = render_result("bg-1000", _BLOCK_OK)

        assert r == RenderedResult(
            content="[bg-1000] success: Investigué X\n\nEl detalle íntegro",
            result_status="success",
            parse_error=False,
        )

    def test_success_without_detail_or_prose_leaves_no_empty_tail(self) -> None:
        raw = '```json\n{"status": "success", "summary": "Hecho", "details": null}\n```'

        r = render_result("bg-1001", raw)

        assert r.content == "[bg-1001] success: Hecho"
        assert r.result_status == "success"

    def test_failure_declared_by_child_carries_its_reason(self) -> None:
        raw = (
            '```json\n{"status": "failed", "summary": "No pude entrar", '
            '"details": "login rechazado", "reason": "auth_error"}\n```'
        )

        r = render_result("bg-1002", raw)

        assert r.content == (
            "[bg-1002] failed (reported by the child, reason: auth_error): "
            "No pude entrar\n\nlogin rechazado"
        )
        assert r.result_status == "failed"
        assert r.parse_error is False

    def test_declared_failure_without_reason_does_not_invent_one(self) -> None:
        raw = '```json\n{"status": "failed", "summary": "No pude", "reason": null}\n```'

        r = render_result("bg-1003", raw)

        assert r.content == "[bg-1003] failed (reported by the child): No pude"

    def test_without_json_block_delivers_marked_raw_text(self) -> None:
        """REQ-BGD-5 S2: prosa sin JSON → el padre recibe el crudo, no se pierde nada."""
        r = render_result("bg-1004", "Listo, ya lo hice todo.")

        assert r.parse_error is True
        assert r.result_status is None
        assert r.content == (
            "[bg-1004] completed, but without the required JSON result block "
            "(result_parse_error). Its raw answer follows:\n\nListo, ya lo hice todo."
        )

    def test_invalid_json_is_also_parse_error_and_keeps_the_raw(self) -> None:
        raw = 'Intenté:\n```json\n{"status": "success", "summary": \n```'

        r = render_result("bg-1005", raw)

        assert r.parse_error is True
        assert r.content.endswith(raw)


# ---------------------------------------------------------------------------
# delegation-resume — footer pausable y render de la pausa
# ---------------------------------------------------------------------------

# El footer del camino sync NO cambia con este cambio (REQ-RES-1 S2): se fija verbatim para
# que la plantilla única parametrizada no lo altere por accidente.
_FOOTER_SYNC_ORIGINAL = """\
You MUST end your response with a fenced JSON block in the following format, exactly:

```json
{
  "status": "success" | "failed",
  "summary": "one-sentence description of what you did",
  "details": "COMPLETE OUTPUT HERE — verbatim, not a summary",
  "reason": "failure reason code or null"
}
```

Rules for each field:
- `status`: `"success"` if you completed the task, `"failed"` if you could not.
- `summary`: one short sentence (what you did or why you failed).
- `details`: the COMPLETE output you produced — the FULL text of anything you wrote, \
generated, or computed. If the task asked you to write articles, posts, code, plans, or \
any artifact, paste the ENTIRE content here verbatim. Do NOT summarize or truncate. \
If nothing was produced, use null.
- `reason`: a short error code if status is "failed", otherwise null.

This JSON block is the LAST thing in your response. Do not add any text after the closing fence."""

_BLOCK_PAUSE = """\
Avancé hasta donde pude.

```json
{"status": "needs_input", "summary": "Necesito un dato", "details": "Ya leí los 3 informes",
 "reason": null, "question": "¿Cuál de las dos cuentas uso?"}
```"""


class TestPausableFooter:
    def test_sync_footer_keeps_its_exact_text(self) -> None:
        assert RESULT_FORMAT_FOOTER == _FOOTER_SYNC_ORIGINAL

    def test_footer_without_pause_does_not_mention_needs_input_or_question(self) -> None:
        """REQ-RES-1 S2: el camino sync no ofrece la pausa."""
        for footer in (RESULT_FORMAT_FOOTER, with_footer("Base")):
            assert "needs_input" not in footer
            assert "question" not in footer

    def test_pausable_footer_offers_needs_input_and_question(self) -> None:
        effective = with_footer("Base", can_pause=True)

        assert '"success" | "failed" | "needs_input"' in effective
        assert '"question"' in effective
        assert "required with `needs_input`" in effective

    def test_pausable_footer_carries_single_precise_question_rule(self) -> None:
        effective = with_footer("Base", can_pause=True)

        assert "ONE precise question" in effective
        assert "Never use it to ask permission" in effective
        assert "only the user or the delegating agent can provide" in effective

    def test_pausable_footer_keeps_four_fields_and_closing(self) -> None:
        effective = with_footer("Base", can_pause=True)

        for field in ('"status"', '"summary"', '"details"', '"reason"'):
            assert field in effective
        assert "MUST end your response with a fenced JSON block" in effective
        assert effective.endswith(
            "This JSON block is the LAST thing in your response. "
            "Do not add any text after the closing fence."
        )

    def test_pausable_variant_respects_base_and_default_prompt(self) -> None:
        assert with_footer("Base", can_pause=True).startswith("Base\n\n")
        assert with_footer(None, default_value="Def", can_pause=True).startswith("Def\n\n")
        assert "Def" not in with_footer("Base", default_value="Def", can_pause=True)

    def test_can_pause_is_false_by_default(self) -> None:
        assert with_footer("Base") == with_footer("Base", can_pause=False)
        assert with_footer("Base") != with_footer("Base", can_pause=True)


class TestRenderPause:
    def test_needs_input_with_question_pauses_and_exposes_question(self) -> None:
        r = render_result("bg-1010", _BLOCK_PAUSE, can_pause=True)

        assert r.result_status == "needs_input"
        assert r.parse_error is False
        assert r.question == "¿Cuál de las dos cuentas uso?"
        assert r.content.startswith("[bg-1010] needs_input: ¿Cuál de las dos cuentas uso?")

    def test_render_offers_both_ways_to_continue(self) -> None:
        """REQ-RES-15: resume propio o preguntar al usuario, y nunca re-delegar."""
        r = render_result("bg-1010", _BLOCK_PAUSE, can_pause=True)

        assert 'delegate(resume="bg-1010", task="<answer>")' in r.content
        assert "ask the user" in r.content
        assert "Do NOT start a new delegation" in r.content

    def test_render_keeps_child_details(self) -> None:
        r = render_result("bg-1010", _BLOCK_PAUSE, can_pause=True)

        assert "Ya leí los 3 informes" in r.content
        assert r.details == "Ya leí los 3 informes"

    def test_includes_workdir_path_when_present(self) -> None:
        """REQ-RES-15 S1."""
        r = render_result("bg-1010", _BLOCK_PAUSE, can_pause=True, workdir="dwss/x7k2p9qa/")

        assert "dwss/x7k2p9qa/" in r.content

    def test_without_workdir_mentions_no_directory(self) -> None:
        r = render_result("bg-1010", _BLOCK_PAUSE, can_pause=True)

        assert "dwss" not in r.content
        assert "Working directory" not in r.content

    def test_question_delivered_without_extra_spaces(self) -> None:
        raw = (
            '```json\n{"status": "needs_input", "summary": "s", "details": null, '
            '"question": "  ¿Sí o no?  \\n"}\n```'
        )

        r = render_result("bg-1011", raw, can_pause=True)

        assert r.question == "¿Sí o no?"
        assert r.content.startswith("[bg-1011] needs_input: ¿Sí o no?")

    @pytest.mark.parametrize("question", ['""', '"   "', '"\\n\\t "', "null"])
    def test_needs_input_without_or_blank_question_is_result_parse_error(
        self, question: str
    ) -> None:
        """REQ-RES-1 S3: sin question no hay pausa; el trabajo del hijo no se pierde."""
        raw = (
            '```json\n{"status": "needs_input", "summary": "Necesito algo", '
            f'"details": null, "question": {question}}}\n```'
        )

        r = render_result("bg-1012", raw, can_pause=True)

        assert r.parse_error is True
        assert r.result_status is None
        assert r.question is None
        assert "result_parse_error" in r.content
        assert raw in r.content

    def test_needs_input_without_question_field_is_also_parse_error(self) -> None:
        raw = '```json\n{"status": "needs_input", "summary": "Necesito algo"}\n```'

        r = render_result("bg-1013", raw, can_pause=True)

        assert r.parse_error is True
        assert r.question is None

    def test_success_and_failure_carry_no_question_or_pause_details(self) -> None:
        ok = render_result("bg-1014", _BLOCK_OK, can_pause=True)

        assert ok.question is None
        assert ok.result_status == "success"
        assert ok.content == "[bg-1014] success: Investigué X\n\nEl detalle íntegro"

    def test_valid_json_and_prose_without_json_unchanged_with_can_pause(self) -> None:
        """REQ-BGD-5 S1-S3: pausable no altera los desenlaces de siempre."""
        assert render_result("bg-1015", _BLOCK_OK, can_pause=True) == render_result(
            "bg-1015", _BLOCK_OK
        )
        without_json = "Listo, ya lo hice todo."
        assert render_result("bg-1016", without_json, can_pause=True) == render_result(
            "bg-1016", without_json
        )

    def test_without_can_pause_needs_input_does_not_pause(self) -> None:
        """El camino que no ofrece la pausa jamás produce una pregunta reanudable."""
        r = render_result("bg-1017", _BLOCK_PAUSE)

        assert r.question is None


class TestRenderNonResumableQuestion:
    def _rendered(self) -> RenderedResult:
        return render_result("bg-1020", _BLOCK_PAUSE, can_pause=True)

    def test_says_not_resumable_and_names_the_reason(self) -> None:
        text = render_non_resumable_question("bg-1020", self._rendered(), "snapshot failed")

        assert text.startswith("[bg-1020] needs_input (NOT resumable: snapshot failed): ")
        assert "¿Cuál de las dos cuentas uso?" in text

    def test_suggests_new_delegation_with_included_answer(self) -> None:
        """REQ-RES-3 S1/S4."""
        text = render_non_resumable_question("bg-1020", self._rendered(), "motivo")

        assert "cannot be resumed" in text
        assert "NEW delegation" in text
        assert "includes the answer" in text

    def test_never_promises_a_continuation(self) -> None:
        text = render_non_resumable_question("bg-1020", self._rendered(), "motivo")

        assert "delegate(resume" not in text
        assert "will continue" not in text
        assert "keeps all its work" not in text

    def test_keeps_child_details_for_context(self) -> None:
        text = render_non_resumable_question("bg-1020", self._rendered(), "motivo")

        assert "Ya leí los 3 informes" in text

    def test_without_details_leaves_no_empty_tail(self) -> None:
        raw = '```json\n{"status": "needs_input", "summary": "s", "question": "¿Q?"}\n```'
        rendered = render_result("bg-1021", raw, can_pause=True)

        text = render_non_resumable_question("bg-1021", rendered, "m")

        assert "None" not in text
        assert text.startswith("[bg-1021] needs_input (NOT resumable: m): ¿Q?")
