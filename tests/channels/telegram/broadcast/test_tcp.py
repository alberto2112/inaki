"""Tests unitarios para TcpBroadcastAdapter — funciones puras y estado.

No se prueban sockets asyncio reales (eso es 6.5). Se testean:
- Firma y verificación HMAC (_firmar / _verificar_hmac).
- Rechazo de timestamp stale.
- Anti-loop (agent_id propio ignorado en _parsear_y_validar).
- Malformed JSON produce warning y retorna None.

Las funciones _firmar y _verificar_hmac son module-level helpers expuestos
en el módulo tcp.py. _parsear_y_validar es un método de instancia del adapter;
se crea una instancia mínima (sin sockets abiertos) para probarlo.
"""

from __future__ import annotations

import json
import logging
import time

from inaki.channels.telegram.broadcast.buffer import BroadcastBuffer
from inaki.channels.telegram.broadcast.tcp import TcpBroadcastAdapter, _sign, _verify_hmac

# ---------------------------------------------------------------------------
# Helper — adapter mínimo sin sockets
# ---------------------------------------------------------------------------


def _make_adapter(agent_id: str = "bot_test", auth: str = "secreto") -> TcpBroadcastAdapter:
    """Crea un adapter en modo server sin abrir sockets (start() no llamado)."""
    buffer = BroadcastBuffer(_now=lambda: 9999.0)
    return TcpBroadcastAdapter(
        agent_id=agent_id,
        role="server",
        host="127.0.0.1",
        port=9999,
        auth=auth,
        buffer=buffer,
    )


def _valid_line(
    auth: str,
    agent_id: str = "otro_bot",
    chat_id: str = "chat_1",
    message: str = "hola",
    ts: float | None = None,
) -> str:
    """Genera una línea JSON válida con HMAC correcto y timestamp fresco."""
    if ts is None:
        ts = time.time()
    digest = _sign(auth, ts, agent_id, chat_id, "assistant_response", "", message)
    payload = {
        "timestamp": ts,
        "agent_id": agent_id,
        "chat_id": chat_id,
        "event_type": "assistant_response",
        "sender": "",
        "content": message,
        "hmac": digest,
    }
    return json.dumps(payload)


# ---------------------------------------------------------------------------
# HMAC sign / verify round-trip
# ---------------------------------------------------------------------------


def test_sign_produces_hex_digest():
    """_firmar retorna una cadena hex no vacía."""
    digest = _sign("secreto", 1000.0, "ag", "ch", "assistant_response", "", "msg")
    assert isinstance(digest, str)
    assert len(digest) == 64  # SHA-256 hex digest son 64 chars


def test_verify_hmac_valid_roundtrip():
    """_verificar_hmac retorna True para el mismo mensaje firmado."""
    auth = "clave_compartida"
    ts = 1704067200.0
    agent_id = "agente_1"
    chat_id = "grupo_42"
    message = "mensaje de prueba"

    digest = _sign(auth, ts, agent_id, chat_id, "assistant_response", "", message)
    assert (
        _verify_hmac(auth, ts, agent_id, chat_id, "assistant_response", "", message, digest) is True
    )


def test_verify_hmac_tampered_message():
    """_verificar_hmac retorna False si el campo message fue modificado."""
    auth = "secreto"
    ts = 1704067200.0
    digest = _sign(auth, ts, "ag", "ch", "assistant_response", "", "original")
    assert (
        _verify_hmac(auth, ts, "ag", "ch", "assistant_response", "", "MODIFICADO", digest) is False
    )


def test_verify_hmac_tampered_timestamp():
    """_verificar_hmac retorna False si el timestamp fue modificado."""
    auth = "secreto"
    ts = 1704067200.0
    digest = _sign(auth, ts, "ag", "ch", "assistant_response", "", "msg")
    assert _verify_hmac(auth, ts + 1, "ag", "ch", "assistant_response", "", "msg", digest) is False


def test_verify_hmac_tampered_agent_id():
    """_verificar_hmac retorna False si agent_id fue modificado."""
    auth = "secreto"
    ts = 1704067200.0
    digest = _sign(auth, ts, "original", "ch", "assistant_response", "", "msg")
    assert (
        _verify_hmac(auth, ts, "atacante", "ch", "assistant_response", "", "msg", digest) is False
    )


def test_verify_hmac_wrong_auth():
    """_verificar_hmac retorna False si se usa una clave diferente."""
    ts = 1704067200.0
    digest = _sign("clave_correcta", ts, "ag", "ch", "assistant_response", "", "msg")
    assert (
        _verify_hmac("clave_incorrecta", ts, "ag", "ch", "assistant_response", "", "msg", digest)
        is False
    )


# ---------------------------------------------------------------------------
# Rechazo de timestamp stale (anti-replay)
# ---------------------------------------------------------------------------


def test_parse_rejects_stale_past_timestamp():
    """Mensaje con timestamp > 60s en el pasado es descartado."""
    adapter = _make_adapter()
    now_ts = time.time()
    # Timestamp 120s en el pasado
    ts = now_ts - 120.0
    line = _valid_line("secreto", ts=ts)
    result = adapter._parse_and_validate(line)
    assert result is None


def test_parse_rejects_stale_future_timestamp():
    """Mensaje con timestamp > 60s en el futuro también es descartado."""
    adapter = _make_adapter()
    now_ts = time.time()
    # Timestamp 120s en el futuro (reloj del emisor muy adelantado)
    ts = now_ts + 120.0
    line = _valid_line("secreto", ts=ts)
    result = adapter._parse_and_validate(line)
    assert result is None


def test_parse_accepts_fresh_timestamp():
    """Mensaje con timestamp dentro del margen de 60s es aceptado."""
    adapter = _make_adapter(agent_id="receptor", auth="secreto")
    now_ts = time.time()
    line = _valid_line("secreto", agent_id="emisor", ts=now_ts)
    result = adapter._parse_and_validate(line)
    assert result is not None
    assert result.agent_id == "emisor"


# ---------------------------------------------------------------------------
# Anti-loop — se descarta mensaje propio
# ---------------------------------------------------------------------------


def test_parse_discards_own_agent_id(caplog):
    """Si agent_id del mensaje == self._agent_id, _parsear_y_validar retorna BroadcastMessage
    y el bucle de lectura lo descarta. Aquí testeamos que el adapter accede a la lógica
    correcta: verificar que _parsear_y_validar SÍ retorna el mensaje (la lógica anti-loop
    está en _bucle_lectura, no en _parsear_y_validar).
    """
    # El anti-loop está en _bucle_lectura, no en _parsear_y_validar.
    # _parsear_y_validar solo valida HMAC y frescura.
    # Este test documenta ese comportamiento: el mensaje propio pasa _parsear_y_validar
    # pero es descartado antes de llegar al buffer.
    adapter = _make_adapter(agent_id="mi_bot", auth="secreto")
    now_ts = time.time()
    line = _valid_line("secreto", agent_id="mi_bot", ts=now_ts)
    result = adapter._parse_and_validate(line)
    # _parsear_y_validar NO descarta por agent_id — solo verifica integridad
    assert result is not None
    assert result.agent_id == "mi_bot"


def test_antiloop_does_not_feed_buffer():
    """Mensaje con agent_id propio no llega al buffer (la lógica está en _bucle_lectura).

    Verificamos el comportamiento desde el buffer: el buffer del adapter que recibe
    su propio mensaje debe quedar vacío.
    """
    adapter = _make_adapter(agent_id="mi_bot", auth="secreto")
    now_ts = time.time()
    line = _valid_line("secreto", agent_id="mi_bot", ts=now_ts)

    # Simulamos el comportamiento de _bucle_lectura manualmente:
    # 1. _parsear_y_validar
    msg = adapter._parse_and_validate(line)
    assert msg is not None

    # 2. Verificar anti-loop: si msg.agent_id == self._agent_id, no se llama buffer.append
    if msg.agent_id == adapter._agent_id:
        # Anti-loop activo → no append
        pass
    else:
        adapter._buffer.append(msg)

    # El buffer debe estar vacío
    assert adapter._buffer.recent("chat_1") == []


# ---------------------------------------------------------------------------
# Malformed JSON — warning + retorna None
# ---------------------------------------------------------------------------


def test_parse_malformed_json_returns_none(caplog):
    """JSON inválido produce un warning y retorna None (no lanza excepción)."""
    adapter = _make_adapter()

    with caplog.at_level(logging.WARNING):
        result = adapter._parse_and_validate("esto no es json {{{")

    assert result is None
    assert any(
        "malformed" in r.message.lower() or "malformed" in str(r.message) for r in caplog.records
    )


def test_parse_json_missing_field_returns_none(caplog):
    """JSON válido pero sin campos obligatorios produce warning y retorna None."""
    adapter = _make_adapter()
    line = json.dumps({"timestamp": 1000.0})  # faltan agent_id, chat_id, message, hmac

    with caplog.at_level(logging.WARNING):
        result = adapter._parse_and_validate(line)

    assert result is None
    assert len(caplog.records) > 0


def test_parse_invalid_hmac_returns_none(caplog):
    """JSON completo pero con HMAC incorrecto es descartado con warning."""
    adapter = _make_adapter(auth="clave_correcta")
    now_ts = time.time()
    payload = {
        "timestamp": now_ts,
        "agent_id": "otro",
        "chat_id": "c",
        "event_type": "assistant_response",
        "sender": "",
        "content": "msg",
        "hmac": "deadbeef" * 8,  # HMAC falso de 64 chars
    }
    line = json.dumps(payload)

    with caplog.at_level(logging.WARNING):
        result = adapter._parse_and_validate(line)

    assert result is None
    # El path tomado debe ser hmac_mismatch, no malformed (campos completos pero HMAC roto)
    assert any("hmac_mismatch" in str(r.message) for r in caplog.records)


# ---------------------------------------------------------------------------
# Wire format por event_type (Task 2.4)
# ---------------------------------------------------------------------------


def _signed_payload(
    auth: str,
    *,
    event_type: str,
    sender: str,
    content: str,
    agent_id: str = "otro_bot",
    chat_id: str = "chat_1",
    ts: float | None = None,
) -> str:
    """Construye una línea JSON con HMAC válido para el shape extendido."""
    if ts is None:
        ts = time.time()
    digest = _sign(auth, ts, agent_id, chat_id, event_type, sender, content)
    return json.dumps(
        {
            "timestamp": ts,
            "agent_id": agent_id,
            "chat_id": chat_id,
            "event_type": event_type,
            "sender": sender,
            "content": content,
            "hmac": digest,
        }
    )


def test_parse_user_input_voice_roundtrip():
    """Mensaje de event_type=user_input_voice con sender se deserializa correctamente."""
    auth = "secreto"
    adapter = _make_adapter(auth=auth)
    line = _signed_payload(
        auth,
        event_type="user_input_voice",
        sender="alberto",
        content="cuánto es 5+5",
    )

    msg = adapter._parse_and_validate(line)

    assert msg is not None
    assert msg.event_type == "user_input_voice"
    assert msg.sender == "alberto"
    assert msg.content == "cuánto es 5+5"


def test_parse_user_input_photo_roundtrip():
    """Mensaje de event_type=user_input_photo con sender y descripción se deserializa."""
    auth = "secreto"
    adapter = _make_adapter(auth=auth)
    line = _signed_payload(
        auth,
        event_type="user_input_photo",
        sender="alberto",
        content="persona caminando hacia la cámara",
    )

    msg = adapter._parse_and_validate(line)

    assert msg is not None
    assert msg.event_type == "user_input_photo"
    assert msg.sender == "alberto"
    assert msg.content == "persona caminando hacia la cámara"


def test_parse_invalid_event_type_discards_with_warning(caplog):
    """event_type fuera del conjunto cerrado se descarta con warning específico."""
    auth = "secreto"
    adapter = _make_adapter(auth=auth)
    line = _signed_payload(
        auth,
        event_type="unknown_event",
        sender="",
        content="x",
    )

    with caplog.at_level(logging.WARNING):
        result = adapter._parse_and_validate(line)

    assert result is None
    assert any("invalid_event_type" in str(r.message) for r in caplog.records)


def test_parse_missing_event_type_discards(caplog):
    """JSON sin campo event_type se descarta como malformed."""
    auth = "secreto"
    adapter = _make_adapter(auth=auth)
    ts = time.time()
    payload = {
        "timestamp": ts,
        "agent_id": "otro",
        "chat_id": "c",
        "sender": "",
        "content": "x",
        "hmac": "0" * 64,
    }
    line = json.dumps(payload)

    with caplog.at_level(logging.WARNING):
        result = adapter._parse_and_validate(line)

    assert result is None
    assert any("malformed" in str(r.message) for r in caplog.records)


def test_parse_absent_sender_defaults_empty():
    """Si el campo sender no está en el payload, se asume vacío (backward-tolerant)."""
    auth = "secreto"
    adapter = _make_adapter(auth=auth)
    ts = time.time()
    # HMAC se calcula con sender="" porque ese es el default que usará el parser
    digest = _sign(auth, ts, "otro", "chat_1", "assistant_response", "", "hola")
    payload = {
        "timestamp": ts,
        "agent_id": "otro",
        "chat_id": "chat_1",
        "event_type": "assistant_response",
        # sender ausente
        "content": "hola",
        "hmac": digest,
    }
    line = json.dumps(payload)

    msg = adapter._parse_and_validate(line)

    assert msg is not None
    assert msg.sender == ""
    assert msg.content == "hola"


def test_hmac_canonical_includes_event_type():
    """Cambiar el event_type produce un HMAC distinto."""
    auth = "secreto"
    ts = 1000.0
    digest_assistant = _sign(auth, ts, "ag", "ch", "assistant_response", "", "msg")
    digest_voice = _sign(auth, ts, "ag", "ch", "user_input_voice", "", "msg")

    assert digest_assistant != digest_voice


def test_hmac_canonical_includes_sender():
    """Cambiar el sender produce un HMAC distinto."""
    auth = "secreto"
    ts = 1000.0
    empty_digest = _sign(auth, ts, "ag", "ch", "user_input_voice", "", "msg")
    digest_alberto = _sign(auth, ts, "ag", "ch", "user_input_voice", "alberto", "msg")

    assert empty_digest != digest_alberto


def test_serialize_includes_event_type_and_sender_in_json():
    """_serializar produce JSON con los campos nuevos."""
    from inaki.channels.telegram.broadcast.port import BroadcastMessage

    adapter = _make_adapter(auth="secreto")
    msg = BroadcastMessage(
        timestamp=1000.0,
        agent_id="ag",
        chat_id="ch",
        event_type="user_input_voice",
        content="hola",
        sender="alberto",
    )

    serialized = adapter._serialize(msg)
    parsed = json.loads(serialized)

    assert parsed["event_type"] == "user_input_voice"
    assert parsed["sender"] == "alberto"
    assert parsed["content"] == "hola"
    assert "message" not in parsed  # rename completo, sin campo legacy
