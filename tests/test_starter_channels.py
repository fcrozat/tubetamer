"""Validation tests for the YAML-backed starter channel catalog."""

import pytest
import yaml

from data.starter_channels import load_starter_channels


@pytest.mark.parametrize(
    "contents",
    ["channels: null\n", "channels: {}\n", "channels: not-a-list\n"],
    ids=["null", "mapping", "string"],
)
def test_invalid_channels_collection_returns_empty_list(tmp_path, contents):
    path = tmp_path / "starter.yaml"
    path.write_text(contents)

    assert load_starter_channels(path) == []


@pytest.mark.parametrize(
    "entry",
    [
        {"handle": None, "name": "SciShow"},
        {"handle": "@scishow", "name": None},
        {"handle": "@scishow", "name": "SciShow", "category": None},
        {"handle": "@scishow", "name": "SciShow", "description": None},
    ],
    ids=["null-handle", "null-name", "null-category", "null-description"],
)
def test_non_string_entry_fields_are_skipped(tmp_path, entry):
    path = tmp_path / "starter.yaml"
    path.write_text(yaml.safe_dump({"channels": [entry]}))

    assert load_starter_channels(path) == []
