"""Unreal Engine versions (UE_5.6 and so on) from the Epic library.

Legendary hides everything in Epic's 'ue' namespace unless asked: that is the engine versions plus every
Fab/Marketplace item on the account. Asking for all of it fetches metadata for every freebie ever claimed,
which can be hundreds of requests. We only want the engine itself, so this fetches metadata for the engine
assets alone and leaves the Marketplace items out.

    epicfast list --unreal
    epicfast install UE_5.6 --path "D:\\Epic\\UE_5.6" --list-tags
    epicfast install 5.6 --path "D:\\Epic\\UE_5.6" --components ... / --base-only / --tags a,b
"""

from __future__ import annotations

import re
from typing import List, Optional

ENGINE_RE = re.compile(r"^UE_(\d+)\.(\d+)$")
_LOOSE_RE = re.compile(r"^(?:unreal\s*engine|unreal|ue)?[\s_-]*(\d+)\.(\d+)$", re.IGNORECASE)


def is_engine_name(app_name: Optional[str]) -> bool:
    return bool(ENGINE_RE.match(app_name or ""))


def normalize(app_name: str) -> str:
    """'5.6', 'ue5.6', 'UE 5.6', 'unreal 5.6', 'UE_5.6' -> 'UE_5.6'. Anything else comes back unchanged."""
    m = _LOOSE_RE.match((app_name or "").strip())
    return f"UE_{int(m.group(1))}.{int(m.group(2))}" if m else app_name


def engine_title(app_name: str) -> str:
    m = ENGINE_RE.match(app_name)
    return f"Unreal Engine {m.group(1)}.{m.group(2)}" if m else app_name


def _version_key(app_name: str):
    m = ENGINE_RE.match(app_name)
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def _engine_assets(core, platform: str, update: bool) -> dict:
    """{app_name: {platform: asset}} for engine versions only."""
    for p in dict.fromkeys(("Windows", platform)):
        core.get_assets(update_assets=update, platform=p)
    by_app: dict = {}
    for p, assets in (core.lgd.assets or {}).items():
        for a in assets or []:
            if getattr(a, "namespace", None) == "ue" and is_engine_name(a.app_name):
                by_app.setdefault(a.app_name, {})[p] = a
    return by_app


def _fetch_info(core, asset) -> dict:
    try:
        try:
            meta = core.egs.get_game_info(asset.namespace, asset.catalog_item_id, timeout=10.0)
        except TypeError:                                   # older Legendary: no timeout argument
            meta = core.egs.get_game_info(asset.namespace, asset.catalog_item_id)
    except Exception:                                       # noqa: BLE001 - a title is all we really need
        meta = None
    return meta or {"title": engine_title(asset.app_name), "namespace": asset.namespace}


def engines(core, platform: str = "Windows", update: bool = True) -> list:
    """Engine versions the signed-in account can download, newest first, as Legendary Game objects.

    Empty if the account has never had Unreal Engine (open the Unreal Engine tab in the Epic launcher once
    and accept its licence to add it)."""
    from legendary.models.game import Game
    out = []
    for app_name, infos in _engine_assets(core, platform, update).items():
        if platform not in infos:
            continue
        game = core.lgd.get_game_meta(app_name)
        stale = game is None or any(game.app_version(p) != a.build_version for p, a in infos.items())
        if stale:
            meta = _fetch_info(core, next(iter(infos.values())))
            meta.setdefault("namespace", "ue")
            game = Game(app_name=app_name, app_title=engine_title(app_name), metadata=meta, asset_infos=infos)
            core.lgd.set_game_meta(app_name, game)
        game.app_title = engine_title(app_name)              # Epic just calls every version "Unreal Engine"
        out.append(game)
    return sorted(out, key=lambda g: _version_key(g.app_name), reverse=True)


def find_app(core, app_name: str, platform: str = "Windows", update_meta: bool = True):
    """core.get_game(), but Unreal Engine versions are found too (Legendary's get_game never sees them)."""
    name = normalize(app_name)
    if not is_engine_name(name):
        return core.get_game(app_name, update_meta=update_meta, platform=platform)
    if not update_meta:
        game = core.lgd.get_game_meta(name)
        if game is not None:
            game.app_title = engine_title(name)
            return game
    return next((g for g in engines(core, platform, update=True) if g.app_name == name), None)


def list_lines(core, platform: str = "Windows") -> List[str]:
    rows = engines(core, platform)
    if not rows:
        return ["(no Unreal Engine versions on this account: open the Unreal Engine tab in the Epic "
                "Games Launcher once and accept the licence, then try again)"]
    return [f"{g.app_name:36s} {g.app_title}" for g in rows]
