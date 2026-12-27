"""El servicio del primer arranque: escribe config válida, crea el operador y arma el emparejado."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
import yaml

from inaki.app.first_run import FirstRunService, needs_first_run, slugify
from inaki.channels.rest.ports import FirstRunError
from inaki.cli import _common
from inaki.config.home import set_inaki_home
from tests.agents_on_disk import read_agent

_ANSWERS: dict[str, Any] = {
    "provider": "anthropic",
    "api_key": "sk-test",
    "base_url": None,
    "model": "claude-test",
    "agent_name": "Iñaki",
    "tone": "Directo",
    "user_name": "Alberto Pérez",
}


@pytest.fixture
def home(tmp_path: Path):
    h = tmp_path / "inaki-home"
    set_inaki_home(h)
    yield h
    set_inaki_home(None)
    os.environ.pop("INAKI_HOME", None)


def _service(home: Path, **kw: Any) -> FirstRunService:
    config_dir, agents_dir = _common.resolve_dirs()
    assert config_dir == home / "config"
    return FirstRunService(config_dir, agents_dir, **kw)


def _wait(service: FirstRunService, state: str) -> dict[str, Any]:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        model = service.status()["model"]
        if model["state"] == state:
            return model
        time.sleep(0.01)
    raise AssertionError(f"el modelo no llegó a '{state}': {service.status()}")


def test_slugify_strips_accents_and_falls_back():
    assert slugify("Iñaki García", fallback="x") == "inaki-garcia"
    assert slugify("  ¡¡  ", fallback="asistente") == "asistente"
    assert slugify("A", fallback="admin") == "admin"


def test_needs_first_run_until_an_agent_exists(home: Path):
    service = _service(home)
    assert needs_first_run(home / "config", home / "agents")
    import asyncio

    asyncio.run(service.finish(**_ANSWERS, host="192.168.1.42"))
    assert not needs_first_run(home / "config", home / "agents")


async def test_finish_writes_a_config_the_daemon_loader_accepts(home: Path):
    from inaki.config import AgentRegistry, load_global_config
    from inaki.identity.wiring import build_identity_cli

    service = _service(home)
    result = await service.finish(**_ANSWERS, host="192.168.1.42")

    global_yaml = yaml.safe_load((home / "config" / "global.yaml").read_text())
    assert global_yaml["providers"]["anthropic"]["api_key"] == "sk-test"
    assert global_yaml["llm"]["provider"] == "anthropic"
    assert global_yaml["llm"]["model"] == "claude-test"
    assert global_yaml["app"]["default_agent"] == "inaki"
    assert global_yaml["listeners"]["gateway"]["host"] == "0.0.0.0"
    assert oct((home / "config" / "global.yaml").stat().st_mode & 0o777) == "0o600"

    agent = read_agent(home / "agents", "inaki")
    assert agent["name"] == "Iñaki"
    assert agent["system_prompt"].startswith("Eres Iñaki, un asistente personal.")
    assert "sin rodeos" in agent["system_prompt"]
    assert agent["channels"] == {"gateway": {"enabled": True}}

    global_cfg, raw = load_global_config(home / "config")
    assert [a.id for a in AgentRegistry(home / "agents", raw).list_all()] == ["inaki"]

    user = await build_identity_cli(global_cfg.identity).show("alberto-perez")
    assert user.name == "Alberto Pérez" and user.role.value == "operator"

    assert result["agent"] == {"id": "inaki", "name": "Iñaki"}
    assert result["user"] == {"id": "alberto-perez", "name": "Alberto Pérez"}
    assert service.status()["configured"] is True


async def test_pairing_carries_the_browser_host_the_gateway_port_and_the_pin(home: Path):
    from inaki.channels.gateway.tls import load_certificate, pin

    service = _service(home)
    pairing = (await service.finish(**_ANSWERS, host="203.0.113.7"))["pairing"]

    assert pairing["address"] == "https://203.0.113.7:6510"
    assert pairing["qr_svg"].startswith("<svg")
    cert = load_certificate(home / "data" / "gateway_tls")
    assert cert is not None, "el certificado se genera ya, para que el QR lleve su pin"
    assert len(pairing["token"]) == 9 and pairing["fingerprint"].count("-") == 3

    # El QR de otra dirección reutiliza el MISMO token y pin.
    other = service.pairing(" https://mi-dominio.com:8443 ")
    assert other["address"] == "https://mi-dominio.com:8443"
    assert other["token"] == pairing["token"]
    from inaki.channels.gateway.tls import qr_content

    assert quote("https://mi-dominio.com:8443", safe="") in qr_content(
        other["token"], pin(cert), other["address"]
    )


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "::1", ""])
async def test_opened_from_this_machine_the_address_is_the_lan_one(home: Path, host: str):
    service = _service(home, lan_ip=lambda: "192.168.1.42")
    pairing = (await service.finish(**_ANSWERS, host=host))["pairing"]
    assert pairing["address"] == "https://192.168.1.42:6510"


async def test_finish_is_idempotent(home: Path):
    service = _service(home)
    first = await service.finish(**_ANSWERS, host="192.168.1.42")
    again = await service.finish(**{**_ANSWERS, "agent_name": "Otro"}, host="10.0.0.1")
    assert again is first


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"agent_name": ""}, "nombre al asistente"),
        ({"user_name": ""}, "cómo te llamas"),
        ({"tone": "Sarcástico"}, "tonos"),
        ({"provider": "nope"}, "proveedores"),
        ({"model": ""}, "modelo"),
    ],
)
async def test_bad_answers_are_rejected_before_anything_is_written(home: Path, change, message):
    service = _service(home)
    with pytest.raises(FirstRunError, match=message):
        await service.finish(**{**_ANSWERS, **change}, host="192.168.1.42")
    assert needs_first_run(home / "config", home / "agents")
    assert "providers" not in yaml.safe_load((home / "config" / "global.yaml").read_text())


def test_pairing_before_finish_and_malformed_addresses_are_rejected(home: Path):
    service = _service(home)
    with pytest.raises(FirstRunError, match="Termina primero"):
        service.pairing("https://x:1")


async def test_malformed_address_is_rejected(home: Path):
    service = _service(home)
    await service.finish(**_ANSWERS, host="192.168.1.42")
    for bad in ("http://x:1", "https://x:1/ruta", "x:1", "https://a b"):
        with pytest.raises(FirstRunError, match="https://equipo:puerto"):
            service.pairing(bad)


def test_providers_offer_only_real_adapters_and_flag_who_needs_a_key(home: Path):
    providers = {p["id"]: p for p in _service(home).providers()}
    assert providers["anthropic"]["needs_key"] is True
    assert providers["ollama"]["needs_key"] is False
    assert all(p["model"] and p["label"] for p in providers.values())


async def test_test_llm_makes_one_real_call_through_the_factory(home: Path, monkeypatch):
    from inaki.llm.wiring import LLMProviderFactory

    seen: dict[str, Any] = {}

    class _LLM:
        async def complete(self, messages, system_prompt, tools=None):
            seen["messages"] = messages
            if seen["cfg"].model == "broken":
                raise RuntimeError("401 invalid x-api-key")

    def create(llm_cfg, providers):
        seen["cfg"], seen["providers"] = llm_cfg, providers
        return _LLM()

    monkeypatch.setattr(LLMProviderFactory, "create", staticmethod(create))
    service = _service(home)

    await service.test_llm(provider="anthropic", api_key="sk", base_url=None, model="m")
    assert seen["providers"]["anthropic"].api_key == "sk" and len(seen["messages"]) == 1

    with pytest.raises(FirstRunError, match="Revisa la clave y el modelo.*invalid x-api-key"):
        await service.test_llm(provider="anthropic", api_key="sk", base_url=None, model="broken")


async def test_test_llm_without_a_required_key_says_so(home: Path):
    with pytest.raises(FirstRunError, match="Falta la clave"):
        await _service(home).test_llm(provider="anthropic", api_key=None, base_url=None, model="m")


def test_model_download_reports_progress_then_done(home: Path):
    def download(dest: Path, *, progress):
        progress("model.onnx", 100, 400)
        progress("tokenizer.json", 30, 30)

    service = _service(home, download=download)
    assert service.status()["model"]["state"] == "idle"
    service.start_model_download()
    model = _wait(service, "done")
    assert model["received"] == 130 and model["total"] > 0 and model["error"] is None


def test_failed_download_is_shown_and_can_be_retried(home: Path):
    calls: list[int] = []

    def download(dest: Path, *, progress):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("network unreachable")

    service = _service(home, download=download)
    service.start_model_download()
    assert "conexión a internet" in _wait(service, "failed")["error"]
    service.start_model_download()
    _wait(service, "done")
    service.start_model_download()  # ya está: no vuelve a bajar
    assert len(calls) == 2


async def test_server_stops_only_when_configured_and_model_ready(home: Path):
    service = _service(home, download=lambda dest, *, progress: None)
    assert not service.should_stop(now=0)
    await service.finish(**_ANSWERS, host="192.168.1.42")
    assert not service.should_stop(now=0), "falta el modelo"
    service.start_model_download()
    _wait(service, "done")
    assert not service.should_stop(now=100), "espera a que la página lo pida"
    assert not service.should_stop(now=119)
    assert service.should_stop(now=120), "pasada la gracia arranca igual"


async def test_page_request_stops_the_server_at_once(home: Path):
    service = _service(home, download=lambda dest, *, progress: None)
    await service.finish(**_ANSWERS, host="192.168.1.42")
    service.start_model_download()
    _wait(service, "done")
    service.request_start()
    assert service.should_stop(now=0)


async def test_a_config_the_loader_rejects_is_rolled_back_and_can_be_retried(
    home: Path, monkeypatch
):
    import inaki.config as config_module
    from inaki.shared.errors import ConfigError

    service = _service(home)
    before = (home / "config" / "global.yaml").read_bytes()
    real_registry = config_module.AgentRegistry

    def broken(*a, **k):
        raise ConfigError("listeners.gateway: no es un canal con listener")

    monkeypatch.setattr(config_module, "AgentRegistry", broken)
    with pytest.raises(FirstRunError, match="no es válida.*listeners.gateway"):
        await service.finish(**_ANSWERS, host="192.168.1.42")
    assert (home / "config" / "global.yaml").read_bytes() == before
    assert oct((home / "config" / "global.yaml").stat().st_mode & 0o777) == "0o600"
    assert needs_first_run(home / "config", home / "agents")
    assert service.status()["configured"] is False

    monkeypatch.setattr(config_module, "AgentRegistry", real_registry)
    result = await service.finish(**_ANSWERS, host="192.168.1.42")
    assert result["agent"]["id"] == "inaki"


async def test_concurrent_double_submit_creates_one_agent_and_returns_one_result(home: Path):
    import asyncio

    service = _service(home)
    results = await asyncio.gather(
        *(service.finish(**_ANSWERS, host="192.168.1.42") for _ in range(3))
    )
    assert results[0] is results[1] is results[2]


async def test_a_failure_after_the_config_is_written_is_rolled_back_and_can_be_retried(
    home: Path, monkeypatch
):
    service = _service(home)
    before = (home / "config" / "global.yaml").read_bytes()
    real = FirstRunService._prepare_gateway

    def no_disk(self, global_cfg):
        raise OSError("No space left on device")

    monkeypatch.setattr(FirstRunService, "_prepare_gateway", no_disk)
    with pytest.raises(FirstRunError, match="No se pudo terminar"):
        await service.finish(**_ANSWERS, host="192.168.1.42")
    assert (home / "config" / "global.yaml").read_bytes() == before
    assert needs_first_run(home / "config", home / "agents")
    assert service.status()["configured"] is False

    monkeypatch.setattr(FirstRunService, "_prepare_gateway", real)
    result = await service.finish(**_ANSWERS, host="192.168.1.42")
    assert result["user"]["id"] == "alberto-perez", "el operador ya creado se reutiliza"


async def test_a_provider_that_needs_a_key_cannot_be_saved_without_one(home: Path):
    service = _service(home)
    with pytest.raises(FirstRunError, match="Falta la clave"):
        await service.finish(**{**_ANSWERS, "api_key": None}, host="192.168.1.42")
    assert needs_first_run(home / "config", home / "agents")


async def test_names_typed_by_the_person_do_not_reach_the_log(home: Path, caplog):
    import logging

    # Nombres que no pueden aparecer por casualidad (la ruta temporal lleva el usuario del SO).
    answers = {**_ANSWERS, "agent_name": "Zurriburri", "user_name": "Quetzal Xyz"}
    with caplog.at_level(logging.DEBUG):
        await _service(home).finish(**answers, host="192.168.1.42")
    # Solo lo que loguea el primer arranque: el loader nombra el id del agente, como siempre.
    logged = " ".join(
        r.getMessage() for r in caplog.records if r.name == "inaki.app.first_run"
    ).lower()
    assert "primer arranque" in logged, "el log debe existir para que la ausencia signifique algo"
    for secret in ("zurriburri", "quetzal", "sk-test"):
        assert secret not in logged


_REMOTE = {"provider": "embeddings", "base_url": "http://10.0.0.5:8080/v1", "api_key": "emb-key"}


async def test_a_remote_embeddings_server_is_written_and_skips_the_model_download(home: Path):
    downloads: list[Path] = []
    service = _service(home, download=lambda dest, progress: downloads.append(dest))
    result = await service.finish(
        **_ANSWERS, host="192.168.1.42", embedding={**_REMOTE, "model": "bge-small"}
    )
    service.start_model_download()

    raw = yaml.safe_load((home / "config" / "global.yaml").read_text())
    assert raw["embedding"]["provider"] == "embeddings"
    assert raw["embedding"]["model"] == "bge-small"
    assert raw["providers"]["embeddings"] == {
        "type": "openai",
        "base_url": "http://10.0.0.5:8080/v1",
        "api_key": "emb-key",
    }
    assert result["embedding"] == "remote"
    assert service.status()["model"]["state"] == "done"
    assert downloads == []
    service.request_start()
    assert service.should_stop()


async def test_remote_embeddings_named_like_the_ai_provider_reuse_its_key(home: Path):
    answers = {**_ANSWERS, "provider": "openai", "model": "gpt-test"}
    await _service(home).finish(
        **answers,
        host="192.168.1.42",
        embedding={"provider": "openai", "base_url": None, "api_key": None, "model": ""},
    )
    raw = yaml.safe_load((home / "config" / "global.yaml").read_text())
    assert raw["embedding"]["provider"] == "openai"
    assert raw["embedding"]["model"] == "text-embedding-3-small", "el modelo por defecto"
    assert raw["providers"]["openai"]["api_key"] == "sk-test"
    assert "type" not in raw["providers"]["openai"]


@pytest.mark.parametrize(
    ("embedding", "message"),
    [
        ({**_REMOTE, "api_key": None}, "Falta la clave del servidor de embeddings"),
        ({**_REMOTE, "provider": "  "}, "nombre al servidor de embeddings"),
        ({**_REMOTE, "provider": "anthropic"}, "otro nombre"),
    ],
)
async def test_an_incomplete_remote_embeddings_choice_writes_nothing(
    home: Path, embedding: dict[str, Any], message: str
):
    service = _service(home)
    with pytest.raises(FirstRunError, match=message):
        await service.finish(**_ANSWERS, host="192.168.1.42", embedding=embedding)
    assert needs_first_run(home / "config", home / "agents")


async def test_local_embeddings_stay_the_default(home: Path):
    result = await _service(home).finish(**_ANSWERS, host="192.168.1.42")
    raw = yaml.safe_load((home / "config" / "global.yaml").read_text())
    assert raw["embedding"]["provider"] == "e5_onnx"
    assert result["embedding"] == "local"


async def test_an_unneeded_download_in_flight_does_not_hold_the_start(home: Path):
    import asyncio
    import threading

    release = threading.Event()

    def slow(dest: Path, progress: Any) -> None:
        release.wait(5)
        raise OSError("sin red")

    service = _service(home, download=slow)
    service.start_model_download()  # eligió local, volvió atrás y cambió a remoto
    await service.finish(**_ANSWERS, host="192.168.1.42", embedding=_REMOTE)
    service.start_model_download()
    assert service.status()["model"]["state"] == "done"
    release.set()
    await asyncio.sleep(0.1)
    assert service.status()["model"]["state"] == "done", "el fallo tardío no lo reabre"


async def test_openai_is_tested_and_saved_with_the_only_temperature_its_models_accept(
    home: Path, monkeypatch
):
    from inaki.llm.wiring import LLMProviderFactory

    tested: list[Any] = []

    class _Llm:
        async def complete(self, *_a: Any, **_k: Any) -> None:
            return None

    def create(cfg: Any, _providers: Any) -> _Llm:
        tested.append(cfg)
        return _Llm()

    monkeypatch.setattr(LLMProviderFactory, "create", create)
    service = _service(home)
    openai = next(p for p in service.providers() if p["id"] == "openai")
    assert openai["model"] == "gpt-6-luna"

    llm = {"provider": "openai", "api_key": "sk-test", "base_url": None, "model": openai["model"]}
    await service.test_llm(**llm)
    assert tested[0].temperature == 1.0

    await service.finish(**{**_ANSWERS, **llm}, host="192.168.1.42")
    raw = yaml.safe_load((home / "config" / "global.yaml").read_text())
    assert raw["llm"]["temperature"] == 1.0


async def test_other_providers_keep_the_default_temperature(home: Path):
    from inaki.config import LLMConfig

    await _service(home).finish(**_ANSWERS, host="192.168.1.42")
    raw = yaml.safe_load((home / "config" / "global.yaml").read_text())
    assert raw["llm"]["temperature"] == LLMConfig().temperature
