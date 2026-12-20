"""Router del primer arranque: la página y su API, detrás de la compuerta del código.

``GET /setup`` sirve el HTML a cualquiera (no contiene nada de la instancia) y
``/setup/api/state`` + ``/setup/api/unlock`` son lo único abierto. El resto exige la
cookie de sesión que entrega el canje del código (``SetupGate``): sin ella no se ve ni
se cambia nada.
"""

from __future__ import annotations

from importlib import resources
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

from inaki.channels.rest.ports import FirstRun, FirstRunError
from inaki.channels.rest.setup_gate import (
    CodeAlreadyUsed,
    GateLocked,
    SetupGate,
    WrongCode,
)

COOKIE = "inaki_setup"

router = APIRouter()


class _Unlock(BaseModel):
    code: str


class _LLMTest(BaseModel):
    provider: str
    api_key: str | None = None
    base_url: str | None = None
    model: str


class _Embedding(BaseModel):
    """Servidor de embeddings remoto, en vez del modelo local."""

    provider: str
    base_url: str | None = None
    api_key: str | None = None
    model: str = ""

    def cleaned(self) -> dict[str, Any]:
        return {
            "provider": self.provider.strip(),
            "base_url": _blank_to_none(self.base_url),
            "api_key": _blank_to_none(self.api_key),
            "model": self.model.strip(),
        }


class _EmbeddingTest(_LLMTest):
    embedding: _Embedding


class _Finish(_LLMTest):
    agent_name: str
    tone: str
    user_name: str
    embedding: _Embedding | None = None


def _gate(request: Request) -> SetupGate:
    return request.app.state.setup_gate


def _first_run(request: Request) -> FirstRun:
    return request.app.state.first_run


def require_session(request: Request) -> None:
    if not _gate(request).is_session(request.cookies.get(COOKIE)):
        raise HTTPException(status_code=401, detail="Introduce primero el código de acceso.")


def _blank_to_none(value: str | None) -> str | None:
    return value.strip() or None if value else None


@router.get("/", include_in_schema=False)
async def root() -> RedirectResponse:
    return RedirectResponse("/setup")


@router.get("/setup", response_class=HTMLResponse, include_in_schema=False)
async def page() -> str:
    return resources.files("inaki.channels.rest").joinpath("static/setup.html").read_text("utf-8")


@router.get("/setup/api/state")
async def state(request: Request) -> dict[str, bool]:
    return {"authenticated": _gate(request).is_session(request.cookies.get(COOKIE))}


@router.post("/setup/api/unlock")
async def unlock(body: _Unlock, request: Request, response: Response) -> dict[str, bool]:
    try:
        session = _gate(request).redeem(body.code)
    except WrongCode as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except GateLocked as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except CodeAlreadyUsed as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    # HTTP simple en la red local (decisión de diseño): sin ``Secure``, o el navegador
    # no devolvería la cookie. ``SameSite=strict`` cierra el CSRF desde otra página.
    response.set_cookie(COOKIE, session, httponly=True, samesite="strict", path="/setup")
    return {"authenticated": True}


@router.get("/setup/api/options", dependencies=[Depends(require_session)])
async def options(request: Request) -> dict[str, Any]:
    first_run = _first_run(request)
    return {"providers": first_run.providers(), "tones": first_run.tones()}


@router.get("/setup/api/status", dependencies=[Depends(require_session)])
async def status(request: Request) -> dict[str, Any]:
    return _first_run(request).status()


@router.post("/setup/api/llm/test", dependencies=[Depends(require_session)])
async def llm_test(body: _LLMTest, request: Request) -> dict[str, bool]:
    try:
        await _first_run(request).test_llm(
            provider=body.provider,
            api_key=_blank_to_none(body.api_key),
            base_url=_blank_to_none(body.base_url),
            model=body.model.strip(),
        )
    except FirstRunError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True}


@router.post("/setup/api/embedding/test", dependencies=[Depends(require_session)])
async def embedding_test(body: _EmbeddingTest, request: Request) -> dict[str, bool]:
    try:
        await _first_run(request).test_embedding(
            embedding=body.embedding.cleaned(),
            provider=body.provider,
            api_key=_blank_to_none(body.api_key),
            base_url=_blank_to_none(body.base_url),
        )
    except FirstRunError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True}


@router.post("/setup/api/finish", dependencies=[Depends(require_session)])
async def finish(body: _Finish, request: Request) -> dict[str, Any]:
    first_run = _first_run(request)
    try:
        result = await first_run.finish(
            provider=body.provider,
            api_key=_blank_to_none(body.api_key),
            base_url=_blank_to_none(body.base_url),
            model=body.model.strip(),
            agent_name=body.agent_name.strip(),
            tone=body.tone,
            user_name=body.user_name.strip(),
            # El host con el que el navegador llegó: si la página cargó, esa dirección
            # alcanza a este equipo. Es lo que va al QR del teléfono.
            host=request.url.hostname or "",
            embedding=body.embedding.cleaned() if body.embedding else None,
        )
    except FirstRunError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    # Recién ahora se sabe si hace falta el modelo local: con embeddings remotos no se
    # baja nada. (La página lo adelanta al elegir "en este equipo"; esto lo garantiza.)
    first_run.start_model_download()
    return result


@router.get("/setup/api/pairing", dependencies=[Depends(require_session)])
async def pairing(address: str, request: Request) -> dict[str, Any]:
    try:
        return _first_run(request).pairing(address)
    except FirstRunError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/setup/api/model/retry", dependencies=[Depends(require_session)])
async def model_retry(request: Request) -> dict[str, bool]:
    _first_run(request).start_model_download()
    return {"ok": True}


@router.post("/setup/api/start", dependencies=[Depends(require_session)])
async def start(request: Request) -> dict[str, bool]:
    _first_run(request).request_start()
    return {"ok": True}


def create_setup_app(first_run: FirstRun, gate: SetupGate) -> FastAPI:
    """El FastAPI del primer arranque. Sin docs automáticas: ``/docs`` listaría la API
    a quien todavía no tiene el código."""
    app = FastAPI(title="Inaki — Primer arranque", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.first_run = first_run
    app.state.setup_gate = gate
    app.include_router(router)
    return app
