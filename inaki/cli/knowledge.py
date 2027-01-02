"""
knowledge_cli — comandos de gestión de fuentes de conocimiento.

Sub-app de Typer con comandos:
  knowledge index <source-id>            — indexa o re-indexa una fuente
  knowledge ingest <source-id> <path>    — incorpora un archivo suelto e indexa
  knowledge list                         — lista fuentes configuradas
  knowledge docs <source-id>             — lista los archivos indexados de una fuente
  knowledge stats <source-id>            — muestra estadísticas del índice de una fuente
  knowledge delete <source-id> <file>    — borra un archivo del índice

Este CLI opera OFFLINE: construye la fuente directamente desde la config, sin
daemon. La misma capacidad está disponible para el LLM (tool ``knowledge_admin``)
y de forma remota vía ``inaki tool knowledge_admin`` / ``POST /admin/tool/invoke``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import typer

from inaki.cli._common import reject_remote
from inaki.shared.errors import KnowledgeError

knowledge_app = typer.Typer(
    help="Fuentes de conocimiento: indexar, incorporar, listar y borrar (sin daemon)."
)


@knowledge_app.callback()
def _group(ctx: typer.Context) -> None:
    reject_remote(ctx, "knowledge")


def _load_global_config():
    """Carga la configuración global del home de instancia. Retorna GlobalConfig."""
    from inaki.config import ensure_user_config, load_global_config
    from inaki.config.tolerance import ConfigIssues
    from inaki.config.home import get_inaki_home

    config_dir = get_inaki_home() / "config"
    agents_dir = get_inaki_home() / "agents"
    ensure_user_config(config_dir, agents_dir)

    try:
        issues = ConfigIssues(echo=True)
        global_cfg, _ = load_global_config(config_dir, issues=issues)
        return global_cfg
    except Exception as exc:
        typer.echo(f"Error al cargar la config de {config_dir}: {exc}", err=True)
        raise typer.Exit(code=1)


def _get_source_config(global_cfg, source_id: str):
    """Busca una fuente de conocimiento por ID. Sale con código 1 si no existe."""
    sources = global_cfg.knowledge.sources
    for source in sources:
        if source.id == source_id:
            return source
    typer.echo(
        f"Error: no existe la fuente '{source_id}'. "
        f"Fuentes configuradas: {', '.join(s.id for s in sources) or '(ninguna)'}.",
        err=True,
    )
    raise typer.Exit(code=1)


def _build_document_source(source_cfg, global_cfg):
    """Instancia un DocumentKnowledgeSource a partir de la config de fuente."""
    from inaki.embedding.wiring import EmbeddingProviderFactory

    if source_cfg.type != "document":
        typer.echo(
            f"Error: la fuente '{source_cfg.id}' es de tipo '{source_cfg.type}' y "
            "el CLI solo maneja las de tipo 'document'.",
            err=True,
        )
        raise typer.Exit(code=1)

    if source_cfg.path is None:
        typer.echo(
            f"Error: la fuente '{source_cfg.id}' no tiene 'path' configurado.",
            err=True,
        )
        raise typer.Exit(code=1)

    from inaki.knowledge.adapters.document_knowledge_source import DocumentKnowledgeSource

    try:
        embedder = EmbeddingProviderFactory.create(global_cfg.embedding, global_cfg.providers)
    except Exception as exc:
        typer.echo(f"Error al iniciar el modelo de embeddings: {exc}", err=True)
        raise typer.Exit(code=1)

    return DocumentKnowledgeSource(
        source_id=source_cfg.id,
        description=source_cfg.description,
        path=source_cfg.path,
        embedder=embedder,
        db_dir=global_cfg.knowledge.db_dirname,
        glob=source_cfg.glob,
        chunk_size=source_cfg.chunk_size,
        chunk_overlap=source_cfg.chunk_overlap,
        dimension=global_cfg.embedding.dimension,
    )


@knowledge_app.command("index")
def knowledge_index(
    ctx: typer.Context,
    source_id: str = typer.Argument(..., metavar="FUENTE", help="Id de la fuente a indexar."),
) -> None:
    """Indexa una fuente; en las siguientes veces, solo lo que cambió."""

    global_cfg = _load_global_config()
    source_cfg = _get_source_config(global_cfg, source_id)
    source = _build_document_source(source_cfg, global_cfg)

    typer.echo(f"Indexando la fuente '{source_id}' desde {source_cfg.path} ...")

    async def _run():
        return await source.index()

    stats = asyncio.run(_run())

    typer.echo(
        f"Listo. Ficheros procesados: {stats['archivos_procesados']}, "
        f"sin cambios: {stats['archivos_saltados']}, "
        f"fragmentos nuevos: {stats['chunks_nuevos']}"
    )


@knowledge_app.command("ingest")
def knowledge_ingest(
    ctx: typer.Context,
    source_id: str = typer.Argument(..., metavar="FUENTE", help="Id de la fuente."),
    path: Path = typer.Argument(
        ...,
        exists=True,
        dir_okay=False,
        readable=True,
        metavar="FICHERO",
        help="Fichero a incorporar e indexar.",
    ),
) -> None:
    """Copia un fichero a la carpeta de la fuente y lo indexa."""

    global_cfg = _load_global_config()
    source_cfg = _get_source_config(global_cfg, source_id)
    source = _build_document_source(source_cfg, global_cfg)

    typer.echo(f"Incorporando '{path}' a la fuente '{source_id}' ...")

    async def _run():
        return await source.ingest_file(path)

    try:
        result = asyncio.run(_run())
    except (FileNotFoundError, KnowledgeError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1)

    typer.echo(
        f"Listo. Guardado en: {result['stored_path']}, fragmentos nuevos: {result['chunks_nuevos']}"
    )


@knowledge_app.command("list")
def knowledge_list(
    ctx: typer.Context,
) -> None:
    """Lista las fuentes configuradas."""

    global_cfg = _load_global_config()
    sources = global_cfg.knowledge.sources

    if not sources:
        typer.echo("No hay fuentes configuradas.")
        return

    typer.echo(f"{'ID':<20} {'TIPO':<12} {'ACTIVA':<8} {'RUTA / DESCRIPCIÓN'}")
    typer.echo("-" * 70)
    for f in sources:
        location = f.path or f.description or "-"
        status = "sí" if f.enabled else "no"
        typer.echo(f"{f.id:<20} {f.type:<12} {status:<8} {location}")


@knowledge_app.command("stats")
def knowledge_stats(
    ctx: typer.Context,
    source_id: str = typer.Argument(..., metavar="FUENTE", help="Id de la fuente."),
) -> None:
    """Muestra las estadísticas del índice de una fuente."""

    global_cfg = _load_global_config()
    source_cfg = _get_source_config(global_cfg, source_id)
    source = _build_document_source(source_cfg, global_cfg)

    async def _run():
        return await source.get_stats()

    stats = asyncio.run(_run())

    typer.echo(f"Fuente:           {stats['source_id']}")
    typer.echo(f"Base de datos:    {stats['db_path']}")
    typer.echo(f"Ficheros:         {stats['archivos_indexados']}")
    typer.echo(f"Fragmentos:       {stats['chunks_totales']}")
    typer.echo(f"Dim. embeddings:  {stats['embedding_dimension']}")

    last_mtime = stats.get("last_indexed_mtime")
    if last_mtime is None:
        typer.echo("Último indexado:  (nunca)")
    else:
        from datetime import datetime, timezone

        ts = datetime.fromtimestamp(float(last_mtime), tz=timezone.utc).strftime(
            "%Y-%m-%d %H:%M:%S UTC"
        )
        typer.echo(f"Último indexado:  {ts}")


@knowledge_app.command("docs")
def knowledge_docs(
    ctx: typer.Context,
    source_id: str = typer.Argument(..., metavar="FUENTE", help="Id de la fuente."),
) -> None:
    """Lista los ficheros indexados de una fuente."""

    global_cfg = _load_global_config()
    source_cfg = _get_source_config(global_cfg, source_id)
    source = _build_document_source(source_cfg, global_cfg)

    async def _run():
        return await source.list_files()

    files = asyncio.run(_run())

    if not files:
        typer.echo(f"No hay ficheros indexados en la fuente '{source_id}'.")
        return

    typer.echo(f"{len(files)} fichero(s) indexado(s) en '{source_id}':")
    for f in files:
        typer.echo(f"  {f['file_path']}  ({f['chunk_count']} fragmentos)")


@knowledge_app.command("delete")
def knowledge_delete(
    ctx: typer.Context,
    source_id: str = typer.Argument(..., metavar="FUENTE", help="Id de la fuente."),
    file_path: str = typer.Argument(
        ...,
        metavar="FICHERO",
        help="Fichero a quitar del índice (nombre o ruta completa, como en 'docs').",
    ),
    remove_file: bool = typer.Option(
        False,
        "--remove-file",
        help="Borra también el fichero del disco (solo si está en la carpeta de la fuente).",
    ),
) -> None:
    """Quita un fichero del índice de una fuente."""

    global_cfg = _load_global_config()
    source_cfg = _get_source_config(global_cfg, source_id)
    source = _build_document_source(source_cfg, global_cfg)

    async def _run():
        return await source.delete_file(file_path, remove_physical=remove_file)

    deleted_items = asyncio.run(_run())

    if deleted_items == 0:
        typer.echo(f"Error: '{file_path}' no está en el índice de '{source_id}'.", err=True)
        raise typer.Exit(code=1)

    typer.echo(f"Listo. {deleted_items} fragmento(s) de '{file_path}' borrados de '{source_id}'.")
