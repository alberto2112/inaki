"""El servidor de primer arranque de punta a punta: escucha, exige el código y se cierra solo."""

from __future__ import annotations

import os
import socket
import threading
import time
from pathlib import Path

import httpx
import pytest
import yaml

from inaki.app import first_run
from inaki.cli import _common
from inaki.config.home import set_inaki_home


@pytest.fixture
def home(tmp_path: Path):
    h = tmp_path / "inaki-home"
    set_inaki_home(h)
    yield h
    set_inaki_home(None)
    os.environ.pop("INAKI_HOME", None)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_serves_until_configured_then_returns_for_the_normal_start(home: Path, monkeypatch, capsys):
    import inaki.embedding.download as download_module

    config_dir, agents_dir = _common.resolve_dirs()
    port = _free_port()
    global_yaml = config_dir / "global.yaml"
    data = yaml.safe_load(global_yaml.read_text())
    data.setdefault("admin", {})["port"] = port
    global_yaml.write_text(yaml.safe_dump(data))

    monkeypatch.setattr(download_module, "download_e5_model", lambda dest, *, progress: None)
    codes: list[str] = []
    real_banner = first_run._banner

    def record_banner(port: int, code: str) -> None:
        codes.append(code)
        real_banner(port, code)

    monkeypatch.setattr(first_run, "_banner", record_banner)

    outcome: list[bool] = []
    thread = threading.Thread(
        target=lambda: outcome.append(first_run.run_first_run(config_dir, agents_dir))
    )
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with httpx.Client(base_url=base) as client:
            deadline = time.monotonic() + 10
            while True:
                try:
                    assert client.get("/setup").status_code == 200
                    break
                except httpx.ConnectError:
                    assert time.monotonic() < deadline, "el servidor no llegó a escuchar"
                    time.sleep(0.05)

            assert client.get("/setup/api/status").status_code == 401
            assert client.post("/setup/api/unlock", json={"code": codes[0]}).status_code == 200
            finished = client.post(
                "/setup/api/finish",
                json={
                    "provider": "anthropic",
                    "api_key": "sk-test",
                    "model": "claude-test",
                    "agent_name": "Iñaki",
                    "tone": "Cercano",
                    "user_name": "Alberto",
                },
            )
            assert finished.status_code == 200, finished.text
            assert finished.json()["pairing"]["address"].endswith(":6510")
            assert thread.is_alive(), "no se cierra hasta que la página lo pide (o pasa la gracia)"
            assert client.post("/setup/api/start").status_code == 200
    finally:
        thread.join(timeout=10)

    assert not thread.is_alive(), "el servidor debía cerrarse tras pedir el arranque"
    assert outcome == [True]
    assert not first_run.needs_first_run(config_dir, agents_dir)
    banner = capsys.readouterr().out
    assert f":{port}/setup" in banner and f"{codes[0][:3]} {codes[0][3:]}" in banner
