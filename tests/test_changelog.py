"""Regression tests for Telegram changelog section selection."""

from bot.commands import _latest_changelog_section


def test_empty_unreleased_section_is_skipped():
    content = "# Changelog\n\n## Unreleased\n\n## v1.4.1 - 2026-12-22\n\n- Fixed\n"
    latest = _latest_changelog_section(content)
    assert latest.startswith("## v1.4.1")
    assert "Unreleased" not in latest


def test_content_without_released_sections_is_preserved():
    content = "# Changelog\n\n## Unreleased\n\n- Work in progress\n"
    assert _latest_changelog_section(content) == content.strip()
