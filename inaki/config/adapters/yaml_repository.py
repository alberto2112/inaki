"""
Implementación de ``IConfigRepository`` usando ``ruamel.yaml`` en modo round-trip.

El adapter preserva comentarios, orden de claves y anchors al escribir.
El flujo de escritura es atómico: escribe a un archivo temporal y luego
hace ``os.replace()`` para que la sustitución sea atómica a nivel del SO.

Todas las capas se crean con permisos ``600`` (solo el propietario puede
leer/escribir): contienen credenciales desde que los ``*.secrets.yaml``
dejaron de existir.

La capa de un agente es UN dict para los use cases (``id``, ``name``,
``description``, ``system_prompt`` y el resto), pero en disco es una carpeta
``agents/{main,sub}/<id>/``: identidad y prompt van a ``SOUL.md``, el resto a
``config.yaml``. Repartir y recomponer es asunto de este adapter y de nadie más.
"""

from __future__ import annotations

import io
import os
import stat
import tempfile
from pathlib import Path
from typing import Any

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap

from inaki.config.loader import (
    CAMPOS_DEL_FRONTMATTER,
    CONFIG_FILENAME,
    MAIN_DIRNAME,
    SOUL_FILENAME,
    SUB_DIRNAME,
    leer_soul,
    listar_carpetas_de_agente,
)
from inaki.config.ports import CapaNoBorrableError, LayerName

# ---------------------------------------------------------------------------
# Headers de creación para archivos nuevos
# ---------------------------------------------------------------------------

_HEADER_GLOBAL = """\
# Generado por inaki
# Config global — ~/.inaki/config/global.yaml
# Editá este archivo a mano, o con `inaki config web` (config efectiva con origen).
# Contiene credenciales (bloque `providers:`) — NUNCA lo commitees.
"""

_HEADER_AGENT = """\
# Generado por inaki
# Config de agente — creado con `inaki init` o desde `inaki config web`.
# Puede contener credenciales (token del canal, auth_keys) — NUNCA lo commitees.
"""

_HEADER_SUB_AGENT = """\
# Generado por inaki
# Config de sub-agente — solo para delegación, sin canales.
# Creado desde `inaki config web`.
"""

_HEADERS: dict[LayerName, str] = {
    LayerName.GLOBAL: _HEADER_GLOBAL,
    LayerName.AGENT: _HEADER_AGENT,
    LayerName.SUB_AGENT: _HEADER_SUB_AGENT,
}


class YamlRepository:
    """
    Repositorio YAML con preservación de comentarios usando ruamel.yaml round-trip.

    Implementa ``IConfigRepository`` a partir de los archivos de configuración
    en ``~/.inaki/`` (``config/global.yaml`` + ``agents/{main,sub}/<id>/``). Cada
    fichero se escribe de forma atómica con ``os.replace()``, preservando
    comentarios, orden de claves y anchors YAML.

    El adapter NO resuelve el home de la instancia: lo recibe ya resuelto del
    composition root. Antes lo reimplementaba en un ``paths.py`` propio —leyendo
    ``INAKI_HOME`` a mano porque ``adapters/`` no puede importar
    ``infrastructure/home.py``—, dos resoluciones sincronizadas solo por un
    comentario, y la del adapter ni siquiera veía el override de ``--home``
    (de ahí que el CLI tuviera que reexportar la env var).

    Args:
        config_dir: Directorio raíz de configuración (``<home>/config/``).
        agents_dir: Directorio de configs de agente. En el layout real es
            ``<home>/agents/`` — **sibling** de ``config/``, no subcarpeta.
            ``None`` cae a ``config_dir/agents`` para simplificar los tests.
    """

    def __init__(self, config_dir: Path, agents_dir: Path | None = None) -> None:
        self._config_dir = config_dir
        self._agents_dir = agents_dir if agents_dir is not None else config_dir / "agents"
        # Mismo layout que el loader: ``agents/main/<id>/`` y ``agents/sub/<id>/``.
        self._main_dir = self._agents_dir / MAIN_DIRNAME
        self._sub_agents_dir = self._agents_dir / SUB_DIRNAME
        self._yaml = YAML(typ="rt")
        self._yaml.preserve_quotes = True
        self._yaml.width = 4096  # Evita el line-wrapping inesperado

    # ------------------------------------------------------------------
    # Resolución de rutas internas (relativas a config_dir inyectado)
    # ------------------------------------------------------------------

    def _layer_path(self, layer: LayerName, agent_id: str | None) -> Path:
        """Ruta de la capa: el fichero global o la CARPETA del agente."""
        match layer:
            case LayerName.GLOBAL:
                return self._config_dir / "global.yaml"
            case LayerName.AGENT:
                self._require_agent_id(agent_id)
                return self._main_dir / str(agent_id)
            case LayerName.SUB_AGENT:
                self._require_agent_id(agent_id)
                return self._sub_agents_dir / str(agent_id)

    @staticmethod
    def _require_agent_id(agent_id: str | None) -> None:
        if not agent_id:
            raise ValueError(
                "agent_id es requerido para capas LayerName.AGENT y LayerName.SUB_AGENT"
            )

    # ------------------------------------------------------------------
    # IConfigRepository — implementación
    # ------------------------------------------------------------------

    def read_layer(self, layer: LayerName, agent_id: str | None = None) -> dict:
        """
        Lee la capa indicada y la devuelve como dict (puede ser CommentedMap).

        La de un agente se recompone desde su carpeta: ``id`` (el nombre de la
        carpeta), ``name``/``description`` (frontmatter de ``SOUL.md``; si faltan,
        el id y vacía, como en el loader), ``system_prompt`` (su cuerpo) y lo que
        haya en ``config.yaml``. ``write_layer`` no escribe esos defaults, así que
        leer y reescribir no cambia el fichero.
        Si la capa no existe, devuelve ``{}`` sin error.
        """
        path = self._layer_path(layer, agent_id)
        if layer is LayerName.GLOBAL:
            return self._leer_yaml(path)
        soul = path / SOUL_FILENAME
        if not soul.is_file():
            return {}
        meta, cuerpo = leer_soul(soul)
        # Sobre el CommentedMap de config.yaml (y no una copia): así sus
        # comentarios sobreviven a un read → modificar → write.
        capa = _ensure_commented_map(self._leer_yaml(path / CONFIG_FILENAME))
        identidad = [
            ("id", agent_id),
            ("name", meta.get("name") or agent_id),
            ("description", meta.get("description") or ""),
            *((k, v) for k, v in meta.items() if k not in CAMPOS_DEL_FRONTMATTER),
            ("system_prompt", cuerpo),
        ]
        for posicion, (clave, valor) in enumerate(identidad):
            capa.insert(posicion, clave, valor)
        return capa

    def write_layer(self, layer: LayerName, data: dict, agent_id: str | None = None) -> None:
        """
        Escribe ``data`` en la capa indicada preservando comentarios y orden.

        Un fichero nuevo se crea con un header comment apropiado; cada fichero
        se escribe de forma atómica (tmp file → ``os.replace()``) y con permisos
        ``600`` (contienen credenciales).

        La capa de un agente se reparte: ``name`` y ``description`` al
        frontmatter de ``SOUL.md`` (se omiten si valen lo que el loader ya asume:
        el id y vacía), ``system_prompt`` a su cuerpo y el resto a
        ``config.yaml``, que se borra si no queda nada. ``id`` no se guarda: es
        el nombre de la carpeta, y uno distinto es ``ValueError``.

        Args:
            layer: Capa de destino.
            data: Contenido a escribir. Puede ser un ``CommentedMap`` (para
                preservar comentarios) o un dict plano.
            agent_id: Requerido para capas de agente.
        """
        path = self._layer_path(layer, agent_id)
        if layer is LayerName.GLOBAL:
            self._escribir_yaml(path, data, header=_HEADERS[layer])
            return

        declarado = data.get("id")
        if declarado not in (None, "", agent_id):
            raise ValueError(
                f"La capa del agente '{agent_id}' declara `id: {declarado}`: el id es el "
                f"nombre de la carpeta ({path})."
            )
        resto = _ensure_commented_map(data)
        meta: dict[str, Any] = {}
        for clave in CAMPOS_DEL_FRONTMATTER:
            valor = resto.get(clave)
            if valor not in (None, "") and not (clave == "name" and valor == agent_id):
                # ruamel carga `>`/`|` como subclases de str que `safe_dump` no sabe
                # representar: al frontmatter va el texto plano.
                meta[clave] = str(valor) if isinstance(valor, str) else valor
        cuerpo = str(resto.get("system_prompt") or "").strip()
        for clave in ("id", *CAMPOS_DEL_FRONTMATTER, "system_prompt"):
            resto.pop(clave, None)

        path.mkdir(parents=True, exist_ok=True)
        soul = ""
        if meta:
            soul = "---\n" + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False) + "---\n"
        elif cuerpo.splitlines()[:1] == ["---"]:
            # Sin frontmatter, un cuerpo que abre con `---` se releería como uno:
            # un frontmatter vacío lo deja inequívoco.
            soul = "---\n---\n"
        self._escribir_atomico(path / SOUL_FILENAME, soul + cuerpo + "\n")
        config = path / CONFIG_FILENAME
        if resto:
            self._escribir_yaml(config, resto, header=_HEADERS[layer])
        else:
            config.unlink(missing_ok=True)

    def _leer_yaml(self, path: Path) -> dict:
        if not path.exists():
            return {}
        with path.open("r", encoding="utf-8") as f:
            data = self._yaml.load(f)
        if data is None:
            return {}
        return data  # type: ignore[no-any-return]

    def _escribir_yaml(self, path: Path, data: dict, *, header: str) -> None:
        cmap = _ensure_commented_map(data)
        if not path.exists():
            # Header comment solo al crear: en un fichero existente, los
            # comentarios del operador ya están en el CommentedMap.
            cmap.yaml_set_start_comment(header.strip())
        buf = io.StringIO()
        self._yaml.dump(cmap, buf)
        self._escribir_atomico(path, buf.getvalue())

    @staticmethod
    def _escribir_atomico(path: Path, contenido: str) -> None:
        """Escribe con tmp file + ``os.replace()`` y deja el fichero en ``600``."""
        es_archivo_nuevo = not path.exists()
        path.parent.mkdir(parents=True, exist_ok=True)
        # Mismo directorio → mismo filesystem → el rename es atómico.
        fd, tmp_path = tempfile.mkstemp(dir=path.parent, suffix=".tmp", prefix=".inaki-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(contenido)

            os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)  # 600

            os.replace(tmp_path, path)

            # El archivo puede haber existido con permisos laxos (editado a mano
            # o heredado de una instalación previa a la erradicación de secrets).
            if not es_archivo_nuevo:
                os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)

        except Exception:
            # Limpieza si algo falla antes del rename
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def list_agents(self) -> list[str]:
        """
        Ids de los agentes regulares: las carpetas de ``agents/main/``.

        Lista ordenada, sin carpetas ocultas (mismo criterio que el loader).
        Vacía si el directorio no existe. NO incluye los sub-agentes.
        """
        return [p.name for p in listar_carpetas_de_agente(self._main_dir)]

    def list_sub_agents(self) -> list[str]:
        """Ids de los sub-agentes: las carpetas de ``agents/sub/``."""
        return [p.name for p in listar_carpetas_de_agente(self._sub_agents_dir)]

    def layer_exists(self, layer: LayerName, agent_id: str | None = None) -> bool:
        """
        ``True`` si la capa existe: el fichero global, o el ``SOUL.md`` del agente.
        """
        path = self._layer_path(layer, agent_id)
        if layer is LayerName.GLOBAL:
            return path.exists()
        return (path / SOUL_FILENAME).is_file()

    def delete_layer(self, layer: LayerName, agent_id: str | None = None) -> None:
        """
        Elimina la capa indicada si existe. Idempotente.

        Para un agente borra ``SOUL.md`` y ``config.yaml`` y después su carpeta.
        Si la carpeta tiene algo más (un ``ext/`` con código del operador), no
        borra nada y levanta ``CapaNoBorrableError``: eso no se borra desde un editor de
        config.
        """
        path = self._layer_path(layer, agent_id)
        if layer is LayerName.GLOBAL:
            path.unlink(missing_ok=True)
            return
        if not path.is_dir():
            return
        # Los ficheros ocultos (`.DS_Store`, swap de editores) son ruido del sistema,
        # no contenido del agente: se borran con él. Una carpeta oculta, no.
        propios = {SOUL_FILENAME, CONFIG_FILENAME} | {
            p.name for p in path.iterdir() if p.name.startswith(".") and p.is_file()
        }
        ajenos = sorted(p.name for p in path.iterdir() if p.name not in propios)
        if ajenos:
            raise CapaNoBorrableError(
                f"No se borra el agente '{agent_id}': su carpeta {path} tiene además "
                f"{', '.join(ajenos)}. Borrala a mano."
            )
        for nombre in propios:
            (path / nombre).unlink(missing_ok=True)
        path.rmdir()

    def render_yaml(self, data: dict) -> str:
        """
        Serializa ``data`` a string YAML sin escribir a disco.

        Útil para generar el diff preview antes de confirmar un guardado.
        """
        buf = io.StringIO()
        self._yaml.dump(_ensure_commented_map(data), buf)
        return buf.getvalue()


# ---------------------------------------------------------------------------
# Helpers internos
# ---------------------------------------------------------------------------


def _ensure_commented_map(data: Any) -> CommentedMap:
    """
    Convierte ``data`` a ``CommentedMap`` si no lo es ya.

    Si ya es un ``CommentedMap`` (p. ej. leído via ruamel.yaml round-trip),
    lo devuelve sin tocar para preservar comentarios. Los dicts planos se
    convierten superficialmente (sin recursión profunda, para no perder la
    estructura que ya tiene ruamel en submapas).
    """
    if isinstance(data, CommentedMap):
        return data
    cm = CommentedMap()
    cm.update(data)
    return cm
