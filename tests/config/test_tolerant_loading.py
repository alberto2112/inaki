"""Carga tolerante (``carga-tolerante``): avisar y seguir, salvo con defaults peligrosos.

Un parámetro que sobra o un valor inválido se ignora con un aviso que nombra el fichero
y la clave. Solo paran los campos cuyo default puede hacer daño.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from inaki.channels.telegram.config import telegram_config
from inaki.config import AgentConfig, AgentRegistry, GlobalConfig, load_global_config
from inaki.config.tolerance import (
    ConfigIssue,
    ConfigIssues,
    UnsafeDefaultError,
    unsafe_default_paths,
)
from inaki.shared.errors import ConfigError
from tests.agents_on_disk import write_agent

_BASE = "llm: {provider: groq, model: m}\n"


def _load(
    tmp_path: Path,
    global_yaml: str = _BASE,
    *,
    agent: str | None = None,
    sub: str | None = None,
) -> tuple[GlobalConfig, AgentRegistry, ConfigIssues]:
    config_dir, agents_dir = tmp_path / "config", tmp_path / "agents"
    config_dir.mkdir()
    (config_dir / "global.yaml").write_text(global_yaml, encoding="utf-8")
    write_agent(agents_dir, "sano", "name: Sano\ndescription: d\n")
    if agent is not None:
        write_agent(agents_dir, "dev", f"name: Dev\ndescription: d\n{agent}")
    if sub is not None:
        write_agent(agents_dir, "worker", f"name: W\ndescription: d\n{sub}", sub=True)
    issues = ConfigIssues()
    cfg, raw = load_global_config(config_dir, issues=issues)
    return cfg, AgentRegistry(agents_dir, raw, issues=issues), issues


def _text(issues: ConfigIssues) -> str:
    return "\n".join(str(i) for i in issues)


# --- lo que se ignora con aviso ---------------------------------------------------------------


def test_clean_config_has_no_issues(tmp_path: Path) -> None:
    _, _, issues = _load(
        tmp_path,
        _BASE + "channels: {thinking_indicator: true, telegram: {allowed_chat_ids: [1]}}\n"
        "photos: {faces: null, scene: {model: x}}\nknowledge: {sources: null}\n"
        "backup:\nproviders: {groq: {api_key: k}, ollama: null}\n",
        agent="transcription: null\nphotos: {scene: {model: y}}\n",
        sub="tools: {allowed: [read_file]}\n",
    )

    assert _text(issues) == ""


@pytest.mark.parametrize(
    "yaml, expected",
    [
        ("llm: {model: m, temperatura: 0.9}\n", ["llm.temperatura", "'temperature'"]),
        ("schedulr: {max_retries: 1}\n", ["schedulr", "'scheduler'"]),
        ("delegation: {grant_workdir: true}\n", ["delegation.grant_workdir"]),
        ("memories: {capture: {zzz: 1}}\n", ["memories.capture.zzz"]),
        ("channels: {slack: {token: t}}\n", ["channels.slack"]),
        ("listeners: {nadie: {port: 1}}\n", ["listeners.nadie"]),
    ],
)
def test_unknown_key_in_global_is_reported_and_ignored(
    tmp_path: Path, yaml: str, expected: list[str]
) -> None:
    _, registry, issues = _load(tmp_path, yaml)

    assert registry.get("sano")
    assert len(issues) == 1, _text(issues)
    for fragment in ["config/global.yaml", *expected]:
        assert fragment in _text(issues)


def test_rest_of_the_block_survives(tmp_path: Path) -> None:
    cfg, _, _ = _load(tmp_path, "llm: {model: mio, temperatura: 0.9, timeout_seconds: sesenta}\n")

    assert cfg.llm.model == "mio"
    assert cfg.llm.timeout_seconds == 60


def test_invalid_value_says_what_applies(tmp_path: Path) -> None:
    _, _, issues = _load(tmp_path, "llm: {timeout_seconds: sesenta}\n")

    assert "llm.timeout_seconds" in _text(issues)
    assert "60" in _text(issues)


def test_invalid_value_in_agent_falls_back_to_global(tmp_path: Path) -> None:
    _, registry, issues = _load(
        tmp_path, "llm: {timeout_seconds: 120}\n", agent="llm: {timeout_seconds: -1}\n"
    )

    assert registry.get("dev").llm.timeout_seconds == 120
    assert "main/dev" in _text(issues)
    assert "120" in _text(issues)


def test_scalar_where_a_block_goes(tmp_path: Path) -> None:
    cfg, _, issues = _load(tmp_path, "llm: groq\nscheduler: {enabled: true}\n")

    assert cfg.llm.timeout_seconds == 60
    assert "llm" in _text(issues)


def test_secret_value_never_reaches_the_issue(tmp_path: Path) -> None:
    _, _, issues = _load(
        tmp_path, _BASE + "providers: {groq: {api_key: [sk-muy-secreta], api_ky: sk-otra}}\n"
    )

    assert "providers.groq.api_key" in _text(issues)
    assert "sk-" not in _text(issues)


def test_invalid_item_only_loses_that_item(tmp_path: Path) -> None:
    cfg, _, issues = _load(
        tmp_path, "knowledge: {sources: [{type: document}, {id: b, type: document, path: /b}]}\n"
    )

    assert [s.id for s in cfg.knowledge.sources] == ["b"]
    assert len(issues) == 1


def test_channel_blocks_are_repaired(tmp_path: Path) -> None:
    _, registry, issues = _load(
        tmp_path, agent="channels: {telegram: {reaction: true, groups: {behavior: gritar}}}\n"
    )

    tg = telegram_config(registry.get("dev"))
    assert tg is not None and tg.groups is not None and tg.groups.behavior == "mention"
    assert "channels.telegram.reaction" in _text(issues)
    assert "channels.telegram.groups.behavior" in _text(issues)


def test_block_that_contradicts_itself_is_dropped_whole(tmp_path: Path) -> None:
    """Un error entre campos no señala a uno: se apaga el bloque, no se adivina cuál sobra."""
    _, registry, issues = _load(
        tmp_path,
        agent="channels: {telegram: {reactions: true, broadcast: "
        "{auth: x, server: {port: 5000}, client: {host: h, port: 5001}}}}\n",
    )

    tg = telegram_config(registry.get("dev"))
    assert tg is not None and tg.broadcast is None and tg.reactions is True
    assert "channels.telegram.broadcast" in _text(issues)


def test_global_block_in_agent_is_reported(tmp_path: Path) -> None:
    _, registry, issues = _load(
        tmp_path, agent="scheduler: {db_filename: otra.db}\nphotos: {faces: {model: buffalo_l}}\n"
    )

    assert registry.get("dev")
    assert "scheduler" in _text(issues) and "GLOBAL" in _text(issues)
    assert "photos.faces" in _text(issues)


def test_sub_agent_delta_is_repaired_for_delegation(tmp_path: Path) -> None:
    """La delegación vuelve a leer el delta crudo: si llevara la clave mala, fallaría ahí."""
    _, registry, issues = _load(
        tmp_path, sub="llm: {temperatura: 1}\ndelegation: {timeout_seconds: 9}\n"
    )

    raw = registry.get_sub_agent_raw("worker")
    assert raw is not None
    assert not raw.get("llm") and not raw.get("delegation")
    assert "delegation.timeout_seconds" in _text(issues)


# --- lo que para -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "yaml, path",
    [
        ("backup: {retention_days: nunca}\n", "backup.retention_days"),
        ("backup: {retention_day: 0}\n", "backup.retention_days"),
        ("backup: 0\n", "backup"),
        ("bakup: {retention_days: 0}\n", "backup.retention_days"),
        ("app: {data_dri: /x}\n", "app.data_dir"),
        ("data_dir: /x\n", "app.data_dir"),
        ("memories: {db_filename: [a]}\n", "memories.db_filename"),
        ("memories: {consolidation: {keep_last_message: 500}}\n", "keep_last_messages"),
        ("embedding: {dimensions: 768}\n", "embedding.dimension"),
    ],
)
def test_unsafe_default_stops_in_global(tmp_path: Path, yaml: str, path: str) -> None:
    with pytest.raises(UnsafeDefaultError) as exc:
        _load(tmp_path, yaml)

    assert "config/global.yaml" in str(exc.value)
    assert path in str(exc.value)


@pytest.mark.parametrize(
    "yaml",
    [
        "tools: {allowed: read_file}\n",
        "tools: {alowed: [read_file]}\n",
        "workspace: {containment: strictt}\n",
        "delegation: {allowed_target: [x]}\n",
    ],
)
def test_unsafe_default_stops_in_agent(tmp_path: Path, yaml: str) -> None:
    with pytest.raises(UnsafeDefaultError, match="main/dev"):
        _load(tmp_path, agent=yaml)


def test_unsafe_fields_are_schema_marks() -> None:
    paths = unsafe_default_paths(GlobalConfig) | unsafe_default_paths(AgentConfig)

    assert {
        "app.data_dir",
        "backup.retention_days",
        "chat_history.db_filename",
        "delegation.allowed_targets",
        "embedding.dimension",
        "memories.consolidation.keep_last_messages",
        "tools.allowed",
        "workspace.containment",
    } <= paths
    assert "llm.timeout_seconds" not in paths


def test_unreadable_global_still_stops(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="mapa"):
        _load(tmp_path, "- a\n- b\n")


# --- un agente irrecuperable no arrastra a los demás -------------------------------------------


@pytest.mark.parametrize("content", ["llm: [sin cerrar\n", "- lista\n"])
def test_unloadable_agent_is_skipped(tmp_path: Path, content: str) -> None:
    config_dir, agents_dir = tmp_path / "config", tmp_path / "agents"
    config_dir.mkdir()
    write_agent(agents_dir, "sano", "name: S\ndescription: d\n")
    broken = write_agent(agents_dir, "roto", "name: R\ndescription: d\n")
    (broken / "config.yaml").write_text(content, encoding="utf-8")
    issues = ConfigIssues()
    _, raw = load_global_config(config_dir, issues=issues)

    registry = AgentRegistry(agents_dir, raw, issues=issues)

    assert [a.id for a in registry.list_all()] == ["sano"]
    assert registry.skipped == ("roto",)
    assert "roto" in _text(issues) and "no arranca" in _text(issues)


def test_all_agents_unloadable_stops(tmp_path: Path) -> None:
    """Sin ningún agente, seguir sería un daemon vacío que se dice sano."""
    agents_dir = tmp_path / "agents"
    (agents_dir / "main" / "roto").mkdir(parents=True)

    with pytest.raises(ConfigError, match="SOUL.md"):
        AgentRegistry(agents_dir, {}, issues=ConfigIssues())


# --- los overrides de `config set` siguen estrictos ----------------------------------------------


def test_runtime_layer_stays_strict_over_a_repaired_disk(tmp_path: Path) -> None:
    (tmp_path / "global.yaml").write_text("llm: {temperatura: 1}\n", encoding="utf-8")
    issues = ConfigIssues()

    cfg, _ = load_global_config(tmp_path, runtime={"llm": {"temperature": 0.1}}, issues=issues)
    assert cfg.llm.temperature == 0.1 and len(issues) == 1

    with pytest.raises((ConfigError, ValueError), match="temperatura"):
        load_global_config(tmp_path, runtime={"llm": {"temperatura": 1}}, issues=ConfigIssues())


# --- casos que encontró la verificación independiente --------------------------------------------


def test_sub_agent_keeps_inherit(tmp_path: Path) -> None:
    """``inherit`` no es del schema: es la instrucción que la delegación resuelve con el caller."""
    _, registry, issues = _load(tmp_path, sub="workspace: {inherit: true}\n")

    raw = registry.get_sub_agent_raw("worker")
    assert raw is not None and raw["workspace"] == {"inherit": True}
    assert _text(issues) == ""


def test_inherit_outside_a_sub_agent_is_unknown(tmp_path: Path) -> None:
    _, _, issues = _load(tmp_path, agent="llm: {inherit: true}\n")

    assert "llm.inherit" in _text(issues)


def test_empty_channel_block_in_global_loads(tmp_path: Path) -> None:
    _, registry, issues = _load(tmp_path, _BASE + "channels:\n  telegram:\n  cli:\n")

    assert registry.get("sano") and _text(issues) == ""


def test_sub_agent_contradiction_does_not_reach_the_delegation(tmp_path: Path) -> None:
    _, registry, issues = _load(
        tmp_path, sub="channels: {telegram: {broadcast: {enabled: true}}}\n"
    )

    raw = registry.get_sub_agent_raw("worker")
    assert raw is not None and "broadcast" not in raw["channels"]["telegram"]
    assert "channels.telegram.broadcast" in _text(issues)


def test_null_provider_in_agent_still_clears_the_inherited_one(tmp_path: Path) -> None:
    _, registry, issues = _load(
        tmp_path,
        _BASE + "providers: {groq: {api_key: G}}\n",
        agent="providers: {groq: null}\n",
    )

    assert registry.get("dev").providers["groq"].api_key is None
    assert _text(issues) == ""


@pytest.mark.parametrize(
    "yaml",
    [
        "memories: {consolidation: {enabled: flase}}\n",
        "memories: {consolidation: {enable: false}}\n",
        "memories: {consolidation: {channels_infused: telegram}}\n",
        "scheduler: {enabled: nop}\n",
    ],
)
def test_what_was_meant_to_be_off_does_not_turn_on(tmp_path: Path, yaml: str) -> None:
    with pytest.raises(UnsafeDefaultError):
        _load(tmp_path, yaml)


def test_ambiguous_names_in_another_block_do_not_stop(tmp_path: Path) -> None:
    """``enabled`` o ``model`` existen en muchos bloques: fuera de sitio no señalan a ninguno."""
    _, _, issues = _load(tmp_path, _BASE + "app: {enabled: true}\nuser: {model: x}\n")

    assert len(issues) == 2


def test_an_old_issue_is_the_same_even_if_what_applies_changes(tmp_path: Path) -> None:
    def load(name: str, tokens: int, agent: str) -> set[ConfigIssue]:
        home = tmp_path / name
        home.mkdir()
        _, _, issues = _load(home, f"llm: {{max_tokens: {tokens}}}\n", agent=agent)
        return {replace(i, where="") for i in issues}

    old = load("a", 2048, "llm: {max_tokens: abc}\n")
    assert load("b", 4096, "llm: {max_tokens: abc}\n") == old
    assert load("c", 2048, "llm: {max_tokens: otra}\n") != old, "otro valor malo sí es nuevo"


@pytest.mark.parametrize(
    ("yaml", "block", "expected"),
    [
        (
            "llm: {inherit: false, model: own}\n",
            "llm",
            {"inherit": False, "model": "own"},
        ),
        (
            "workspace: {inherit: false, containment: strict}\n",
            "workspace",
            {"inherit": False, "containment": "strict"},
        ),
        (
            "tools: {inherit: false, allowed: [read_file]}\n",
            "tools",
            {"inherit": False, "allowed": ["read_file"]},
        ),
    ],
)
def test_sub_agent_can_refuse_to_inherit(
    tmp_path: Path, yaml: str, block: str, expected: dict
) -> None:
    _, registry, issues = _load(tmp_path, sub=yaml)

    raw = registry.get_sub_agent_raw("worker")
    assert raw is not None and raw[block] == expected
    assert _text(issues) == ""
