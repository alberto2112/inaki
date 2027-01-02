"""Primer arranque por navegador: un daemon sin agentes sirve una página en vez de salir.

``inaki daemon`` sin configurar llama a ``run_first_run``: levanta un servidor HTTP en
toda la red (``0.0.0.0:admin.port``) protegido por un código de un solo uso que se
imprime en la terminal, y cuando la persona termina (y el modelo de embeddings está
descargado) el servidor se cierra y el arranque normal sigue en el MISMO proceso.

``FirstRunService`` es lo que la página necesita (``inaki.channels.rest.ports.FirstRun``).
Escribe por los MISMOS use cases que ``inaki init`` y cualquier otra edición de config, y
valida con el loader del arranque: si lo que escribió no carga, lo dice en la página y no
cuando el daemon se niega a levantar.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
import threading
import time
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Any

from inaki.channels.rest.ports import FirstRunError

logger = logging.getLogger(__name__)

# (id del adapter, etiqueta, pista, modelo sugerido). El modelo es una SUGERENCIA editable:
# "Probar" hace una llamada real, así que uno retirado se descubre en la página.
_PROVIDERS: tuple[tuple[str, str, str, str], ...] = (
    ("anthropic", "Anthropic", "Claude", "claude-sonnet-5-5"),
    ("openai", "OpenAI", "GPT", "gpt-6-luna"),
    ("deepseek", "DeepSeek", "Económico", "deepseek-flash"),
    ("groq", "Groq", "Muy rápido", "openai/gpt-oss-120b"),
    ("openrouter", "OpenRouter", "Muchos modelos", "anthropic/claude-haiku-5.5"),
    ("ollama", "Ollama", "Local, sin clave", "llama3.2"),
)

# Los modelos GPT-6 rechazan una temperatura que no sea 1, y la default de Inaki es otra.
# Va por proveedor y no por modelo: 1 también sirve si la persona escribe otro de OpenAI.
_LLM_EXTRA: dict[str, dict[str, Any]] = {"openai": {"temperature": 1.0}}

_TONES: dict[str, str] = {
    "Cercano": "Hablas de forma cercana y cálida, como alguien de confianza.",
    "Profesional": "Hablas de forma profesional, clara y ordenada.",
    "Directo": "Vas al grano: respuestas breves, sin rodeos ni relleno.",
    "Con humor": "Hablas con humor y ligereza, sin perder la utilidad.",
}

_DEFAULT_EMBEDDING_MODEL = "text-embedding-3-small"
_TEST_TIMEOUT_SECONDS = 30
_START_GRACE_SECONDS = 20
"""Con todo listo, cuánto se espera a que la página pida arrancar antes de hacerlo igual
(la persona pudo cerrar la pestaña)."""


def slugify(text: str, *, fallback: str) -> str:
    """``Iñaki García`` → ``inaki-garcia``. Vacío o de un carácter → ``fallback``."""
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-")[:32].strip("-")
    return slug if len(slug) >= 2 else fallback


def detect_lan_ip() -> str | None:
    """La IP de este equipo en la red local, o ``None`` si no hay ruta.

    El ``connect`` de un socket UDP no manda nada: solo hace que el sistema elija la
    interfaz de salida, y esa es la dirección que otros equipos de la red ven."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(("10.255.255.255", 1))
            return sock.getsockname()[0]
        except OSError:
            return None


def _is_loopback(host: str) -> bool:
    if host in ("", "localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def needs_first_run(config_dir: Path, agents_dir: Path) -> bool:
    """``True`` si la instancia no tiene ningún agente: no hay nada que arrancar."""
    from inaki.config.adapters.yaml_repository import YamlRepository

    return not YamlRepository(config_dir=config_dir, agents_dir=agents_dir).list_agents()


class FirstRunService:
    def __init__(
        self,
        config_dir: Path,
        agents_dir: Path,
        *,
        lan_ip: Callable[[], str | None] = detect_lan_ip,
        download: Callable[..., Any] | None = None,
    ) -> None:
        self._config_dir = config_dir
        self._agents_dir = agents_dir
        self._lan_ip = lan_ip
        self._download = download
        self._lock = threading.Lock()
        self._finish_lock = asyncio.Lock()
        self._model_unneeded = False
        self._model: dict[str, Any] = {"state": "idle", "received": 0, "total": 0, "error": None}
        self._files: dict[str, int] = {}
        self._result: dict[str, Any] | None = None
        self._token: str | None = None
        self._pin: str | None = None
        self._fingerprint: str | None = None
        self._ready_since: float | None = None
        self._start_requested = False

    # ---- proveedor de IA ---------------------------------------------------

    def providers(self) -> list[dict[str, Any]]:
        from inaki.llm.wiring import LLMProviderFactory

        available = set(LLMProviderFactory.available())
        out = []
        for provider_id, label, hint, model in _PROVIDERS:
            if provider_id not in available:
                continue
            adapter = LLMProviderFactory._resolve_adapter(provider_id, None)
            out.append(
                {
                    "id": provider_id,
                    "label": label,
                    "hint": hint,
                    "model": model,
                    "needs_key": bool(adapter.REQUIRES_CREDENTIALS),
                }
            )
        return out

    def tones(self) -> list[str]:
        return list(_TONES)

    def _llm_config(
        self, provider: str, api_key: str | None, base_url: str | None, model: str
    ) -> tuple[Any, dict[str, Any]]:
        from inaki.config import LLMConfig, ProviderConfig
        from inaki.llm.wiring import LLMProviderFactory
        from inaki.shared.errors import ConfigError

        if provider not in {p["id"] for p in self.providers()}:
            raise FirstRunError("Elige uno de los proveedores de la lista.")
        if not model:
            raise FirstRunError("Indica qué modelo usar.")
        llm_cfg = LLMConfig(provider=provider, model=model, **_LLM_EXTRA.get(provider, {}))
        providers = {provider: ProviderConfig(api_key=api_key, base_url=base_url)}
        try:
            # Lo MISMO que exigirá el arranque: sin esto se guardaría un proveedor sin
            # clave que valida como config y recién falla al levantar el daemon.
            LLMProviderFactory.verify(llm_cfg, providers)
        except ConfigError as exc:
            raise FirstRunError("Falta la clave de este proveedor.") from exc
        return llm_cfg, providers

    async def test_llm(
        self, *, provider: str, api_key: str | None, base_url: str | None, model: str
    ) -> None:
        from inaki.llm.wiring import LLMProviderFactory
        from inaki.shared.message import Message, Role

        llm_cfg, providers = self._llm_config(provider, api_key, base_url, model)
        llm = LLMProviderFactory.create(llm_cfg, providers)
        try:
            await asyncio.wait_for(
                llm.complete([Message(role=Role.USER, content="ping")], "Reply with: ok"),
                timeout=_TEST_TIMEOUT_SECONDS,
            )
        except TimeoutError as exc:
            raise FirstRunError(
                "El proveedor no respondió a tiempo. Revisa la conexión de este equipo."
            ) from exc
        except Exception as exc:
            # El detalle del proveedor va a la página (ayuda a corregir la clave o el
            # modelo) pero NO al log: puede traer texto de la petición.
            logger.info(
                "Primer arranque: la prueba de '%s' falló (%s)", provider, type(exc).__name__
            )
            detail = str(exc).strip()[:200]
            raise FirstRunError(
                "No se pudo conectar. Revisa la clave y el modelo."
                + (f" Detalle: {detail}" if detail else "")
            ) from exc

    # ---- embeddings ---------------------------------------------------------

    def _embedding_choice(
        self,
        embedding: dict[str, Any] | None,
        llm_provider: str,
        llm_api_key: str | None,
        llm_base_url: str | None,
    ) -> dict[str, Any] | None:
        """``None`` = modelo local (hay que descargarlo). Si no, el servidor remoto resuelto:
        ``key``, ``model``, las credenciales con las que se llama (``api_key``, ``base_url``)
        y ``entry``: lo que hay que escribir en ``providers.<key>``, o ``None`` cuando el
        servidor se llama igual que el proveedor de IA y comparte su entrada."""
        if embedding is None:
            return None
        from inaki.config import EmbeddingConfig, ProviderConfig
        from inaki.embedding.wiring import EmbeddingProviderFactory
        from inaki.shared.errors import ConfigError

        key = (embedding.get("provider") or "").strip()
        if not key:
            raise FirstRunError("Ponle un nombre al servidor de embeddings (por ejemplo, openai).")
        if key != slugify(key, fallback=""):
            raise FirstRunError(
                "El nombre del servidor de embeddings solo admite minúsculas, números y guiones."
            )
        model = (embedding.get("model") or "").strip() or _DEFAULT_EMBEDDING_MODEL
        api_key, base_url = embedding.get("api_key"), embedding.get("base_url")
        available = EmbeddingProviderFactory.available()
        entry: dict[str, Any] | None
        if key == llm_provider:
            # Una sola entrada ``providers.<key>`` sirve a la IA y a los embeddings.
            if key not in available:
                raise FirstRunError(
                    "Ese nombre ya es el del proveedor de IA y no sirve embeddings. "
                    "Usa otro nombre para el servidor de embeddings."
                )
            api_key, base_url, entry = api_key or llm_api_key, base_url or llm_base_url, None
        else:
            # Un nombre propio habla el dialecto de OpenAI (``/embeddings``).
            adapter = None if key in available else "openai"
            entry = {"type": adapter, "base_url": base_url, "api_key": api_key}
        if not api_key:
            raise FirstRunError("Falta la clave del servidor de embeddings.")
        cfg = EmbeddingConfig(provider=key, model=model)
        provider_cfg = ProviderConfig(
            type=entry["type"] if entry else None, api_key=api_key, base_url=base_url
        )
        try:
            EmbeddingProviderFactory.verify(cfg, {key: provider_cfg})
        except ConfigError as exc:
            raise FirstRunError(f"El servidor de embeddings no es válido: {exc}") from exc
        return {
            "key": key,
            "model": model,
            "entry": entry,
            "config": cfg,
            "providers": {key: provider_cfg},
        }

    async def test_embedding(
        self,
        *,
        embedding: dict[str, Any],
        provider: str,
        api_key: str | None,
        base_url: str | None,
    ) -> None:
        from inaki.embedding.wiring import EmbeddingProviderFactory

        choice = self._embedding_choice(embedding, provider, api_key, base_url)
        assert choice is not None
        try:
            embedder = EmbeddingProviderFactory.create(choice["config"], choice["providers"])
            vector = await asyncio.wait_for(
                embedder.embed_query("ping"), timeout=_TEST_TIMEOUT_SECONDS
            )
        except TimeoutError as exc:
            raise FirstRunError("El servidor de embeddings no respondió a tiempo.") from exc
        except Exception as exc:
            logger.info("Primer arranque: la prueba de embeddings falló (%s)", type(exc).__name__)
            detail = str(exc).strip()[:200]
            raise FirstRunError(
                "No se pudo conectar con el servidor de embeddings. Revisa dirección, clave y "
                "modelo." + (f" Detalle: {detail}" if detail else "")
            ) from exc
        expected = choice["config"].dimension
        if len(vector) != expected:
            raise FirstRunError(
                f"Ese modelo devuelve vectores de {len(vector)} dimensiones e Inaki necesita "
                f"{expected}. Elige un modelo que admita recortar la dimensión."
            )

    # ---- escribir la config ------------------------------------------------

    async def finish(
        self,
        *,
        provider: str,
        api_key: str | None,
        base_url: str | None,
        model: str,
        agent_name: str,
        tone: str,
        user_name: str,
        host: str,
        embedding: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # Un doble envío (o dos pestañas) espera al primero y recibe SU resultado: sin el
        # candado, el segundo pasaba el chequeo durante un ``await`` y creaba el agente dos veces.
        async with self._finish_lock:
            if self._result is None:
                self._result = await self._finish(
                    provider, api_key, base_url, model, agent_name, tone, user_name, host, embedding
                )
            return self._result

    async def _finish(
        self,
        provider: str,
        api_key: str | None,
        base_url: str | None,
        model: str,
        agent_name: str,
        tone: str,
        user_name: str,
        host: str,
        embedding: dict[str, Any] | None,
    ) -> dict[str, Any]:
        if not agent_name:
            raise FirstRunError("Ponle un nombre al asistente.")
        if not user_name:
            raise FirstRunError("Dinos cómo te llamas.")
        if tone not in _TONES:
            raise FirstRunError("Elige uno de los tonos de la lista.")
        self._llm_config(provider, api_key, base_url, model)
        remote = self._embedding_choice(embedding, provider, api_key, base_url)

        agent_id = slugify(agent_name, fallback="asistente")
        user_id = slugify(user_name, fallback="admin")
        global_cfg, undo = self._write_config(
            provider, api_key, base_url, model, agent_id, agent_name, _TONES[tone], remote
        )
        try:
            await self._register_operator(global_cfg, user_id, user_name)
            self._prepare_gateway(global_cfg)
            address_host = host
            if _is_loopback(host):
                # Abierta desde este mismo equipo: ``localhost`` no le sirve al teléfono.
                address_host = self._lan_ip() or host
            if ":" in address_host:  # IPv6 literal
                address_host = f"[{address_host}]"
            pairing = self.pairing(f"https://{address_host}:{self._gateway_port}")
        except FirstRunError:
            undo()
            self._token = None
            raise
        except Exception as exc:
            undo()
            self._token = None
            logger.error("Primer arranque: no se pudo terminar (%s)", type(exc).__name__)
            raise FirstRunError(
                "No se pudo terminar la configuración en este equipo. Revisa el espacio en "
                "disco y los permisos de la carpeta de Inaki, y vuelve a intentarlo."
            ) from exc
        # Sin nombres: los escribió la persona y el log a INFO no lleva texto del usuario.
        logger.info("Primer arranque: agente y operador creados")
        return {
            "agent": {"id": agent_id, "name": agent_name},
            "provider": provider,
            # ``remote``: no hay modelo que descargar y la página no muestra la barra.
            "embedding": "remote" if remote else "local",
            "user": {"id": user_id, "name": user_name},
            "pairing": pairing,
        }

    def _write_config(
        self,
        provider: str,
        api_key: str | None,
        base_url: str | None,
        model: str,
        agent_id: str,
        agent_name: str,
        tone_line: str,
        remote: dict[str, Any] | None,
    ) -> tuple[Any, Callable[[], None]]:
        """Escribe provider, agente y capa global. Devuelve la config cargada y cómo
        DESHACER lo escrito: sin vuelta atrás, un fallo posterior dejaría el agente a medio
        crear, el reintento fallaría ("ya existe") y el próximo arranque ya no entraría acá."""
        from inaki.config import AgentRegistry, load_global_config
        from inaki.config.tolerance import ConfigIssues
        from inaki.config.adapters.yaml_repository import YamlRepository
        from inaki.config.ports import LayerName
        from inaki.config.use_cases.create_agent import CreateAgentUseCase
        from inaki.config.use_cases.update_global_layer import UpdateGlobalLayerUseCase
        from inaki.config.use_cases.upsert_provider import UpsertProviderUseCase
        from inaki.shared.errors import ConfigError

        repo = YamlRepository(config_dir=self._config_dir, agents_dir=self._agents_dir)
        global_yaml = self._config_dir / "global.yaml"
        before = global_yaml.read_bytes()

        def undo() -> None:
            global_yaml.write_bytes(before)
            if repo.layer_exists(LayerName.AGENT, agent_id=agent_id):
                repo.delete_layer(LayerName.AGENT, agent_id=agent_id)

        try:
            UpsertProviderUseCase(repo).execute(provider, api_key=api_key, base_url=base_url)
            if remote and remote["entry"]:
                UpsertProviderUseCase(repo).execute(remote["key"], **remote["entry"])
            embedding_layer = (
                {"embedding": {"provider": remote["key"], "model": remote["model"]}}
                if remote
                else {}
            )
            CreateAgentUseCase(repo).execute(
                agent_id,
                agent_name,
                description="Asistente personal",
                system_prompt=f"Eres {agent_name}, un asistente personal. {tone_line}",
                # Encender el canal lo hace alcanzable desde la app y abre el listener.
                template_extra={"channels": {"gateway": {"enabled": True}}},
            )
            UpdateGlobalLayerUseCase(repo).execute(
                {
                    "llm": {
                        "provider": provider,
                        "model": model,
                        **_LLM_EXTRA.get(provider, {}),
                    },
                    "app": {"default_agent": agent_id},
                    # El gateway nace en loopback (pensado para un túnel). El primer arranque
                    # promete emparejar el teléfono por la red: sin esto no llegaría.
                    "listeners": {"gateway": {"host": "0.0.0.0"}},
                    **embedding_layer,
                }
            )
            issues = ConfigIssues(echo=True)
            global_cfg, global_raw = load_global_config(self._config_dir, issues=issues)
            AgentRegistry(self._agents_dir, global_raw, issues=issues)
        except ConfigError as exc:
            undo()
            raise FirstRunError(f"La configuración no es válida: {exc}") from exc
        return global_cfg, undo

    async def _register_operator(self, global_cfg: Any, user_id: str, user_name: str) -> None:
        from inaki.identity.wiring import build_identity_cli
        from inaki.shared.errors import UserAlreadyExistsError

        manage = build_identity_cli(global_cfg.identity)
        try:
            _, token = await manage.add(user_id, name=user_name, operator=True)
        except UserAlreadyExistsError:
            token = await manage.token(user_id)
        # El token solo existe acá y en la página: nunca en un log.
        self._token = token.display()

    def _prepare_gateway(self, global_cfg: Any) -> None:
        """Genera ya el certificado del gateway para que el QR lleve su pin.

        El canal lo crearía en su primer arranque, pero eso ocurre DESPUÉS de esta
        página; con el certificado en disco el daemon reutiliza exactamente esta clave."""
        from inaki.channels.gateway.config import GatewayListenerConfig
        from inaki.channels.gateway.tls import (
            cert_fingerprint,
            ensure_certificate,
            load_certificate,
            pin,
        )

        listener = global_cfg.listener("gateway", GatewayListenerConfig) or GatewayListenerConfig()
        tls_dir = Path(listener.tls_dir)
        ensure_certificate(tls_dir)
        cert = load_certificate(tls_dir)
        assert cert is not None  # recién generado
        self._pin = pin(cert)
        self._fingerprint = cert_fingerprint(cert)
        self._gateway_port = listener.port

    def pairing(self, address: str) -> dict[str, Any]:
        import segno

        from inaki.channels.gateway.tls import qr_content

        if self._token is None:
            raise FirstRunError("Termina primero la configuración.")
        address = address.strip()
        if not re.fullmatch(r"https://[^\s/?#]+", address):
            raise FirstRunError("La dirección debe tener la forma https://equipo:puerto")
        qr = segno.make(qr_content(self._token, self._pin, address), error="m")
        return {
            "address": address,
            "qr_svg": qr.svg_inline(border=2, omitsize=True, dark="#111", light="#fff"),
            "token": self._token,
            "fingerprint": self._fingerprint,
        }

    # ---- modelo de embeddings ----------------------------------------------

    def start_model_download(self) -> None:
        from inaki.config import load_global_config
        from inaki.config.tolerance import ConfigIssues
        from inaki.embedding.download import APPROX_SIZE_MB, e5_model_complete

        with self._lock:
            global_cfg, _ = load_global_config(self._config_dir, issues=ConfigIssues())
            if global_cfg.embedding.provider != "e5_onnx":
                # Embeddings remotos: no hay nada que bajar. Una descarga que ya estuviera
                # en vuelo (eligió local y cambió de idea) deja de contar.
                self._model_unneeded = True
                self._model.update(state="done", error=None)
                return
            if self._model["state"] in ("downloading", "done"):
                return
            dest = Path(global_cfg.embedding.model_dirname)
            if e5_model_complete(dest):
                self._model.update(state="done", error=None)
                return
            self._files = {}
            self._model.update(
                state="downloading", received=0, total=APPROX_SIZE_MB * 1024 * 1024, error=None
            )
        threading.Thread(
            target=self._download_model, args=(dest,), name="first-run-model", daemon=True
        ).start()

    def _download_model(self, dest: Path) -> None:
        from inaki.embedding.download import download_e5_model

        download = self._download or download_e5_model

        def progress(name: str, received: int, _total: int | None) -> None:
            with self._lock:
                self._files[name] = received
                self._model["received"] = sum(self._files.values())

        try:
            download(dest, progress=progress)
        except Exception as exc:
            logger.error("Primer arranque: no se pudo descargar el modelo de embeddings: %s", exc)
            with self._lock:
                if self._model_unneeded:
                    return
                self._model.update(
                    state="failed",
                    error="No se pudo descargar. Revisa la conexión a internet de este equipo.",
                )
            return
        with self._lock:
            self._model.update(state="done", error=None)

    def status(self) -> dict[str, Any]:
        with self._lock:
            # ``result`` (con el token de emparejado) viaja para que recargar la página
            # no pierda la pantalla final. Solo lo ve quien tiene la sesión del código.
            return {
                "configured": self._result is not None,
                "result": self._result,
                "model": dict(self._model),
            }

    # ---- ciclo de vida -------------------------------------------------------

    @property
    def configured(self) -> bool:
        return self._result is not None

    def request_start(self) -> None:
        self._start_requested = True

    def should_stop(self, now: float | None = None) -> bool:
        """``True`` cuando el servidor de primer arranque ya puede cerrarse.

        Hace falta la config escrita y el modelo descargado; después, que la página lo
        pida o que pase la gracia (la persona pudo cerrar la pestaña)."""
        with self._lock:
            ready = self._result is not None and self._model["state"] == "done"
        if not ready:
            self._ready_since = None
            return False
        now = time.monotonic() if now is None else now
        if self._ready_since is None:
            self._ready_since = now
        return self._start_requested or now - self._ready_since >= _START_GRACE_SECONDS


def _banner(port: int, code: str) -> None:
    """Dirección y código, a stdout: es el canal de entrega (terminal, journal o log del
    contenedor). El logging todavía no está configurado y un código no va a un fichero."""
    host = detect_lan_ip() or "<dirección-de-este-equipo>"
    print(
        "\nInaki sin configurar. Abre en tu navegador:\n\n"
        f"  http://{host}:{port}/setup\n\n"
        f"Código de acceso: {code[:3]} {code[3:]}\n",
        flush=True,
    )


def run_first_run(config_dir: Path, agents_dir: Path) -> bool:
    """Sirve el primer arranque hasta que termina. Devuelve ``True`` si quedó configurado
    (``False`` si el proceso recibió la señal de parar antes)."""
    import uvicorn

    from inaki.channels.rest.routers.setup import create_setup_app
    from inaki.channels.rest.setup_gate import SetupGate
    from inaki.config import load_global_config
    from inaki.config.boundary import config_boundary
    from inaki.config.tolerance import ConfigIssues

    with config_boundary(str(config_dir)):
        global_cfg, _ = load_global_config(config_dir, issues=ConfigIssues(echo=True))
    port = global_cfg.admin.port
    service = FirstRunService(config_dir, agents_dir)
    gate = SetupGate(announce=lambda code: _banner(port, code))
    server = uvicorn.Server(
        uvicorn.Config(
            create_setup_app(service, gate), host="0.0.0.0", port=port, log_level="warning"
        )
    )

    async def serve() -> None:
        async def watch() -> None:
            while not service.should_stop():
                await asyncio.sleep(0.5)
            server.should_exit = True

        watcher = asyncio.create_task(watch())
        try:
            await server.serve()
        finally:
            watcher.cancel()

    asyncio.run(serve())
    return service.configured
