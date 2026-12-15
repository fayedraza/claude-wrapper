"""Tolerant JSON-object file reader shared by the Settings Router's grant
store and the Claude model resolver."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def read_json_object(path: Path) -> dict[str, Any]:
    """Read a JSON file as a dict, tolerating a missing or malformed file.

    A missing file is an empty dict, not an error. A malformed file (not
    JSON, or JSON that isn't an object) is treated the same way rather than
    crashing. A genuine filesystem failure (permission denied, ...) is left
    to propagate so the gateway's `OSError` handler can surface it.
    """
    if not path.is_file():
        return {}
    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}
