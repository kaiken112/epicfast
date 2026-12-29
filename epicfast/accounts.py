"""Several Epic accounts side by side.

Each account is its own Legendary config folder (that is where Legendary keeps `user.json`), so switching
accounts is just pointing epicfast at a different folder. Layout under ~/.epicfast:

    legendary/                  the original single login ("main"), kept so nothing existing breaks
    accounts/<id>/legendary/    every account added later
    accounts.json               which added accounts exist

Heroic's saved login, when there is one, is listed too (id "heroic") but is only ever read, never changed.
"""

from __future__ import annotations

import json
import os
import shutil
import uuid
from typing import Dict, List, Optional

MAIN, HEROIC = "main", "heroic"


def _home() -> str:
    return os.path.join(os.path.expanduser("~"), ".epicfast")


def accounts_root() -> str:
    return os.path.join(_home(), "accounts")


def registry_path() -> str:
    return os.path.join(_home(), "accounts.json")


def norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def new_id() -> str:
    return uuid.uuid4().hex[:8]


def config_dir_for(account_id: str) -> str:
    return os.path.join(accounts_root(), account_id, "legendary")


def read_info(config_dir: str) -> Dict[str, Optional[str]]:
    """{"name", "account_id"} from a config folder's user.json (None for whatever isn't there). Only those
    two fields are read; the tokens next to them are never touched."""
    try:
        with open(os.path.join(config_dir, "user.json"), encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {"name": None, "account_id": None}
    if not isinstance(d, dict):
        return {"name": None, "account_id": None}
    return {"name": d.get("displayName") or None, "account_id": d.get("account_id") or None}


def _load_ids() -> List[str]:
    try:
        with open(registry_path(), encoding="utf-8") as f:
            ids = json.load(f).get("accounts", [])
    except (OSError, ValueError, AttributeError):
        return []
    return [i for i in ids if isinstance(i, str) and i.isalnum()]


def _save_ids(ids: List[str]) -> None:
    os.makedirs(_home(), exist_ok=True)
    with open(registry_path(), "w", encoding="utf-8") as f:
        json.dump({"accounts": ids}, f)


def register(account_id: str) -> None:
    ids = _load_ids()
    if account_id not in ids:
        _save_ids(ids + [account_id])


def unregister(account_id: str) -> None:
    _save_ids([i for i in _load_ids() if i != account_id])
    shutil.rmtree(os.path.join(accounts_root(), account_id), ignore_errors=True)


def list_accounts(own_dir: str, heroic_dir: Optional[str]) -> List[Dict[str, Optional[str]]]:
    """Every account epicfast can use: the original login, the added ones, then Heroic's.
    Each: {"id", "name", "account_id", "source" ("epicfast"|"heroic"), "config_dir"}."""
    out = []
    main = read_info(own_dir)
    if main["name"] or main["account_id"]:
        out.append({"id": MAIN, "source": "epicfast", "config_dir": own_dir, **main})
    for i in _load_ids():
        d = config_dir_for(i)
        if os.path.isdir(d):
            out.append({"id": i, "source": "epicfast", "config_dir": d, **read_info(d)})
    if heroic_dir:
        out.append({"id": HEROIC, "source": "heroic", "config_dir": heroic_dir, **read_info(heroic_dir)})
    return out


def resolve(name: str, own_dir: str, heroic_dir: Optional[str]) -> Optional[str]:
    """Config folder for an account given by id or by (case-insensitive) display name."""
    want = (name or "").strip().lower()
    for a in list_accounts(own_dir, heroic_dir):
        if want in (a["id"].lower(), (a["name"] or "").lower()):
            return a["config_dir"]
    return None


def same_account(entries: List[dict], account_id: Optional[str]) -> Optional[dict]:
    """The epicfast-owned entry already signed in as this Epic account, if any (Heroic's is never replaced)."""
    if not account_id:
        return None
    return next((e for e in entries if e["source"] == "epicfast" and e["account_id"] == account_id), None)
