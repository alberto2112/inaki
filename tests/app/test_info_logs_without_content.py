"""Lo que dicen las personas y el modelo no llega a un log INFO o superior.

Complementa ``tests/llm/test_logs_without_content.py`` (tool loop y providers LLM) con los
demás puntos que tocan contenido. El nivel del texto es DEBUG.
"""

from __future__ import annotations

import json
import logging
import traceback
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import respx

from inaki.channels.telegram.broadcast.ingress import BroadcastIngress
from inaki.kernel._result_parser import parse_delegation_result
from inaki.kernel._turn_pipeline import expand_includes
from inaki.knowledge.tools.knowledge_search_tool import KnowledgeSearchTool
from inaki.memory.use_cases.consolidate_all_agents import ConsolidateAllAgentsUseCase
from inaki.memory.use_cases.consolidate_memory import ConsolidateMemoryUseCase
from inaki.memory.use_cases.reconcile_memory import ReconcileMemoryUseCase
from inaki.perception.adapters.transcription.base import ResolvedTranscriptionConfig
from inaki.perception.adapters.transcription.groq import GroqTranscriptionProvider
from inaki.perception.use_cases.process_photo import ProcessPhotoUseCase
from inaki.shared.errors import ConsolidationError
from tests.channels.telegram.broadcast.test_tcp import _make_adapter
from tests.scheduler.test_scheduler_tool import _make_tool

MARKER = "MARCA-SECRETA-9137"


def _dump(records: list[logging.LogRecord]) -> str:
    # El formatter agrega el traceback; ``__dict__``, los campos de ``extra=``.
    return "\n".join(f"{logging.Formatter().format(r)} {r.__dict__}" for r in records)


@pytest.fixture
def assert_only_debug(caplog: pytest.LogCaptureFixture):
    """El evento se loguea a INFO o más, pero el texto solo aparece a DEBUG."""
    caplog.set_level(logging.DEBUG)

    def _check(*, detail_in_debug: bool = True) -> None:
        loud = [r for r in caplog.records if r.levelno >= logging.INFO]
        assert loud, "el evento dejó de loguearse"
        assert MARKER not in _dump(loud)
        if detail_in_debug:
            assert MARKER in _dump([r for r in caplog.records if r.levelno < logging.INFO])

    return _check


@respx.mock
async def test_transcription(assert_only_debug) -> None:
    respx.post("https://api.groq.com/openai/v1/audio/transcriptions").mock(
        return_value=httpx.Response(200, text=f"hola {MARKER}")
    )
    cfg = ResolvedTranscriptionConfig(provider="groq", model="m", api_key="k")

    assert MARKER in await GroqTranscriptionProvider(cfg).transcribe(b"x", "audio/ogg")

    assert_only_debug()


async def test_group_broadcast(assert_only_debug) -> None:
    ingress: Any = BroadcastIngress.__new__(BroadcastIngress)
    ingress._agent_id = "inaki"
    ingress._auth = SimpleNamespace(is_allowed_chat=lambda _chat: True)
    ingress._history = SimpleNamespace(record_user_message=AsyncMock(side_effect=RuntimeError))
    msg: Any = SimpleNamespace(
        agent_id="otro", chat_id="-100", content=f"hola {MARKER}", sender=None
    )

    await ingress.on_received(msg)

    assert_only_debug()


def test_malformed_broadcast_line(assert_only_debug) -> None:
    assert _make_adapter()._parse_and_validate(f"no es json {MARKER}") is None
    assert_only_debug()


async def test_knowledge_search_failure(assert_only_debug) -> None:
    tool: Any = KnowledgeSearchTool.__new__(KnowledgeSearchTool)
    tool._embedder = SimpleNamespace(
        embed_query=AsyncMock(side_effect=RuntimeError(f"input: {MARKER}"))
    )
    tool._orchestrator = MagicMock()

    assert (await tool.execute(query=f"datos de {MARKER}")).success is False

    assert_only_debug()


@pytest.mark.parametrize("operation", ["create", "update"])
async def test_scheduler_invalid_payload(assert_only_debug, operation: str) -> None:
    tool, _uc = _make_tool()

    result = await tool.execute(
        operation=operation,
        task_id=200,
        name="x",
        task_kind="one_shot",
        trigger_type="channel_send",
        schedule="+2h",
        trigger_payload=f"recordale {MARKER}",
    )

    assert result.success is False
    assert_only_debug()


def test_delegation_result_with_wrong_schema(assert_only_debug) -> None:
    block = json.dumps({"status": "success", "summary": [MARKER]})
    assert parse_delegation_result(f"```json\n{block}\n```").status == "failed"
    assert_only_debug()


def test_dirty_include(assert_only_debug, tmp_path) -> None:
    expand_includes(f"{MARKER} @include(notas.md)", str(tmp_path))
    assert_only_debug(detail_in_debug=False)


def test_reconciliation_without_json(assert_only_debug) -> None:
    uc = ReconcileMemoryUseCase.__new__(ReconcileMemoryUseCase)
    assert uc._parse_actions(f"no es json {MARKER}", "seed") == []
    assert_only_debug()


async def test_nightly_consolidation_failure(assert_only_debug) -> None:
    agent: Any = SimpleNamespace(
        execute=AsyncMock(side_effect=ConsolidationError(f"json: {MARKER}"))
    )
    await ConsolidateAllAgentsUseCase({"inaki": agent}, delay_seconds=0).execute()
    assert_only_debug()


async def test_scene_description_failure(assert_only_debug) -> None:
    uc: Any = ProcessPhotoUseCase.__new__(ProcessPhotoUseCase)
    uc._scene_describer = SimpleNamespace(
        describe_image=AsyncMock(side_effect=RuntimeError(f"provider: {MARKER}"))
    )
    assert await uc.describe_scene(b"x") is None
    assert_only_debug()


def test_reconciliation_unknown_action(assert_only_debug) -> None:
    uc = ReconcileMemoryUseCase.__new__(ReconcileMemoryUseCase)
    assert uc._parse_actions(json.dumps([{"action": MARKER}]), "seed") == []
    assert_only_debug()


async def test_reconciliation_action_failure(assert_only_debug) -> None:
    uc: Any = ReconcileMemoryUseCase.__new__(ReconcileMemoryUseCase)
    uc._memory = SimpleNamespace(update=AsyncMock())
    seed: Any = SimpleNamespace(id="m1")
    action = {"action": "downweight", "ids": ["m1"], "new_relevance": MARKER}

    await uc._apply([action], seed, [seed])

    assert_only_debug()


@pytest.mark.parametrize("raw", [f"no es json {MARKER}", f"[{{{MARKER}}}]"])
def test_consolidation_error_does_not_quote_the_reply(
    caplog: pytest.LogCaptureFixture, raw: str
) -> None:
    """``/new``, el borrado de sesiones y REST loguean este error con su traceback."""
    caplog.set_level(logging.DEBUG)
    uc = ConsolidateMemoryUseCase.__new__(ConsolidateMemoryUseCase)

    with pytest.raises(ConsolidationError) as error:
        uc._parse_facts(raw)

    assert MARKER not in "".join(traceback.format_exception(error.value))
    assert MARKER in _dump([r for r in caplog.records if r.levelno == logging.DEBUG])
