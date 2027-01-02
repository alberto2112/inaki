"""``/admin/config`` — la config EFECTIVA con origen, editable por capa.

Regla ``config-show-effective``: una interfaz de config se construye sobre la
config efectiva con origen (``ShowEffectiveConfigUseCase``), nunca sobre los
ficheros crudos. Y regla ``borde-de-config``: una edición se valida con el MISMO
loader del arranque; ``ApplyConfigChangesUseCase`` deshace la escritura si el
loader la rechaza, así que este router nunca deja en disco algo que no arranca.

Un solo router para dos modos: montado en el admin server del daemon (auth
``X-Admin-Key``) o servido solo por ``inaki config web`` en loopback, que anula
la dependencia de auth con ``dependency_overrides``. Los secretos salen SIEMPRE
redactados; se escriben, nunca se leen.

Lo que este router necesita del mundo config lo construye ``build_config_web``
(``inaki/config/wiring.py``, el único punto que conoce loader, repo e
introspección) y quien monta la app lo deja en ``app.state.config_web``: el
router solo lo consume.
"""

from __future__ import annotations

from importlib import resources
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from inaki.channels.rest.routers.deps import check_admin_auth
from inaki.config.introspection import SchemaField
from inaki.config.ports import LayerName
from inaki.config.use_cases.apply_changes import InvalidConfigError
from inaki.config.use_cases.manage_agents import EntityInUseError
from inaki.config.wiring import ConfigWeb
from inaki.kernel.domain.agent_context import PROMPT_VARIABLES
from inaki.shared.errors import AgentNotFoundError, AgentAlreadyExistsError

router = APIRouter(prefix="/admin/config", tags=["config"])


def _web(request: Request) -> ConfigWeb:
    web = getattr(request.app.state, "config_web", None)
    if web is None:
        raise HTTPException(status_code=503, detail="La UI de config no está montada.")
    return web


class NewAgentRequest(BaseModel):
    agent_id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9_-]+$")
    name: str = Field(min_length=1)
    description: str = ""
    system_prompt: str = ""
    sub_agent: bool = False


class ProviderRequest(BaseModel):
    type: str | None = None
    base_url: str | None = None
    api_key: str | None = Field(default=None, description="write-only; vacío = no tocar")


def _422_invalid_config(exc: InvalidConfigError) -> HTTPException:
    # La capa ya volvió a su snapshot (o el fichero nuevo se borró): el mensaje es
    # el del loader, accionable.
    return HTTPException(status_code=422, detail={"error": "config_invalida", "mensaje": str(exc)})


class ChangesRequest(BaseModel):
    layer: str = Field(description="global | agent | sub_agent")
    agent_id: str | None = None
    cambios: dict[str, Any] = Field(default_factory=dict, description="path punteado → valor")
    heredar: list[str] = Field(default_factory=list, description="paths que vuelven a heredar")


def _metadata_by_path(schema: list[SchemaField]) -> dict[str, SchemaField]:
    return {c.path: c for c in schema}


def _find_metadata(path: str, exact: dict[str, SchemaField]) -> SchemaField | None:
    """Match exacto o con comodín por segmento (``providers.*.api_key``)."""
    if path in exact:
        return exact[path]
    segments = path.split(".")
    for candidate in exact.values():
        if "*" not in candidate.path:
            continue
        parts = candidate.path.split(".")
        if len(parts) == len(segments) and all(p == "*" or p == s for p, s in zip(parts, segments)):
            return candidate
    return None


def _view(web: ConfigWeb, agent_id: str | None) -> dict[str, Any]:
    view = web.show.execute(agent_id)
    exact = _metadata_by_path(web.schema)
    fields = []
    for c in view.fields:
        meta = _find_metadata(c.path, exact)
        fields.append(
            {
                "path": c.path,
                "valor": c.value,
                "origen": c.source,
                "secreto": c.is_secret,
                "configurado": c.configured,
                "tipo": meta.kind if meta else None,
                "doc": meta.doc if meta else "",
                "default": meta.default if meta else None,
                "solo_global": web.is_global_only(c.path),
            }
        )
    return {"agent": agent_id, "campos": fields}


@router.get("/agents", dependencies=[Depends(check_admin_auth)])
async def list_agents(request: Request) -> dict[str, Any]:
    web = _web(request)
    regular, subs = web.agents()
    return {
        "agents": regular,
        "sub_agents": subs,
        "daemon": web.daemon,
        "avisos": web.issues(),
    }


@router.get("/effective", dependencies=[Depends(check_admin_auth)])
async def effective_config(request: Request, agent: str | None = None) -> dict[str, Any]:
    try:
        return _view(_web(request), agent)
    except AgentNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.put("/layer", dependencies=[Depends(check_admin_auth)])
async def edit_layer(body: ChangesRequest, request: Request) -> dict[str, Any]:
    web = _web(request)
    try:
        layer = LayerName(body.layer)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"layer inválida: {body.layer!r}") from exc
    try:
        result = web.apply.execute(
            layer=layer, changes=body.cambios, inherit=body.heredar, agent_id=body.agent_id
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except InvalidConfigError as exc:
        raise _422_invalid_config(exc) from exc
    view = _view(web, body.agent_id if layer is not LayerName.GLOBAL else None)
    return {"cambiados": result.changed, "heredados": result.inherited_fields, **view}


def _agents(web: ConfigWeb) -> dict[str, Any]:
    regular, subs = web.agents()
    return {"agents": regular, "sub_agents": subs}


@router.post("/agents", status_code=201, dependencies=[Depends(check_admin_auth)])
async def create_agent(body: NewAgentRequest, request: Request) -> dict[str, Any]:
    web = _web(request)
    try:
        web.manage_agents.create(
            body.agent_id,
            body.name,
            description=body.description,
            system_prompt=body.system_prompt,
            sub_agent=body.sub_agent,
        )
    except AgentAlreadyExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except InvalidConfigError as exc:
        raise _422_invalid_config(exc) from exc
    return {"creado": body.agent_id, **_agents(web)}


@router.delete("/agents/{agent_id}", dependencies=[Depends(check_admin_auth)])
async def delete_agent(agent_id: str, request: Request, sub_agent: bool = False) -> dict[str, Any]:
    web = _web(request)
    try:
        web.manage_agents.delete(agent_id, sub_agent=sub_agent)
    except AgentNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except EntityInUseError as exc:
        raise HTTPException(
            status_code=422, detail={"error": "en_uso", "mensaje": str(exc)}
        ) from exc
    except InvalidConfigError as exc:
        raise _422_invalid_config(exc) from exc
    return {"borrado": agent_id, **_agents(web)}


def _providers(web: ConfigWeb) -> dict[str, Any]:
    return {
        "providers": [
            {"key": p.key, "type": p.type, "base_url": p.base_url, "tiene_api_key": p.has_api_key}
            for p in web.manage_providers.list_items()
        ]
    }


@router.get("/providers", dependencies=[Depends(check_admin_auth)])
async def list_providers(request: Request) -> dict[str, Any]:
    return _providers(_web(request))


@router.put("/providers/{key}", dependencies=[Depends(check_admin_auth)])
async def save_provider(key: str, body: ProviderRequest, request: Request) -> dict[str, Any]:
    web = _web(request)
    try:
        web.manage_providers.save(key, type=body.type, base_url=body.base_url, api_key=body.api_key)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except InvalidConfigError as exc:
        raise _422_invalid_config(exc) from exc
    return {"guardado": key, **_providers(web)}


@router.delete("/providers/{key}", dependencies=[Depends(check_admin_auth)])
async def delete_provider(key: str, request: Request) -> dict[str, Any]:
    web = _web(request)
    try:
        web.manage_providers.delete(key)
    except EntityInUseError as exc:
        raise HTTPException(
            status_code=422, detail={"error": "en_uso", "mensaje": str(exc)}
        ) from exc
    except InvalidConfigError as exc:
        raise _422_invalid_config(exc) from exc
    return {"borrado": key, **_providers(web)}


@router.get("/prompt-variables", dependencies=[Depends(check_admin_auth)])
async def prompt_variables() -> dict[str, Any]:
    """Las variables ``{{...}}`` que el turno resuelve en el ``system_prompt``, con su ayuda."""
    return {"variables": [{"nombre": v.name, "doc": v.doc} for v in PROMPT_VARIABLES]}


@router.get("/ui", response_class=HTMLResponse, include_in_schema=False)
async def ui() -> str:
    """La página. Sin auth: es HTML estático; los datos los pide con la key."""
    return resources.files("inaki.channels.rest").joinpath("static/config.html").read_text("utf-8")
