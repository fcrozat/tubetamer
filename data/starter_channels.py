"""Loader for the starter channels YAML file."""

import logging
import re
from pathlib import Path
from typing import Optional

import yaml

logger = logging.getLogger(__name__)

_HANDLE_RE = re.compile(r"^@[\w.-]+$")
_VALID_CATEGORIES = {"edu", "fun"}


def load_starter_channels(path: Optional[Path] = None) -> list[dict]:
    """Load and validate starter channels from a YAML file.

    Returns a list of dicts with keys: handle, name, category, description.
    Returns [] if the file is missing or invalid.
    """
    if path is None or not path.exists():
        logger.debug(f"Starter channels file not found: {path}")
        return []

    try:
        with open(path) as f:
            data = yaml.safe_load(f)
    except Exception as e:
        logger.warning(f"Failed to load starter channels: {e}")
        return []

    if not isinstance(data, dict) or "channels" not in data:
        logger.warning("Starter channels file missing 'channels' key")
        return []

    channels = data["channels"]
    if not isinstance(channels, list):
        logger.warning("Starter channels 'channels' value must be a list")
        return []

    result = []
    for entry in channels:
        if not isinstance(entry, dict):
            continue
        fields = [
            entry.get(key, "")
            for key in ("handle", "name", "category", "description")
        ]
        if any(not isinstance(value, str) for value in fields):
            logger.warning(f"Skipping starter channel with non-string metadata: {entry}")
            continue
        handle, name, category, description = (value.strip() for value in fields)
        if not handle or not name:
            logger.warning(f"Skipping starter channel missing handle/name: {entry}")
            continue
        if not _HANDLE_RE.fullmatch(handle):
            logger.warning(f"Skipping invalid handle: {handle}")
            continue
        category = category.lower() or None
        if category and category not in _VALID_CATEGORIES:
            logger.warning(f"Skipping invalid category '{category}' for {handle}")
            category = None
        result.append({
            "handle": handle.lower(),
            "name": name,
            "category": category,
            "description": description,
        })

    logger.info(f"Loaded {len(result)} starter channels")
    return result
