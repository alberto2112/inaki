"""The user's choice: defaults are the full export; a subset narrows."""

from __future__ import annotations

from inaki.backup.selection import DATABASE_KINDS, Selection


def test_default_selection_is_the_full_export() -> None:
    sel = Selection()
    assert sel.is_full
    assert not sel.cuts_agents
    assert sel.workspace_mode() == "all"
    assert sel.database_kinds() == frozenset(DATABASE_KINDS)
    assert sel.to_manifest()["scope"] == "full"


def test_subset_of_agents_cuts_and_leaves_global_kinds_out() -> None:
    sel = Selection(agents=frozenset({"bot"}))
    assert not sel.is_full
    assert sel.cuts_agents
    assert sel.workspace_mode() == "referenced"
    assert "faces" not in sel.database_kinds()
    assert "history" in sel.database_kinds()


def test_explicit_choices_win_over_defaults() -> None:
    sel = Selection(agents=frozenset({"bot"}), databases=frozenset({"faces"}), workspace="none")
    assert sel.database_kinds() == {"faces"}
    assert sel.workspace_mode() == "none"


def test_manifest_block_names_only() -> None:
    sel = Selection(agents=frozenset({"b", "a"}), sensitive=True, caches=True)
    block = sel.to_manifest()
    assert block["agents"] == ["a", "b"]
    assert block["sub_agents"] == "all"
    assert block["scope"] == "partial"
    assert block["sensitive"] is True and block["caches"] is True


def test_only_dropping_config_is_partial() -> None:
    assert not Selection(config=False).is_full
    assert Selection(workspace="all").is_full


def test_an_explicit_null_is_the_default_for_every_field() -> None:
    from inaki.backup.selection import selection_from_fields

    nulls = {key: None for key in ("agents", "config", "workspace", "include_caches")}
    assert selection_from_fields(nulls) == Selection()
