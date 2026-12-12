"""``download_e5_model``: idempotente, atómica por fichero y con progreso inyectable."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from inaki.embedding.download import (
    E5_MODEL_FILES,
    download_e5_model,
    e5_model_complete,
)

_BASE = "https://huggingface.co/intfloat/multilingual-e5-small/resolve/main"


def _mock(router: Any, *, model: bytes = b"onnx", tok: bytes = b"{}") -> None:
    router.get(f"{_BASE}/onnx/model.onnx").mock(
        return_value=httpx.Response(200, content=model, headers={"content-length": str(len(model))})
    )
    router.get(f"{_BASE}/tokenizer.json").mock(return_value=httpx.Response(200, content=tok))


@respx.mock
def test_downloads_both_files_and_leaves_no_partials(tmp_path: Path) -> None:
    _mock(respx, model=b"x" * 3000)
    dest = tmp_path / "e5-small"
    calls: list[tuple[str, int, int | None]] = []

    downloaded = download_e5_model(
        dest, progress=lambda n, r, t: calls.append((n, r, t)), client=httpx.Client()
    )

    assert [p.name for p in downloaded] == [n for n, _ in E5_MODEL_FILES]
    assert (dest / "model.onnx").read_bytes() == b"x" * 3000
    assert (dest / "tokenizer.json").read_bytes() == b"{}"
    assert not list(dest.glob("*.part"))
    assert e5_model_complete(dest)
    # El progreso informa bytes recibidos y el total que anuncia el servidor.
    assert calls[0][0] == "model.onnx" and calls[0][2] == 3000
    assert calls[-1] == ("tokenizer.json", 2, 2)


@respx.mock
def test_is_idempotent_over_present_files(tmp_path: Path) -> None:
    _mock(respx)
    dest = tmp_path / "e5-small"
    dest.mkdir()
    (dest / "model.onnx").write_bytes(b"ya estaba")

    downloaded = download_e5_model(dest, client=httpx.Client())

    assert [p.name for p in downloaded] == ["tokenizer.json"]
    assert (dest / "model.onnx").read_bytes() == b"ya estaba"
    assert respx.get(f"{_BASE}/onnx/model.onnx").call_count == 0


@respx.mock
def test_http_error_propagates_and_leaves_no_target_file(tmp_path: Path) -> None:
    respx.get(f"{_BASE}/onnx/model.onnx").mock(return_value=httpx.Response(503))
    dest = tmp_path / "e5-small"

    with pytest.raises(httpx.HTTPStatusError):
        download_e5_model(dest, client=httpx.Client())

    assert not (dest / "model.onnx").exists()
    assert not e5_model_complete(dest)
