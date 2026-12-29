"""epicfast's own record of where it installed each game (~/.epicfast/installs.json).

Without it, a game installed outside the library folder (another drive, say) is forgotten as soon as the
download ends unless the Epic launcher or Heroic happens to list it.
"""

from __future__ import annotations

import json
import os
from typing import Dict, List, Optional


def registry_path() -> str:
    return os.path.join(os.path.expanduser("~"), ".epicfast", "installs.json")


def load() -> Dict[str, dict]:
    """{app_name: {"path", "version", "tags", "title"}}; empty if there is no readable record."""
    try:
        with open(registry_path(), encoding="utf-8") as f:
            data = json.load(f)
        return {k: v for k, v in data.items() if isinstance(v, dict) and v.get("path")}
    except (OSError, ValueError, AttributeError):
        return {}


def record(app_name: str, path: str, version: Optional[str] = None, tags: Optional[List[str]] = None,
           title: Optional[str] = None) -> None:
    data = load()
    data[app_name] = {"path": os.path.abspath(path), "version": version,
                      "tags": list(tags) if tags is not None else None, "title": title}
    target = registry_path()
    os.makedirs(os.path.dirname(target), exist_ok=True)
    tmp = target + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, target)
