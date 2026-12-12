"""``setup_logging``: un solo stack, dos formatos, y los ``extra`` SIEMPRE visibles."""

from __future__ import annotations

import io
import json
import logging

import pytest

from inaki.observability import setup_logging
from inaki.observability.log_setup import _HANDLER_MARK


@pytest.fixture
def output():
    buffer = io.StringIO()
    yield buffer
    # Dejar el root como estaba para no ensuciar otros tests.
    root = logging.getLogger()
    for h in list(root.handlers):
        if getattr(h, _HANDLER_MARK, False):
            root.removeHandler(h)


def test_console_publishes_time_level_logger_and_extras(output: io.StringIO) -> None:
    setup_logging("INFO", "console", stream=output)

    logging.getLogger("prueba.mod").info(
        "broadcast.message.received", extra={"from_agent_id": "otro", "chat_id": "-100"}
    )

    line = output.getvalue().strip()
    assert "INFO" in line and "prueba.mod" in line
    assert "broadcast.message.received" in line
    assert "from_agent_id='otro'" in line and "chat_id='-100'" in line


def test_json_is_one_parseable_line_with_extras(output: io.StringIO) -> None:
    setup_logging("WARNING", "json", stream=output)

    logging.getLogger("prueba.json").warning("algo pasó", extra={"resource": "broadcast"})

    event = json.loads(output.getvalue().strip())
    assert event["level"] == "WARNING"
    assert event["logger"] == "prueba.json"
    assert event["msg"] == "algo pasó"
    assert event["resource"] == "broadcast"
    assert event["ts"].endswith("+00:00")


def test_unknown_level_falls_back_to_info(output: io.StringIO) -> None:
    setup_logging("VERBOSO", "console", stream=output)

    assert logging.getLogger().level == logging.INFO


def test_is_idempotent_and_does_not_touch_foreign_handlers(output: io.StringIO) -> None:
    root = logging.getLogger()
    foreign = logging.NullHandler()
    root.addHandler(foreign)
    try:
        setup_logging("INFO", "console", stream=output)
        setup_logging("DEBUG", "json", stream=output)

        own = [h for h in root.handlers if getattr(h, _HANDLER_MARK, False)]
        assert len(own) == 1
        assert foreign in root.handlers
        assert root.level == logging.DEBUG
    finally:
        root.removeHandler(foreign)
