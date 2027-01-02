"""``inaki init`` — el primer arranque, en preguntas secuenciales.

Sin TUI: ``typer.prompt``/``typer.confirm`` uno detrás de otro, y Rich solo
para la barra de descarga del modelo. Escribe por los MISMOS use cases que
cualquier otra edición de config (``UpsertProvider``, ``UpdateGlobalLayer``,
``CreateAgent``) sobre el ``YamlRepository``, y al final valida con el MISMO
loader del arranque: si lo que escribió no carga, lo dice acá y no cuando el
daemon se niega a levantar.

Idempotente a propósito: sobre un home ya configurado pregunta antes de pisar
credenciales y antes de crear otro agente; nunca borra nada.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer

from inaki.cli import _common
from inaki.config.home import get_inaki_home


def _repo():
    from inaki.config.adapters.yaml_repository import YamlRepository

    return YamlRepository(config_dir=_common.get_config_dir(), agents_dir=_common.get_agents_dir())


def _step(numero: int, title: str) -> None:
    typer.secho(f"\n[{numero}] {title}", bold=True)


def init(
    ctx: typer.Context,
    no_model: bool = typer.Option(
        False, "--no-model", help="No ofrecer la descarga del modelo local de embeddings."
    ),
) -> None:
    """Configura una instalación nueva: provider, primer agente, Telegram y modelo de embeddings."""
    _common.reject_remote(ctx, "init")
    from inaki.config import AgentRegistry, load_global_config
    from inaki.config.tolerance import ConfigIssues
    from inaki.config.boundary import config_boundary
    from inaki.config.ports import LayerName
    from inaki.config.schema.llm import LLMConfig
    from inaki.config.use_cases.create_agent import CreateAgentUseCase
    from inaki.config.use_cases.update_global_layer import UpdateGlobalLayerUseCase
    from inaki.config.use_cases.upsert_provider import UpsertProviderUseCase
    from inaki.llm.wiring import LLMProviderFactory

    home = get_inaki_home()
    config_dir, agents_dir = _common.resolve_dirs()  # crea el layout y global.yaml si faltan
    repo = _repo()
    typer.echo(f"Inaki — configuración inicial en {home}")

    # --- [1] provider LLM --------------------------------------------------
    _step(1, "Proveedor de LLM")
    available = LLMProviderFactory.available()
    llm_default = LLMConfig()
    typer.echo("Adapters disponibles: " + ", ".join(available))
    provider = typer.prompt("Provider", default=llm_default.provider)
    if provider not in available:
        typer.secho(f"'{provider}' no es un adapter conocido.", fg="red", err=True)
        raise typer.Exit(code=1)

    existing: dict = (repo.read_layer(LayerName.GLOBAL).get("providers") or {}).get(provider) or {}
    api_key: Optional[str] = None
    if existing.get("api_key") and not typer.confirm(
        f"'{provider}' ya tiene api_key configurada. ¿Reemplazarla?", default=False
    ):
        typer.echo("  se conserva la credencial existente")
    else:
        api_key = typer.prompt(
            "API key (vacío si el provider no la necesita)",
            default="",
            hide_input=True,
            show_default=False,
        )
    base_url = typer.prompt(
        "Base URL (Enter para el default del adapter)", default="", show_default=False
    )
    model = typer.prompt(
        "Modelo", default=llm_default.model if provider == llm_default.provider else None
    )

    UpsertProviderUseCase(repo).execute(
        provider, api_key=api_key or None, base_url=base_url or None
    )

    # --- [2] primer agente -------------------------------------------------
    _step(2, "Primer agente")
    agents = repo.list_agents()
    create_agent = True
    if agents:
        typer.echo("Agentes existentes: " + ", ".join(agents))
        create_agent = typer.confirm("¿Crear otro agente?", default=False)
    agent_id = agents[0] if agents else "general"
    if create_agent:
        agent_id = typer.prompt("Id (slug, sin espacios)", default="general")
        if agent_id in agents:
            typer.secho(f"El agente '{agent_id}' ya existe.", fg="red", err=True)
            raise typer.Exit(code=1)
        name = typer.prompt("Nombre", default="Inaki")
        description = typer.prompt("Descripción", default="Asistente personal")
        system_prompt = typer.prompt(
            "System prompt (una línea; después lo editás en SOUL.md)",
            default=f"Sos {name}, un asistente personal.",
        )

        # --- [3] Telegram (opcional) ----------------------------------------
        _step(3, "Telegram (opcional)")
        extra: dict = {}
        if typer.confirm("¿Conectar este agente a Telegram?", default=False):
            token = typer.prompt("Token del bot (BotFather)", hide_input=True)
            telegram: dict = {"enabled": True, "token": token}
            extra["channels"] = {"telegram": telegram}

        CreateAgentUseCase(repo).execute(
            agent_id,
            name,
            description=description,
            system_prompt=system_prompt,
            template_extra=extra or None,
        )
        typer.echo(f"  agente '{agent_id}' creado en {agents_dir / 'main' / agent_id}/")
    else:
        _step(3, "Telegram (opcional)")
        typer.echo("  sin agente nuevo, no hay nada que conectar")

    UpdateGlobalLayerUseCase(repo).execute(
        {"llm": {"provider": provider, "model": model}, "app": {"default_agent": agent_id}}
    )

    # --- validar con el loader del arranque ---------------------------------
    with config_boundary(str(home)):
        issues = ConfigIssues(echo=True)
        global_cfg, global_raw = load_global_config(config_dir, issues=issues)
        AgentRegistry(agents_dir, global_raw, issues=issues)
    typer.secho("\n✓ Configuración válida.", fg="green")

    # --- [4] usuario operador ------------------------------------------------
    if create_agent:
        _step(4, "Usuario operador")
        _offer_operator()

    # --- [5] modelo de embeddings -------------------------------------------
    if not no_model and global_cfg.embedding.provider == "e5_onnx":
        _step(5, "Modelo local de embeddings")
        _download_model(Path(global_cfg.embedding.model_dirname))

    typer.echo(
        "\nListo. Probá con `inaki` (chat) o instalá el servicio con `inaki service install`."
    )


def _offer_operator() -> None:
    """Ofrece dar de alta al operador por el MISMO camino que ``inaki users add --operator``.

    Quién habla con el bot ya no se declara en el YAML: se vincula con un token. El token
    se IMPRIME (es el canal de entrega del CLI) y nunca se loguea."""
    from inaki.cli.users import _run, _print_token, _line, _manage
    from inaki.identity.domain.user import validate_slug
    from inaki.shared.errors import UserAlreadyExistsError

    if not typer.confirm("¿Crear tu usuario operador?", default=True):
        typer.echo("  sin usuarios, el bot no responde a nadie; creá uno con `inaki users add`")
        return
    while True:
        user_id = typer.prompt("Id de usuario (slug: a-z, 0-9, '-'; 2 a 32)", default="admin")
        try:
            validate_slug(user_id)
            break
        except ValueError as exc:
            typer.secho(str(exc), fg="red", err=True)

    async def _register():
        try:
            return await _manage().add(user_id, operator=True)
        except UserAlreadyExistsError as exc:
            return exc

    result = _run(_register())  # otros errores de identidad cortan, como en `inaki users`
    if isinstance(result, UserAlreadyExistsError):
        # Un segundo agente (o un alta previa con `inaki users add`) no es un error del
        # asistente: se avisa y se sigue con los pasos que faltan.
        typer.echo(f"  {result} Si es tuyo, pedí un token nuevo con `inaki users token {user_id}`.")
        return
    user, token = result
    typer.echo(f"  usuario creado: {_line(user)}")
    _print_token(token)
    typer.echo("  Mandá el token al bot por privado, o abrí el bot y escribí `/start <token>`.")


def _download_model(dest: Path) -> None:
    from inaki.embedding.download import (
        E5_MODEL_REPO,
        APPROX_SIZE_MB,
        download_e5_model,
        e5_model_complete,
    )

    if e5_model_complete(dest):
        typer.echo(f"  modelo ya presente en {dest}")
        return
    if not typer.confirm(
        f"¿Descargar {E5_MODEL_REPO} (≈{APPROX_SIZE_MB} MB) a {dest}?", default=True
    ):
        typer.echo("  sin modelo, la memoria semántica no arranca; volvé a correr `inaki init`")
        return

    import httpx
    from rich.progress import (
        BarColumn,
        DownloadColumn,
        Progress,
        TaskID,
        TextColumn,
        TransferSpeedColumn,
    )

    with Progress(
        TextColumn("{task.description}"), BarColumn(), DownloadColumn(), TransferSpeedColumn()
    ) as bar:
        tasks: dict[str, TaskID] = {}

        def progress(name: str, received: int, total: int | None) -> None:
            if name not in tasks:
                tasks[name] = bar.add_task(name, total=total)
            bar.update(tasks[name], completed=received, total=total)

        try:
            download_e5_model(dest, progress=progress)
        except httpx.HTTPError as exc:
            typer.secho(f"\nNo se pudo descargar el modelo: {exc}", fg="red", err=True)
            typer.echo("Volvé a correr `inaki init` con red; los ficheros ya bajados se conservan.")
            raise typer.Exit(code=1) from exc
    typer.echo(f"  modelo listo en {dest}")
