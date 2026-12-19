"""``include_targets`` lists exactly the files ``expand_includes`` would read."""

from pathlib import Path

from inaki.kernel._turn_pipeline import include_targets


def test_lists_clean_includes_only_resolved_like_expand_includes() -> None:
    text = "\n".join(
        [
            "intro",
            "@include(prompts/a.md)",
            "   @include( /abs/b.md )",
            "prosa con @include(dirty.md) adentro",
        ]
    )
    assert include_targets(text, "/home/x") == [Path("/home/x/prompts/a.md"), Path("/abs/b.md")]
